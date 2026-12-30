"""Assign proof modules, run Workers and integrate checked results into the project."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import time

from . import blueprint as bp, contracts, feedback, scheduler as sch
from ..common import atomic_json, atomic_write, read_json, sha256_file, tree_manifest
from ..lean.libraries import PINNED
from ..lean.verify import closure_from_root, module_of, task_verdict
from ..review import trusted
from ..sessions.base import Session, SessionSpec
from ..workspace import history, snapshot


class WorkerPool:
    """Manage assignments for one episode. Integrate one result at a time against the latest checkpoint."""

    def __init__(self, episode, verifier):
        self.episode = episode
        self.verifier = verifier
        self.scheduler = sch.Scheduler(max(episode.worker_slots, 1), episode.limits.worker_attempts)
        self.running = {}       # task ID -> session
        self.bases = {}         # task ID -> file hashes at launch
        self.stubs = {}         # helper modules needed on resume
        self.stub_pending = set()
        self.integrations = []
        self.refuted = set()

    def assign_modules(self, check: dict) -> list:
        ep = self.episode
        if not ep.worker_slots:
            ep.mode = 'S'
            ep.log.emit('mode', mode='S', reason='workers disabled')
            return ['Mode: you prove everything yourself.']
        surf = check.get('surface') or {}
        known = {}
        for d in surf.get('decls', []):
            known.setdefault(bp.user_name(d['name']), d)
        # A Worker must close the whole module. Leave mixed modules to the Formalizer.
        held = {d['module'] for d in known.values() if d['name'] in self.refuted}
        open_decls = sorted({bp.user_name(d['name']) for d in surf.get('decls', [])
                             if d.get('sorry') and d['module'] not in held})
        br = bp.branches(known, open_decls, ep.limits.branch_min)
        ep.mode = bp.decide_mode(br)
        ep.log.emit('mode', mode=ep.mode, branches=[[b['module'], len(b['decls'])] for b in br],
                      open_total=len(open_decls))
        if ep.mode == 'S':
            return ['No initial Worker assignments. You can submit independent modules as needed.']
        blue = bp.parse(ep.live)
        texts = check.get('texts') or {}
        candidates = bp.branches(known, open_decls, ep.limits.queue_min) if ep.limits.queue_min else br
        # Count prerequisites of the Formalizer's own module when prioritizing workers.
        todo = bp.worker_order(blue, candidates, keep=br[0]['module'])
        if not ep.limits.queue_min:
            todo = todo[:ep.worker_slots]
        out, used, batch = [], set(self.scheduler.tasks), {}
        for b in todo:
            file = b['module'].replace('.', '/') + '.lean'
            tid = sch.task_id(b['module'], used)
            used.add(tid)
            if self.submit_task(tid, file, b['decls'], [], bp.card(blue, b['decls'], b['module']), quiet=True,
                                 fallback=texts.get(file), batch=batch):
                out.append(f'- {file} ({len(b["decls"])} declarations), task {tid}')
        self._stub_batch(batch)
        if not out:
            ep.mode = 'S'
            return ['No initial Worker assignments. You can submit independent modules as needed.']
        keep = br[0]['module'].replace('.', '/') + '.lean'
        return ([f'These modules go to workers, up to {ep.worker_slots} at a time. Others wait in a queue.'] + out +
                ['Leave each assigned module and its subdirectory untouched until integration or return.',
                 f'You keep {keep}. Choose the order of work in unassigned modules.'])

    def delegate(self, msg: dict) -> None:
        ep = self.episode
        if not ep.frozen or ep.audit_kind or ep.finish in ('checking', 'auditing', 'accepted'):
            ep.deliver('task_update', 'Request rejected. Delegate after statement approval and before finish.')
            return
        if msg['kind'] == 'retry':
            prior = self.scheduler.tasks.get(msg['id'])
            if (not prior or prior.state not in (sch.BLOCKED, sch.CANCELLED)
                    or not prior.history or prior.id in self.stub_pending):
                ep.deliver('task_update', 'Retry requires a failed Worker task. Check ./wf status.')
                return
            tid, file, decls = prior.id, prior.file, prior.decls
        else:
            file, decls = msg['file'], msg['decls']
            module = module_of(file)
            for d in ep.frozen['surface']['decls']:
                if d['name'] in decls and d['module'] != module:
                    ep.deliver('task_update', f"Request rejected. {d['name']} belongs to {d['module']}.")
                    return
            for other in self.scheduler.tasks.values():
                if other.file == file or set(decls).intersection(other.decls):
                    if not other.attempts and other.state in (sch.BLOCKED, sch.CANCELLED):
                        continue
                    ep.deliver('task_update', f'Already assigned to task {other.id}. Retry a failed task by ID.')
                    return
            tid = sch.task_id(module, set(self.scheduler.tasks))
        for other in self.scheduler.tasks.values():
            if other.state in sch.ACTIVE and (file.startswith(other.file[:-5] + '/') or
                                               other.file.startswith(file[:-5] + '/')):
                ep.deliver('task_update', f'Request rejected. Module overlaps active task {other.id}.')
                return
        card = bp.card(bp.parse(ep.live), decls, module_of(file))
        if msg['note']:
            card += '\n\nFormalizer guidance:\n' + msg['note']
        self.submit_task(tid, file, decls, [], card)

    def submit_task(self, tid: str, file: str, decls: list, deps: list, card: str, quiet: bool = False,
                    fallback: str = None, batch: dict = None) -> bool:
        """Queue a proof task. At freeze, collect stub checks into one batch."""
        ep = self.episode
        if denied := self.refuted.intersection(decls):
            ep.deliver('task_update', f'Task {tid} rejected. Verified counterexamples: {sorted(denied)}.')
            return False
        path = os.path.join(ep.live, file)
        if not os.path.isfile(path) or os.path.realpath(path) != os.path.join(os.path.realpath(ep.live), file):
            ep.deliver('task_update', f'Task {tid} rejected: write the stub file {file} first.')
            return False
        try:
            t = self.scheduler.submit(tid, file, decls, deps, card)
        except sch.SchedulerError as e:
            ep.deliver('task_update', f'Task {tid} rejected: {e}')
            return False
        t.base_sha = sha256_file(path)
        live, file, decls, tid = ep.live, t.file, t.decls, t.id
        if batch is not None and ep.stable is not None and file in ep.stable:
            fallback = ep.stable[file]

        def check():
            self.stub_pending.add(tid)
            ep.submit_job(self._sig_job(live, file, decls, self._stable_overlay(t)), done, stub_priority=1)

        def done(sig, _err, fb=fallback):
            self.stub_pending.discard(tid)
            task = self.scheduler.tasks.get(tid)
            if task is None or task.state in (sch.CANCELLED, sch.BLOCKED):
                return
            self._note_base(tid, sig)
            if not sig['ok'] and fb is not None and task.state == sch.READY and self._restore_checked_module(task, fb):
                self.stub_pending.add(tid)
                ep.submit_job(self._sig_job(live, file, decls, self._stable_overlay(task)),
                                lambda s2, e2: done(s2, e2, None), stub_priority=1)
                return
            if not sig['ok']:
                self._cancel_worker(tid)
                self.scheduler.mark_blocked(tid, 'stub does not compile')
                ep.deliver('task_update', f'Task {tid} rejected: the stub does not compile.\n'
                             + '\n'.join(sig['build']['first_errors'][:15]))
                ep.deliver('task_update', self._return_note(tid))
                return
            missing = [d for d in decls if not (sig['facts'].get(d) or {}).get('type_hash')]
            if missing:
                self._cancel_worker(tid)
                self.scheduler.mark_blocked(tid, f'declarations not found: {missing}')
                ep.deliver('task_update', f'Task {tid} rejected: declarations not found in the stub: {missing}')
                ep.deliver('task_update', self._return_note(tid))
                return
            # Only the initial audit batch and retries may include proofs already completed.
            error = ''
            own = sig.get('own_sorry')
            if not history.unchanged(ep.live, file, t.base_sha):
                error = 'module changed after dispatch was requested'
            elif t.signature and any(t.signature[d]['type_hash'] != sig['facts'][d]['type_hash'] for d in decls):
                error = 'retry changed an assigned statement'
            elif batch is None and not t.attempts and set(own or []) != set(decls):
                error = 'list exactly the open declarations of this module'
            elif own is None or set(own) - set(decls):
                error = 'unexpected open declarations in this module'
            elif not own and sig.get('refuted_paths'):
                error = 'Proof uses a refuted claim: ' + ' → '.join(sig['refuted_paths'][0])
            if error:
                self.scheduler.mark_blocked(tid, error)
                ep.deliver('task_update', f'Task {tid} rejected: {error}. {file} is yours again.')
                return
            task.signature = sig['facts']
            if file not in (ep.stable or {}):
                self.stubs[tid] = Path(ep.live, file).read_text(encoding='utf-8')
            if own == [] and task.state == sch.READY:
                # The Formalizer may have finished this module during the audit.
                released = self.scheduler.mark_verified(tid)
                ep.log.emit('task_verified', task=tid, files=[], released=released, note='no sorry at dispatch')
                ep.deliver('task_update', f'Task {tid}: {file} has no sorry left, so no worker was needed; it counts '
                             f'as done.')
            else:
                ep.mode = 'L'
                ep.log.emit('task_checked', task=tid)
                if not quiet:
                    ep.deliver('task_update', f'Task {tid} queued for {file}. Leave the module to the Worker.')

        def preflight():
            if not self._needs_checkpoint(file):
                check()
                return
            head, base = ep.history.head, ep.stable
            self.stub_pending.add(tid)
            ep.submit_job(lambda: self._check_module(live, file, base), lambda result, _: refresh(head, result))

        def refresh(head, result):
            if t.state != sch.READY:
                self.stub_pending.discard(tid)
                return
            if head != ep.history.head:
                # Another submission or integration advanced the checked project.
                preflight()
                return
            ep.stable_from_check(result, 'Check ' + module_of(file) + ' and its imports')
            if self._needs_checkpoint(file):
                self.stub_pending.discard(tid)
                self.scheduler.mark_blocked(tid, 'unverified module or imports')
                ep.record_check(dict(passed=False, problems=result['problems'] or
                                     [f'{file} or its imports differ from the approved project.']), 'dispatch')
                ep.deliver('task_update', f'Task {tid} rejected: could not verify {file} and its imports against '
                             'the approved project. Check your edits with ./wf check --stage statements. '
                             'Revised statements need a change audit.\n' + '\n'.join(result['problems']))
                return
            ep.record_check(result, 'dispatch')
            check()

        if batch is not None:
            self.stub_pending.add(tid)
            batch[tid] = (t, done, check)
        else:
            preflight()
        ep.log.emit('task_submitted', task=t.id, state=t.state, by='host' if quiet else 'formalizer')
        return True

    def _needs_checkpoint(self, file):
        """Recheck edits to an existing module and its imports against the approval before dispatch."""
        ep = self.episode
        for name in closure_from_root(ep.live, module_of(file)):
            rel = name.replace('.', '/') + '.lean'
            text = (ep.stable or {}).get(rel)
            if rel == file and text is None:
                continue  # A new helper gets its first signature check on submission.
            if text is None or not history.unchanged(ep.live, rel, history.digest(text.encode())):
                return True
        return False

    def _check_module(self, live, file, base):
        """Check the submitted module and its imports without pulling in unrelated Lean drafts."""
        ep = self.episode
        with tempfile.TemporaryDirectory(dir=ep.root) as tmp:
            snapshot.rsync(live, tmp, '/.lake', '/.git', '/.wf', '/.wf-out', '/Formal', '/Formal.lean')
            sources = dict(base)
            for name in closure_from_root(live, module_of(file)):
                rel = name.replace('.', '/') + '.lean'
                try:
                    data = history.read_current(live, rel)
                    if data is None:
                        return dict(passed=False, problems=[f'Missing module: {rel}'])
                    sources[rel] = data.decode()
                except (OSError, ValueError) as exc:
                    return dict(passed=False, problems=[f'Could not read {rel}: {exc}'])
            self._write_modules(tmp, sources)
            return ep.check_candidate(tmp, 'dispatch')

    @staticmethod
    def _write_modules(root, sources):
        for rel, text in sources.items():
            path = Path(root, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())

    def _stable_overlay(self, task: sch.Task) -> dict:
        """Overlay for a build of this task's module: every other file of the project as it last compiled."""
        ep = self.episode
        if ep.stable is None:
            return {}
        own = set(self.scheduler.task_files(task, ep.stable))
        return {rel: os.path.join(ep.root, 'stable', rel) for rel in ep.stable if rel not in own}

    def _sig_job(self, live: str, file: str, decls: list, overlay: dict):
        """Check signatures against the stable tree, falling back to the workspace on build failure."""
        sv = self.verifier

        def job():
            r = sv.signatures(live, file, decls, overlay=overlay)
            r['base'] = 'stable' if overlay else 'live'
            if not r['ok'] and overlay and r.get('reason', '').startswith('lake build'):
                r2 = sv.signatures(live, file, decls, overlay={})
                if r2['ok']:
                    r2['base'] = 'live'
                    r2['stable_errors'] = r['build'].get('first_errors', [])[:5]
                    return r2
            return r
        return job

    def _note_base(self, tid: str, sig: dict) -> None:
        ep = self.episode
        if sig.get('base') == 'live' and sig.get('stable_errors') is not None:
            ep.stable_suspect = True
            ep.log.emit('stable_fallback', task=tid, errors=sig['stable_errors'])

    def _stub_batch(self, batch: dict) -> None:
        """One build and one inspection for all stubs handed out at the freeze; if it fails (a module the Formalizer
        kept editing), each stub is checked on its own, which also restores a broken one."""
        ep = self.episode
        if not batch:
            return
        own = set()
        for t, _d, _c in batch.values():
            own.update(self.scheduler.task_files(t, ep.stable or {}))
            own.add(t.file)
        overlay = {rel: os.path.join(ep.root, 'stable', rel) for rel in (ep.stable or {}) if rel not in own}
        files = {t.file: list(t.decls) for t, _d, _c in batch.values()}
        live = ep.live

        def done(res, _err):
            ep.log.emit('stub_batch', tasks=sorted(batch), ok=res['ok'], reason=res.get('reason', ''))
            for tid, (t, cb, single) in batch.items():
                if res['ok'] and t.file in res['per']:
                    cb(res['per'][t.file], None)
                else:
                    single()

        ep.submit_job(lambda: self.verifier.signatures_many(live, files, overlay=overlay), done, stub_priority=1)

    def _restore_checked_module(self, task: sch.Task, text: str) -> bool:
        """Save edits made during the audit and give the Worker the last buildable version."""
        ep = self.episode
        path = os.path.join(ep.live, task.file)
        try:
            with open(path, encoding='utf-8') as f:
                cur = f.read()
        except (OSError, UnicodeDecodeError):
            cur = None
        if cur == text:
            return False
        keep = f'.wf/inbox/files/{task.id}-your-edits/{task.file}'
        if cur is not None:
            atomic_write(os.path.join(ep.live, keep), cur.encode('utf-8'))
        atomic_write(path, text.encode('utf-8'))
        task.base_sha = sha256_file(path)
        ep.log.emit('stub_restored', task=task.id, file=task.file)
        ep.deliver('task_update', f'{task.file} did not compile when it was handed out, so the host put back the '
                     f'version the statements audit built and gave that to the worker. Your later edits to it are in '
                     f'{keep}. Do not edit {task.file} until the inbox says task {task.id} is done or returned.')
        return True

    def _seed(self, task: sch.Task, name: str, card: str) -> str:
        ep = self.episode
        seed = os.path.join(ep.root, 'seeds', name)
        # Use the captured paper even if the Formalizer edited its private copy.
        source = Path(ep.task_dir, 'source')
        exclude = ('/Task/source',) if source.is_dir() else ()
        snapshot.rsync(ep.live, seed, '/.lake', '/.git', '/.wf', *exclude)
        if exclude and not Path(seed, 'Task').is_symlink():
            shutil.copytree(source, Path(seed, 'Task/source'), symlinks=True)
        overlay = {} if ep.stable_suspect else self._stable_overlay(task)
        for rel, src in overlay.items():
            dst = os.path.join(seed, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        ep.write_wf(seed, ['status', 'report', 'lean', 'build'], 'worker')
        atomic_write(os.path.join(seed, '.wf', 'task.md'), card.encode('utf-8'))
        draft = Path(ep.root, 'seeds/formalizer-1/.wf/inbox/files/recovery', 'worker-' + task.id)
        if ep.resume_from and draft.is_dir():
            shutil.copytree(draft, Path(seed, '.wf/recovery'))
        for entry in task.history:
            dest = Path(seed, '.wf', 'attempts', str(entry['attempt']))
            src = Path(ep.live, entry['saved'])
            if src.is_dir() and not src.is_symlink():
                shutil.copytree(src, dest, symlinks=True)
            atomic_json(dest / 'report.json', entry)
        return seed

    def _start(self, task: sch.Task) -> None:
        ep = self.episode
        if denied := self.refuted.intersection(task.decls):
            self.scheduler.mark_blocked(task.id, 'verified counterexample')
            ep.deliver('task_update', f'Task {task.id} returned. Verified counterexamples: {sorted(denied)}.')
            return
        if not history.unchanged(ep.live, task.file, task.base_sha):
            self.scheduler.mark_blocked(task.id, 'module changed while queued')
            ep.deliver('task_update', f'Task {task.id} stopped. {task.file} changed after dispatch was requested and is yours again.')
            return
        name = f'worker-{task.id}-{task.attempts + 1}'
        card = task.card
        if self.refuted:
            card += '\n\nLean verified counterexamples. Do not use these claims: ' + ', '.join(sorted(self.refuted))
        seed = self._seed(task, name, card)
        self.bases[task.id] = tree_manifest(seed)
        spec = SessionSpec(name=name, role='worker', seed_dir=seed, move_source=True,
                           model=ep.model, effort=ep.worker_effort,
                           stoogle_dir=ep.stoogle_dir, lean_lsp=ep.lean_lsp,
                           timeout_s=ep.seconds_left(ep.limits.worker_timeout_s),
                           prompt=ep.proof_prompt(ep.prompt('worker.md', TASK_ID=task.id, FILE=task.file,
                                                          DECLS=', '.join(task.decls), CARD=card)))
        atomic_json(Path(seed, '.wf/state.json'), {'seconds_left': spec.timeout_s})
        s = ep.backend.start(spec)
        ep.sessions.append(s)
        self.running[task.id] = s
        if ep.admission:
            ep.admission.peak_workers = max(ep.admission.peak_workers, len(self.running))
        self.scheduler.mark_running(task.id, name)
        ep.write_progress()
        ep.log.emit('session_start', name=name, role='worker', task=task.id)

    def cancel(self, msg: dict) -> None:
        ep = self.episode
        t = self.scheduler.tasks.get(msg.get('id'))
        if t is not None and t.state == sch.BLOCKED:
            ep.deliver('task_update', f'Task {t.id} has already returned to you.')
            return
        if t is not None and t.state in (sch.RUNNING, sch.VERIFYING):
            ep.deliver('task_update', f'Task {t.id} has a worker on it already; it cannot be taken back. '
                         'Wait for its result.')
            return
        try:
            self.scheduler.cancel(msg['id'])
        except sch.SchedulerError as e:
            ep.deliver('task_update', str(e))
            return
        self._cancel_worker(msg['id'])
        t = self.scheduler.tasks[msg['id']]
        ep.log.emit('task_taken', task=t.id, file=t.file)
        ep.deliver('task_update', f'Task {t.id} cancelled: {t.file} is yours now.')

    def _cancel_worker(self, tid: str) -> None:
        s = self.running.get(tid)
        if s is not None and s.alive():
            s.cancel()

    def poll(self) -> None:
        ep = self.episode
        for tid, s in list(self.running.items()):
            if s.alive():
                continue
            del self.running[tid]
            res = s.result()
            ep.log.emit('session_end', name=s.name, state=res.state, detail=res.detail)
            task = self.scheduler.tasks[tid]
            if task.state != sch.CANCELLED:
                self._worker_finished(task, s, res)
            ep.release_source(s.workspace)
        if ep.finish in ('checking', 'auditing', 'accepted'):
            return
        ready = self.scheduler.next_to_start(exclude=self.stub_pending)
        # Verification can overlap a launch from the last stable snapshot.
        # Pause for changes to the approval or a check of the live fallback.
        if (not ready or len(self.running) >= ep.worker_slots or ep.audit_kind
                or (ep.stable_suspect and ep.jobs)):
            if ep.admission:
                ep.admission.waiting_since = None
            return
        if ep.remaining() < ep.limits.worker_min_remaining_s:
            self._return_queue('Time is running short')
            return
        if not ep.admission:
            for task in ready:
                self._start(task)
            return
        live = [s for s in ep.sessions if s.ended_at is None]
        decision = ep.admission.decide(live, len(self.running), time.monotonic(), ep.log,
                                       checking=bool(ep.jobs))
        if decision == 'start':
            self._start(ready[0])
        elif decision == 'return':
            self._return_queue('Insufficient resources for another Worker')

    def _return_queue(self, reason):
        ep = self.episode
        for task in self.scheduler.tasks.values():
            if task.state == sch.READY and task.id not in self.stub_pending:
                self.scheduler.cancel(task.id)
                ep.log.emit('worker_return', task=task.id, reason=reason)
                ep.deliver('task_update', f'{reason}. Task {task.id} returned to you. Prove {task.file} yourself.')

    def _save_attempt(self, task: sch.Task, s: Session, files: list) -> str:
        """Keep a worker's output available to the Formalizer whatever happened to it."""
        ep = self.episode
        rel = f'.wf/inbox/files/{task.id}-attempt-{task.attempts}'
        dst = os.path.join(ep.live, rel)
        for f in files:
            src = os.path.join(s.workspace, f)
            if os.path.isfile(src):
                os.makedirs(os.path.dirname(os.path.join(dst, f)), exist_ok=True)
                shutil.copy2(src, os.path.join(dst, f))
        return rel

    def _return_note(self, tid: str) -> str:
        """Record the handoff and tell the Formalizer where to find the attempt."""
        ep = self.episode
        t = self.scheduler.tasks[tid]
        ep.log.emit('task_returned', task=tid)
        note = f'{t.file} is back with you.'
        if t.history:
            note += f' Review the last attempt in {t.history[-1]["saved"]}.'
            if t.attempts < ep.limits.worker_attempts:
                note += f' To try a different route, use ./wf retry {tid} --note "new approach".'
            else:
                note += ' The Worker attempt limit has been reached. Finish the proof yourself.'
        return note

    def _worker_finished(self, task: sch.Task, s: Session, res) -> None:
        ep = self.episode
        after = tree_manifest(s.workspace)
        base = self.bases.get(task.id, {})
        changed = sorted(p for p in after if after[p] != base.get(p))
        allowed = [rel for rel in self.scheduler.task_files(task, changed) if history.source_path(rel)]
        # Discard worker scratch files outside the Lean sources.
        ignored = [p for p in changed if p not in allowed and p not in base and not p.startswith(('Formal/', 'Task/'))
                   and p != 'Formal.lean' and not p.startswith(('.lake/', '.wf-out/'))]
        outside = [p for p in changed if p not in allowed and p not in ignored and not p.startswith(('.lake/', '.wf-out/'))]
        outside += sorted(rel for rel in base.keys() - after.keys() if history.source_path(rel))
        try:
            report = contracts.validate_worker_report(read_json(os.path.join(s.workspace, '.wf', 'result.json')))
        except (OSError, ValueError):
            report = {'status': 'no_report', 'notes': res.last_message or f'worker ended ({res.state}) without a report'}
        saved = self._save_attempt(task, s, allowed)
        entry = dict(attempt=task.attempts, session=s.name, saved=saved, guidance=task.card, **report)
        if outside:
            entry['outside'] = outside
        task.history.append(entry)
        atomic_json(Path(ep.live, saved, 'report.json'), entry)
        ep.log.emit('worker_report', task=task.id, status=report['status'], changed=changed, outside=outside,
                      ignored=ignored)
        if report['status'] != 'done':
            self.scheduler.mark_blocked(task.id, report['notes'][:2000])
            note = self._return_note(task.id)
            headline = f'Task {task.id} {report["status"]} (attempt {task.attempts}). Partial work: {saved}'
            ep.deliver('task_update', feedback.worker_message(entry, headline, action=note))
            return
        if outside:
            self.scheduler.mark_blocked(task.id, f'edited outside its files: {outside}')
            note = self._return_note(task.id)
            headline = f'Task {task.id} rejected: the worker edited files it does not own: {outside}. Saved: {saved}'
            ep.deliver('task_update', feedback.worker_message(entry, headline, action=note))
            return
        self.scheduler.mark_verifying(task.id)
        ep.write_progress()
        self.integrations.append((task, s, allowed, entry))
        if len(self.integrations) == 1:
            self._integrate_next()

    def _integrate_next(self, refresh=True):
        """Build each candidate on top of the last accepted project."""
        ep = self.episode
        if refresh and ep.stable_suspect:
            live, head = ep.live, ep.history.head

            def refreshed(result, _err):
                if ep.history.head == head:
                    ep.stable_from_check(result)
                self._integrate_next(refresh=False)

            ep.submit_job(lambda: self.verifier.check(live, 'statements'), refreshed, stub_priority=0)
            return
        task, session, files, entry = self.integrations[0]
        tid, saved = task.id, entry['saved']
        base = self.bases[tid]
        seed = Path(ep.root, 'seeds', session.name)
        expected, changes, merged = {}, {}, []

        def advance():
            self.integrations.pop(0)
            if self.integrations:
                self._integrate_next()

        def reject(problems, conflict=False):
            self.scheduler.mark_blocked(tid, '; '.join(problems)[:2000])
            entry['verification'] = problems
            atomic_json(Path(ep.live, saved, 'report.json'), entry)
            note = self._return_note(tid)
            ep.log.emit('task_conflict' if conflict else 'task_rejected', task=tid, problems=problems)
            reason = 'merge conflict' if conflict else 'verification failed'
            headline = f'Task {tid}: {reason}. Worker files: {saved}'
            ep.deliver('task_update', feedback.worker_message(entry, headline, problems=problems, action=note))
            advance()

        try:
            for rel in sorted({task.file, *files}):
                original = history.read_current(seed, rel)
                current = history.read_current(ep.live, rel)
                theirs = history.read_current(session.workspace, rel)
                if history.digest(original) != base.get(rel) or theirs is None:
                    raise ValueError(f'Missing source or changed base for {rel}')
                expected[rel] = history.digest(current)
                if current != original:
                    merged.append(rel)
                data = history.merge(ep.root, rel, original, current, theirs)
                changes[rel] = data.decode('utf-8')
        except (OSError, ValueError) as exc:
            reject([str(exc)], conflict=True)
            return

        def verify():
            with tempfile.TemporaryDirectory(dir=ep.root) as tmp:
                for name in PINNED:
                    shutil.copy2(Path(ep.env_src, name), tmp)
                self._write_modules(tmp, candidate)
                assigned = {f: [] for f in owned}
                assigned[task.file] = task.decls
                build = self.verifier.build_tree(tmp, roots=frozen['roots'], files_decls=assigned)
                if not build['ok']:
                    return [build.get('reason', 'The project no longer builds or passes inspection with this module.'),
                            *build['build']['first_errors'][:10]], set()
                problems = []
                for rel, names in assigned.items():
                    problems.extend(task_verdict(build['per'][rel], task.signature, names, foreign_sorry_ok=True))
                surface = build['surface']
                problems.extend(trusted.problems(surface, 'integration'))
                refuted = trusted.refuted_claims(surface)
                lost = prior_refutations - refuted
                if lost:
                    problems.append(f'Worker removed verified counterexamples for {sorted(lost)}')
                if surface['hash'] != frozen['hash']:
                    problems.append(f'Worker changed approved declarations: {trusted.diff(frozen, surface)}')
                return problems, refuted

        def done(result, _err):
            problems, refuted = result
            for rel, sha in expected.items():
                if not history.unchanged(ep.live, rel, sha):
                    reject([f'{rel} changed during verification.'], conflict=True)
                    return
            if head != ep.history.head:
                # A whole-project check replaced the base while Lean was running.
                self._integrate_next()
                return
            if problems:
                reject(problems)
                return
            for rel, text in changes.items():
                atomic_write(Path(ep.live, rel), text.encode())
            title = history.integration_title(module_of(task.file), task.attempts)
            ep.history.record(title, candidate, milestone=True)
            ep.stable = candidate
            self.refuted = refuted
            released = self.scheduler.mark_verified(tid)
            ep.log.emit('task_verified', task=tid, files=sorted(changes), merged=merged, released=released)
            entry.update(integrated=sorted(changes), released=released)
            atomic_json(Path(ep.live, saved, 'report.json'), entry)
            headline = f'Task {tid} verified and integrated ({sorted(changes)}). Newly ready: {released}'
            ep.deliver('task_update', feedback.worker_message(entry, headline))
            advance()

        candidate = {**ep.stable, **changes}
        owned = self.scheduler.task_files(task, candidate)
        head = ep.history.head
        frozen = ep.frozen['surface']
        prior_refutations = self.refuted
        ep.submit_job(verify, done, stub_priority=0)
