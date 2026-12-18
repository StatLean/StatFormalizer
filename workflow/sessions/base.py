"""Backend interface: one role's session, started once and never resumed.

`codex exec` cannot receive events mid-turn, so workers are one-shot and a Formalizer that stops
early is cold-restarted from its workspace; the interface therefore has no resume operation.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import time


@dataclass
class SessionSpec:
    name: str                  # unique inside the episode, e.g. formalizer-1, worker-T3-1
    role: str                  # formalizer | worker | auditor
    prompt: str
    seed_dir: str              # copied into the session as its workspace
    timeout_s: int | None
    model: str = ''
    effort: str = ''
    stoogle_dir: str | None = None
    lean_lsp: tuple[str, ...] = ()
    move_source: bool = False

    def create_workspace(self, dest):
        """Hand off a single-use seed's private source copy without duplicating it."""
        task = Path(self.seed_dir, 'Task')
        source = task / 'source'
        move = self.move_source and not task.is_symlink() and not source.is_symlink() and source.is_dir()

        def ignore(folder, names):
            return {'source'} if move and Path(folder) == task else set()

        shutil.copytree(self.seed_dir, dest, symlinks=True, ignore=ignore)
        if move:
            shutil.move(str(source), str(Path(dest, 'Task/source')))


@dataclass
class SessionResult:
    state: str                 # completed | timeout | rate_limited | cancelled | failed
    detail: str = ''
    last_message: str = ''


class Session:
    name: str = ''
    role: str = ''
    workspace: str = ''        # host path of the live workspace; '' until it exists
    deadline: float | None = None

    def _start_timer(self, timeout_s: int | None) -> None:
        self.started_at = time.monotonic()
        self.deadline = self.started_at + timeout_s if timeout_s is not None else None

    def alive(self) -> bool:
        raise NotImplementedError

    def cancel(self) -> None:
        raise NotImplementedError

    def result(self) -> SessionResult:
        """Valid once alive() is false."""
        raise NotImplementedError

    def usage(self) -> dict:
        """Token usage and CLI version for the session."""
        raise NotImplementedError


class Backend:
    runtime = 'local'

    def start(self, spec: SessionSpec) -> Session:
        raise NotImplementedError
