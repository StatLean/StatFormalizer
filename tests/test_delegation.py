"""Delegate proof modules and retry blocked proofs through the real session mailbox."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow.coordination import contracts, scheduler
from fakes import Base, SurfaceVerifier, report, wait_for
from test_episode_fake import finish, module, until


class Requests(unittest.TestCase):
    def test_reject_invalid_requests(self):
        msg = dict(kind='submit', file='Formal/Bounds.lean', decls=['Formal.lower'])
        for fields in [dict(file='../A.lean'), dict(file='Formal/../B.lean'), dict(file='Formal.lean'),
                       dict(decls=[]), dict(decls=['a', 'a']), dict(decls=['a\nb']), dict(deps=['B'])]:
            with self.subTest(fields=fields), self.assertRaises(contracts.Rejected):
                contracts.validate_outgoing({**msg, **fields}, ['submit'])
        with self.assertRaises(contracts.Rejected):
            contracts.validate_outgoing(dict(kind='retry', id='A', note=' '), ['retry'])
        with self.assertRaises(contracts.Rejected):
            contracts.validate_outgoing(msg, ['finish'])

    def test_nested_tasks_own_their_whole_subtree(self):
        queue = scheduler.Scheduler(2)
        a = queue.submit('A', 'Formal/A.lean', ['a'], [], '')
        b = queue.submit('B', 'Formal/A/B.lean', ['b'], [], '')
        files = [a.file, b.file, 'Formal/A/B/C.lean', 'Formal/A/D.lean']
        self.assertEqual(queue.task_files(a, files), [a.file, 'Formal/A/D.lean'])
        self.assertEqual(queue.task_files(b, files), [b.file, 'Formal/A/B/C.lean'])


class Delegation(Base):
    def test_refuted_claim_is_excluded_from_work_and_reported_on_integration(self):
        class Checked(SurfaceVerifier):
            def build_tree(self, *args, **kwargs):
                result = super().build_tree(*args, **kwargs)
                result['surface']['decls'] = self.decls
                result['per']['Formal/Bounds.lean']['refuted_paths'] = [['lower', 'mid', 'bad']]
                return result

        def action(s):
            s.write('Formal/Bounds.lean', 'stub')
            s.wf('submit', 'Formal/Bounds.lean', 'bad')
            until(s, 'task_update', 'Verified counterexamples')
            s.wf('submit', 'Formal/Bounds.lean', 'lower')
            until(s, 'task_update', 'lower → mid → bad')
            self.assertEqual(Path(s.workspace, 'Formal/Bounds.lean').read_text(), 'stub')
            s.write('Formal/Bounds.lean', 'proved')

        def worker(s):
            card = Path(s.workspace, '.wf/task.md').read_text()
            self.assertIn('Do not use these claims: bad', card)
            self.assertIn(card, s.spec.prompt)
            s.write('Formal/Bounds.lean', 'proved via bad')
            s.wf('report', '--status', 'done')

        self.run_workflow(action, worker, Checked(decls=[
            dict(name='bad', module='Formal.Bounds', kind='theorem', sorry=True,
                 refuted_by='bad_counterexample')]))

    def run_workflow(self, action, worker, verifier=None):
        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            action(s)
            finish(s)

        ep, _ = self.episode(2, {'formalizer': formalizer, 'worker': worker, 'auditor': report},
                             verifier=verifier or SurfaceVerifier(), max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in ep.sessions])
        return result

    def test_new_module_and_fresh_worker_with_history(self):
        def action(s):
            s.write('Formal/Bounds.lean', 'stub')
            s.wf('submit', 'Formal/Bounds.lean', 'Formal.lower', '--note', 'initial idea')
            until(s, 'task_update', 'is back with you')
            s.wf('retry', 'Bounds', '--note', 'second route')
            until(s, 'task_update', 'verified and integrated')
            assert Path(s.workspace, 'Formal/Bounds.lean').read_text() == 'proved'
            brief = json.JSONDecoder().raw_decode(s.wf('status').stdout)[0]
            self.assertEqual(brief['verified_tasks'], 1)
            self.assertEqual(brief['tasks'], [])
            self.assertTrue(brief['inspection']['stale'])
            self.assertNotEqual(brief['checkpoint'], brief['inspection']['checkpoint'])

        def worker(s):
            if s.name.endswith('-1'):
                assert 'initial idea' in s.spec.prompt
                s.write('Formal/Bounds.lean', 'partial')
                s.wf('report', '--status', 'blocked', '--note', 'failed step')
            else:
                prior = Path(s.workspace, '.wf/attempts/1')
                assert json.loads((prior / 'report.json').read_text())['notes'] == 'failed step'
                assert (prior / 'Formal/Bounds.lean').read_text() == 'partial'
                assert Path(s.workspace, 'Formal/Bounds.lean').read_text() == 'stub'
                assert 'second route' in s.spec.prompt
                s.write('Formal/Bounds.lean', 'proved')
                s.wf('report', '--status', 'done')
        result = self.run_workflow(action, worker)
        self.assertEqual(result['tasks'][0]['attempts'], 2)
        self.assertEqual(result['audit_verdicts'], ['PASS'])

    def test_long_worker_note_preserves_the_handoff_and_evidence(self):
        note = 'Missing positivity. ' + 'details ' * 800

        def action(s):
            s.write('Formal/Bounds.lean', 'stub')
            s.wf('submit', 'Formal/Bounds.lean', 'Formal.lower')
            msg = until(s, 'task_update', 'is back with you')['text']
            self.assertLess(len(msg), 1800)
            self.assertIn('Missing positivity.', msg)
            path = '.wf/inbox/files/Bounds-attempt-1/report.json'
            self.assertIn(path, msg)
            self.assertEqual(json.loads(Path(s.workspace, path).read_text())['notes'], note)
            brief = json.JSONDecoder().raw_decode(s.wf('status').stdout)[0]
            self.assertEqual(brief['tasks'][0]['state'], 'blocked')
            self.assertNotIn('note', brief['tasks'][0])
            detail = json.JSONDecoder().raw_decode(s.wf('status', '--details').stdout)[0]
            self.assertEqual(detail['tasks'][0]['decls'], ['Formal.lower'])
            s.write('Formal/Bounds.lean', 'proved')

        def worker(s):
            self.assertNotIn('inspection', s.wf('status', '--details').stdout)
            s.wf('report', '--status', 'blocked', '--note', note)

        self.run_workflow(action, worker)

    def test_retry_limit_and_cumulative_history(self):
        def action(s):
            s.write('Formal/H.lean', 'stub')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            for i in range(1, 4):
                until(s, 'task_update', f'blocked (attempt {i})')
                s.wf('retry', 'H', '--note', f'route {i+1}')
            until(s, 'task_update', 'limit of 3 attempts')
            s.write('Formal/H.lean', 'proved')

        def worker(s):
            number = int(s.name.split('-')[-1])
            for i in range(1, number):
                record = Path(s.workspace, f'.wf/attempts/{i}/report.json')
                assert json.loads(record.read_text())['notes'] == f'route {i} failed'
            s.wf('report', '--status', 'blocked', '--note', f'route {number} failed')
        result = self.run_workflow(action, worker)
        self.assertEqual(result['by_role']['worker']['sessions'], 3)

    def test_retry_keeps_signature_even_after_rejected_retry(self):
        class Checked(SurfaceVerifier):
            def signatures(self, live, file, decls, overlay=None):
                sig = super().signatures(live, file, decls, overlay)
                if Path(live, file).read_text() == 'different':
                    sig['facts'][decls[0]]['type_hash'] = 'U'
                return sig

        def action(s):
            s.write('Formal/H.lean', 'stub')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            until(s, 'task_update', 'is back with you')
            s.write('Formal/H.lean', 'different')
            s.wf('retry', 'H', '--note', 'changed claim')
            until(s, 'task_update', 'changed an assigned statement')
            s.write('Formal/H.lean', 'stub')
            s.wf('retry', 'H', '--note', 'use the old claim')
            until(s, 'task_update', 'verified and integrated')

        def worker(s):
            if s.name.endswith('-1'):
                s.wf('report', '--status', 'blocked')
            else:
                s.write('Formal/H.lean', 'proved')
                s.wf('report', '--status', 'done')
        result = self.run_workflow(action, worker, Checked())
        self.assertEqual(result['tasks'][0]['attempts'], 2)

    def test_delegate_remaining_proofs_in_an_approved_module(self):
        file = 'Formal/Bounds.lean'
        Path(self.env, file).write_text('three open proofs')
        decls = [d['name'] for d in module('Bounds')]

        class Partial(SurfaceVerifier):
            def signatures(self, live, file, names, overlay=None):
                sig = super().signatures(live, file, names, overlay)
                if Path(live, file).read_text() == 'two open proofs':
                    sig['own_sorry'] = decls[1:]
                return sig

        def action(s):
            s.write(file, 'two open proofs')
            s.wf('submit', file, decls[1])
            until(s, 'task_update', 'list exactly the open declarations')
            s.wf('submit', file, *decls[1:])
            until(s, 'task_update', 'verified and integrated')
            self.assertEqual(Path(s.workspace, file).read_text(), 'proved')
            brief = json.JSONDecoder().raw_decode(s.wf('status').stdout)[0]
            self.assertEqual(brief['tasks'], [])
            self.assertEqual(brief['verified_tasks'], 1)
            detail = json.JSONDecoder().raw_decode(s.wf('status', '--details').stdout)[0]
            self.assertEqual([t['state'] for t in detail['tasks']], ['blocked', 'verified'])

        def worker(s):
            self.assertEqual(Path(s.workspace, file).read_text(), 'two open proofs')
            s.write(file, 'proved')
            s.wf('report', '--status', 'done')

        result = self.run_workflow(action, worker, Partial(decls=module('Bounds')))
        self.assertEqual(result['by_role']['worker']['sessions'], 1)
        self.assertEqual(result['tasks'][-1]['decls'], decls[1:])
        self.assertEqual(result['audit_verdicts'], ['PASS'])

    def test_partial_module_uses_updated_imports_and_ignores_unrelated_edits(self):
        file = 'Formal/Bounds.lean'
        Path(self.env, file).write_text('import Formal.Tools\nstub')
        Path(self.env, 'Formal/Tools.lean').write_text('initial tools')

        def action(s):
            s.write(file, 'import Formal.Tools\npartial')
            s.write('Formal/Tools.lean', 'updated tools')
            s.write('Formal/Main.lean', 'clash in an unrelated draft')
            s.write('Formal/Scratch.lean', 'clash in a new draft')
            s.wf('submit', file, 'Formal.Bounds.x0')
            self.assertIn('queued for', wait_for(s, ['task_update'])['text'])
            self.assertIn('integrated', wait_for(s, ['task_update'])['text'])
            self.assertIn('clash', Path(s.workspace, 'Formal/Main.lean').read_text())
            self.assertIn('clash', Path(s.workspace, 'Formal/Scratch.lean').read_text())
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Scratch.lean', 'fixed')

        def worker(s):
            self.assertEqual(Path(s.workspace, 'Formal/Tools.lean').read_text(), 'updated tools')
            self.assertEqual(Path(s.workspace, 'Formal/Main.lean').read_text(), 'initial')
            s.write(file, 'import Formal.Tools\nproved')
            s.wf('report', '--status', 'done')

        self.run_workflow(action, worker, SurfaceVerifier(decls=module('Bounds', 1)))

    def test_concurrent_submissions_keep_both_partial_modules(self):
        for name in ('A', 'B'):
            Path(self.env, f'Formal/{name}.lean').write_text('stub')

        def action(s):
            for name in ('A', 'B'):
                s.write(f'Formal/{name}.lean', 'partial')
                s.wf('submit', f'Formal/{name}.lean', f'Formal.{name}.x0')
            for _ in range(4):
                self.assertNotIn('rejected', wait_for(s, ['task_update'])['text'])
            for name in ('A', 'B'):
                self.assertEqual(Path(s.workspace, f'Formal/{name}.lean').read_text(), 'proved')

        def worker(s):
            file = f'Formal/{s.name.split("-")[1]}.lean'
            self.assertEqual(Path(s.workspace, file).read_text(), 'partial')
            s.write(file, 'proved')
            s.wf('report', '--status', 'done')

        self.run_workflow(action, worker, SurfaceVerifier(decls=module('A', 1) + module('B', 1)))

    def test_approval_and_module_ownership_required(self):
        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            until(s, 'task_update', 'after statement approval')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('submit', 'Formal/H.lean', 'Formal.main')
            until(s, 'task_update', 'belongs to Formal.Main')
            s.wf('retry', 'unknown', '--note', 'try again')
            until(s, 'task_update', 'failed Worker task')
            finish(s)
        ep, _ = self.episode(1, {'formalizer': formalizer, 'auditor': report}, max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertFalse(result['tasks'])

    def test_changed_approved_statement_stops_before_worker_launch(self):
        def action(s):
            s.write('Formal/Main.lean', 'changed statement')
            s.wf('submit', 'Formal/Main.lean', 'Formal.main')
            until(s, 'task_update', 'Revised statements need a change audit')
            last = json.JSONDecoder().raw_decode(s.wf('status').stdout)[0]['last_check']
            self.assertEqual(last['stage'], 'dispatch')
            self.assertFalse(last['passed'])
            s.write('Formal/Main.lean', 'initial')

        result = self.run_workflow(action, self.fail)
        self.assertEqual(result['tasks'][0]['attempts'], 0)
        self.assertEqual(result['tasks'][0]['state'], 'blocked')

    def test_original_assignment_retry_after_verification_failure(self):
        def main(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/A.lean', 'stub')
            s.wf('audit')
            until(s, 'task_update', 'verification failed')
            s.wf('retry', 'A', '--note', 'finish all declarations')
            until(s, 'task_update', 'verified and integrated')
            finish(s)

        def worker(s):
            if s.name.endswith('-2'):
                rec = json.loads(Path(s.workspace, '.wf/attempts/1/report.json').read_text())
                assert 'uses sorry' in rec['verification'][0]
                s.write('Formal/A.lean', 'proved')
            s.wf('report', '--status', 'done')

        verifier = SurfaceVerifier(decls=module('Main', 4) + module('A'))
        ep, _ = self.episode(1, {'formalizer': main, 'auditor': report, 'worker': worker},
                             verifier=verifier, max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result['tasks'][0]['attempts'], 2)

    def test_no_duplicate_or_overlapping_assignment(self):
        def action(s):
            s.write('Formal/H.lean', 'stub')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            until(s, 'task_update', 'queued for')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            until(s, 'task_update', 'Already assigned')
            s.wf('submit', 'Formal/H/Sub.lean', 'Formal.extra')
            until(s, 'task_update', 'overlaps active task')
            release.append(True)
            until(s, 'task_update', 'verified and integrated')

        def worker(s):
            for _ in range(100):
                if release:
                    break
                s.sleep(.05)
            s.write('Formal/H.lean', 'proved')
            s.wf('report', '--status', 'done')

        release = []
        result = self.run_workflow(action, worker)
        self.assertEqual(len(result['tasks']), 1)

    def test_disabled_workers_have_no_dispatch_commands(self):
        ep, _ = self.episode(0, {})
        for name in ('submit', 'retry', 'cancel'):
            self.assertNotIn(name, ep._formalizer_commands())
            self.assertNotIn('./wf ' + name, ep._formalizer_prompt())
        ep.pool.shutdown()
        ep.log.close()
