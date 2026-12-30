"""Coordinate sessions, verification, worker assignments and delivery for one task.

The main loop owns event logging and scheduler state. Lean checks run on background
queues and return results to the main thread. A new Formalizer can resume work from
the previous session's workspace and inbox.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import itertools
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import AGENT
from .common import WORKFLOW_DETAILS, atomic_json, atomic_write, read_json, sha256_file, tree_manifest, utcnow
from .config import DEFAULTS
from .coordination import contracts, feedback, scheduler as sch
from .coordination.workers import WorkerPool
from .lean.libraries import PINNED, check_packages
from .lean.search import serve_stoogle
from .lean.verify import facts_markdown, formal_files
from .review import fidelity, report, trusted
from .sessions.admission import Admission
from .sessions.base import Backend, Session, SessionSpec
from .sessions.events import EventLog
from .workspace import history, recovery as checkpoints, snapshot

PROMPTS = os.path.join(AGENT, 'prompts')


@dataclass
class Limits:
    wall_s: int | None
    max_audits: int
    statement_audits: int
    branch_min: int  # minimum open declarations for a parallel branch
    queue_min: int  # zero limits assignments to the first set of free slots
    worker_attempts: int
    worker_min_remaining_s: int
    worker_timeout_s: int | None
    auditor_timeout_s: int | None
    max_formalizer_sessions: int
    quick_exit_s: int  # a session shorter than this without file changes made no progress
    max_no_progress: int
    checkpoint_interval_s: int
    poll_s: float
    finish_grace_s: int

    @classmethod
    def defaults(cls, **overrides):
        return cls(**{**DEFAULTS['limits'], **overrides})


class PriorityExecutor:
    """Verify returning workers before queued stubs. Equal priorities run in submission order."""

    def __init__(self, name: str = 'stub'):
        self.q = queue.PriorityQueue()
        self.n = itertools.count()
        self.t = threading.Thread(target=self._run, name=name, daemon=True)
        self.t.start()

    def submit(self, fn, priority: int = 1) -> cf.Future:
        fut = cf.Future()
        self.q.put((priority, next(self.n), fn, fut))
        return fut

    def _run(self) -> None:
        while True:
            _p, _n, fn, fut = self.q.get()
            if fn is None:
                return
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn())
            except BaseException as e:  # noqa: BLE001
                fut.set_exception(e)

    def shutdown(self, wait: bool = True, cancel_pending: bool = True) -> None:
        if cancel_pending:              # the episode is over: stub checks still queued are moot
            while True:
                try:
                    _p, _n, _fn, fut = self.q.get_nowait()
                except queue.Empty:
                    break
                if fut is not None:
                    fut.cancel()
        self.q.put((1 << 30, next(self.n), None, None))
        if wait:
            self.t.join()


def prompt_text(name: str) -> str:
    with open(os.path.join(PROMPTS, name), encoding='utf-8') as f:
        return f.read()


class Episode:
    def __init__(self, episode_id: str, worker_slots: int | str, task_dir: str, env_src: str, root: str, backend: Backend, verifier,
                 limits: Limits = None, effort: str = DEFAULTS['effort'], auditor_effort: str = DEFAULTS['auditor_effort'],
                 model: str = DEFAULTS['model'],
                 worker_effort: str = DEFAULTS['worker_effort'], wait_timeout: int = DEFAULTS['wait_timeout'], stub_verifier=None,
                 libraries=None, stoogle=None, online=(), report_format=DEFAULTS['report_format'],
                 report_template=DEFAULTS['report_template'],
                 lean_lsp=(), memory=DEFAULTS['memory'], cpu=DEFAULTS['cpu'], scheduling=DEFAULTS['scheduling']):
        self.id, self.task_dir, self.env_src = episode_id, task_dir, env_src
        self.admission = Admission(worker_slots, memory, cpu, scheduling) if backend.runtime == 'local' else None
        self.worker_slots = self.admission.slots if self.admission else (1 if worker_slots == 'auto' else worker_slots)
        self.root, self.backend, self.verifier = root, backend, verifier
        self.limits = limits or Limits.defaults()
        self.effort, self.auditor_effort, self.model = effort, auditor_effort, model
        self.worker_effort = worker_effort or effort
        self.wait_timeout = wait_timeout
        self.libraries = libraries or {}
        self.lean_lsp = lean_lsp
        self.stoogle = stoogle
        self.stoogle_dir = None
        self.search_tools = (['stoogle'] if stoogle else []) + list(online)
        os.makedirs(root, exist_ok=True)
        self.log = EventLog(os.path.join(root, 'events.jsonl'))
        self.task_dir = os.path.join(root, 'input')
        snapshot.stage(task_dir, self.task_dir)
        self.task = snapshot.targets(self.task_dir)
        self.source_hash = snapshot.source_hash(self.task_dir)
        self.accept_cfg = None
        self.resume_options = {}
        self.resume_from = self.saved_state = None
        self.revise_feedback = self.proof_guidance = self.revision = None
        self.partial = False
        self.audit_hashes = {}
        self.pool = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix='verify')
        # Worker checks use a separate queue and a buildable copy of shared modules.
        self.workers = WorkerPool(self, stub_verifier if stub_verifier is not None else verifier)
        self.stub_pool = PriorityExecutor() if stub_verifier is not None else None
        self.stable = None            # rel path -> text of the last version known to compile (freeze, integrations)
        self.final_reuse = None       # (tree hash, result) of the last passing final check the Formalizer ran
        self.stable_suspect = False   # a build on the stable tree failed where the workspace built; seed from live
        self.jobs = []
        self.sessions = []            # every session ever started: Session objects
        self.formalizer = None
        self.formalizer_n = 0
        self.live = ''                # host path of the workspace integrations go to
        self.auditor = None
        self.audit_n = 0
        self.audit_kind = None        # statements | change | alarm | final
        self.audit_note = ''
        self.audit_reports = []
        self.processed = set()
        self.inbox_n = 0
        self.finish = None            # None | 'checking' | 'auditing' | 'accepted' | 'rejected'
        self.finish_note = ''
        self.accepted_at = None
        self.terminal = None
        self.t0 = self.stop_signal = None
        self.no_progress = 0
        self.seed_manifest = None
        self.restart_reason = ''
        self.violations = []
        self.check_inflight = False
        self.next_checkpoint = 0.0
        self.last_formalizer_result = None
        self.formalizer_started = 0.0
        self.formalizer_tree = {}
        # Statement review and freeze
        self.frozen = None            # last approved surface and evidence
        self.initial_hash = None
        self.preview_file = None
        self.stmt_rounds = 0
        self.change_rounds = 0
        self.alarm_rounds = 0
        self.audit_basis = None       # statement and evidence last rejected for drift
        self.pending_alarms = set()
        self.hypothesis_reviews = {}
        self.audit_targets = []
        self.audit_items = []
        self.review_reason = ''
        self.audit_check = None       # the check the running audit is based on
        self.audit_retried = False
        self.mode = None
        self.report_format, self.report_template = report_format, report_template
        self.last_final_check = None
        self.inspection = self.last_check = None
        self.history = None

    # ------------------------------------------------------------------ seeds
    def write_wf(self, seed: str, commands, role: str) -> None:
        wf = os.path.join(seed, '.wf')
        for d in ('bin', 'outbox', 'inbox/read', 'inbox/files'):
            os.makedirs(os.path.join(wf, d), exist_ok=True)
        shutil.copy2(os.path.join(AGENT, 'wf', 'wf'), os.path.join(wf, 'bin', 'wf'))
        commands = list(commands) + (['search'] if self.search_tools else [])
        atomic_json(os.path.join(wf, 'session.json'), {
            'role': role, 'commands': sorted(commands), 'search': self.search_tools,
            'wait_timeout': self.wait_timeout})
        launcher = os.path.join(seed, 'wf')
        with open(launcher, 'w') as f:
            f.write('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\nexec python3 .wf/bin/wf "$@"\n')
        os.chmod(launcher, 0o755)
        with open(os.path.join(seed, '.gitignore'), 'w') as f:
            f.write('.lake/\n.wf/\nwf\n')

    def _formalizer_commands(self) -> list:
        cmds = ['status', 'inbox', 'wait', 'finish', 'check', 'audit', 'lean', 'build', 'history', 'diff', 'restore']
        if self.worker_slots:
            cmds += ['submit', 'retry', 'cancel']
        return cmds

    def _first_seed(self) -> str:
        seed = os.path.join(self.root, 'seeds', 'formalizer-1')
        snapshot.rsync(self.env_src, seed, '/.lake', '/.git')
        shutil.copytree(self.task_dir, os.path.join(seed, 'Task'), dirs_exist_ok=True)
        mapping = {t['id']: [] for t in self.task['targets']}
        atomic_json(os.path.join(seed, 'Task', 'mapping.json'), mapping)
        self.write_wf(seed, self._formalizer_commands(), 'formalizer')
        return seed

    def _restart_seed(self, n: int) -> str:
        seed = os.path.join(self.root, 'seeds', f'formalizer-{n}')
        snapshot.rsync(self.live, seed, '/.lake', '/.git', '/.wf/outbox/*')
        os.makedirs(os.path.join(seed, '.wf', 'outbox'), exist_ok=True)
        return seed

    def _export_checked(self, dst: str, check: dict) -> None:
        """Audits and delivery use the checked inputs even if the Formalizer kept editing."""
        os.makedirs(dst, exist_ok=True)
        for rel, text in check.get('blueprint', {}).items():
            atomic_write(os.path.join(dst, rel), text.encode('utf-8'))
        atomic_write(os.path.join(dst, '.gitignore'), history.IGNORE)
        shutil.copytree(self.task_dir, os.path.join(dst, 'Task'), dirs_exist_ok=True)
        if snapshot.source_hash(Path(dst, 'Task')) != self.source_hash:
            raise ValueError('Saved input changed during the run. Restore the original source.')
        atomic_json(os.path.join(dst, 'Task', 'mapping.json'), check['mapping'])
        atomic_json(os.path.join(dst, fidelity.PATH), check['fidelity'])
        if check.get('deviations') is not None:
            atomic_write(os.path.join(dst, 'DEVIATIONS.md'), check['deviations'].encode())
        for rel, text in check['texts'].items():
            atomic_write(os.path.join(dst, rel), text.encode())
        for rel in PINNED:
            atomic_write(os.path.join(dst, rel), Path(self.env_src, rel).read_bytes())

    def _auditor_seed(self, name: str, check: dict) -> str:
        seed = os.path.join(self.root, 'seeds', name)
        self._export_checked(seed, dict(check, blueprint={}))
        audit = os.path.join(seed, '.audit')
        os.makedirs(audit, exist_ok=True)
        atomic_write(os.path.join(audit, 'facts.md'), facts_markdown(check).encode('utf-8'))
        if check.get('surface'):
            atomic_write(os.path.join(audit, 'surface.md'), trusted.surface_markdown(check['surface']).encode('utf-8'))
            if self.frozen and self.audit_kind == 'change':
                atomic_write(os.path.join(audit, 'frozen-surface.md'),
                             trusted.surface_markdown(self.frozen['surface']).encode('utf-8'))
        for i, r in enumerate(self.audit_reports, 1):
            atomic_json(os.path.join(audit, f'previous-report-{i}.json'), r)
        if self.revision and self.initial_hash and self.audit_kind != 'alarm':
            prior = report.comparison_snapshot(self.root, self.initial_hash)
            if prior and prior['reader'].get('revision_baseline'):
                items = [dict(name=r['name'], review=r['review'],
                              statement=r.get('full_type') or r.get('source') or r['type'])
                         for r in prior['reader']['items']]
                atomic_json(Path(audit, 'before-revision.json'),
                            dict(items=items, mapping=prior['mapping'], fidelity=prior['fidelity']))
        return seed

    # ------------------------------------------------------------------ prompts
    def prompt(self, name: str, **subst) -> str:
        text = prompt_text(name)
        for k, v in subst.items():
            text = text.replace('{{' + k + '}}', str(v))
        return text

    def _formalizer_prompt(self, recovery: str = '') -> str:
        text = self.prompt('formalizer.md', MAX_AUDITS=self.limits.max_audits,
                            STATEMENT_AUDITS=self.limits.statement_audits)
        text += '\n\n' + self.prompt('efficiency.md', WAIT=self.wait_timeout)
        if self.worker_slots:
            text += '\n\n' + self.prompt('delegation.md', ATTEMPTS=self.limits.worker_attempts)
        if recovery:
            text += '\n\n' + self.prompt('recovery.md', REASON=recovery)
        if self.revision and not self.frozen:
            text += '\n\n## Revision questions\n\n' + json.dumps(self.revision['feedback'], ensure_ascii=False)
        if self.proof_guidance:
            text += ('\n\n## Proof strategy suggestions\n\nKeep the approved mathematical scope.\n\n'
                     + json.dumps(self.proof_guidance, ensure_ascii=False))
        return self.proof_prompt(text)

    def proof_prompt(self, text: str) -> str:
        text += '\n\n' + self.prompt('lean_style.md')
        if self.lean_lsp:
            text += '\n\n' + self.prompt('lean_lsp.md')
        text += ('\n\n## Library search\n\nBefore developing a substantial proof, look for existing results '
                 'that prove the goal or its main intermediate steps.')
        if self.libraries.get('statlean'):
            text += f"\nStatLean {self.libraries['statlean']} is installed in `.lake/packages/StatLean/StatLean`."
        if self.search_tools:
            hints = {
                'leanexplore': "When you know the mathematics but not the Mathlib name, use natural language. "
                               "`./wf search leanexplore 'continuity of a parameter integral'`",
                'loogle': "For known constants or type patterns in Mathlib, use Loogle. "
                          "`./wf search loogle 'Real.exp, _ ≤ _'`",
            }
            if 'stoogle' in self.search_tools:
                if self.stoogle.mode == 'lexical':
                    query = "Use distinctive mathematical keywords or known Lean identifiers. Try other terms if needed."
                    example = 'sample mean variance'
                else:
                    query = "Search by mathematical concept or known Lean name."
                    example = 'variance of a sample mean'
                hints['stoogle'] = (f"For statistical results, search StatLean with Stoogle first. {query} "
                                    f"`./wf search stoogle '{example}'`")
            text += '\n\n' + '\n'.join(f'- {hints[tool]}' for tool in self.search_tools)
            if self.stoogle and self.stoogle.commit != self.libraries.get('statlean'):
                text += f'\nStoogle indexes StatLean {self.stoogle.commit[:8]}. Names and types may have changed.'
            if 'loogle' in self.search_tools or 'leanexplore' in self.search_tools:
                text += '\nUse generic math queries online. Keep private source text and project code local.'
        text += ('\n\nUse narrow `rg -n` searches to inspect local definitions, nearby lemmas and examples. '
                 'If no direct match appears, search for intermediate implications or equivalent formulations. '
                 'Combine results when that simplifies the proof. Check signatures locally with `#check` and `./wf lean`.\n')
        return text

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def remaining(self) -> float:
        return self.limits.wall_s - self.elapsed() if self.limits.wall_s else float('inf')

    def seconds_left(self, cap: float | None = None) -> int | None:
        remaining = self.remaining()
        if cap is not None:
            remaining = min(remaining, cap)
        return None if remaining == float('inf') else max(0, int(remaining))

    def deliver(self, kind: str, text: str, payload: dict = None, attach: dict = None) -> None:
        """Queue a message for the Formalizer. It survives a restart because the inbox is in the workspace."""
        self.inbox_n += 1
        name = f'{self.inbox_n:05d}-{kind}'
        rec = {'kind': kind, 't': utcnow(), 'text': text}
        if payload is not None:
            rec['data'] = payload
        # Preflight failures can include long Lean errors before a report exists.
        if attach is None and kind in ('audit_result', 'task_update') and len(text) > 2000:
            attach = {'message': text}
            rec['text'] = feedback.preview(text, 1200) + '\nRead the attachment for the complete message.'
        if attach is not None:
            rel = f'.wf/inbox/files/{name}.json'
            atomic_json(os.path.join(self.live, rel), attach)
            rec['path'] = rel
        # Publish the state before the message that tells the Formalizer to act on it.
        if kind in ('audit_result', 'task_update', 'check_result', 'finish_result'):
            self.write_progress()
        atomic_json(os.path.join(self.live, '.wf', 'inbox', name + '.json'), rec)
        self.log.emit('inbox', name=name, kind=kind)

    def write_progress(self, workspace=None):
        last = self.audit_reports[-1] if self.audit_reports else None
        head = self.history.head if self.history else None
        st = {'worker_slots': self.worker_slots, 'seconds_left': self.seconds_left(),
              'audits_used': self.audit_n, 'audits_allowed': self.limits.max_audits,
              'audit_running': self.auditor is not None, 'finish': self.finish,
              'tasks': self.workers.scheduler.summary() if self.worker_slots else [],
              'checkpoint': head[:12] if head else None,
              'checkpoint_title': self.history.revisions.get(head) if head else None,
              'approved_by': self.frozen['report']['auditor'] if self.frozen else None,
              'last_audit': {k: last[k] for k in ('auditor', 'stage', 'verdict')} if last else None,
              'target_count': len(self.task['targets']), 'inspection': self.inspection,
              'last_check': self.last_check}
        atomic_json(Path(workspace or self.live, '.wf/state.json'), st)

    def write_state(self) -> None:
        if not self.live or not os.path.isdir(os.path.join(self.live, '.wf')):
            return
        self.write_progress()
        for s in self.workers.running.values():
            if s.workspace and os.path.isdir(os.path.join(s.workspace, '.wf')):
                cap = s.deadline - time.monotonic() if s.deadline is not None else None
                atomic_json(os.path.join(s.workspace, '.wf', 'state.json'), {'seconds_left': self.seconds_left(cap)})

    # ------------------------------------------------------------------ sessions
    def release_source(self, work):
        if not work:
            return
        try:
            snapshot.release_source(self.root, work, self.source_hash)
        except (OSError, ValueError, RuntimeError) as error:
            self.log.emit('source_retained', workspace=str(work), reason=str(error))

    def start_formalizer(self, recovery: str = '') -> None:
        self.formalizer_n += 1
        n = self.formalizer_n
        seed = self._first_seed() if n == 1 else self._restart_seed(n)
        if n == 1:
            if self.resume_from:
                recovery = checkpoints.restore(self, seed)
                checkpoints.save(self)
                if self.stop_signal or self.remaining() <= 0:
                    return
            self.seed_manifest = tree_manifest(seed)
        # Resume checks may still read the first seed on a background thread.
        previous = self.live
        self.write_progress(seed)
        spec = SessionSpec(name=f'formalizer-{n}', role='formalizer', prompt=self._formalizer_prompt(recovery),
                           move_source=not (n == 1 and self.resume_from),
                           stoogle_dir=self.stoogle_dir, lean_lsp=self.lean_lsp,
                           seed_dir=seed, timeout_s=self.seconds_left(), model=self.model, effort=self.effort)
        self.formalizer = self.backend.start(spec)
        self.sessions.append(self.formalizer)
        self.log.emit('session_start', name=spec.name, role='formalizer', recovery=recovery)
        # the live workspace moves to the new session once its snapshot exists; until then keep the old one
        self._await_workspace(self.formalizer, seed)
        self.formalizer_started = time.monotonic()
        self.formalizer_tree = tree_manifest(self.live)
        if n > 1 and self.live != previous:
            self.release_source(previous)

    def _await_workspace(self, s: Session, seed: str, patience: float = 900.0) -> None:
        """Wait for the session snapshot before delivering messages."""
        probe = os.path.join(s.workspace, '.wf', 'session.json')
        t = time.monotonic()
        while not os.path.exists(probe) and s.alive() and time.monotonic() - t < patience:
            time.sleep(0.5)
        if os.path.exists(probe):
            self.live = s.workspace
        elif not self.live:
            self.live = seed

    # ------------------------------------------------------------------ mailbox
    def poll_outbox(self) -> None:
        if self.finish == 'accepted' or not self.formalizer or not self.formalizer.workspace:
            return
        box = os.path.join(self.formalizer.workspace, '.wf', 'outbox')
        if not os.path.isdir(box):
            return
        for name in sorted(os.listdir(box)):
            if not name.endswith('.json') or name.startswith('.'):
                continue
            key = (self.formalizer.name, name)
            if key in self.processed:
                continue
            self.processed.add(key)
            try:
                raw = read_json(os.path.join(box, name))
                msg = contracts.validate_outgoing(raw, self._formalizer_commands())
            except (OSError, ValueError) as e:      # Rejected is a ValueError
                self.log.emit('message_rejected', name=name, reason=str(e))
                self.deliver('rejected', f'Your request {name} was rejected: {e}')
                continue
            self.log.emit('message', source=self.formalizer.name, msg={k: v for k, v in msg.items() if k != 'card'})
            if msg['kind'] in ('submit', 'retry'):
                self.workers.delegate(msg)
            elif msg['kind'] == 'cancel':
                self.workers.cancel(msg)
            else:
                getattr(self, 'on_' + msg['kind'])(msg)

    def submit_job(self, fn, callback, stub_priority: int = None) -> None:
        """stub_priority: run on the stable-tree verifier's queue (0 = a worker's result, 1 = a stub check)."""
        if stub_priority is not None and self.stub_pool is not None:
            self.jobs.append((self.stub_pool.submit(fn, stub_priority), callback))
        else:
            self.jobs.append((self.pool.submit(fn), callback))

    # ------------------------------------------------------------------ project history
    def on_history(self, msg):
        self.deliver('history_result', self.history.listing())

    def on_diff(self, msg):
        rel, rev = msg['file'], msg['rev']
        try:
            saved = self.history.read(rev, rel)
            current = history.read_current(self.live, rel)
            diff = history.difference(rev, rel, saved, current)
            self.deliver('diff_result', diff or 'No differences.')
        except (OSError, ValueError) as exc:
            self.deliver('diff_result', str(exc))

    def on_restore(self, msg):
        rel, rev = msg['file'], msg['rev']
        try:
            if self.audit_kind or self.check_inflight or self.finish in ('checking', 'auditing', 'accepted'):
                raise ValueError('Wait for the current check or review to finish.')
            for task in self.workers.scheduler.tasks.values():
                if task.state in sch.ACTIVE and self.workers.scheduler.task_files(task, [rel]):
                    raise ValueError(f'{rel} belongs to active task {task.id}.')
            saved = self.history.read(rev, rel)
            current = history.read_current(self.live, rel)
            if history.digest(current) != msg['expected']:
                raise ValueError(f'{rel} changed since the request. Review it before restoring.')
            if saved == current:
                self.deliver('restore_result', f'{rel} already matches {rev}.')
                return
            note = ''
            if current is not None:
                backup = f'.wf/inbox/files/restore-{self.inbox_n + 1}/{rel}'
                atomic_write(Path(self.live, backup), current)
                note = f' Previous contents saved in {backup}.'
            if not history.unchanged(self.live, rel, msg['expected']):
                raise ValueError(f'{rel} changed during restore.')
            atomic_write(Path(self.live, rel), saved)
            self.final_reuse = None
            self.log.emit('file_restored', file=rel, checkpoint=rev)
            self.deliver('restore_result', f'Restored {rel} from {rev}.{note} Run ./wf check before continuing.')
        except (OSError, ValueError) as exc:
            self.deliver('restore_result', f'Restore rejected. {exc}')

    def record_check(self, check, stage):
        issues = check.get('problems', []) or check.get('build', {}).get('first_errors', [])
        self.last_check = dict(stage=stage, passed=check['passed'], issues=len(issues))
        if issues:
            self.last_check['first_issue'] = feedback.preview(issues[0], 240)

    def _checkpoint(self, title, check, *, milestone=False):
        self.history.record(title, check['texts'], check, milestone=milestone)
        self.inspection = feedback.inspection(self.task, check, self.history)
        self.workers.refuted = trusted.refuted_claims(check['surface'])
        self.stable = dict(check['texts'])
        if self.stable_suspect:
            self.log.emit('stable_refreshed')
        self.stable_suspect = False

    def stable_from_check(self, result, title=None):
        if not result['passed'] or not result.get('texts') or self.finish == 'accepted':
            return
        snapshot.check_source(result, Path(self.live, 'Task'), self.source_hash)
        if not result['passed']:
            return
        if self.frozen and (not result.get('fidelity') or fidelity.fingerprint(result) != self.frozen['fingerprint']):
            return
        self._checkpoint(title or history.CHECK_TITLES[result['stage']], result)

    def poll_checkpoint(self):
        """Coalesce successful local builds. A background check never supersedes a newer commit."""
        if (self.jobs or self.audit_kind or self.finish in ('checking', 'auditing', 'accepted')
                or time.monotonic() < self.next_checkpoint):
            return
        live, head = self.live, self.history.head
        try:
            Path(live, '.wf/compiled').unlink()
        except FileNotFoundError:
            return
        self.next_checkpoint = time.monotonic() + self.limits.checkpoint_interval_s

        def check():
            try:
                return self.verifier.check(live, 'statements')
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return {'passed': False, 'problems': [str(exc)]}

        def done(result, _err):
            if self.history.head == head and self.live == live and not self.audit_kind:
                self.stable_from_check(result, 'Save checked proof progress')
                self.record_check(result, 'statements')
                self.write_progress(live)
                self.log.emit('progress_check', saved=self.history.head != head, problems=result['problems'])

        self.submit_job(check, done)

    def poll_jobs(self) -> None:
        # Keep new jobs submitted by callbacks during this poll.
        current, self.jobs, rest = self.jobs, [], []
        for fut, cb in current:
            if fut.done():
                try:
                    cb(fut.result(), None)
                except Exception as e:  # noqa: BLE001
                    self.log.emit('job_callback_error', error=repr(e))
                    raise
            else:
                rest.append((fut, cb))
        self.jobs = rest + self.jobs

    # ------------------------------------------------------------------ check
    def on_check(self, msg: dict) -> None:
        if self.check_inflight:
            self.deliver('check_result', 'A check is already running; its result will arrive here.')
            return
        self.check_inflight = True
        live, stage, head = self.live, msg['stage'], self.history.head

        def done(out, _err):
            h1, result, h2 = out
            self.check_inflight = False
            self.log.emit('check_done', stage=stage, passed=result['passed'], problems=result['problems'])
            if self.history.head == head:
                self.stable_from_check(result)
            self.record_check(result, stage)
            if stage == 'final' and result['passed'] and h1 == h2:
                self.final_reuse = (h1, result)
            lines = [f'Mechanical check ({stage}): {"PASS" if result["passed"] else "FAIL"}']
            lines += [f'- {p}' for p in result['problems']]
            lines += result['build']['first_errors'][:15]
            if result['passed'] and stage == 'statements':
                lines += [f'- Before audit: {e}' for e in fidelity.problems(result, self.task['targets'])]
                for name, fact in result['facts'].items():
                    if variables := fidelity.variable_inventory(fact):
                        lines.append(f'Quantified variables of {name}: ' + json.dumps(variables, ensure_ascii=False))
                    if fact.get('conclusion'):
                        lines.append(f"Conclusion of {name}: {fact['conclusion']}")
            self.deliver('check_result', '\n'.join(lines), attach=fidelity.inventory(result))

        def job():
            h1 = self._tree_hash(live)
            result = self.check_candidate(live, stage) if stage == 'final' else self.verifier.check(live, stage)
            return h1, result, self._tree_hash(live)

        self.submit_job(job, done)

    @staticmethod
    def _tree_hash(live: str) -> str:
        """What a check copies from the workspace (Verifier._copy), hashed."""
        m = tree_manifest(live, exclude_top=('.lake', '.git', '.wf', '.wf-out'))
        return hashlib.sha256(json.dumps(sorted(m.items())).encode()).hexdigest()

    # ------------------------------------------------------------------ audit
    def on_audit(self, msg: dict) -> None:
        if self.audit_kind or self.finish in ('checking', 'auditing', 'accepted'):
            self.deliver('audit_result', 'An audit or finish is already running.')
            return
        self.audit_note = msg.get('note', '')
        self._request_audit()

    def _start_auditor(self, check: dict) -> None:
        self.audit_n += 1
        number = self.audit_n
        while f'auditor-{number}' in self.audit_hashes:
            number += 1
        name = f'auditor-{number}'
        seed = self._auditor_seed(name, check)
        items = ('Return `items: []` for this hypothesis review.'
                 if self.audit_kind == 'alarm' else prompt_text('audit_items.md').strip())
        hypotheses = (prompt_text('audit_hypotheses.md').strip() if self.hypothesis_reviews else
                      'Check every binder as part of its declaration. Omit `reviewed_hypotheses`.')
        note = self.audit_note
        if self.revision and self.audit_kind != 'alarm':
            note += '\n\nRevision questions\n\n' + json.dumps(self.revision['feedback'], ensure_ascii=False)
        spec = SessionSpec(name=name, role='auditor', seed_dir=seed, move_source=True,
                           model=self.model, effort=self.auditor_effort,
                           timeout_s=self.seconds_left(self.limits.auditor_timeout_s),
                           prompt=self.prompt('auditor.md', STAGE=self.audit_kind,
                                               TARGETS=json.dumps(self.audit_targets, ensure_ascii=False),
                                               ITEMS=items, HYPOTHESES=hypotheses,
                                               NOTE='\n\n' + note if note else ''))
        self.auditor = self.backend.start(spec)
        self.sessions.append(self.auditor)
        self.write_progress()
        self.log.emit('session_start', name=name, role='auditor', stage=self.audit_kind)

    def poll_auditor(self) -> None:
        if self.auditor is None or self.auditor.alive():
            return
        s, self.auditor = self.auditor, None
        res = s.result()
        self.log.emit('session_end', name=s.name, state=res.state, detail=res.detail)
        check = self.audit_check
        try:
            if res.state != 'completed':
                raise contracts.Rejected(f'Auditor session {res.state} ({res.detail})')
            raw = read_json(os.path.join(s.workspace, '.audit', 'report.json'), unique=True)
            validated = contracts.validate_audit_report(raw, binders=fidelity.inventory(check))
            if 'revision_hash' in validated or 'revision_ids' in validated:
                raise contracts.Rejected('Only the host can identify the revision request.')
            revision = self.revision if self.audit_kind != 'alarm' else None
            questions = revision['feedback'] if revision else {}
            report = contracts.assess_audit(validated, self.audit_targets, self.audit_items,
                                            hypotheses=self.hypothesis_reviews, revisions=questions)
            if revision:
                report.update(revision_ids=list(questions), revision_hash=snapshot.digest(revision))
        except (OSError, ValueError) as e:
            report = {'verdict': 'INCOMPLETE', 'valid': False, 'findings': [], 'items': [],
                      'summary': f'No valid report: {e}', 'missing_items': self.audit_items,
                      'missing_targets': self.audit_targets}
        self.release_source(s.workspace)
        self._complete_audit(s, report, session_failed=res.state != 'completed')

    # ------------------------------------------------------------------ finish
    def on_finish(self, msg: dict) -> None:
        self.finish_note = msg.get('note', '')
        self._check_finish(msg.get('partial', False))

    def _accept_finish(self, reason: str) -> None:
        self.finish = 'accepted'
        self.accepted_at = time.monotonic()
        self.log.emit('finish_accepted', reason=reason)
        self.deliver('finish_result', f'Accepted ({reason}). End your turn now.')

    # ------------------------------------------------------------------ review and freeze
    def _preview(self, check, review, *, resume_hash=None):
        """Write a reading copy without granting delivery or changing the approved checkpoint."""
        try:
            if review.get('stage') == 'alarm':
                # This review covers only unused hypotheses on the frozen statements.
                review = dict(review, items=self.frozen['report']['items'])
            data = report.preview(self.task, check, review, self.libraries, reason=self.review_reason)
            if resume_hash:
                self.initial_hash = resume_hash
            if self.initial_hash:
                report.add_comparison(self.root, self.initial_hash, data, check,
                                      resume_from=self.resume_from if resume_hash else None)
            elif not self.review_reason:
                self.initial_hash = report.save_initial(self.root, data, check)
            self.preview_file = report.show_preview(self.root, data, self.report_format, self.report_template)
            self.log.emit('statement_preview', file=self.preview_file, status=data['terminal'])
        except Exception as exc:
            self._retire_preview()
            self.log.emit('report_error', error=repr(exc))
        if self.preview_file and not self.review_reason and self.backend.runtime == 'local':
            try:
                print('Statement preview:', Path(self.root, self.preview_file), flush=True)
            except OSError as exc:
                self.log.emit('preview_notice_failed', error=str(exc))

    def _retire_preview(self):
        if self.preview_file:
            Path(self.root, self.preview_file).unlink(missing_ok=True)
            self.preview_file = None

    def _needs_review(self, reason: str, check=None, review=None) -> None:
        self.terminal, self.review_reason = 'needs_review', reason
        self.log.emit('stop', reason=reason)
        if check is not None:
            self._preview(check, review)
        else:
            self._retire_preview()

    def check_candidate(self, live: str, stage: str) -> dict:
        result = self.verifier.check(live, stage)
        snapshot.check_source(result, Path(live, 'Task'), self.source_hash)
        if result['passed']:
            result['problems'].extend(fidelity.problems(result, self.task['targets']))
            result['passed'] = not result['problems']
        return result

    def _request_audit(self) -> None:
        error = fidelity.snapshot(self.live).get('evidence_error')
        if error:
            self.deliver('audit_result', 'The audit did not start. ' + error)
            return
        kind = 'change' if self.frozen else 'statements'
        self.audit_kind = kind
        live = self.live

        def done(result, _err):
            self.record_check(result, 'statements')
            self.log.emit('check_done', stage='statements', passed=result['passed'], problems=result['problems'],
                          before='audit')
            self.audit_kind = None
            if not result['passed']:
                self.deliver('audit_result', 'The audit did not start because the mechanical check failed:\n'
                             + '\n'.join(f'- {p}' for p in result['problems'] + result['build']['first_errors'][:15]))
                return
            key = fidelity.fingerprint(result)
            if (key, result.get('deviations')) == self.audit_basis:
                self.deliver('audit_result', 'No audit was run. Correct the discrepancy or answer it in DEVIATIONS.md.')
                return
            if self.frozen and key == self.frozen['fingerprint']:
                self.deliver('audit_result', 'No audit was run. These statements and records are already frozen.')
                return
            self._begin_review(kind, result)

        self.submit_job(lambda: self.check_candidate(live, 'statements'), done)

    def _begin_review(self, kind: str, check: dict) -> None:
        if self.audit_n >= self.limits.max_audits or (
                kind == 'statements' and self.stmt_rounds >= self.limits.statement_audits):
            self._needs_review(f'No audits left for the required {kind} review', check,
                               dict(verdict='INCOMPLETE', stage=kind, items=[]))
            return
        self.audit_kind = kind
        self.audit_check, self.audit_retried = check, False
        self.hypothesis_reviews = {}
        if kind in ('alarm', 'final'):
            unused = set(trusted.unused_hypotheses(check))
            for d, i in sorted(self.pending_alarms | unused):
                name = check['facts'][d]['binders'][i - 1]['name']
                self.hypothesis_reviews[d, i] = 'retain' if (d, i) in unused else 'resolved'
                self.audit_note += f'\n- {d}: {name} (binder {i}, {"unused" if (d, i) in unused else "now used"})'
        self.audit_targets, self.audit_items = contracts.audit_scope(
            check, flagged=self.hypothesis_reviews if kind == 'alarm' else None)
        self._start_auditor(check)

    def _complete_audit(self, s, rep: dict, *, session_failed=False) -> None:
        kind, check = self.audit_kind, self.audit_check
        rep.update(stage=kind, auditor=s.name, fingerprint=fidelity.fingerprint(check))
        self.audit_reports.append(rep)
        path = Path(self.root, 'audits', f'{s.name}.json')
        atomic_json(path, rep)
        self.audit_hashes[s.name] = sha256_file(path)
        missing = (rep['missing_items'] + rep['missing_targets'] + rep.get('missing_hypotheses', [])
                   + rep.get('unresolved_revisions', []))
        findings = rep['findings']
        self.log.emit('audit_done', name=s.name, stage=kind, verdict=rep['verdict'], findings=len(findings),
                      missing_items=len(rep['missing_items']), missing_targets=len(rep['missing_targets']), valid=rep['valid'])
        exhausted = self.audit_n >= self.limits.max_audits
        open_revision = any(r['decision'] == 'open' for r in rep.get('revision_responses', []))
        incomplete = missing and rep['valid'] and rep['verdict'] == 'INCOMPLETE' and not findings and not open_revision
        if (session_failed or incomplete) and not self.audit_retried and not exhausted:
            self.audit_retried = True
            if session_failed:
                self.log.emit('audit_session_retry', name=s.name)
            else:
                self.log.emit('audit_coverage_retry', name=s.name, missing=missing)
                self.audit_note += '\nThe previous report omitted ' + ', '.join(missing)
            self._start_auditor(check)
            return
        self.audit_kind, self.audit_check = None, None
        if kind == 'statements':
            self.stmt_rounds += 1
            left = self.limits.statement_audits - self.stmt_rounds
            exhausted |= left <= 0
            if left == 1 and self.stmt_rounds >= 2 and rep['verdict'] != 'PASS':
                exhausted |= not contracts.narrowing_review(self.audit_reports[-2], rep)
        elif kind == 'change':
            self.change_rounds += 1
        elif kind == 'alarm':
            self.alarm_rounds += 1
            exhausted |= self.alarm_rounds >= 2

        passed = rep['verdict'] == 'PASS'
        lines = [f'Audit {self.audit_n} ({kind}): {rep["verdict"]}']
        lines.extend(feedback.audit_lines(rep, missing))

        if passed and kind != 'alarm':
            lines += self._freeze(check, rep)
        elif not passed:
            if kind in ('statements', 'change'):
                self.audit_basis = (rep['fingerprint'], check.get('deviations')) if rep['verdict'] == 'FAIL' else None
            if exhausted:
                self._needs_review(f'{kind} review ended with {rep["verdict"]} at the audit limit', check, rep)
                lines.append(self.review_reason)
            elif kind == 'statements':
                lines.append(f'Address the report and run ./wf audit again. {left} statement rounds left.')
            elif kind == 'change':
                lines.append('Correct the change and run ./wf audit again, or revert to the frozen version.')
        self.deliver('audit_result', '\n'.join(lines), attach=rep)
        if kind in ('alarm', 'final'):
            if passed:
                self._accept_finish(f'{kind} audit passed')
            else:
                self.finish = 'rejected'
                self.deliver('finish_result', 'Finish rejected. Address the audit report before retrying.')

    def _freeze(self, check: dict, report: dict) -> list:
        surf = check['surface']
        self.frozen = {'hash': surf['hash'], 'surface': surf, 'fingerprint': report['fingerprint'],
                       'report': report, 'elapsed_s': self.frozen['elapsed_s'] if self.frozen else round(self.elapsed())}
        self.pending_alarms.clear()
        self.audit_basis = None
        change = report['stage'] == 'change'
        self.log.emit('refrozen' if change else 'frozen', hash=surf['hash'], items=len(surf['items']),
                      fingerprint=report['fingerprint'], elapsed_s=self.frozen['elapsed_s'])
        if report['stage'] == 'final':
            if self.accept_cfg:
                self._checkpoint('Approve final statements', check, milestone=True)
            return []
        number = int(report['auditor'].split('-')[-1])
        self._checkpoint(history.approval_title(number, revised=change), check, milestone=True)
        self._preview(check, report)
        if change:
            return ['The change is accepted and the frozen version now includes it.']
        return ['Frozen: targets, dependencies, mapping and fidelity records.'] + self.workers.assign_modules(check)

    def _check_finish(self, partial=False) -> None:
        if self.finish in ('checking', 'auditing', 'accepted'):
            self.deliver('finish_result', 'Finish checks are already running; wait for the result.')
            return
        if self.audit_kind:
            self.deliver('finish_result', 'Rejected: an audit is still running. Wait for its report, then finish.')
            return
        active = [t.id for t in self.workers.scheduler.tasks.values()
                  if t.state in (sch.READY, sch.RUNNING, sch.VERIFYING)]
        if active:
            self.deliver('finish_result', f'Rejected: worker tasks are still running: {active}. Wait for them.')
            return
        if partial and self.frozen is None:
            self.deliver('finish_result', 'Review the original statements with ./wf audit before a partial finish.')
            return
        self.finish = 'checking'
        live = self.live
        stage = 'partial' if partial else 'final'

        def done(result, _err):
            self.record_check(result, stage)
            self.log.emit('check_done', stage=stage, passed=result['passed'], problems=result['problems'],
                          before='finish')
            if not result['passed']:
                self.finish = 'rejected'
                self.deliver('finish_result', 'Finish rejected: the mechanical check failed.\n'
                             + '\n'.join(f'- {p}' for p in result['problems'] + result['build']['first_errors'][:15]))
                return
            self.last_final_check = result
            surf = result.get('surface') or {}
            if self.frozen is None:
                self.finish = 'auditing'
                self.audit_note = 'Review all targets, including any unused hypotheses identified in .audit/facts.md.'
                self._begin_review('final', result)
                return
            if fidelity.fingerprint(result) != self.frozen['fingerprint']:
                self.finish = 'rejected'
                changed = trusted.diff(self.frozen['surface'], surf)
                self.log.emit('surface_changed', changed=changed)
                reason = f'the trusted surface changed after the freeze: {changed}' if changed else (
                    'the mapping or fidelity records changed after the freeze')
                self.deliver('finish_result', f'Finish rejected: {reason}. Revert the changes or run ./wf audit.')
                return
            if partial:
                self.partial = True
                self._accept_finish('partial results only')
                return
            self.pending_alarms.update(trusted.unused_hypotheses(result))
            if self.pending_alarms:
                self.finish = 'auditing'
                self.audit_note = 'Review these previously or currently unused hypotheses.'
                self.log.emit('alarm', unused=sorted(self.pending_alarms))
                self._begin_review('alarm', result)
                return
            self._accept_finish('mechanical check passed and the audited statements and records are unchanged')

        if not partial and self.final_reuse is not None and self.final_reuse[0] == self._tree_hash(live):
            self.log.emit('check_reused', stage='final')
            done(self.final_reuse[1], None)
            return
        self.submit_job(lambda: self.check_candidate(live, stage), done)

    def _publish(self, result):
        partial = self.terminal == 'partial'
        approved = self.frozen['report']
        last = self.audit_reports[-1]
        alarm = last if last['stage'] == 'alarm' and last['verdict'] == 'PASS' else None
        names = [r['auditor'] for r in (approved, alarm) if r]
        result['approvals'] = {name: self.audit_hashes[name] for name in names}
        reviews = snapshot.approvals(self.root, result, allow_partial=True)
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            self._export_checked(temp, self.last_final_check)
            result['project_hash'] = snapshot.project_hash(temp)
            if self.accept_cfg and not partial:
                from .review.acceptance import accept_episode
                summary = accept_episode(self.accept_cfg, self.root, self.task_dir, result=result,
                                         project_dir=temp, reviews=reviews)['summary']
                result['acceptance'] = summary
                if not summary['mechanical_pass']:
                    raise ValueError('Acceptance failed: ' + '; '.join(summary['problems']))
                snapshot.verify_reviews(self.root, result['approvals'])
            elif self.backend.runtime == 'local':
                check_packages(self.env_src)
        self._checkpoint('Save partial results' if partial else history.COMPLETE, self.last_final_check, milestone=True)
        result['checkpoint'] = self.history.head
        files = history.revision_files(self.root, self.history.head)
        if snapshot.full_hash(self.task_dir, files) != result['project_hash']:
            raise ValueError('The saved checkpoint differs from the checked project.')
        try:
            report.publish(self.root, result, self.last_final_check, self.report_format, self.report_template, reviews)
        except Exception as exc:
            self._retire_preview()
            self.log.emit('report_error', error=repr(exc))

    # ------------------------------------------------------------------ formalizer lifecycle
    def waiting_on_host(self) -> bool:
        return bool(self.jobs or self.workers.running or self.audit_kind or
                    self.finish in ('checking', 'auditing') or
                    any(t.state in (sch.READY, sch.VERIFYING) for t in self.workers.scheduler.tasks.values()))

    def poll_formalizer(self) -> None:
        f = self.formalizer
        if f is None or f.alive():
            return
        if not getattr(f, 'end_logged', False):
            f.end_logged = True
            res = f.result()
            self.last_formalizer_result = res
            self.log.emit('session_end', name=f.name, state=res.state, detail=res.detail)
            now_tree = tree_manifest(self.live)
            quick = time.monotonic() - self.formalizer_started < self.limits.quick_exit_s
            unchanged = now_tree == self.formalizer_tree
            self.no_progress = self.no_progress + 1 if (quick and unchanged) else 0
        if self.finish == 'accepted':
            self.terminal = 'delivered'
            return
        if self.waiting_on_host():
            return                         # restart once the result is ready to be read
        res = self.last_formalizer_result
        if res.state == 'timeout':
            self.terminal = 'timeout'
            return
        if self.no_progress >= self.limits.max_no_progress:
            self.terminal = 'incomplete'
            self.log.emit('stop', reason=f'{self.no_progress} sessions ended without changes')
            return
        if self.formalizer_n >= self.limits.max_formalizer_sessions:
            self.terminal = 'incomplete'
            self.log.emit('stop', reason='formalizer session limit')
            return
        reason = {'failed': f'the previous session failed ({res.detail})',
                  'completed': 'the previous session ended its turn without an accepted finish'}.get(res.state, res.state)
        self.start_formalizer(recovery=reason)

    # ------------------------------------------------------------------ main loop
    def _on_signal(self, signum, _frame) -> None:
        self.stop_signal = signum

    def run(self) -> dict:
        import signal
        with serve_stoogle(self.stoogle) as self.stoogle_dir:
            self.stop_signal = None
            previous = {}
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, self._on_signal)
            try:
                return self._run()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
                # A local CLI starts in its own process group and outlives Ctrl-C on the host.
                if self.backend.runtime == 'local':
                    for session in self.sessions:
                        if session.alive():
                            session.kill_hard()

    def _run(self) -> dict:
        self.t0 = time.monotonic()
        self.log.emit('episode_start', libraries=self.libraries, search=self.search_tools,
                      worker_slots=self.worker_slots, task=self.task.get('id'), limits=vars(self.limits),
                      model=self.model, effort=self.effort)
        if self.admission:
            self.log.emit('resource_budget', **self.admission.summary())
        self.history = history.History(self.root, self.env_src, self.log)
        initial = {f: Path(self.env_src, f).read_text(encoding='utf-8') for f in formal_files(self.env_src)}
        self.history.record(history.INITIALIZE, initial)
        if not self.resume_from:
            checkpoints.save(self)
        try:
            self.start_formalizer()
        except ValueError:
            if not self.stop_signal and self.remaining() > 0:
                raise
            self.terminal = 'interrupted' if self.stop_signal else 'timeout'
        last_state = 0.0
        while self.terminal is None:
            if self.remaining() <= 0:
                self.terminal = 'timeout'
                break
            if self.stop_signal:
                self.terminal = 'interrupted'
                self.log.emit('stop', reason=f'signal {self.stop_signal}')
                break
            self.poll_outbox()
            self.poll_jobs()
            self.poll_auditor()
            if self.terminal:
                break
            if self.worker_slots:
                self.workers.poll()
            self.poll_formalizer()
            if self.terminal:
                break
            self.poll_checkpoint()
            if self.finish == 'accepted' and time.monotonic() - self.accepted_at > self.limits.finish_grace_s:
                self.terminal = 'delivered'
                break
            checkpoints.save(self)
            if time.monotonic() - last_state > 10:
                self.write_state()
                last_state = time.monotonic()
            time.sleep(max(0, min(self.limits.poll_s, self.remaining())))
        return self.finalize()

    def finalize(self) -> dict:
        if self.finish == 'accepted':
            self.terminal = 'partial' if self.partial else 'delivered'
        for s in self.sessions:
            if s.alive():
                s.cancel()
        t = time.monotonic()
        while any(s.alive() for s in self.sessions) and time.monotonic() - t < self.limits.finish_grace_s:
            time.sleep(1)
        for s in self.sessions:
            if s.alive() and hasattr(s, 'kill_hard'):
                s.kill_hard()
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.stub_pool is not None:
            self.stub_pool.shutdown(wait=True)
        for fut, cb in self.jobs:
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                self.log.emit('job_error', error=repr(e))
        rows = []
        for s in self.sessions:
            u = s.usage()
            started = getattr(s, 'started_at', None)
            ended = getattr(s, 'ended_at', None)
            alive = s.alive()
            rows.append({'name': s.name, 'role': s.role, 'state': 'alive' if alive else s.result().state,
                         'wall_s': round(ended - started) if started and ended else None,
                         'tokens': u.get('tokens'), 'cli_versions': u.get('cli_versions')})
            if 'service_cleanup' in u:
                rows[-1]['service_cleanup'] = u['service_cleanup']
            if not alive:
                self.release_source(s.workspace)
        if self.resume_from:
            self.release_source(Path(self.root, 'seeds/formalizer-1'))
        by_role = {}
        for r in rows:
            d = by_role.setdefault(r['role'], {'sessions': 0, 'wall_s': 0})
            d['sessions'] += 1
            d['wall_s'] += r.get('wall_s') or 0
        result = {'episode': self.id, 'worker_slots': self.worker_slots, 'task': self.task.get('id'), 'terminal': self.terminal,
                  'finish_note': self.finish_note, 'elapsed_s': round(self.elapsed()), 'by_role': by_role,
                  'sessions': rows, 'audits': self.audit_n, 'audit_verdicts': [r.get('verdict') for r in self.audit_reports],
                  'tasks': self.workers.scheduler.summary(), 'violations': self.violations, 'finished_utc': utcnow(),
                  'seed_manifest_entries': len(self.seed_manifest or {}),
                  'unknown_usage': any(r['tokens'] is None for r in rows)}
        if self.admission:
            result['resources'] = self.admission.summary()
        result['checkpoint'] = self.history.head
        result['runtime'] = self.backend.runtime
        result['libraries'] = self.libraries
        result['search'] = self.search_tools
        result['lean_lsp_configured'] = bool(self.lean_lsp)
        if self.stoogle:
            result['stoogle_commit'] = self.stoogle.commit
            result['stoogle_corpus_sha256'] = self.stoogle.checksum
        if self.review_reason:
            result['review_reason'] = self.review_reason
        last = self.audit_reports[-1] if self.audit_reports and self.terminal == 'needs_review' else {}
        fc = (self.last_final_check or {}).get('surface') or {}
        frozen = self.frozen or {}
        result[WORKFLOW_DETAILS] = {
            'mode': self.mode, 'frozen_elapsed_s': frozen.get('elapsed_s'),
            'statement_rounds': self.stmt_rounds, 'change_rounds': self.change_rounds,
            'alarm_rounds': self.alarm_rounds, 'frozen_hash': frozen.get('hash'),
            'final_hash': fc.get('hash'), 'frozen_fingerprint': frozen.get('fingerprint'),
            'approved_audit': frozen.get('report', {}).get('auditor'),
            'open_findings': [f.get('id') or f['claim'] for f in last.get('findings', [])],
            'report_verified': False, 'report_file': None, 'initial_hash': self.initial_hash,
        }
        result['source_hash'] = self.source_hash
        if self.revision:
            result['revision'] = self.revision
        if self.terminal in ('delivered', 'partial'):
            try:
                self._publish(result)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._needs_review(str(exc))
                result.update(terminal=self.terminal, review_reason=self.review_reason)
        if self.terminal not in ('delivered', 'partial'):
            result[WORKFLOW_DETAILS]['report_file'] = self.preview_file
        checkpoints.save(self)
        if self.resume_from:
            result['resumed_from'] = str(self.resume_from)
        result['targets'] = snapshot.outcomes(self.task, result['terminal'], self.last_final_check)
        result['elapsed_s'] = round(self.elapsed())
        self.log.emit('terminal', state=self.terminal, elapsed_s=result['elapsed_s'])
        atomic_json(os.path.join(self.root, 'result.json'), result)
        self.log.emit('finalized')
        self.log.close()
        return result
