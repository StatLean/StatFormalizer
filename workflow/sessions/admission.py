"""Decide when the host can start another proof session."""
from __future__ import annotations

import subprocess

from . import resources


class Admission:
    def __init__(self, workers, memory, cpu, policy):
        self.policy = policy
        self.limits = resources.allocation()
        self.monitor = resources.Monitor(self.limits, policy)
        self.budget = resources.memory_mib(memory, self.limits.total_mib)
        self.cpu_budget = self.limits.cpus * resources.percent(cpu, 'cpu') / 100
        self.requested = workers
        # Leave capacity for the OS, then count the Formalizer as one proof session.
        self.slots = max(0, int(self.cpu_budget / policy['threads_per_session']) - 1)
        if workers != 'auto':
            self.slots = min(self.slots, workers)
        memory_slots = max(0, ((self.budget or 0) - self.policy['build_mib']) // self.policy['worker_mib'] - 1)
        self.slots = min(self.slots, memory_slots)
        self.estimate = self.policy['worker_mib']
        self.peak_workers = 0
        self.next_sample = 0
        self.busy = False
        self.cool_samples = 0
        self.waiting_since = None
        self.reason = None

    def summary(self):
        return dict(cpus=self.limits.cpus, budget_cpus=self.cpu_budget, total_mib=self.limits.total_mib,
                    budget_mib=self.budget, workers=self.requested, peak_workers=self.peak_workers,
                    worker_mib=self.estimate)

    def _pressure(self, cpu):
        if cpu is not None and cpu > self.policy['pause_cpu_percent'] / 100:
            self.busy = True
        if self.busy:
            cool = cpu is not None and cpu < self.policy['resume_cpu_percent'] / 100
            self.cool_samples = self.cool_samples + 1 if cool else 0
            if self.cool_samples >= self.policy['resume_samples']:
                self.busy = False
                self.cool_samples = 0
        return self.busy

    def _check(self, sessions, now):
        try:
            free = self.limits.available_mib()
            usage = self.monitor.sample(sessions, now)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return 'unavailable', dict(error=str(exc))
        proofs = [s for s in sessions if s.role in ('formalizer', 'worker')]
        # Account for delayed CLI startup, even when a model has yet to call Lean.
        reserved = 0
        for s in proofs:
            if s.role == 'worker':
                self.estimate = max(self.estimate, usage.private_mib.get(s.name, 0))
        for s in proofs:
            expected = self.estimate if s.role == 'worker' else self.policy['worker_mib']
            reserved += max(0, expected - usage.private_mib.get(s.name, 0))
        if not any(s.role == 'formalizer' for s in proofs):
            reserved += self.policy['worker_mib']
        if not usage.warm:
            reserved += self.policy['cold_start_mib']
        required = reserved + self.policy['build_mib'] + self.estimate
        info = dict(available_mib=free, used_mib=usage.used_mib, required_mib=required,
                    worker_mib=self.estimate, cpu=round(usage.cpu, 3) if usage.cpu is not None else None)
        if self._pressure(usage.cpu):
            return 'cpu', info
        if free is None:
            return 'unavailable', info
        if self.budget - usage.used_mib < required or free - self.policy['system_mib'] < required:
            return 'memory', info
        if usage.cpu is None:
            return 'sampling', info
        return 'ready', info

    def decide(self, sessions, running, now, log, *, checking=False):
        """Return start, wait or return. Only idle queues have a timeout."""
        idle = not running and not checking
        if not idle:
            self.waiting_since = None
        if now < self.next_sample:
            return 'wait'
        self.next_sample = now + self.policy['sample_s']
        reason, info = self._check(sessions, now)
        if reason != self.reason or reason == 'ready':
            log.emit('worker_capacity', reason=reason, running=running, checking=checking, **info)
        self.reason = reason
        if reason == 'ready':
            self.waiting_since = None
            return 'start'
        if idle and reason != 'sampling':
            if self.waiting_since is None:
                self.waiting_since = now
            elif now - self.waiting_since >= self.policy['return_s']:
                self.waiting_since = None
                return 'return'
        return 'wait'
