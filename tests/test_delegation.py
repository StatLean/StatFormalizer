"""Delegate helper modules and retry blocked proofs through the real session mailbox."""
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

    def test_only_new_helpers_after_approval(self):
        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('submit', 'Formal/H.lean', 'Formal.h')
            until(s, 'task_update', 'after statement approval')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('submit', 'Formal/Main.lean', 'Formal.main')
            until(s, 'task_update', 'fresh names')
            s.wf('retry', 'unknown', '--note', 'try again')
            until(s, 'task_update', 'failed Worker task')
            finish(s)
        ep, _ = self.episode(1, {'formalizer': formalizer, 'auditor': report}, max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertFalse(result['tasks'])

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
