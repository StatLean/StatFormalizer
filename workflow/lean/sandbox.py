"""Run Lake on a project copy using the prepared dependencies."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from ..common import sha256_file
from ..sessions import resources
from .environment import proof_env
from .libraries import PINNED, checkout_packages


def link_packages(work, packages):
    """Share the prepared dependencies. Each session or verifier builds its own Formal modules."""
    dest = Path(work, '.lake/packages')
    dest.parent.mkdir(exist_ok=True)
    if not dest.is_symlink():
        dest.symlink_to(Path(packages).resolve(strict=True), target_is_directory=True)
    elif dest.resolve() != Path(packages).resolve():
        raise ValueError(f'Unexpected package directory in {work}')


class LocalLake:
    """Run the same Lean checks in a private build tree using the installed Lake."""

    def __init__(self, src, tools_dir, *, isolated=False):
        self.src, self.tools_dir = Path(src), tools_dir
        self.isolated = isolated
        self.cancelled = lambda: False
        self.threads = max(1, min(4, int(resources.allocation().cpus / 4)))

    def run(self, work, command, timeout, env=None):
        for name in PINNED:
            path = Path(work, name)
            if path.is_symlink() or not path.is_file() or sha256_file(path) != sha256_file(self.src / name):
                return 1, f'error: changed project file {name}'
        if not self.isolated:
            link_packages(work, self.src / '.lake/packages')
        elif command == ['lake', 'build']:
            checkout_packages(self.src, Path(work, '.lake/packages'))
            command = ['lake', '--rehash', 'build']
        clean = {k: v for k, v in proof_env(self.threads).items() if not k.startswith(
            ('OPENAI_', 'CODEX_', 'ANTHROPIC_', 'CLAUDE_'))}
        if self.cancelled():
            return 130, 'error: check cancelled'
        end = time.monotonic() + timeout
        with subprocess.Popen(command, cwd=work, start_new_session=True, env={**clean, **(env or {})},
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            try:
                while not self.cancelled():
                    left = end - time.monotonic()
                    if left <= 0:
                        return 124, f'error: Lake timed out after {timeout}s'
                    try:
                        output, _ = proc.communicate(timeout=min(left, 1))
                        return proc.returncode, output.decode('utf-8', 'replace')
                    except subprocess.TimeoutExpired:
                        continue
                return 130, 'error: check cancelled'
            finally:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
