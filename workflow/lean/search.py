"""Select a local Stoogle index and serve offline queries from proof sessions."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from ..common import atomic_json, read_json
from .stoogle_mcp import StoogleServer

QUERY_TIMEOUT = 90  # The proof session waits up to 100 seconds for a reply.
HYBRID_PROBE_TIMEOUT = 180  # Allow for cold model loads before serving queries.


def _fallback_output(command, env, timeout, stop):
    """Let run shutdown interrupt a CLI fallback, including a cold model load."""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, start_new_session=True) as proc:
        try:
            while not stop.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    stdout, _ = proc.communicate(timeout=min(0.2, left))
                except subprocess.TimeoutExpired:
                    continue
                if proc.returncode:
                    raise subprocess.CalledProcessError(proc.returncode, command)
                return stdout
            raise TimeoutError('Stoogle CLI stopped or timed out')
        finally:
            if proc.poll() is None:
                proc.kill()


@dataclass(frozen=True)
class Stoogle:
    executable: str
    index: Path
    commit: str
    checksum: str
    mode: str = 'lexical'
    cpu_only: bool = False

    @staticmethod
    def environment():
        # The index and models are installed by the operator. A query must not fetch them.
        return dict(os.environ, HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')

    def command(self, operation, *args):
        # Stoogle auto-selects CUDA and reranks on GPU when the index has a reranker.
        options = ['--device', 'cpu', '--rerank', 'off'] if self.cpu_only else []
        return [self.executable, operation, '--index', str(self.index), *options, *args]

    def validate_index(self, data):
        if not isinstance(data, dict) or data.get('commit') != self.commit:
            raise ValueError('Stoogle returned a different StatLean commit')
        if data.get('mode') != self.mode:
            raise ValueError('Stoogle returned a different index mode')
        if data.get('corpus_sha256', self.checksum) != self.checksum:
            raise ValueError('Stoogle corpus changed')
        return data

    def _run(self, operation: str, *args, timeout=QUERY_TIMEOUT, stop=None):
        command = self.command(operation, *args)
        if stop is None:
            output = subprocess.run(command, capture_output=True, timeout=timeout, check=True,
                                    env=self.environment(), stdin=subprocess.DEVNULL).stdout
        else:
            output = _fallback_output(command, self.environment(), timeout, stop)
        return self.validate_index(json.loads(output))

    def _search(self, text: str, limit: int, *, timeout=QUERY_TIMEOUT, stop=None):
        args = ('search', '--limit', str(limit), '--', text)
        tool = self
        start = time.monotonic()
        try:
            data = tool._run(*args, timeout=timeout, stop=stop)
        except subprocess.CalledProcessError:
            # CUDA can be visible but unusable. Share the query timeout with one CPU retry.
            remaining = timeout - (time.monotonic() - start)
            if self.mode != 'hybrid' or self.cpu_only or remaining <= 0:
                raise
            tool = replace(self, cpu_only=True)
            data = tool._run(*args, timeout=remaining, stop=stop)
        if not isinstance(data.get('results'), list):
            raise ValueError('Invalid Stoogle results')
        return tool, data

    def query(self, text: str, *, server=None) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > 2000 or '\x00' in text:
            raise ValueError('Invalid search query')
        if server is None:
            return self._search(text, 8)[1]
        deadline = time.monotonic() + QUERY_TIMEOUT
        data = server.search(text, deadline)
        if data is not None:
            return data
        remaining = deadline - time.monotonic()
        if server.stop.is_set() or remaining <= 0:
            raise TimeoutError('Stoogle query stopped or timed out')
        return self._search(text, 8, timeout=remaining, stop=server.stop)[1]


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
                if not probe['results']:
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


def _serve_queries(query, directory, stop):
    while not stop.wait(0.1):
        for request in directory.glob('*.query'):
            if stop.is_set():
                return
            try:
                if request.is_symlink() or not request.is_file():
                    continue
                with request.open('rb') as stream:
                    text = json.loads(stream.read(16384))
                result = query(text)
            except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
                result = {'error': 'local index unavailable or invalid query'}
            try:
                request.unlink()
                atomic_json(request.with_suffix('.reply'), result)
            except OSError:
                pass  # The session may have timed out.


@contextmanager
def serve_stoogle(tool):
    """Use a private run directory for local queries. Offline sandboxes can block Unix sockets."""
    if not tool:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix='wf-search-', dir='/tmp') as directory:
        server = StoogleServer(tool)
        query = partial(tool.query, server=server)
        thread = threading.Thread(target=_serve_queries, args=(query, Path(directory), server.stop), daemon=True)
        thread.start()
        try:
            yield directory
        finally:
            server.stop.set()
            thread.join()
            server.close()
