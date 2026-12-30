"""Progress views and inbox summaries against real wf commands in simulated sessions."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from fakes import Base, BLOCK, report, wait_for
from test_episode_fake import finish
from workflow.coordination import feedback


def status(s, *args):
    result = s.wf('status', *args)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.JSONDecoder().raw_decode(result.stdout)[0]


class Progress(Base):
    def test_checked_progress_survives_failed_check_but_marks_edits(self):
        def formalizer(s):
            self.assertIsNone(status(s)['inspection'])
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            summary = status(s)
            self.assertEqual(summary['last_audit']['verdict'], 'PASS')
            self.assertEqual(summary['approved_by'], summary['last_audit']['auditor'])
            checked = summary['inspection']
            self.assertEqual(checked['checkpoint'], summary['checkpoint'])
            self.assertFalse(checked['stale'])
            self.assertEqual(checked['targets_with_clean_axioms'], 0)
            self.assertEqual(checked['open_declarations'], 1)
            self.assertNotIn('files', checked)
            self.assertNotIn('changed_files', checked)
            self.assertNotIn('inspection', s.wf('wait', '--timeout', '0').stdout)

            s.write('Task/mapping.json', '{"T1":[],"T1":["Formal.main"]}')
            self.assertEqual(status(s, '--details')['inspection']['changed_files'], ['Task/mapping.json'])
            s.write('Task/mapping.json', '{"T1":["Formal.main"]}')
            self.assertFalse(status(s)['inspection']['stale'])
            s.write('Formal/Main.lean', 'clash')
            self.assertTrue(status(s)['inspection']['stale'])
            s.wf('check', '--stage', 'statements')
            wait_for(s, ['check_result'])
            details = status(s, '--details')
            self.assertFalse(details['last_check']['passed'])
            self.assertEqual(details['checkpoint'], summary['checkpoint'])
            self.assertEqual(details['inspection']['open_declarations'], ['Formal.main'])
            self.assertEqual(details['inspection']['changed_files'], ['Formal/Main.lean'])
            self.assertTrue(details['inspection']['stale'])
            s.write('Formal/Main.lean', 'initial')
            s.wf('check', '--stage', 'final')
            wait_for(s, ['check_result'])
            self.assertEqual(status(s)['inspection']['targets_with_clean_axioms'], 1)
            s.write('DEVIATIONS.md', 'new explanation')
            s.write('Formal/New.lean', 'new')
            self.assertEqual(status(s, '--details')['inspection']['changed_files'], ['DEVIATIONS.md', 'Formal/New.lean'])
            finish(s)

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report}, max_formalizer_sessions=1)
        self.assertEqual(ep.run()['terminal'], 'delivered', [s.result() for s in ep.sessions])

    def test_preflight_failure_has_full_diagnostics(self):
        ep, _ = self.episode(0, {}, wall_s=None)
        self.addCleanup(ep.log.close)
        ep.live = self.env
        diagnostics = 'Task rejected. ' + 'Lean error ' * 500
        ep.deliver('task_update', diagnostics)
        inbox = Path(ep.live, '.wf/inbox')
        message = json.loads(next(inbox.glob('*.json')).read_text())
        self.assertLess(len(message['text']), 1500)
        self.assertEqual(json.loads(Path(ep.live, message['path']).read_text())['message'], diagnostics)

    def test_long_audit_keeps_action_and_full_attachment(self):
        finding = dict(BLOCK, witness='evidence ' * 1100, required_change='Restore the endpoint.')

        def auditor(s):
            if s.name.endswith('-1'):
                report(s, 'FAIL', [finding])
            else:
                report(s)

        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            msg = wait_for(s, ['audit_result'])
            self.assertLess(len(msg['text']), 2000)
            for part in ('FAIL', '[ADDRESS] F1', 'Restore the endpoint.', 'statement rounds left'):
                self.assertIn(part, msg['text'])
            self.assertEqual(json.loads(Path(s.workspace, msg['path']).read_text())['findings'][0], finding)
            s.write('Formal/Main.lean', 'fixed')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            finish(s)

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': auditor}, max_formalizer_sessions=1)
        self.assertEqual(ep.run()['terminal'], 'delivered', [s.result() for s in ep.sessions])

    def test_target_requires_evidence_for_every_mapped_declaration(self):
        task = {'targets': [{'id': 'T1'}]}
        fact = {'kind': 'theorem', 'axioms': []}
        check = {'texts': {}, 'mapping': {'T1': ['a', 'b']}, 'facts': {'a': fact}}
        for other, clean in [({}, False), (dict(fact, axioms=['sorryAx']), False), (fact, True)]:
            check['facts']['b'] = other
            checkpoint = SimpleNamespace(head='abc', files={})
            self.assertEqual(feedback.inspection(task, check, checkpoint)['targets'][0]['axioms_ok'], clean)


if __name__ == '__main__':
    unittest.main()
