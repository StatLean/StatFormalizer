"""Run boundaries, saved evidence and recovery with a scripted provider."""
import os
from pathlib import Path
import signal
import threading
from types import SimpleNamespace
from unittest.mock import patch

from fakes import Base, SurfaceVerifier, fast_limits, report, wait_for
from workflow import cli, config
from workflow.common import atomic_json, read_json, sha256_file
from workflow.review.report import export
from workflow.runner import Episode
from workflow.sessions.fake import FakeBackend
from workflow.workspace import publication, snapshot


def finish(session):
    session.wf('finish')
    wait_for(session, ['finish_result'])


def answer_revision(s, decision='retained'):
    report(s)
    path = Path(s.workspace, '.audit/report.json')
    data = read_json(path)
    data['revision_responses'] = [dict(id='R1', decision=decision, reason='Lemma 1 specifies this bound.')]
    atomic_json(path, data)


class Lifecycle(Base):
    def test_default_role_efforts(self):
        ep, _ = self.episode(1, {})
        self.assertEqual((ep.effort, ep.worker_effort, ep.auditor_effort), ('medium', 'medium', 'high'))

    def test_unlimited_by_default(self):
        limits = config.resolve({})['limits']
        for key in ('wall_s', 'worker_timeout_s', 'auditor_timeout_s'):
            self.assertIsNone(limits[key])
        ep, backend = self.episode(0, {'formalizer': finish, 'auditor': report}, wall_s=None)
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.assertIsNone(backend.sessions[0].spec.timeout_s)
        self.assertIsNone(backend.sessions[1].spec.timeout_s)
        self.assertIsNone(ep.seconds_left())

    def test_session_budget_uses_earlier_deadline(self):
        ep, backend = self.episode(0, {'formalizer': finish, 'auditor': report}, auditor_timeout_s=40)
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.assertEqual(backend.sessions[1].spec.timeout_s, 40)
        with patch.object(ep, 'remaining', return_value=12.9):
            self.assertEqual(ep.seconds_left(40), 12)
            self.assertEqual(ep.seconds_left(), 12)
            self.assertEqual(ep.seconds_left(-1), 0)

    def test_worker_status_tracks_session_deadline(self):
        ep, _ = self.episode(1, {}, wall_s=None)
        ep.live = ep._first_seed()
        work = Path(self.d, 'worker')
        (work / '.wf').mkdir(parents=True)
        worker = SimpleNamespace(workspace=work, deadline=140)
        ep.workers.running['A'] = worker
        with patch('time.monotonic', return_value=100):
            ep.write_state()
            self.assertEqual(read_json(work / '.wf/state.json')['seconds_left'], 40)
            worker.deadline = None
            ep.write_state()
            self.assertIsNone(read_json(work / '.wf/state.json')['seconds_left'])

    def test_proof_plan_stays_with_the_proof_team(self):
        plan = 'blueprint/src/content.tex'

        class Planned(SurfaceVerifier):
            def check(self, live, stage):
                return dict(super().check(live, stage), blueprint={plan: 'Proof sketch'})

        def review(s):
            self.assertFalse(Path(s.workspace, plan).exists())
            self.assertTrue(Path(s.workspace, 'blueprint/fidelity.json').is_file())
            report(s)

        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': review}, verifier=Planned())
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.assertEqual(Path(ep.root, 'stable', plan).read_text(), 'Proof sketch')

    def test_private_sources_survive_restart_and_resume_without_archiving_copies(self):
        book = Path(self.task, 'source/tex/chapter.tex')
        book.parent.mkdir(parents=True)
        book.write_text('original')
        seen = []

        def check(s):
            local = Path(s.workspace, 'Task/source/tex/chapter.tex')
            run = Path(s.workspace).parents[2]
            seen.append((s.name, local.read_text(), local.samefile(run / 'input/source/tex/chapter.tex')))
            if s.role == 'auditor':
                report(s)
            elif s.name == 'formalizer-1' and len(seen) == 1:
                book.write_text('edited outside the run')
                s.write('Formal/Main.lean', 'initial')
            else:
                finish(s)

        first, _ = self.episode(0, {'formalizer': check, 'auditor': check})
        self.assertEqual(first.run()['terminal'], 'delivered')
        second = self.resume_episode(first, 'again', {'formalizer': check})
        self.assertEqual(second.run()['terminal'], 'delivered')
        self.assertEqual([name for name, _, _ in seen], ['formalizer-1', 'formalizer-2', 'auditor-1', 'formalizer-1'])
        self.assertTrue(all(text == 'original' and not shared for _, text, shared in seen))
        for run in (first, second):
            root = Path(run.root)
            self.assertEqual(list(root.rglob('chapter.tex')), [root / 'input/source/tex/chapter.tex'])
            self.assertTrue((root / 'sessions/formalizer-1/workspace/Task/mapping.json').exists())
            self.assertTrue(export(root).exists())

    def test_cleanup_preserves_links_and_the_last_intact_copy(self):
        book = Path(self.task, 'source/book.txt')
        book.parent.mkdir()
        book.write_text('original')
        ep, _ = self.episode(0, {})
        self.addCleanup(ep.log.close)
        seed = Path(ep._first_seed())
        source = seed / 'Task/source'
        original = Path(ep.task_dir, 'source/book.txt')
        source.rename(seed / 'saved')
        source.symlink_to(original.parent, target_is_directory=True)
        ep.release_source(seed)
        self.assertTrue(source.is_symlink())
        self.assertEqual(original.read_text(), 'original')
        source.unlink()
        (seed / 'saved').rename(source)
        original.write_text('unexpected edit')
        ep.release_source(seed)
        self.assertEqual((source / 'book.txt').read_text(), 'original')

    def test_keep_session_source_edits(self):
        source = Path(self.task, 'source')
        source.mkdir()
        (source / 'book.txt').write_text('paper')

        def edit(s):
            s.write('Task/source/book.txt', 'changed')
            s.write('Task/source/notes.txt', 'keep')
            ep._on_signal(signal.SIGTERM, None)

        ep, _ = self.episode(0, {'formalizer': edit})
        self.assertEqual(ep.run()['terminal'], 'interrupted')
        self.assertEqual(Path(ep.task_dir, 'source/book.txt').read_text(), 'paper')
        self.assertEqual(Path(ep.live, 'Task/source/book.txt').read_text(), 'changed')
        self.assertEqual(Path(ep.live, 'Task/source/notes.txt').read_text(), 'keep')

    def test_frozen_input_and_offline_edits(self):
        def edit(session):
            Path(self.task, 'PROBLEM.md').write_text('new paper')
            finish(session)
        ep, _ = self.episode(0, {'formalizer': edit, 'auditor': report})
        result = ep.run()
        root = Path(ep.root)
        self.assertEqual(result['source_hash'], snapshot.source_hash(root / 'input'))
        self.assertEqual((root / 'input/PROBLEM.md').read_text(), 'fixture\n')
        self.assertEqual(result['targets'][0]['status'], 'verified')
        self.assertEqual(read_json(root / 'report/verified.json')['checks']['delivery_commit'], result['checkpoint'])
        export(root, 'md')
        (root / 'input/PROBLEM.md').write_text('another paper')
        with self.assertRaisesRegex(ValueError, 'Project or input changed'):
            export(root)
        self.assertFalse((root / 'REPORT.html').exists())
        self.assertFalse((root / 'REPORT.md').exists())
        self.assertFalse(read_json(root / 'result.json')['workflow']['report_verified'])

    def test_edited_review_cannot_publish(self):
        def change(session):
            session.wf('audit')
            wait_for(session, ['audit_result'])
            Path(ep.root, 'audits/auditor-1.json').write_text('{}')
            finish(session)
        ep, _ = self.episode(0, {'formalizer': change, 'auditor': report})
        result = ep.run()
        self.assertEqual(result['terminal'], 'needs_review')
        self.assertFalse(Path(ep.root, 'REPORT.html').exists())

    def test_recheck_failure_prevents_delivery(self):
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        ep.accept_cfg = {'backend': 'codex'}
        with patch('workflow.review.acceptance.accept_episode', return_value={
                'summary': {'mechanical_pass': False, 'problems': ['proof changed']}}):
            result = ep.run()
        self.assertEqual(result['terminal'], 'needs_review')
        self.assertFalse(result['workflow']['report_verified'])
        self.assertFalse(Path(ep.root, 'report/verified.json').exists())
        self.assertFalse(any(e.get('title') == 'Complete formalization' for e in self.events()))

    def test_partial_save(self):
        def partial(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish', '--partial')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(0, {'formalizer': partial, 'auditor': report})
        result = ep.run()
        self.assertEqual(result['terminal'], 'partial')
        self.assertEqual(result['targets'][0]['status'], 'incomplete')
        self.assertFalse(result['workflow']['report_verified'])
        self.assertEqual(result['workflow']['report_file'], 'REPORT.html')
        root = Path(ep.root)
        reader = root / 'REPORT.html'
        self.assertTrue(reader.is_file())
        self.assertFalse((root / 'report/verified.json').exists())
        self.assertEqual(read_json(root / 'report/partial.json')['targets'][0]['status'], 'incomplete')
        self.assertEqual(export(root), reader)
        with self.assertRaisesRegex(ValueError, 'no current verified delivery'):
            publication.export(root, root.parent / 'formalizations')
        (root / 'audits/auditor-1.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Approval record changed'):
            export(root)
        self.assertFalse(reader.exists())
        self.assertTrue(Path(ep.root, 'stable/blueprint/fidelity.json').exists())

    def test_signal_after_acceptance_preserves_checked_files(self):
        def stop(s):
            finish(s)
            s.write('Formal/Main.lean', 'late edit')
            ep._on_signal(signal.SIGTERM, None)
            s.sleep(2)
        ep, _ = self.episode(0, {'formalizer': stop, 'auditor': report})
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertTrue(result['workflow']['report_verified'])
        self.assertFalse(Path(ep.root, 'stable/Formal/Main.lean').exists())

    def test_resume_uses_commit_and_requeues(self):
        started = threading.Event()

        def interrupted_worker(s):
            s.write('Formal/Extra.lean', 'partial Worker proof')
            started.set()
            s.sleep(10)

        def pause(s):
            s.write('Formal/Main.lean', 'checked')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.write('Formal/Extra.lean', 'stub')
            s.wf('submit', 'Formal/Extra.lean', 'extra')
            wait_for(s, ['task_update'])
            self.assertTrue(started.wait(5))
            s.write('Formal/Main.lean', 'draft')
            s.write('NOTES.md', 'Continue the proof of the main theorem.')
            ep._on_signal(signal.SIGINT, None)
            s.sleep(1)
        ep, _ = self.episode(1, {'formalizer': pause, 'worker': interrupted_worker, 'auditor': report})
        self.assertEqual(ep.run()['terminal'], 'interrupted')
        root = Path(ep.root)
        (root / 'stable/Formal/Main.lean').write_text('uncommitted')
        self.assertFalse((root / 'final').exists())
        self.assertEqual(Path(ep.live, 'Formal/Main.lean').read_text(), 'draft')

        def worker(s):
            self.assertEqual(Path(s.workspace, 'Formal/Extra.lean').read_text(), 'stub')
            self.assertEqual(Path(s.workspace, '.wf/recovery/Formal/Extra.lean').read_text(), 'partial Worker proof')
            s.write('Formal/Extra.lean', 'proved')
            s.wf('report', '--status', 'done')

        def resume(s):
            state = read_json(Path(s.workspace, '.wf/state.json'))
            self.assertEqual(state['last_check']['stage'], 'resume')
            self.assertEqual(state['inspection']['targets'][0]['id'], 'T1')
            self.assertEqual(state['approved_by'], state['last_audit']['auditor'])
            self.assertEqual(Path(s.workspace, 'Formal/Main.lean').read_text(), 'checked')
            self.assertIn('Continue', Path(s.workspace, 'NOTES.md').read_text())
            drafts = Path(s.workspace, '.wf/inbox/files/recovery')
            self.assertEqual((drafts / 'formalizer/Formal/Main.lean').read_text(), 'draft')
            self.assertEqual((drafts / 'worker-Extra/Formal/Extra.lean').read_text(), 'partial Worker proof')
            self.assertIn('integrated', wait_for(s, ['task_update'], 5)['text'])
            finish(s)

        backend = FakeBackend(str(root.parent / 'new-sessions'), {'formalizer': resume, 'worker': worker})
        nxt = Episode('r', 1, str(root / 'input'), self.env, str(root.parent / 'new'), backend,
                      SurfaceVerifier(), limits=fast_limits(max_formalizer_sessions=1))
        nxt.resume_from = root
        result = nxt.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in nxt.sessions])
        self.assertEqual(result['audits'], 0)
        self.assertEqual(result['tasks'][0]['state'], 'verified')
        self.assertFalse(Path(nxt.root, 'stable/NOTES.md').exists())
        self.assertEqual(read_json(root / 'result.json')['terminal'], 'interrupted')

        revised = self.resume_episode(ep, 'revised', {'formalizer': finish, 'auditor': answer_revision}, slots=1)
        revised.revise_feedback = ['Review the bound first']
        result = revised.run()
        self.assertEqual((result['terminal'], result['audits'], result['tasks']), ('delivered', 1, []))
        self.assertEqual([s.role for s in revised.sessions], ['formalizer', 'auditor'])

    def test_resume_rechecks_the_full_assignment_before_starting_a_worker(self):
        class TwoProofs(SurfaceVerifier):
            def signatures(self, live, file, decls, overlay=None):
                sig = super().signatures(live, file, decls, overlay)
                sig['own_sorry'] = ['Formal.main', 'Formal.other']
                return sig

        def pause(s):
            s.write('Formal/Main.lean', 'checked')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            first._on_signal(signal.SIGTERM, None)
            s.sleep(1)

        first, _ = self.episode(1, {'formalizer': pause, 'auditor': report})
        self.assertEqual(first.run()['terminal'], 'interrupted')
        path = Path(first.root, 'resume.json')
        state = read_json(path)
        # A run can stop after submission but before the signature check returns.
        state['tasks'] = [dict(id='Main', file='Formal/Main.lean', decls=['Formal.main'], card='proof')]
        atomic_json(path, state)

        def resume(s):
            msg = wait_for(s, ['task_update'], 5)
            self.assertIn('list exactly the open declarations', msg['text'])
            finish(s)

        nxt = self.resume_episode(first, 'again', {'formalizer': resume}, slots=1, verifier=TwoProofs())
        result = nxt.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in nxt.sessions])
        self.assertEqual(result['tasks'][0]['attempts'], 0)

    def resume_episode(self, old, name, behaviours, slots=0, verifier=None):
        root = Path(self.d, name)
        backend = FakeBackend(str(root / 'sessions'), behaviours)
        ep = Episode(name, slots, str(Path(old.root, 'input')), self.env, str(root), backend,
                     verifier or SurfaceVerifier(), limits=fast_limits(max_formalizer_sessions=1))
        ep.resume_from = old.root
        return ep

    def test_revise_compares_the_parent_and_requires_a_new_audit(self):
        def author(s):
            for value in ('original', 'published'):
                s.write('Formal/Main.lean', value)
                s.wf('audit')
                wait_for(s, ['audit_result'])
            finish(s)

        parent, _ = self.episode(0, {'formalizer': author, 'auditor': report})
        old = parent.run()
        root = Path(parent.root)
        before = snapshot.manifest(root / 'report')
        (root / 'stable/Formal/Main.lean').write_text('uncommitted')

        def edit(s):
            self.assertIn('Check the bound', s.spec.prompt)
            self.assertEqual(Path(s.workspace, 'Formal/Main.lean').read_text(), 'published')
            s.write('Formal/Main.lean', 'revised')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            finish(s)

        def audit(s):
            self.assertIn('Check the bound', s.spec.prompt)
            self.assertTrue(Path(s.workspace, '.audit/before-revision.json').is_file())
            answer_revision(s, 'corrected')

        new = self.resume_episode(parent, 'revision', {'formalizer': edit, 'auditor': audit})
        new.revise_feedback = ['Check the bound']
        result = new.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in new.sessions])
        self.assertEqual(result['audits'], 1)
        self.assertEqual(result['revision']['checkpoint'], old['checkpoint'])
        record = read_json(Path(new.root, 'report/verified.json'))
        self.assertTrue(record['compares_previous'])
        self.assertEqual(record['initial']['checks']['fingerprint'], old['workflow']['frozen_fingerprint'])
        self.assertTrue(record['changes']['declarations'])
        self.assertEqual(record['revision_responses'][0]['decision'], 'corrected')
        self.assertNotIn('Check the bound', Path(new.root, 'REPORT.html').read_text())
        md = export(new.root, 'md').read_text()
        self.assertIn('Lemma 1 specifies this bound.', md)
        self.assertIn('Changes since the previous version', md)
        self.assertEqual(snapshot.manifest(root / 'report'), before)
        self.assertEqual((root / 'stable/Formal/Main.lean').read_text(), 'uncommitted')

    def test_revise_unchanged_finish_retries_missing_answers(self):
        original, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(original.run()['terminal'], 'delivered')

        def review(s):
            if s.name == 'auditor-1':
                report(s)
            else:
                answer_revision(s)

        new = self.resume_episode(original, 'revision', {'formalizer': finish, 'auditor': review})
        new.revise_feedback = ['Explain the bound']
        result = new.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result['audit_verdicts'], ['INCOMPLETE', 'PASS'])
        data = read_json(Path(new.root, 'report/verified.json'))
        self.assertTrue(data['statements_unchanged'])
        self.assertEqual(data['revision_responses'][0]['decision'], 'retained')
        self.assertNotIn('changes', data)
        copy = publication.export(Path(new.root), Path(self.d, 'out'), evidence=True)
        self.assertNotIn('Explain the bound', (copy / 'evidence/verification.json').read_text())
        resumed = self.resume_episode(new, 'again', {'formalizer': finish})
        self.assertEqual(resumed.run()['audits'], 0)
        self.assertEqual(read_json(Path(resumed.root, 'report/verified.json'))['revision_responses'],
                         data['revision_responses'])

    def test_interrupted_revision_keeps_request_and_baseline(self):
        def pause(s):
            revised._on_signal(signal.SIGINT, None)
            s.sleep(1)

        original, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(original.run()['terminal'], 'delivered')
        revised = self.resume_episode(original, 'revision', {'formalizer': pause})
        revised.revise_feedback = ['Explain the bound']
        self.assertEqual(revised.run()['terminal'], 'interrupted')
        saved = read_json(Path(revised.root, 'resume.json'))
        self.assertIsNone(saved['approved'])
        self.assertTrue(saved['initial_hash'])
        resumed = self.resume_episode(revised, 'again', {'formalizer': finish, 'auditor': answer_revision})
        result = resumed.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result['revision'], saved['revision'])
        self.assertEqual(result['workflow']['initial_hash'], saved['initial_hash'])
        self.assertIn('Explain the bound', resumed.sessions[1].spec.prompt)

    def test_revision_open_question_prevents_delivery(self):
        original, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(original.run()['terminal'], 'delivered')
        new = self.resume_episode(original, 'again', {'formalizer': finish,
                                                       'auditor': lambda s: answer_revision(s, 'open')})
        new.limits.max_audits = 1
        new.revise_feedback = ['Check the bound']
        result = new.run()
        self.assertEqual(result['terminal'], 'needs_review')
        self.assertIsNone(result['workflow']['approved_audit'])
        self.assertIn('Unresolved revision questions', Path(new.root, 'REPORT.html').read_text())

    def test_proof_guidance_keeps_approval(self):
        parent, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(parent.run()['terminal'], 'delivered')
        new = self.resume_episode(parent, 'proof', {'formalizer': finish})
        new.proof_guidance = ['Use the coupling argument']
        result = new.run()
        self.assertEqual((result['terminal'], result['audits']), ('delivered', 0))
        self.assertIn('Use the coupling argument', new.sessions[0].spec.prompt)
        self.assertNotIn('revision', result)

    def test_resume_preserves_the_first_approval_after_revisions(self):
        def pause(s):
            for value in ('first', 'second'):
                s.write('Formal/Main.lean', value)
                s.wf('audit')
                wait_for(s, ['audit_result'])
            ep._on_signal(signal.SIGINT, None)
            s.sleep(1)

        ep, _ = self.episode(0, {'formalizer': pause, 'auditor': report})
        self.assertEqual(ep.run()['terminal'], 'interrupted')
        initial = Path(ep.root, 'report/initial.json')
        first = read_json(initial)['reader']
        self.assertEqual(first['auditor'], 'auditor-1')
        resumed = self.resume_episode(ep, 'again', {'formalizer': finish})
        result = resumed.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result['workflow']['initial_hash'], sha256_file(initial))
        final = read_json(Path(resumed.root, 'report/verified.json'))
        self.assertEqual(final['initial'], first)
        self.assertEqual(final['auditor'], 'auditor-2')

    def test_repeated_interruption_before_approval(self):
        def pause(s):
            s.write('Formal/Main.lean', 'checked')
            s.wf('check', '--stage', 'statements')
            wait_for(s, ['check_result'])
            first._on_signal(signal.SIGTERM, None)
            s.sleep(2)

        def again(s):
            second._on_signal(signal.SIGTERM, None)
            s.sleep(2)

        first, _ = self.episode(0, {'formalizer': pause})
        self.assertEqual(first.run()['terminal'], 'interrupted')
        second = self.resume_episode(first, 'second', {'formalizer': again})
        self.assertEqual(second.run()['terminal'], 'interrupted')
        third = self.resume_episode(second, 'third', {'formalizer': finish, 'auditor': report})
        self.assertEqual(third.run()['terminal'], 'delivered')
        self.assertEqual(Path(third.root, 'stable/Formal/Main.lean').read_text(), 'checked')

    def test_resume_requires_new_review_after_fingerprint_upgrade(self):
        first, _ = self.episode(0, {'formalizer': finish, 'auditor': report})
        self.assertEqual(first.run()['terminal'], 'delivered')
        state = read_json(Path(first.root, 'resume.json'))
        path = Path(first.root, 'audits', state['approved'] + '.json')
        approval = read_json(path)
        approval['fingerprint'] = '0' * 64
        atomic_json(path, approval)
        state['approved_hash'] = sha256_file(path)
        atomic_json(Path(first.root, 'resume.json'), state)
        second = self.resume_episode(first, 'again', {'formalizer': finish, 'auditor': report})
        result = second.run()
        self.assertEqual((result['terminal'], result['audits']), ('delivered', 1))

    def test_interrupted_resume_keeps_the_original_sources(self):
        def start(s):
            s.write('Formal/Main.lean', 'checked')
            finish(s)

        first, _ = self.episode(0, {'formalizer': start, 'auditor': report})
        self.assertEqual(first.run()['terminal'], 'delivered')
        second = self.resume_episode(first, 'second', {})

        def stop(*args):
            second._on_signal(signal.SIGTERM, None)
            return {'passed': False, 'problems': ['check cancelled']}

        with patch.object(second, 'check_candidate', side_effect=stop):
            self.assertEqual(second.run()['terminal'], 'interrupted')
        third = self.resume_episode(second, 'third', {'formalizer': finish, 'auditor': report})
        self.assertEqual(third.run()['terminal'], 'delivered')
        self.assertEqual(Path(third.root, 'stable/Formal/Main.lean').read_text(), 'checked')

    def test_local_build_saves_checked_progress_only(self):
        def wait_checks(s, count):
            for _ in range(250):
                if sum(e['event'] == 'progress_check' for e in self.events()) >= count:
                    return
                s.sleep(.02)
            self.fail('background check did not complete')

        def pause(s):
            s.write('Formal/Main.lean', 'approved')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.write('Formal/Progress.lean', 'proof')
            self.assertEqual(s.wf('build', 'Formal.Progress').returncode, 0)
            wait_checks(s, 1)
            s.write('Formal/Main.lean', 'changed statement')
            for _ in range(2):
                self.assertEqual(s.wf('lean', 'Formal/Main.lean').returncode, 0)
            self.assertEqual(len([e for e in self.events() if e['event'] == 'progress_check']), 1)
            ep.next_checkpoint = 0
            wait_checks(s, 2)
            ep._on_signal(signal.SIGINT, None)
            s.sleep(2)

        lake = Path(self.d, 'lake')
        lake.write_text('#!/bin/sh\nexit 0\n')
        lake.chmod(0o755)
        ep, _ = self.episode(0, {'formalizer': pause, 'auditor': report}, max_formalizer_sessions=1)
        with patch.dict(os.environ, PATH=self.d + os.pathsep + os.environ['PATH']):
            self.assertEqual(ep.run()['terminal'], 'interrupted', [s.result() for s in ep.sessions])
        self.assertEqual([e['saved'] for e in self.events() if e['event'] == 'progress_check'], [True, False])
        second = self.resume_episode(ep, 'again', {'formalizer': finish})
        self.assertEqual(second.run()['terminal'], 'delivered')
        self.assertEqual(Path(second.root, 'stable/Formal/Main.lean').read_text(), 'approved')
        self.assertEqual(Path(second.root, 'stable/Formal/Progress.lean').read_text(), 'proof')

    def test_resume_preserves_search_choices_and_allows_overrides(self):
        root = Path(self.d)
        atomic_json(root / 'resume.json', dict(libraries={'statlean': None}, source_hash=snapshot.source_hash(self.task),
                    options=dict(backend='claude', workers=0, loogle=False, leanexplore=False, accept=True,
                                 memory='auto', scheduling={'cpu_percent': 45, 'memory_percent': 40})))
        Path(self.task).rename(root / 'input')
        with patch.object(cli, 'run_one', return_value=0) as run:
            self.assertEqual(cli.main(['resume', str(root), '--workers', '1', '--wall-s', '3600']), 0)
        cfg, request = run.call_args.args
        self.assertEqual((cfg['workers'], cfg['backend'], cfg['limits']['wall_s']), (1, 'claude', 3600))
        self.assertFalse(cfg['search']['loogle'] or cfg['search']['leanexplore'])
        self.assertEqual((cfg['cpu'], cfg['memory']), ('45%', '40%'))
        self.assertTrue(request.accept)
        self.assertIsNone(cfg['statlean'])

    def test_resume_inherits_session_settings_and_resets_wall_time(self):
        root = Path(self.d)
        cfg = cli.config.resolve({'backend': 'codex', 'model': 'example', 'wait_timeout': 11,
                                  'limits': {'wall_s': 123, 'worker_attempts': 4},
                                  'memory': '32GiB', 'cpu': '50%', 'scheduling': {'worker_mib': 5120},
                                  'search': {'leanexplore': False}})
        options = cli.config.resume_settings(cfg)
        self.assertNotIn('wall_s', options['limits'])
        self.assertNotIn('runs_root', options)
        atomic_json(root / 'resume.json', dict(libraries={'statlean': None}, source_hash=snapshot.source_hash(self.task),
                                               options=options))
        Path(self.task).rename(root / 'input')
        with patch.object(cli, 'run_one', return_value=0) as run:
            self.assertEqual(cli.main(['resume', str(root), '--backend', 'claude']), 0)
        restored, _ = run.call_args.args
        self.assertEqual(restored['scheduling'], cfg['scheduling'])
        self.assertEqual((restored['memory'], restored['cpu']), ('32GiB', '50%'))
        self.assertEqual(restored['search'], cfg['search'])
        self.assertEqual(restored['limits']['worker_attempts'], 4)
        self.assertIsNone(restored['limits']['wall_s'])
        self.assertEqual(restored['wait_timeout'], 11)
        self.assertEqual((restored['backend'], restored['model']), ('claude', ''))

    def test_revise_cli_collects_questions_and_pins_the_source(self):
        root = Path(self.d)
        atomic_json(root / 'resume.json', dict(libraries={'statlean': None},
                                                source_hash=snapshot.source_hash(self.task)))
        Path(self.task).rename(root / 'input')
        args = ['revise', str(root), '--feedback', 'Check the domain', '--feedback', 'Inspect the quantifiers']
        with patch.object(cli, 'run_one', return_value=0) as run:
            self.assertEqual(cli.main(args), 0)
            cfg, request = run.call_args.args
            self.assertEqual(request.feedback, ['Check the domain', 'Inspect the quantifiers'])
            self.assertIsNone(cfg['statlean'])
            with patch('sys.stderr'):
                for options in (args[:2], args[:2] + ['--feedback', '  ']):
                    with self.assertRaises(SystemExit):
                        cli.main(options)
                (root / 'input/PROBLEM.md').write_text('different source')
                with self.assertRaises(SystemExit):
                    cli.main(args)
            run.assert_called_once()

    def test_tex_input(self):
        path = Path(self.d, 'paper.tex')
        path.write_text('\\input{defs}\n% \\input{ignored}\n\\include{lemma.tex}')
        Path(self.d, 'defs.tex').write_text('Definitions.')
        Path(self.d, 'lemma.tex').write_text('Lemma.')
        task = Path(snapshot.prepare_task(Path(self.d, 'input'), path, ['Lemma']))
        self.assertIn('Definitions.', (task / 'source/book.txt').read_text())
        self.assertEqual((task / 'source/tex/lemma.tex').read_text(), 'Lemma.')
        path.write_text('\\input{paper}')
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            snapshot.prepare_task(Path(self.d, 'bad'), path, ['Lemma'])
        path.write_text('\\input{missing}')
        with self.assertRaisesRegex(ValueError, 'Missing'):
            snapshot.prepare_task(Path(self.d, 'missing'), path, ['Lemma'])

    def test_tex_and_rendered_pdf_keep_separate_source_evidence(self):
        root = Path(self.d)
        tex, pdf = root / 'main.tex', root / 'printed.pdf'
        (root / 'chapters').mkdir()
        (root / 'chapters/body.tex').write_text(r'\label{bound}\rate')
        tex.write_text(r'\newcommand{\rate}{\sqrt{n}}\input{chapters/body}')
        pdf.write_bytes(b'%PDF-1.7\n% Different revision')
        task = Path(snapshot.prepare_task(root / 'pair', tex, ['Bound'], pdf=pdf))
        self.assertEqual((task / 'source/book.txt').read_text(), r'\newcommand{\rate}{\sqrt{n}}\label{bound}\rate')
        self.assertEqual((task / 'source/book.pdf').read_bytes(), pdf.read_bytes())
        self.assertIn('follow the TeX', (task / 'PROBLEM.md').read_text())
        initial = snapshot.source_hash(task)
        (task / 'source/book.pdf').write_bytes(b'%PDF-1.7\n% New printing')
        self.assertNotEqual(snapshot.source_hash(task), initial)
        with self.assertRaisesRegex(ValueError, '--source FILE.tex'):
            snapshot.prepare_task(root / 'bad', pdf, ['Bound'], pdf=pdf)
        with patch.object(cli, 'dry_run', return_value=0) as dry:
            self.assertEqual(cli.main(['dry-run', '--source', str(tex), '--pdf', str(pdf), '--target', 'Bound']), 0)
            dry.assert_called_once()
