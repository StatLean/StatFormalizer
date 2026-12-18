"""Queue proof tasks and release them when their dependencies pass verification."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config import DEFAULTS

PENDING, READY, RUNNING, VERIFYING = 'pending', 'ready', 'running', 'verifying'
VERIFIED, BLOCKED, CANCELLED = 'verified', 'blocked', 'cancelled'
ACTIVE = (PENDING, READY, RUNNING, VERIFYING)


def task_id(module: str, used: set) -> str:
    """Task id from the module path below Formal (Formal.OneSample.Block -> OneSample_Block), unique."""
    parts = module.split('.')
    parts = parts[1:] if len(parts) > 1 and parts[0] == 'Formal' else parts
    tid = re.sub(r'[^A-Za-z0-9_]', '_', '_'.join(parts))
    tid = (tid if tid[:1].isalpha() else 'M' + tid)[:40]
    base, n = tid, 2
    while tid in used:
        tid, n = f'{base[:36]}_{n}', n + 1
    return tid


class SchedulerError(ValueError):
    """Reason is shown to the Formalizer."""


@dataclass
class Task:
    id: str
    file: str
    decls: list
    deps: list
    card: str
    state: str = PENDING
    attempts: int = 0
    session: str = ''
    base_sha: str = ''
    signature: dict = field(default_factory=dict)
    last_note: str = ''
    history: list = field(default_factory=list)


class Scheduler:
    def __init__(self, max_workers: int, max_attempts: int = DEFAULTS['limits']['worker_attempts']):
        if max_workers < 1:
            raise ValueError('max_workers must be >= 1')
        self.max_workers = max_workers
        self.max_attempts = max_attempts
        self.tasks = {}

    def task_files(self, task: Task, files) -> list:
        """The files a task owns among `files`: its module and the modules under its directory, minus the modules of
        other tasks (Formal/Ranks/Lemma131.lean is its own task even though it lies under Formal/Ranks/)."""
        stem = task.file[:-len('.lean')] + '/'
        nested = [t.file for t in self.tasks.values() if t.file.startswith(stem)]
        return sorted(p for p in files if p == task.file or (p.startswith(stem) and not any(
            p == child or p.startswith(child[:-5] + '/') for child in nested)))

    def owner_of(self, path: str):
        for t in self.tasks.values():
            if t.state in ACTIVE and t.file == path:
                return t
        return None

    def submit(self, id: str, file: str, decls, deps, card: str) -> Task:
        prev = self.tasks.get(id)
        if prev is not None and prev.state not in (BLOCKED, CANCELLED):
            raise SchedulerError(f'task {id} already exists in state {prev.state}')
        if prev is not None:
            if prev.file != file or prev.decls != list(decls):
                raise SchedulerError('retry must keep the original file and declarations')
            if prev.attempts >= self.max_attempts:
                raise SchedulerError(f'task {id} has reached its limit of {self.max_attempts} attempts')
        missing = [d for d in deps if d not in self.tasks]
        if missing:
            raise SchedulerError(f'unknown dependencies: {missing}')
        if id in deps:
            raise SchedulerError('a task cannot depend on itself')
        other = self.owner_of(file)
        if other is not None:
            raise SchedulerError(f'{file} is owned by active task {other.id}')
        t = Task(id=id, file=file, decls=list(decls), deps=list(deps), card=card,
                 attempts=(prev.attempts if prev else 0))
        if prev is not None:
            t.signature = prev.signature
            t.history = prev.history
        self.tasks[id] = t
        self._release()
        return t

    def _release(self) -> None:
        for t in self.tasks.values():
            if t.state == PENDING and all(self.tasks[d].state == VERIFIED for d in t.deps):
                t.state = READY

    def running(self) -> list:
        return [t for t in self.tasks.values() if t.state == RUNNING]

    def next_to_start(self, exclude=()) -> list:
        """Choose among checked stubs before applying the concurrency limit."""
        free = self.max_workers - len(self.running())
        return [t for t in self.tasks.values() if t.state == READY and t.id not in exclude][:max(free, 0)]

    def mark_running(self, id: str, session: str) -> None:
        t = self.tasks[id]
        if t.state != READY:
            raise SchedulerError(f'{id} is {t.state}, not ready')
        t.state, t.session = RUNNING, session
        t.attempts += 1

    def mark_verifying(self, id: str) -> None:
        t = self.tasks[id]
        if t.state != RUNNING:
            raise SchedulerError(f'{id} is {t.state}, not running')
        t.state = VERIFYING

    def mark_verified(self, id: str) -> list:
        """Returns the tasks this release made ready."""
        before = {x.id for x in self.tasks.values() if x.state == READY}
        self.tasks[id].state = VERIFIED
        self._release()
        return [x.id for x in self.tasks.values() if x.state == READY and x.id not in before]

    def mark_blocked(self, id: str, note: str) -> None:
        t = self.tasks[id]
        t.state, t.last_note = BLOCKED, note

    def cancel(self, id: str) -> Task:
        t = self.tasks.get(id)
        if t is None:
            raise SchedulerError(f'unknown task {id}')
        if t.state in (VERIFIED, CANCELLED):
            raise SchedulerError(f'{id} is already {t.state}')
        t.state = CANCELLED
        return t

    def summary(self) -> list:
        return [{'id': t.id, 'state': t.state, 'file': t.file, 'decls': t.decls, 'deps': t.deps,
                 'attempts': t.attempts, 'note': t.last_note} for t in self.tasks.values()]
