"""Source coverage against elaborated binders, and the host's audit decisions."""
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from workflow.common import WORKFLOW_DETAILS  # noqa: E402
from fakes import BLOCK, Base, SurfaceVerifier, report, source_record, wait_for  # noqa: E402
from workflow.coordination import contracts  # noqa: E402
from workflow.review import fidelity  # noqa: E402


def example_check():
    record = source_record()
    return {'surface': {'hash': 'abc', 'items': [{'name': 'Formal.main', 'role': 'main'}]},
            'facts': {'Formal.main': {'binders': [{'name': 'h', 'is_prop': True}]}},
            'mapping': {'T1': ['Formal.main']}, 'fidelity': record}


def problems(check):
    return fidelity.problems(check, [{'id': 'T1'}])


def example_json(path):
    text = (HERE.parent / path).read_text()
    return json.loads(re.search(r'```json\n(.*?)\n```', text, re.S).group(1))


class Coverage(unittest.TestCase):
    def test_quantified_variables_are_identified_by_position(self):
        check = example_check()
        entry = check['fidelity']['T1']
        entry['clauses'][0]['clause'] = r'There is a constant \(c_1\).'
        var = dict(name='c', type='ℝ', quantifier='∃', scope=[], offsets=[1])
        check['facts']['Formal.main']['variables'] = [var]
        check['stage'] = 'statements'
        self.assertTrue(problems(check))
        row = dict(decl='Formal.main', variable=1, symbol='c_1', classification='Source',
                   evidence='A real constant chosen before the sample size.')
        entry['variables'] = [row]
        self.assertEqual(problems(check), [])
        approved = fidelity.fingerprint(check)
        var['scope'] = [2]
        self.assertNotEqual(approved, fidelity.fingerprint(check))
        var['scope'] = []
        for invalid in ([], [row, row], [dict(row, symbol='constant')], [dict(row, variable=True)],
                        [dict(row, classification='Drift')]):
            entry['variables'] = invalid
            self.assertTrue(problems(check))

    def test_conclusion_excerpts_are_unique_and_disjoint(self):
        check = example_check()
        check['facts']['Formal.main']['conclusion'] = 'P a ∧\n  Q a'
        rows = check['fidelity']['T1']['clauses']
        rows[0]['lean'] = 'P  a'
        rows.append(dict(rows[0], clause='Second claim', lean='Q a'))
        self.assertEqual(problems(check), [])
        for invalid in ('a', 'P a', 'P a ∧ Q a', 'R a', '', None):
            rows[1]['lean'] = invalid
            self.assertTrue(problems(check), invalid)

    def test_links_follow_the_target_through_local_definitions(self):
        check = example_check()
        entry = check['fidelity']['T1']
        entry['lead'] = r'Assume \(x > 0\) and x is small.'
        a = dict(decl='Formal.main', phrase=r'\(x > 0\)', definition='Formal.Valid', lean='0 < x')
        b = dict(a, phrase='x is small', lean='x < 10')
        entry['links'] = [a, b]
        check['surface'].update(dependencies={'Formal.main': ['Formal.Setup'],
            'Formal.Setup': ['Formal.Valid'], 'Formal.Valid': ['Formal.Setup'], 'Formal.other': ['Formal.Other']})
        for name in ('Formal.Valid', 'Formal.Other'):
            check['surface']['items'].append(dict(name=name, role='definition',
                source='/-- Use bound x. -/\ndef Valid (x : ℕ) := 0 <\n  x ∧ x < 10'))
        self.assertEqual(problems(check), [])
        self.assertEqual(fidelity.definition_path(check['surface'], 'Formal.main', 'Formal.Valid'),
                         ['Formal.Setup', 'Formal.Valid'])
        before = fidelity.fingerprint(check)
        for change in (dict(phrase='missing'), dict(phrase='x > 0'), dict(lean='x'),
                       dict(lean='bound x'), dict(lean='0 ≤ x'), dict(definition='Formal.main'),
                       dict(definition='Formal.Other'), dict(definition='Missing'), dict(definition=[]),
                       dict(decl='Formal.other'), dict(evidence={}), dict(lean='0 < x ∧ x < 10')):
            entry['links'] = [dict(a, **change), b]
            self.assertTrue(problems(check), change)
        entry['links'] = [a, dict(b, phrase=a['phrase'])]
        self.assertEqual(problems(check), [])
        self.assertNotEqual(before, fidelity.fingerprint(check))

    def test_links_share_the_source_and_conclusion_with_existing_records(self):
        check = example_check()
        entry = check['fidelity']['T1']
        entry['clauses'][0].update(clause='Given a bound, P and Q hold.', lean='P x')
        check['facts']['Formal.main']['conclusion'] = 'P x ∧ Q x'
        entry['hypotheses'][0]['phrase'] = 'a bound'
        item = dict(decl='Formal.main', phrase='Q', lean='Q x')
        entry['links'] = [item]
        self.assertEqual(problems(check), [])
        for invalid in (None, [item, item], ['Q'], [dict(item, lean='P x')], [dict(item, phrase='bound')]):
            entry['links'] = invalid
            self.assertTrue(problems(check), invalid)

    def test_missing_proof_sketch_blocks_delivery_only(self):
        check = dict(example_check(), stage='statements', plan_problems=['missing proof sketch'])
        self.assertEqual(problems(check), [])
        check['stage'] = 'final'
        self.assertEqual(problems(check), ['missing proof sketch'])

    def test_examples_match_the_protocol(self):
        check = example_check()
        name = 'Formal.square_nonneg'
        check.update(fidelity=example_json('prompts/formalizer.md'), mapping={'T1': [name]},
                     facts={name: {'binders': [{'name': 'x'}]}})
        check['surface']['items'][0]['name'] = name
        self.assertEqual(problems(check), [])
        raw = example_json('prompts/audit_items.md')
        result = contracts.assess_audit(contracts.validate_audit_report(raw), ['T1'], [name])
        self.assertEqual(result['verdict'], 'PASS')

    def test_fingerprint_includes_mapping_and_ignores_json_layout(self):
        check = example_check()
        initial = fidelity.fingerprint(check)
        check['fidelity'] = json.loads(json.dumps(check['fidelity'], sort_keys=True, indent=4))
        self.assertEqual(initial, fidelity.fingerprint(check))
        check['mapping'] = {'T2': ['Formal.main']}
        self.assertNotEqual(initial, fidelity.fingerprint(check))

    def test_all_parameters_including_implicit_and_instance(self):
        check = example_check()
        check['facts']['Formal.main']['binders'] += [
            {'name': 'α', 'visibility': 'implicit'}, {'name': 'inst', 'visibility': 'instance_implicit'}]
        rows = check['fidelity']['T1']['hypotheses']
        self.assertEqual(len(problems(check)), 2)
        rows.extend(dict(rows[0], binder=n, classification='Encoding', evidence='Ambient space') for n in (2, 3))
        self.assertEqual(problems(check), [])
        rows[2]['binder'] = 1
        self.assertIn('repeats binder', str(problems(check)))
        self.assertIn('omits binder 3', str(problems(check)))

    def test_missing_or_unjustified_records(self):
        for section in ('clauses', 'hypotheses'):
            for change in ({'classification': 'Derived'}, {'classification': 'Drift'}, {'classification': None},
                           {'decl': 'Formal.other'}, {'evidence': ' '}, {'evidence': []}):
                check = example_check()
                check['fidelity']['T1'][section][0].update(change)
                self.assertTrue(problems(check), (section, change))
        for number in (0, 2, True, 'h', None):
            check = example_check()
            check['fidelity']['T1']['hypotheses'][0]['binder'] = number
            self.assertTrue(problems(check), number)
        for field, value in [('mapping', {'T1': ['Formal.main'], 'T2': ['Formal.main']}),
                             ('mapping', {'T1': ['Formal.main'] * 2}), ('fidelity', {}), ('facts', {}),
                             ('fidelity', {'T1': {'book': 'ref'}}), ('surface', None)]:
            check = example_check()
            check[field] = value
            self.assertTrue(problems(check), field)

    def test_each_mapped_declaration_needs_a_clause(self):
        check = example_check()
        check['mapping']['T1'].append('Formal.other')
        check['surface']['items'].append({'name': 'Formal.other', 'role': 'main'})
        check['facts']['Formal.other'] = {'binders': []}
        self.assertIn('no clause for Formal.other', str(problems(check)))
        clauses = check['fidelity']['T1']['clauses']
        clauses.append(dict(clauses[0], decl='Formal.other'))
        self.assertEqual(problems(check), [])

    def test_condition_in_one_part_of_its_own_declaration(self):
        check = example_check()
        record = check['fidelity']['T1']
        row = record['clauses'][0]
        row.update(part='(i)', clause='If p < 1/2, then A.')
        condition = record['hypotheses'][0]
        condition['phrase'] = 'p < 1/2'
        self.assertEqual(problems(check), [])
        record['clauses'].append(dict(row, part='(ii)'))
        self.assertIn('exactly once', str(problems(check)))
        record['clauses'][1]['decl'] = 'Formal.other'
        check['mapping']['T1'].append('Formal.other')
        check['surface']['items'].append({'name': 'Formal.other', 'role': 'main'})
        check['facts']['Formal.other'] = {'binders': []}
        self.assertEqual(problems(check), [])
        row['clause'] = 'If p > 1/2, then B.'
        self.assertIn('exactly once', str(problems(check)))

    def test_shared_conditions_and_part_boundaries(self):
        check = example_check()
        record = check['fidelity']['T1']
        record['lead'] = 'For all real x and y,'
        record['hypotheses'][0]['phrase'] = 'real x'
        check['facts']['Formal.main']['binders'].append({'name': 'y'})
        record['hypotheses'].append(dict(record['hypotheses'][0], binder=2))
        rows = record['clauses']
        rows[0]['part'] = '(a)'
        self.assertEqual(problems(check), [])
        approved = fidelity.fingerprint(check)
        for phrase in ('x and y', 'missing', '', [], 'a'):
            record['hypotheses'][1]['phrase'] = phrase
            self.assertTrue(problems(check), phrase)
        record['hypotheses'][1]['phrase'] = 'y'
        self.assertEqual(problems(check), [])
        self.assertNotEqual(approved, fidelity.fingerprint(check))
        rows.append(dict(rows[0], part=''))
        self.assertIn('nonempty source label', str(problems(check)))
        rows[1]['part'] = '(b)'
        rows.append(rows[0])
        self.assertIn('out of source order', str(problems(check)))

    def test_unmapped_public_declaration_is_not_silently_omitted(self):
        check = example_check()
        check['surface']['items'].append({'name': 'Formal.extra', 'role': 'main'})
        self.assertIn('Formal.extra has no mapped target', problems(check))


class Reports(unittest.TestCase):
    def setUp(self):
        self.raw = example_json('prompts/audit_items.md')

    def verdict(self, raw):
        report = contracts.validate_audit_report(raw)
        return contracts.assess_audit(report, ['T1'], ['Formal.square_nonneg'])['verdict']

    def test_task_scope_uses_explicit_binder_numbers(self):
        item = self.raw['items'][0]
        inventory = {item['name']: [{'binder': 1}]}
        item['task_binders'] = []
        contracts.validate_audit_report(self.raw, binders=inventory)
        item['task_binders'] = [1]
        with self.assertRaises(contracts.Rejected):
            contracts.validate_audit_report(self.raw, binders=inventory)
        item['task_scope'] = 'Scope supplied by the task.'
        for value in ([1], []):
            item['task_binders'] = value
            contracts.validate_audit_report(self.raw, binders=inventory)
        for value in (1, None, [True], ['1'], [1, 1], [0], [2]):
            item['task_binders'] = value
            with self.assertRaises(contracts.Rejected):
                contracts.validate_audit_report(self.raw, binders=inventory)

    def test_pass_requires_complete_unambiguous_scope(self):
        for key in ('reviewed_targets', 'items'):
            self.assertEqual(self.verdict(dict(self.raw, **{key: []})), 'INCOMPLETE')
            for value in (None, [None], self.raw[key] * 2):
                with self.assertRaises(contracts.Rejected):
                    self.verdict(dict(self.raw, **{key: value}))
        with self.assertRaises(contracts.Rejected):
            self.verdict(dict(self.raw, reviewed_targets=['other']))
        for change in ({'name': 'unknown'}, {'classification': 'Derived'}, {'book_text': ''}, {'book_ref': None}):
            with self.assertRaises(contracts.Rejected):
                self.verdict(dict(self.raw, items=[dict(self.raw['items'][0], **change)]))

    def test_pass_with_a_finding_or_unresolved_item_is_blocked(self):
        for change, expected in [({'classification': 'Drift'}, 'FAIL'), ({'verdict': 'mismatch'}, 'FAIL'),
                                 ({'verdict': 'open'}, 'INCOMPLETE')]:
            self.assertEqual(self.verdict(dict(self.raw, items=[dict(self.raw['items'][0], **change)])), expected)
        for kind in ('infrastructure', 'interpretation', 'proof_obligation'):
            self.assertEqual(self.verdict(dict(self.raw, findings=[{'class': kind, 'claim': 'unresolved'}])), 'INCOMPLETE')
        self.assertEqual(self.verdict(dict(self.raw, findings=[BLOCK])), 'FAIL')
        self.assertEqual(self.verdict(dict(self.raw, verdict='INCOMPLETE')), 'INCOMPLETE')


def request(s, command='audit', *args):
    s.wf(command, *args)
    return wait_for(s, [command + '_result'])


class AuditorCopy(Base):
    def test_auditor_sees_the_checked_files(self):
        """The Formalizer edits while the check runs; the auditor gets the files the check built."""
        seen = {}

        class Slow(SurfaceVerifier):
            def check(self, live, stage):
                r = super().check(live, stage)
                time.sleep(0.8)
                return r
        ver = Slow()

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            t = time.time()
            while not any(c[0] == 'check' for c in ver.calls) and time.time() - t < 20:
                s.sleep(0.02)
            s.write('Formal/Extra.lean', 'half-edited')
            s.write('Task/mapping.json', '{}')
            s.write('blueprint/fidelity.json', '{}')
            s.write('DEVIATIONS.md', 'late edits')
            wait_for(s, ['audit_result'])
            s.write('Task/mapping.json', '{"T1":["Formal.main"]}')
            s.write('blueprint/fidelity.json', json.dumps(source_record()))
            os.remove(os.path.join(s.workspace, 'Formal/Extra.lean'))
            s.wf('finish')
            wait_for(s, ['finish_result'])
            s.write('Formal/Main.lean', 'late edit')
            s.write('blueprint/fidelity.json', '{}')

        def aud(s):
            seen['extra'] = os.path.exists(os.path.join(s.workspace, 'Formal/Extra.lean'))
            seen['main'] = Path(s.workspace, 'Formal/Main.lean').read_text(encoding='utf-8')
            seen['mapping'] = json.loads(Path(s.workspace, 'Task/mapping.json').read_text())
            seen['record'] = json.loads(Path(s.workspace, 'blueprint/fidelity.json').read_text())
            seen['notes'] = Path(s.workspace, 'DEVIATIONS.md').exists()
            report(s)
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': aud}, verifier=ver)
        r = ep.run()
        self.assertEqual(r['terminal'], 'delivered')
        self.assertEqual(seen, {'extra': False, 'main': 'initial', 'notes': False, 'record': source_record(),
                                'mapping': {'T1': ['Formal.main']}})
        self.assertEqual(Path(ep.root, 'stable/Formal/Main.lean').read_text(), 'initial')
        self.assertEqual(json.loads(Path(ep.root, 'stable/blueprint/fidelity.json').read_text()), source_record())


class Gates(Base):
    def test_binder_list_and_drift_repair_before_audit(self):
        messages = []

        def formalizer(s):
            s.write(fidelity.PATH, '{}')
            message = request(s, 'check', '--stage', 'statements')
            messages.append(json.loads(Path(s.workspace, message['path']).read_text()))
            record = source_record()
            record['T1']['hypotheses'][0]['classification'] = 'Drift'
            s.write(fidelity.PATH, json.dumps(record))
            messages.append(request(s)['text'])
            s.write(fidelity.PATH, json.dumps(source_record()))
            request(s)
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report})
        result = ep.run()
        self.assertEqual(messages[0]['Formal.main'][0]['binder'], 1)
        self.assertIn('Restore the source', messages[1])
        self.assertEqual((result['terminal'], result['audits']), ('delivered', 1))

    def test_incomplete_can_retry_even_without_statement_edit(self):
        def formalizer(s):
            request(s)
            request(s)
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor-1': lambda s: report(s, 'INCOMPLETE'),
                                   'auditor-2': report})
        result = ep.run()
        self.assertEqual(result['audit_verdicts'], ['INCOMPLETE', 'PASS'])
        self.assertEqual(result['terminal'], 'delivered')

    def test_statement_cap_and_coverage_retry_do_not_force_a_freeze(self):
        ep, _ = self.episode(2, {'formalizer': request, 'auditor': lambda s: report(s, items=('Formal.main',))},
                             statement_audits=1)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audits']), ('needs_review', 2))
        self.assertIsNone(ep.frozen)
        self.assertIsNone(result[WORKFLOW_DETAILS]['mode'])

    def test_last_session_cannot_start_an_extra_coverage_retry(self):
        ep, _ = self.episode(0, {'formalizer': request, 'auditor': lambda s: report(s, items=())}, max_audits=1)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audits']), ('needs_review', 1))

    def test_missing_or_forged_report_cannot_pass_direct_finish(self):
        def formalizer(s):
            report(s)  # A file planted in the candidate must not reach the Auditor's output directory.
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': lambda s: None}, max_audits=1)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audits']), ('needs_review', 1))
        self.assertIsNone(ep.frozen)
        self.assertFalse(Path(ep.root, 'final').exists())

    def test_evidence_edit_is_a_change_even_when_surface_is_unchanged(self):
        answers = []

        def formalizer(s):
            request(s)
            record = source_record()
            record['T1']['book'] = 'p. 2'
            s.write(fidelity.PATH, json.dumps(record))
            answers.append(request(s, 'finish')['text'])
            request(s)
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report})
        result = ep.run()
        self.assertIn('fidelity records changed', answers[0])
        self.assertEqual((result['terminal'], result[WORKFLOW_DETAILS]['change_rounds']), ('delivered', 1))
        self.assertIn('p. 2', Path(ep.root, 'REPORT.html').read_text())

    def test_duplicate_key_cannot_hide_drift(self):
        replies = []

        def formalizer(s):
            record = json.dumps(source_record()).replace('"classification": "Source"',
                                                       '"classification": "Drift", "classification": "Source"')
            s.write(fidelity.PATH, record)
            replies.append(request(s)['text'])
            s.write(fidelity.PATH, json.dumps(source_record()))
            request(s)
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report})
        result = ep.run()
        self.assertIn('duplicate JSON field', replies[0])
        self.assertEqual((result['terminal'], result['audits']), ('delivered', 1))

    def test_failed_change_can_be_reverted_to_approved_version(self):
        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            request(s)
            s.write('Formal/Main.lean', 'changed')
            request(s)
            s.write('Formal/Main.lean', 'initial')
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor-1': report,
                                   'auditor-2': lambda s: report(s, 'FAIL', [BLOCK])})
        result = ep.run()
        self.assertEqual(result['audit_verdicts'], ['PASS', 'FAIL'])
        self.assertEqual(result[WORKFLOW_DETAILS]['approved_audit'], 'auditor-1')
        self.assertEqual(result['terminal'], 'delivered')
        record = json.loads(Path(ep.root, 'report/verified.json').read_text())
        self.assertEqual(record['verdict'], 'PASS')
        self.assertEqual(record['checks']['fingerprint'], result[WORKFLOW_DETAILS]['frozen_fingerprint'])

    def test_failed_change_at_limit_does_not_replace_frozen_state(self):
        def formalizer(s):
            s.write('Formal/Main.lean', 'initial')
            request(s)
            s.write('Formal/Main.lean', 'changed')
            request(s)

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor-1': report,
                                   'auditor-2': lambda s: report(s, 'FAIL', [BLOCK])}, max_audits=2)
        result = ep.run()
        self.assertEqual(result['terminal'], 'needs_review')
        self.assertFalse(any(e['event'] == 'refrozen' for e in self.events()))

    def test_repeated_finish_cannot_bypass_an_unresolved_alarm(self):
        def formalizer(s):
            request(s)
            request(s, 'finish')
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor-1': report,
                                   'auditor': lambda s: report(s, 'INCOMPLETE', items=())},
                             verifier=SurfaceVerifier(unused=True))
        result = ep.run()
        self.assertEqual((result['terminal'], result[WORKFLOW_DETAILS]['alarm_rounds']), ('needs_review', 2))
        self.assertFalse(result[WORKFLOW_DETAILS]['report_verified'])

    def test_required_alarm_at_budget_limit(self):
        def formalizer(s):
            request(s)
            request(s, 'finish')

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report},
                             verifier=SurfaceVerifier(unused=True), max_audits=1)
        result = ep.run()
        self.assertEqual((result['terminal'], result['audits']), ('needs_review', 1))
        self.assertIn('alarm', result['review_reason'])


if __name__ == '__main__':
    unittest.main()
