"""Check local tools and initialize the Lean environment."""
from __future__ import annotations

import fcntl
import os
import re
from pathlib import Path
import shutil
import ssl
import subprocess
import sys

from . import lean_mcp, libraries, search
from ..sessions.admission import Admission


def lean_env():
    env = os.environ.copy()
    for key in ('ELAN_TOOLCHAIN', 'LEAN_PATH', 'LEAN_SRC_PATH'):
        env.pop(key, None)
    return env


def proof_env(threads):
    env = lean_env()
    requested = env.get('LEAN_NUM_THREADS', '')
    if requested.isdecimal() and int(requested) > 0:
        threads = min(threads, int(requested))
    env['LEAN_NUM_THREADS'] = str(threads)
    return env


def check_tools(cfg, verbose=False):
    missing = []
    for name in ['git', 'rsync', 'elan', 'lake', 'lean', cfg['backend']]:
        path = shutil.which(name)
        if verbose:
            print(f"{name}: {path or 'missing'}")
        if not path:
            missing.append(name)
    for name in ('rg', 'pdftotext', 'pdftoppm'):
        if verbose and not shutil.which(name):
            print(f'Optional tool missing: {name}')
    if cfg['backend'] not in missing:
        provider = cfg['backend']
        cmd = [provider, 'login' if provider == 'codex' else 'auth', 'status']
        try:
            ready = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ready = False
        if verbose or not ready:
            print('CLI login: ' + ('ready' if ready else f'check with {" ".join(cmd)}'))
        if not ready:
            missing.append('login')
        elif provider == 'codex':
            state = Path(os.getenv('CODEX_SQLITE_HOME') or os.getenv('CODEX_HOME') or '~/.codex').expanduser()
            while not state.exists() and state != state.parent:
                state = state.parent
            if not state.is_dir() or not os.access(state, os.W_OK | os.X_OK):
                print('Codex cannot write its state directory. Run the command from a signed-in terminal.')
                missing.append('writable Codex state directory')
    return missing


def doctor(cfg):
    print(f"Local runtime · {sys.platform}")
    policy = Admission(cfg['workers'], cfg['memory'], cfg['cpu'], cfg['scheduling'])
    budget = f'{policy.budget} MiB' if policy.budget is not None else 'unknown'
    print(f'Proof resources: {policy.cpu_budget:g} of {policy.limits.cpus:g} CPUs, '
          f'{budget} budget, up to {policy.slots} Workers')
    missing = check_tools(cfg, verbose=True)
    server = lean_mcp.launcher(cfg)
    if server:
        print('Lean LSP MCP launcher:', *server)
    elif cfg['lean_lsp']:
        print('Lean LSP MCP unavailable. Install lean-lsp-mcp or uvx for interactive proof tools.')
    else:
        print('Lean LSP MCP disabled.')
    src = libraries.project(cfg)
    if not (src / 'lake-manifest.json').is_file():
        print(f'Project not initialized. The first run will prepare {src}.')
        print('A new StatLean build can use over 12 GB. Run python3 -m workflow.cli init to prepare it now.')
    elif not (src / '.lake/build/lib/lean/Formal.olean').is_file():
        print('Project build incomplete. Let init finish or rerun python3 -m workflow.cli init with the same library options.')
        return 1
    else:
        info = libraries.inspect_environment(cfg)
        print(f"Project: {src}\nLean: {info['lean_toolchain']}\nStatLean: {info['statlean'] or 'disabled'}\nMathlib: {info['mathlib']}")
        try:
            tool, detail = search.find_stoogle(info, cfg['search']['stoogle'], cfg['stoogle_fallback'],
                                               device=cfg['search']['stoogle_device'])
        except ValueError as exc:
            print(exc)
            return 1
        print(f'Stoogle: {detail}' if tool else f'Stoogle off ({detail})')
    return int(bool(missing))


def ensure_project(cfg):
    missing = check_tools(cfg)
    if missing:
        raise ValueError('Missing local prerequisites: ' + ', '.join(missing))
    if not (libraries.project(cfg) / '.lake/build/lib/lean/Formal.olean').is_file():
        initialize(cfg)


def initialize(cfg):
    """Let elan select the project toolchain. A failed download can be retried with init."""
    sha = cfg['statlean']
    src = libraries.project(cfg)
    src.parent.mkdir(parents=True, exist_ok=True)
    with (src.parent / '.init.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not src.exists():
            if sha:
                if len(sha) != 40:
                    raise ValueError('A new local installation requires a full StatLean commit or latest')
                tc, mathlib = libraries.official_pins(sha)
            else:
                tc = cfg['mathlib_only']['lean_toolchain']
                mathlib = cfg['mathlib_only']['mathlib']
            libraries.write_project(src, tc, mathlib, sha)
        tc = libraries.toolchain_name(src)
        if not (src / '.lake/build/lib/lean/Formal.olean').is_file():
            if sha and not re.search(r'^rev = "' + re.escape(sha) + r'[a-f0-9]*"$',
                                     (src / 'lakefile.toml').read_text(), re.MULTILINE):
                raise ValueError(f'Unfinished project does not match StatLean {sha}: {src}')
            print(f'Building {src} with {tc}. First-time downloads and builds may use over 12 GB.',
                  flush=True)
            # Fetch once explicitly, including on retries after Lake wrote the manifest.
            env = dict(lean_env(), GIT_TERMINAL_PROMPT='0', MATHLIB_NO_CACHE_ON_UPDATE='1')
            # Mathlib can supply its own curl, which may not know the system CA path.
            ca = ssl.get_default_verify_paths().cafile
            if ca and sys.platform.startswith('linux') and not env.get('SSL_CERT_DIR'):
                env.setdefault('CURL_CA_BUNDLE', ca)
            for args in (['lake', 'exe', 'cache', 'get'], ['lake', 'build']):
                subprocess.run(args, check=True, cwd=src, env=env)
