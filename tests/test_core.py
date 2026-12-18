import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from workflow.coordination import contracts, scheduler as sch  # noqa: E402
from workflow.sessions.events import EventLog  # noqa: E402
from fakes import read_events


class Contracts(unittest.TestCase):
    def ok(self, **m):
        return contracts.validate_outgoing(m, ('finish', 'audit', 'check', 'cancel'))

    def test_bad_task_id_rejected(self):
        self.assertEqual(self.ok(kind='cancel', id='OneSample_Block')['id'], 'OneSample_Block')
        for bad in ('../x', '1abc', 'a' * 41, 'a b', ''):
            with self.assertRaises(contracts.Rejected, msg=bad):
                self.ok(kind='cancel', id=bad)

    def test_unknown_fields_rejected(self):
        with self.assertRaises(contracts.Rejected):
            self.ok(kind='finish', note='n', extra=1)

    def test_only_checks_take_a_stage(self):
        self.assertEqual(self.ok(kind='audit'), {'kind': 'audit', 'note': ''})
        self.assertEqual(self.ok(kind='audit', note='change')['note'], 'change')
        for stage in ('statements', 'final'):
            with self.assertRaisesRegex(contracts.Rejected, 'stage'):
                self.ok(kind='audit', stage=stage)
            self.assertEqual(self.ok(kind='check', stage=stage)['stage'], stage)

    def test_command_outside_session_permissions(self):
        with self.assertRaises(contracts.Rejected):
            contracts.validate_outgoing({'kind': 'cancel', 'id': 'A'}, ('finish',))

    def test_semantic_claim_needs_evidence_for_failure(self):
        finding = {'class': 'semantic', 'claim': 'extra condition'}
        report = {'verdict': 'PASS', 'findings': [finding], 'items': [], 'reviewed_targets': ['T1']}
        for witness, expected in [('', 'INCOMPLETE'), ('extra binder h not present in Lemma 1', 'FAIL')]:
            finding['witness'] = witness
            result = contracts.assess_audit(contracts.validate_audit_report(report), ['T1'], [])
            self.assertEqual(result['verdict'], expected)


class Scheduling(unittest.TestCase):
    def test_dependency_release(self):
        s = sch.Scheduler(2)
        s.submit('A', 'Formal/A.lean', ['a'], [], 'c')
        s.submit('B', 'Formal/B.lean', ['b'], ['A'], 'c')
        self.assertEqual([t.id for t in s.next_to_start()], ['A'])
        s.mark_running('A', 'w')
        self.assertEqual(s.next_to_start(), [])
        s.mark_verifying('A')
        self.assertEqual(s.mark_verified('A'), ['B'])

    def test_blocked_dependency_never_releases(self):
        s = sch.Scheduler(2)
        s.submit('A', 'Formal/A.lean', ['a'], [], 'c')
        s.submit('B', 'Formal/B.lean', ['b'], ['A'], 'c')
        s.mark_running('A', 'w')
        s.mark_blocked('A', 'false lemma')
        self.assertEqual(s.next_to_start(), [])
        self.assertEqual(s.tasks['B'].state, sch.PENDING)

    def test_file_ownership(self):
        s = sch.Scheduler(2)
        s.submit('A', 'Formal/A.lean', ['a'], [], 'c')
        with self.assertRaises(sch.SchedulerError):
            s.submit('B', 'Formal/A.lean', ['b'], [], 'c')

    def test_slots(self):
        s = sch.Scheduler(1)
        s.submit('A', 'Formal/A.lean', ['a'], [], 'c')
        s.submit('B', 'Formal/B.lean', ['b'], [], 'c')
        self.assertEqual(len(s.next_to_start()), 1)
        self.assertEqual([t.id for t in s.next_to_start(exclude={'A'})], ['B'])
        s.mark_running('B', 'w')
        self.assertEqual(s.next_to_start(), [])

    def test_retry_after_block_keeps_attempts(self):
        s = sch.Scheduler(1)
        s.submit('A', 'Formal/A.lean', ['a'], [], 'c')
        s.mark_running('A', 'w')
        s.mark_blocked('A', 'x')
        t = s.submit('A', 'Formal/A.lean', ['a'], [], 'better card')
        self.assertEqual((t.attempts, t.state), (1, sch.READY))

    def test_unknown_dep(self):
        with self.assertRaises(sch.SchedulerError):
            sch.Scheduler(1).submit('A', 'Formal/A.lean', ['a'], ['Z'], 'c')


class Events(unittest.TestCase):
    def test_append_and_reopen(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x', 'events.jsonl')
            e = EventLog(p)
            e.emit('a', v=1)
            e.close()
            e2 = EventLog(p)
            r = e2.emit('b')
            e2.close()
            self.assertEqual(r['seq'], 2)
            self.assertEqual([x['event'] for x in read_events(p)], ['a', 'b'])
