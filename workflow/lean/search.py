"""Select a local Stoogle index and expose a query-only socket to proof sessions."""
from __future__ import annotations

import json
import os
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ..common import read_json

QUERY_TIMEOUT = 90  # The proof session waits up to 100 seconds on the socket.
HYBRID_PROBE_TIMEOUT = 180  # Allow for cold model loads before serving queries.


@dataclass(frozen=True)
class Stoogle:
    executable: str
    index: Path
    commit: str
    checksum: str
    mode: str = 'lexical'
    cpu_only: bool = False

    def _run(self, operation: str, *args, timeout=QUERY_TIMEOUT):
        # The index and models are installed by the operator. A query must not fetch them.
        env = dict(os.environ, HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
        # Stoogle auto-selects CUDA and reranks on GPU when the index has a reranker.
        options = ['--device', 'cpu', '--rerank', 'off'] if self.cpu_only else []
        result = subprocess.run([self.executable, operation, '--index', str(self.index), *options, *args],
                                capture_output=True, timeout=timeout, check=True, env=env, stdin=subprocess.DEVNULL)
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or data.get('commit') != self.commit:
            raise ValueError('Stoogle returned a different StatLean commit')
        return data

    def _search(self, text: str, limit: int, *, timeout=QUERY_TIMEOUT):
        args = ('search', '--limit', str(limit), '--', text)
        tool = self
        start = time.monotonic()
        try:
            data = tool._run(*args, timeout=timeout)
        except subprocess.CalledProcessError:
            # CUDA can be visible but unusable. Share the query timeout with one CPU retry.
            remaining = timeout - (time.monotonic() - start)
            if self.mode != 'hybrid' or self.cpu_only or remaining <= 0:
                raise
            tool = replace(self, cpu_only=True)
            data = tool._run(*args, timeout=remaining)
        if not isinstance(data.get('results'), list):
            raise ValueError('Invalid Stoogle results')
        return tool, data

    def query(self, text: str) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > 2000 or '\x00' in text:
            raise ValueError('Invalid search query')
        return self._search(text, 8)[1]


def find_stoogle(libraries: dict, policy: bool | str, fallback=None, *, device: str = 'auto'):
    """Prefer an exact index. Only the configured alternate revision may supply older hints."""
    commit = libraries['statlean']
    if policy is False or policy == 'off':
        return None, 'disabled'
    executable = shutil.which('stoogle')
    if not commit:
        reason = 'no StatLean dependency'
    elif not executable:
        reason = 'stoogle is not on PATH'
    else:
        cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
        home = Path(os.environ.get('STOOGLE_HOME') or cache / 'stoogle')
        reason = f'no matching index for StatLean {commit} in {home}'
        seen, candidates = set(), []
        installed = sorted(path.parent for path in home.glob('*/manifest.json'))
        for candidate in [home / 'current', *installed]:
            try:
                index = candidate.resolve(strict=True)
                if index in seen:
                    continue
                seen.add(index)
                source = read_json(index / 'manifest.json', unique=True)
                revision = source.get('commit') if isinstance(source, dict) else None
                if not revision or revision not in (commit, fallback):
                    continue
                reason = 'index metadata disagrees with the Lean or Mathlib version'
                if (source.get('lean_toolchain') != libraries['lean_toolchain']
                        or source.get('mathlib_rev') != libraries['mathlib']):
                    continue
                reason = 'Stoogle index failed integrity checks'
                meta = read_json(index / 'index.json', unique=True)
                checksum = source.get('corpus_sha256')
                if not isinstance(meta, dict) or not isinstance(checksum, str) or len(checksum) != 64 or (
                        meta.get('corpus_sha256') != checksum):
                    continue
                mode = meta.get('mode', 'lexical')
                if mode in ('lexical', 'hybrid'):
                    candidates.append(Stoogle(executable, index, revision, checksum, mode,
                                              cpu_only=mode == 'hybrid' and device == 'cpu'))
            except (ValueError, RuntimeError, OSError):
                continue
        for tool in sorted(candidates, key=lambda t: (t.commit != commit, t.mode != 'hybrid')):
            try:
                reason = 'Stoogle index failed integrity checks'
                if tool.mode == 'lexical':
                    if tool._run('search', '--limit', '1', '--', '').get('results') == []:
                        return tool, f'lexical (CPU) · {tool.index}'
                    continue
                # An empty query skips lazy model loading, so exercise inference offline.
                reason = 'Stoogle hybrid search failed offline. Check the index and cached models'
                tool, probe = tool._search('theorem', 1, timeout=HYBRID_PROBE_TIMEOUT)
                if probe.get('mode') != 'hybrid' or not probe['results']:
                    continue
                detail = 'GPU reranking' if probe.get('reranked') else 'no reranking'
                if device == 'cpu':
                    detail = 'CPU, no reranking'
                elif tool.cpu_only:
                    detail = 'CPU fallback, no reranking'
                return tool, f'hybrid ({detail}) · {tool.index}'
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                continue
    if policy == 'required':
        raise ValueError(f'Stoogle required: {reason}')
    return None, reason


class _SearchRequest(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            text = json.loads(self.rfile.readline(16384))
            result = self.server.tool.query(text)
        except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
            result = {'error': 'local index unavailable or invalid query'}
        try:
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b'\n')
        except OSError:
            pass  # The asking session may have ended.


@contextmanager
def serve_stoogle(tool):
    """Expose a query socket to the proof sessions for one run."""
    if not tool:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix='wf-search-', dir='/tmp') as directory:
        with socketserver.UnixStreamServer(directory + '/stoogle.sock', _SearchRequest) as server:
            server.tool = tool
            thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                yield directory
            finally:
                server.shutdown()
                thread.join()
