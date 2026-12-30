"""Regression checks for review sessions and per-binder evidence."""
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from fakes import Base, SurfaceVerifier, report, wait_for  # noqa: E402
from workflow.common import WORKFLOW_DETAILS, read_json  # noqa: E402
from workflow.coordination import contracts  # noqa: E402
from workflow.review import trusted  # noqa: E402
from workflow.sessions.base import SessionResult  # noqa: E402

ROW = {'declaration': 'Formal.main', 'binder': 1, 'decision': 'retain',
       'reason': 'The theorem explicitly includes this condition.', 'source': 'Proposition 1, p. 2'}


class Coverage(unittest.TestCase):
    def test_audit_without_revision_questions(self):
        report = dict(verdict='PASS', reviewed_targets=[], items=[], findings=[])
        self.assertEqual(contracts.assess_audit(report, [], [])['verdict'], 'PASS')
        report['revision_responses'] = [
            dict(id='T1', decision='retained', reason='The statement matches the source.')]
        with self.assertRaisesRegex(contracts.Rejected, 'unknown or duplicate revision response'):
            contracts.assess_audit(report, [], [])

    def test_revision_coverage(self):
        def assess(rows):
            return contracts.assess_audit(dict(verdict='PASS', reviewed_targets=[], items=[], findings=[],
                                               revision_responses=rows), [], [], revisions=['R1', 'R2'])

        first = dict(id='R1', decision='corrected', reason='The strict inequality is restored.')
        second = dict(id='R2', decision='retained', reason='Lemma 1 quantifies over natural numbers.')
        self.assertEqual(assess([second, first])['verdict'], 'PASS')
        for rows in ([first], [first, dict(second, decision='open')]):
            result = assess(rows)
            self.assertEqual(result['verdict'], 'INCOMPLETE')
            self.assertEqual(result['unresolved_revisions'], ['R2'])
        for bad in (first, dict(second, decision='ok'), dict(second, id='R3'), dict(second, reason='  ')):
            with self.assertRaises(contracts.Rejected):
                assess([first, bad])

    def test_reserved_round_needs_documented_progress(self):
        earlier = dict(stage='statements', valid=True, verdict='FAIL', missing_items=[], missing_targets=[],
                       open_items=[], reviewed_targets=['A', 'B', 'C'], findings=[{'targets': ['A', 'B']}],
                       fingerprint='before')
        later = dict(earlier, fingerprint='after', findings=[{'targets': ['B']}])
        self.assertTrue(contracts.narrowing_review(earlier, later))
        for change in (dict(fingerprint='before'), dict(valid=False), dict(missing_items=['name']),
                       dict(open_items=['name']), dict(verdict='INCOMPLETE'), dict(findings=[{}]),
                       dict(findings=[{'targets': ['C']}]), dict(findings=earlier['findings'])):
            with self.subTest(change=change):
                self.assertFalse(contracts.narrowing_review(earlier, dict(later, **change)))

    def test_hypothesis_review_covers_exactly_the_targets_sharing_a_declaration(self):
        main, other = 'Formal.main', 'Formal.other'
        check = {'facts': {main: {'binders': [{'is_prop': True}]}},
                 'mapping': {'T1': [other], 'T2': [main, other], 'T3': [main]},
                 'surface': {'items': [{'name': main}, {'name': other}]}}
        self.assertEqual(contracts.audit_scope(check), (['T1', 'T2', 'T3'], [main, other]))
        flagged = {(main, 1): 'retain'}
        targets, items = contracts.audit_scope(check, flagged=flagged)
        self.assertEqual((targets, items), (['T2', 'T3'], []))
        review = dict(verdict='PASS', findings=[], reviewed_targets=targets, items=items, reviewed_hypotheses=[ROW])
        self.assertEqual(contracts.check_coverage(check, review, alarm=True), set(flagged))
        for ids in (['T2'], ['T1', 'T2', 'T3']):
            with self.assertRaises(contracts.Rejected):
                contracts.check_coverage(check, dict(review, reviewed_targets=ids), alarm=True)

    def test_saved_approval_must_cover_current_targets_and_private_definitions(self):
        main = 'Formal.main'
        helper = '_private.Formal.Basic.0.helper'
        check = {'facts': {main: {'binders': [{'is_prop': True}]}}, 'mapping': {'T1': [main], 'T2': [main]},
                 'surface': {'items': [{'name': main}, {'name': helper}]}}
        items = [dict(name=n, verdict='ok', classification='Source', book_ref='p. 2', book_text='Claim.')
                 for n in (main, helper)]
        review = dict(verdict='PASS', findings=[], reviewed_targets=['T1', 'T2'], items=items)
        self.assertEqual(contracts.check_coverage(check, review), set())
        for bad in [dict(review, reviewed_targets=['T1']), dict(review, items=items[:1]),
                    dict(review, items=[items[0], dict(items[1], verdict='open')])]:
            with self.assertRaises(contracts.Rejected):
                contracts.check_coverage(check, bad)
        alarm = dict(review, items=[], reviewed_hypotheses=[ROW])
        self.assertEqual(contracts.check_coverage(check, alarm, alarm=True), {(main, 1)})
        with self.assertRaises(contracts.Rejected):
            contracts.check_coverage(check, dict(alarm, reviewed_targets=['T2']), alarm=True)

    def test_internal_declarations_are_checked_even_when_hidden(self):
        entry = dict(name='Formal.hidden', kind='def', internal=True, uses_sorry=True, instance=False,
                     type_hash='type', value_hash='body')
        surface = trusted.summarize({'entries': [entry]}, '.')
        self.assertEqual(trusted.audit_items(surface), [])
        self.assertIn('Formal.hidden uses sorry', str(trusted.problems(surface, 'statements')))

    def test_exact_coverage_even_when_binder_names_repeat(self):
        binder = {'is_prop': True, 'name': 'h', 'effectively_used': False}
        facts = {'Formal.main': {'kind': 'theorem', 'binders': [binder, binder]}}
        required = dict.fromkeys(trusted.unused_hypotheses({'decls': list(facts), 'facts': facts}), 'retain')
        self.assertEqual(len(required), 2)

        def assess(rows):
            raw = dict(verdict='PASS', reviewed_targets=['T1'], findings=[], items=[], reviewed_hypotheses=rows)
            return contracts.assess_audit(contracts.validate_audit_report(raw), ['T1'], [], hypotheses=required)

        self.assertEqual(assess([ROW])['verdict'], 'INCOMPLETE')
        second = dict(ROW, binder=2)
        self.assertEqual(assess([second, ROW])['verdict'], 'PASS')
        for change in ({'binder': True}, {'binder': 1}, {'binder': 3}, {'declaration': 'Other'},
                       {'reason': ' '}, {'source': None}, {'decision': 'resolved'}, {'decision': 'reject'}):
            with self.assertRaises(contracts.Rejected, msg=str(change)):
                assess([ROW, {**second, **change}])


def finish(s):
    s.wf('finish')
    wait_for(s, ['finish_result'])


def audit_first(s):
    s.wf('audit')
    wait_for(s, ['audit_result'])
    finish(s)


def failed(s):
    report(s)
    return SessionResult('failed', 'runtime failure')


class AuditGates(Base):
    def test_reduced_scope_earns_one_full_correction_round(self):
        targets = ['T1', 'T2']
        Path(self.task, 'targets.json').write_text(json.dumps({'id': 'FX', 'targets': [{'id': t} for t in targets]}))

        def author(s):
            mapping = {t: ['Formal.main'] for t in targets}
            record = read_json(Path(s.workspace, 'blueprint/fidelity.json'))['T1']
            s.write('Task/mapping.json', json.dumps(mapping))
            s.write('blueprint/fidelity.json', json.dumps({t: record for t in targets}))
            for i in range(4):
                s.write('Formal/Main.lean', str(i))
                s.wf('audit')
                wait_for(s, ['audit_result'])
                self.assertEqual(Path(ep.root, 'REPORT.html').exists(), i == 3)
            finish(s)

        def review(s):
            n = int(s.name.split('-')[-1])
            issues = [{'targets': targets if n < 3 else ['T2'], 'class': 'delivery', 'claim': 'Missing clause'}]
            report(s, 'FAIL' if n < 4 else 'PASS', issues if n < 4 else [])
            path = Path(s.workspace, '.audit/report.json')
            path.write_text(json.dumps(dict(read_json(path), reviewed_targets=targets)))

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': review})
        result = ep.run()
        self.assertEqual(result['audit_verdicts'], ['FAIL', 'FAIL', 'FAIL', 'PASS'])
        self.assertEqual(result['terminal'], 'delivered')
        initial = read_json(Path(ep.root, 'report/initial.json'))['reader']
        self.assertEqual(initial['auditor'], 'auditor-4')
        self.assertNotIn('findings', initial)
        self.assertTrue(read_json(Path(ep.root, 'report/verified.json'))['statements_unchanged'])

    def test_failed_session_cannot_approve_direct_finish(self):
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': failed}, max_audits=1)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audit_verdicts']), ('needs_review', ['INCOMPLETE']))
        self.assertIsNone(ep.frozen)

    def test_failed_session_retries_once_on_same_statements(self):
        ep, backend = self.episode(0, {'formalizer': audit_first, 'auditor-1': failed, 'auditor-2': report})
        result = ep.run()
        for session in backend.sessions:
            if session.spec.role == 'auditor':
                self.assertIn('Assigned targets `["T1"]`', session.spec.prompt)
        self.assertEqual((result['terminal'], result['audit_verdicts']), ('delivered', ['INCOMPLETE', 'PASS']))
        self.assertEqual(result[WORKFLOW_DETAILS]['approved_audit'], 'auditor-2')
        self.assertEqual(result[WORKFLOW_DETAILS]['statement_rounds'], 1)

    def test_empty_alarm_pass_cannot_deliver(self):
        ep, _ = self.episode(0, {'formalizer': audit_first, 'auditor-1': report,
                                  'auditor-2': lambda s: report(s, items=())},
                             verifier=SurfaceVerifier(unused=True), max_audits=2)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audit_verdicts']), ('needs_review', ['PASS', 'INCOMPLETE']))
        html = Path(ep.root, 'REPORT.html').read_text()
        data = json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0])
        self.assertEqual(data['checks']['audit_stage'], 'alarm')
        self.assertEqual(data['verdict'], 'INCOMPLETE')
        self.assertTrue(all(item['review']['verdict'] == 'ok' for item in data['items']))

    def test_fixed_proof_still_needs_resolution_of_previous_alarm(self):
        verifier = SurfaceVerifier(unused=True)

        def author(s):
            audit_first(s)
            verifier.unused = False
            finish(s)

        def resolved(s):
            report(s, items=())
            path = Path(s.workspace, '.audit/report.json')
            row = dict(ROW, decision='resolved', reason='The corrected proof uses h in its final step.')
            path.write_text(json.dumps({**read_json(path), 'reviewed_hypotheses': [row]}))

        ep, _ = self.episode(0, {'formalizer': author, 'auditor-1': report,
                                  'auditor-2': lambda s: report(s, 'INCOMPLETE', items=()),
                                  'auditor-3': resolved}, verifier=verifier)
        result = ep.run()
        self.assertEqual(result['audit_verdicts'], ['PASS', 'INCOMPLETE', 'PASS'])
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result[WORKFLOW_DETAILS]['alarm_rounds'], 2)

    def test_direct_finish_needs_evidence_and_exports_it(self):
        def corrected(s):
            report(s)
            path = Path(s.workspace, '.audit/report.json')
            path.write_text(json.dumps({**read_json(path), 'reviewed_hypotheses': [ROW]}))

        ep, _ = self.episode(0, {'formalizer': finish, 'auditor-1': report, 'auditor-2': corrected},
                             verifier=SurfaceVerifier(unused=True))
        result = ep.run()
        self.assertEqual((result['terminal'], result['audit_verdicts']), ('delivered', ['INCOMPLETE', 'PASS']))
        view = read_json(Path(ep.root, 'report/verified.json'))
        self.assertEqual(view['checks']['unused_review']['reviewed_hypotheses'], [ROW])
        self.assertIn(ROW['source'], Path(ep.root, 'REPORT.html').read_text())
        md = trusted.render_report(view, view['status'], view['notes'])
        self.assertEqual(md.count(ROW['reason']), 1)
        self.assertFalse(any(ROW['reason'] in note for note in view['notes']))
