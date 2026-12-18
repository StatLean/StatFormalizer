"""Run scripted sessions through the workflow mailbox for dry runs and tests."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

from ..common import read_json
from .base import Backend, Session, SessionResult, SessionSpec


class FakeSession(Session):
    def __init__(self, spec: SessionSpec, root: str, behaviour):
        self.name, self.role, self.spec = spec.name, spec.role, spec
        self.workspace = os.path.join(root, spec.name, 'workspace')
        spec.create_workspace(self.workspace)
        self._cancelled = threading.Event()
        self._result = SessionResult('completed')
        self._start_timer(spec.timeout_s)
        self.ended_at = None
        self._thread = threading.Thread(target=self._run, args=(behaviour,), daemon=True)
        self._thread.start()

    def _run(self, behaviour):
        try:
            r = behaviour(self) if behaviour else None
            if self._cancelled.is_set():
                self._result = SessionResult('cancelled')
            elif isinstance(r, SessionResult):
                self._result = r
        except Exception as e:  # noqa: BLE001
            self._result = SessionResult('failed', repr(e))
        self.ended_at = time.monotonic()

    def wf(self, *args):
        """Run the real wf client against this workspace."""
        return subprocess.run([sys.executable, '-I', os.path.join(self.workspace, '.wf/bin/wf'), *args],
                              capture_output=True, text=True, cwd=self.workspace)

    def sleep(self, seconds: float) -> bool:
        """False if the session was cancelled meanwhile."""
        return not self._cancelled.wait(seconds)

    def write(self, rel: str, text: str):
        p = os.path.join(self.workspace, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(text)

    def read_inbox(self):
        d = os.path.join(self.workspace, '.wf/inbox')
        out = []
        for base in (d, os.path.join(d, 'read')):
            if os.path.isdir(base):
                for n in sorted(os.listdir(base)):
                    if n.endswith('.json'):
                        out.append(read_json(os.path.join(base, n)))
        return out

    def alive(self):
        return self._thread.is_alive()

    def cancel(self):
        self._cancelled.set()

    def result(self):
        return self._result

    def usage(self):
        return {'tokens': {}, 'cli_versions': ['fake']}


class FakeBackend(Backend):
    """behaviours maps a session-name prefix to a callable; the longest matching prefix wins."""

    runtime = 'simulation'

    def __init__(self, root: str, behaviours: dict):
        self.root, self.behaviours = root, behaviours
        self.sessions = []

    def start(self, spec: SessionSpec) -> FakeSession:
        match = sorted((k for k in self.behaviours if spec.name.startswith(k)), key=len)
        s = FakeSession(spec, self.root, self.behaviours[match[-1]] if match else None)
        self.sessions.append(s)
        return s
