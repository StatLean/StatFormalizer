"""Exercise the delivery and offline reader using checked episode fixtures."""
import contextlib
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))
from fakes import Base, SurfaceVerifier, report as accept, wait_for  # noqa: E402
from workflow import cli, config  # noqa: E402
from workflow.common import WORKFLOW_DETAILS, read_json  # noqa: E402
from workflow.lean import references  # noqa: E402
from workflow.review import fidelity, report  # noqa: E402


def finish(s):
    s.wf('finish')
    wait_for(s, ['finish_result'])


class Report(Base):
    def reader(self, ep):
        html = Path(ep.root, 'REPORT.html').read_text()
        return json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0])

    def test_definition_links_survive_approval_delivery_and_export(self):
        class Bound(SurfaceVerifier):
            def check(self, live, stage):
                check = super().check(live, stage)
                check['surface']['dependencies'] = {'Formal.main': ['Formal.score']}
                check['surface']['items'][1]['source'] = 'def score := 2 + 3'
                return check

        phrase = dict(decl='Formal.main', phrase='the score', definition='Formal.score', lean='2 + 3')
        previews = []

        def author(s):
            path = Path(s.workspace, fidelity.PATH)
            record = read_json(path)
            record['T1'].update(lead='Given the score,', links=[phrase])
            path.write_text(json.dumps(record))
            s.wf('audit')
            wait_for(s, ['audit_result'])
            previews.append(self.reader(ep))
            finish(s)

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': accept}, verifier=Bound())
        self.assertEqual(ep.run()['terminal'], 'delivered')
        report.export(ep.root)
        for view in [*previews, self.reader(ep)]:
            self.assertEqual(view['items'][0]['links'], [dict(phrase='the score', definition='Formal.score',
                                                              lean='2 + 3', path=['Formal.score'])])
        self.assertIn('2 + 3', report.export(ep.root, 'md').read_text())

    def test_first_approval_precedes_proof_and_only_changed_statements_need_two_views(self):
        seen = []

        def author(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])
            seen.append(self.reader(ep))
            finish(s)

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': accept})
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(seen[0]['terminal'], 'initial')
        self.assertEqual(seen[0]['verdict'], 'PASS')
        self.assertNotIn('effectively_used', seen[0]['items'][0]['binders'][0])
        self.assertNotIn('unused_hypotheses', seen[0]['checks'])
        final = self.reader(ep)
        self.assertEqual(final['terminal'], 'delivered')
        self.assertTrue(final['statements_unchanged'])
        self.assertNotIn('initial', final)
        self.assertNotIn('changes', final)
        self.assertEqual(report.load_initial(ep.root, result['workflow']['initial_hash'])['reader'], seen[0])

    def test_comparison_shows_the_signature_unless_the_change_is_implicit(self):
        before = dict(role='main', type='x ≤ y', lean_signature='bound : x ≤ y', full_type='@LE.le Nat inst x y')
        after = dict(before, type='x < y', lean_signature='bound : x < y', full_type='@LT.lt Nat inst x y')
        self.assertEqual(report._comparison_text(before, after), ('bound : x ≤ y', 'bound : x < y'))
        hidden = dict(before, full_type='@LE.le Int inst x y')
        self.assertEqual(report._comparison_text(before, hidden), (before['full_type'], hidden['full_type']))
        self.assertEqual(report._comparison_text(None, after), (None, 'bound : x < y'))

    def test_only_the_first_approval_and_the_final_definition_survive(self):
        class Definitions(SurfaceVerifier):
            def check(self, live, stage):
                check = super().check(live, stage)
                value = check['texts']['Formal/Main.lean']
                check['surface']['hashes']['Formal.main'] = ['theorem', 'T', None]
                check['surface']['items'][1]['source'] = 'def score := ' + value
                return check

        def author(s):
            for value in ['1', '2', '3']:
                s.write('Formal/Main.lean', value)
                s.wf('audit')
                wait_for(s, ['audit_result'])
            finish(s)

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': accept}, verifier=Definitions())
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        final = self.reader(ep)
        self.assertEqual(final['initial']['auditor'], 'auditor-1')
        self.assertEqual(final['auditor'], 'auditor-3')
        self.assertEqual(final['changes']['declarations'], [
            dict(name='Formal.score', kind='Changed', before='def score := 1', after='def score := 3')])
        self.assertNotIn('def score := 2', json.dumps(final))
        md = report.export(ep.root, 'md').read_text()
        self.assertIn('def score := 1', md)
        self.assertIn('def score := 3', md)
        self.assertEqual(report.export(ep.root).name, 'REPORT.html')
        self.assertEqual(self.reader(ep), final)

    def test_edited_baseline_cannot_supply_a_comparison(self):
        def author(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])
            (Path(ep.root) / report.INITIAL).write_text('{}')
            finish(s)

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': accept})
        self.assertEqual(ep.run()['terminal'], 'delivered')
        data = self.reader(ep)
        self.assertNotIn('initial', data)
        self.assertNotIn('statements_unchanged', data)
        self.assertIn('could not be validated', str(data['notes']))

    def test_review_stop_displays_open_items_without_granting_approval(self):
        def author(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])

        def auditor(s):
            accept(s, 'FAIL', findings=[dict(id='F1', targets=['T1'], **{'class': 'semantic'},
                                             claim='A missing condition', witness='zero')], items=['Formal.main'])

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': auditor}, max_audits=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'needs_review')
        self.assertFalse(report.is_verified(result))
        self.assertEqual(result['workflow']['report_file'], 'REPORT.html')
        data = self.reader(ep)
        self.assertEqual(data['terminal'], 'needs_review')
        self.assertEqual(data['items'][1]['review']['verdict'], 'open')
        self.assertEqual(data['findings'][0]['targets'], ['T1'])
        self.assertIn('A missing condition', report.render(data, 'md'))
        self.assertFalse((Path(ep.root) / report.INITIAL).exists())
        self.assertFalse((Path(ep.root) / report.RECORD).exists())
        with self.assertRaises(ValueError):
            report.export(ep.root)
        self.assertEqual(self.reader(ep), data)

    def test_coverage_failure_produces_a_readable_preview(self):
        def author(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])

        def invalid(s):
            s.write('.audit/report.json', '{}')

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': invalid}, max_audits=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'needs_review')
        data = self.reader(ep)
        self.assertEqual(data['verdict'], 'INCOMPLETE')
        self.assertTrue(all(i['review']['verdict'] == 'open' for i in data['items']))
        self.assertIn('No valid report', str(data['notes']))

    def test_correspondence_changes_do_not_require_a_lean_edit(self):
        def author(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])
            path = Path(s.workspace, fidelity.PATH)
            proof = read_json(path)
            proof['T1']['hypotheses'][0]['evidence'] = 'Definition 2'
            path.write_text(json.dumps(proof))
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish', '--partial')
            wait_for(s, ['finish_result'])

        ep, _ = self.episode(0, {'formalizer': author, 'auditor': accept})
        self.assertEqual(ep.run()['terminal'], 'partial')
        data = self.reader(ep)
        self.assertEqual(data['changes']['declarations'], [])
        self.assertEqual(data['changes']['correspondence'], [dict(target='T1', fields=['hypotheses'])])
        self.assertEqual(data['initial']['items'][0]['binders'][0]['evidence'], 'Lemma 1')
        self.assertEqual(data['items'][0]['binders'][0]['evidence'], 'Definition 2')

    def test_partial_negation_is_readable_and_does_not_approve_the_claim(self):
        class Negation(SurfaceVerifier):
            def check(self, live, stage):
                check = super().check(live, stage)
                if stage == 'partial':
                    check['facts']['Formal.main']['counterexample'] = {
                        'name': 'Formal.main_counterexample', 'axioms': [], 'type': '¬ T',
                        'doc': 'The witness uses the empty set.'}
                return check

        def partial(s):
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish', '--partial')
            wait_for(s, ['finish_result'])

        ep, _ = self.episode(0, {'formalizer': partial, 'auditor': accept}, verifier=Negation())
        result = ep.run()
        root = Path(ep.root)
        self.assertFalse(result[WORKFLOW_DETAILS]['report_verified'])
        page = (root / 'REPORT.html').read_text()
        data = json.loads(page.split('id="data">', 1)[1].split('</script>', 1)[0])
        self.assertEqual(data['terminal'], 'partial')
        self.assertEqual(data['targets'][0]['status'], 'counterexample_verified')
        self.assertEqual(data['items'][0]['axioms'], ['sorryAx'])
        self.assertNotIn('effectively_used', data['items'][0]['binders'][0])
        self.assertEqual(data['items'][0]['counterexample']['axioms'], [])
        md = report.export(root, 'md').read_text()
        self.assertIn('Formal.main_counterexample', md)
        self.assertIn('The witness uses the empty set.', md)
        self.assertIn('¬ T', md)
        note = root / 'COUNTEREXAMPLE.md'
        self.assertEqual(note.read_text(), data['counterexample_markdown'])
        self.assertIn('The witness uses the empty set.', note.read_text())
        self.assertIn('Formal.main_counterexample', note.read_text())
        report.invalidate(root, result)
        self.assertFalse(note.exists())

    def test_default_html_and_offline_exports(self):
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': accept})
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered')
        self.assertEqual(result[WORKFLOW_DETAILS]['report_file'], 'REPORT.html')
        self.assertFalse((Path(ep.root) / 'COUNTEREXAMPLE.md').exists())
        self.assertTrue(result[WORKFLOW_DETAILS]['report_verified'])
        root = Path(ep.root)
        data = read_json(root / report.RECORD)
        self.assertEqual(data['hash'], result[WORKFLOW_DETAILS]['final_hash'])
        self.assertEqual(data['auditor'], result[WORKFLOW_DETAILS]['approved_audit'])
        self.assertEqual(data['targets'][0]['parts'][0]['phrases'],
                         [{'text': 'conclusion', 'decls': ['Formal.main']}])
        self.assertTrue(data['checks']['passed'])
        self.assertEqual(data['checks']['stage'], 'final')
        self.assertEqual(data['checks']['sorry_warnings'], 0)
        self.assertTrue(data['checks']['fingerprint'])
        main, definition = data['items']
        self.assertEqual(main['clauses'][0]['clause'], 'conclusion')
        self.assertEqual(main['binders'][0]['evidence'], 'Lemma 1')
        self.assertEqual(main['conclusion'], 'T')
        self.assertEqual(main['full_type'], '∀ (h : True), T')
        self.assertEqual(definition['review']['classification'], 'Source')
        default = (root / 'REPORT.html').read_text()
        self.assertFalse((root / 'REPORT.md').exists())
        payload = default.split('id="data">', 1)[1].split('</script>', 1)[0]
        self.assertEqual(json.loads(payload), data)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(cli, 'load_config', side_effect=AssertionError), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['report', ep.root, '--format', 'md']), 0)
            self.assertIn('book text of Formal.main', (root / 'REPORT.md').read_text())
            self.assertEqual((root / 'REPORT.html').read_text(), default)
            template = root / 'custom.html'
            template.write_text('<script type="application/json">{{REPORT_JSON}}</script>')
            self.assertEqual(cli.main(['report', ep.root, '--template', str(template)]), 0)
            self.assertEqual((root / 'REPORT.html').read_text(), template.read_text().replace(report.MARKER, payload))
            self.assertEqual(cli.main(['report', ep.root]), 0)
            self.assertEqual((root / 'REPORT.html').read_text(), default)
        self.assertEqual(data, read_json(root / report.RECORD))

    def test_delivery_leaves_session_files_in_the_workspace(self):
        def prove(s):
            s.write('NOTES.md', 'progress')
            s.write('Probe.lean', 'temporary')
            finish(s)

        ep, _ = self.episode(0, {'formalizer': prove, 'auditor': accept})
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.assertFalse(Path(ep.root, 'final').exists())
        root = Path(ep.root, 'stable')
        for name in ('NOTES.md', 'Probe.lean', '.wf', '.wf-out'):
            self.assertFalse((root / name).exists(), name)
        self.assertTrue((root / 'blueprint/fidelity.json').exists())

    def test_md_only(self):
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': accept})
        ep.report_format = 'md'
        result = ep.run()
        self.assertEqual(result[WORKFLOW_DETAILS]['report_file'], 'REPORT.md')
        self.assertTrue(Path(ep.root, 'REPORT.md').is_file())
        self.assertFalse(Path(ep.root, 'REPORT.html').exists())
        self.assertTrue(Path(ep.root, report.RECORD).is_file())

    def test_quantifier_links_join_checked_positions_with_source_evidence(self):
        name = 'Formal.exists'
        item = dict(name=name, role='main', kind='theorem', type='∃ c : ℕ, c = 1',
                    module='Formal.Basic', line=1, source='')
        var = dict(name='c', quantifier='∃', type='ℕ', offsets=[1, 5], scope=[])
        evidence = dict(decl=name, classification='Source', evidence='The witness equals one.')
        entry = dict(book='Example', clauses=[dict(evidence, clause=r'There is a \(c=1\).')],
                     hypotheses=[], variables=[dict(evidence, variable=1, symbol='c')])
        check = dict(mapping={'T1': [name]}, fidelity={'T1': entry}, stage='statements',
                     surface=dict(hash='abc', items=[item]),
                     facts={name: dict(conclusion=item['type'], binders=[], variables=[var])})
        audit = dict(verdict='PASS', items=[dict(name=name, verdict='ok')], fingerprint=fidelity.fingerprint(check))
        data = report.build({'targets': [{'id': 'T1'}]}, check, audit, 'status', {})
        self.assertEqual(data['items'][0]['variables'], [dict(var, variable=1, symbol='c',
                         classification='Source', evidence=evidence['evidence'])])
        entry['variables'][0]['evidence'] = 'Another reading'
        with self.assertRaisesRegex(ValueError, 'correspondence'):
            report.build({'targets': [{'id': 'T1'}]}, check, audit, 'status', {})

    def test_source_order_shared_phrase_and_separate_audit(self):
        names = ['Formal.first', 'Formal.second']
        items = [{'name': name, 'role': 'main', 'kind': 'theorem', 'type': '∀ h : P, P',
                  'line': 1, 'module': 'Formal.Basic',
                  'source': f'theorem {name.split(".")[-1]} (h : P) : P := by exact h'} for name in names]
        task = {'targets': [{'id': 'B'}, {'id': 'A'}]}
        facts = {n: {'binders': [{'name': 'h', 'type': 'P', 'is_prop': True, 'effectively_used': True}],
                     'conclusion': 'P', 'axioms': []} for n in names}
        evidence = {'classification': 'Source', 'evidence': 'Formalizer evidence'}
        record = {'book': 'Lemma 1', 'lead': 'Assume P.',
                  'clauses': [dict(evidence, decl=n, part='(i)', clause='Then P.', lean='P') for n in names],
                  'hypotheses': [dict(evidence, decl=n, binder=1, phrase='P') for n in names]}
        check = {'surface': {'hash': 'abc', 'items': items}, 'facts': facts, 'mapping': {'A': names, 'B': names},
                 'fidelity': {'A': record, 'B': dict(record, book='Lemma 2')}}
        audit = {'verdict': 'PASS', 'fingerprint': fidelity.fingerprint(check),
                 'items': [dict(name=n, verdict='ok', classification='Source', book_ref='p. 1',
                                book_text='Auditor text', task_scope='Restricted task') for n in names]}
        audit['items'][0]['task_binders'] = [1]
        data = report.build(task, check, audit, 'status', {})
        self.assertEqual([t['id'] for t in data['targets']], ['B', 'A'])
        self.assertEqual(data['targets'][1]['parts'], [
            {'label': '(i)', 'phrases': [{'text': 'Then P.', 'decls': names}]}])
        row = data['items'][0]
        self.assertEqual(row['signature'], 'theorem first (h : P) : P')
        self.assertEqual(row['review']['task_scope'], 'Restricted task')
        self.assertEqual(row['review']['task_binders'], [1])
        self.assertNotIn('task_binders', data['items'][1]['review'])
        self.assertIn('Task scope · Formalizer evidence', report.render(data, 'md'))
        self.assertIn('Source · Formalizer evidence', report.render(data, 'md'))
        self.assertEqual(row['review']['book_text'], 'Auditor text')
        self.assertEqual(row['binders'][0]['phrase'], 'P')
        self.assertEqual(row['clauses'][0]['evidence'], 'Formalizer evidence')
        self.assertEqual(row['clauses'][0]['lean'], 'P')
        self.assertIn('Assume P.', report.render(data, 'md'))
        record['clauses'][0]['clause'] = 'Changed clause'
        with self.assertRaisesRegex(ValueError, 'different statements'):
            report.build(task, check, audit, 'status', {})

    def test_header_keeps_names_with_doc_comment_and_anonymous_instances(self):
        header = ('theorem transfer {X 𝓧 : Type*} [MeasurableSpace 𝓧]\n'
                  '    (s : Set 𝓧) (hs : MeasurableSet s) : MeasurableSet s')
        binders = [{'name': 'X'}, {'name': '𝓧'}, {'name': 'inst._hyg.1', 'visibility': 'instance_implicit'},
                   {'name': 's'}, {'name': 'hs'}]
        row = {'role': 'main', 'name': 'Formal.transfer', 'binders': binders, 'signature': None,
               'source': '/-- Transfer.\nExample with `:=`. -/\n' + header + ' := by exact hs'}
        self.assertEqual(report._signature(row, binders), header)
        self.assertIsNone(report._signature(row, binders[:2] + binders[3:]))
        self.assertIsNone(report._signature(row, [*binders[:2], {'name': 'z'}, *binders[3:]]))
        html = report.render({'schema': 1, 'items': [row]}, 'html')
        self.assertIn('font-family:MathLetters', html)
        payload = json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0])
        self.assertEqual(payload['items'][0]['signature'], header)
        self.assertIsNone(row['signature'])

    def test_ambiguous_header_uses_elaborated_type(self):
        for source in ('theorem ex : P := by exact h', 'theorem ex (h : P) : let x := P; x := h',
                       'theorem ex : ∀ (h : P), P := fun h => h',
                       'theorem ex (h : P) : /- := -/ P := h', 'theorem ex (h : P) : P'):
            self.assertIsNone(report._signature({'name': 'Formal.ex', 'source': source}, [{'name': 'h'}]))

    def test_reference_excerpts_and_unavailable_source(self):
        src = ['  /-- Notice -/', 'def α := 5 -- trailing text']
        self.assertEqual(references._excerpt(src, dict(line=1, column=2, end_line=2, end_column=10)), 'def α := 5')
        self.assertEqual(references._excerpt([], dict(line=1, end_line=2)), '')
        item = dict(name='StatLean.Foo', kind='def', module='StatLean.Unavailable',
                    type='Prop', line=1, end_line=1, doc=None)
        raw = {'entries': [item], 'links': {'Formal.test': [item['name']]}}
        docs = references.collect(raw, self.d, {'items': [{'name': 'Formal.test'}]})
        self.assertEqual(docs[0]['source'], '')
        self.assertEqual(docs[0]['type'], 'Prop')
        self.assertIsNone(docs[0]['doc'])

    def test_evidence_is_inert_json(self):
        attack = '</script><img src=x onerror=alert(1)><!--'
        record = {'schema': 1, 'items': [{'role': 'main', 'source': attack}], 'status': '∀ x'}
        html = report.render(record, 'html')
        self.assertNotIn(attack, html)
        self.assertNotIn('innerHTML', html)
        self.assertEqual(json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0]), record)

    def test_syntax_glossary_is_offline_and_separate_from_the_audit(self):
        record = {'schema': 1, 'items': [{'role': 'main', 'type': 'Type u_1'}]}
        html = report.render(record, 'html')
        glossary = json.loads(html.split('id="lean-syntax">', 1)[1].split('</script>', 1)[0])
        self.assertEqual(glossary, read_json(report.TEMPLATE.with_name('lean-syntax.json'), unique=True))
        self.assertIn('aria-controls="guideDialog"', html)
        self.assertIn('<dialog id="guideDialog"', html)
        for title, entries in glossary.items():
            self.assertTrue(title.strip())
            self.assertTrue(entries)
            for entry in entries:
                for field in ('title', 'description', 'example'):
                    self.assertTrue(entry[field].strip())
        examples = ' '.join(entry['example'] for entries in glossary.values() for entry in entries)
        for token in ('u_1', '∀', '∃', '→', '↑', '∂μ', '∀ᵐ', '∫⁻'):
            self.assertIn(token, examples)
        self.assertNotIn(report.SYNTAX_MARKER, html)
        self.assertEqual(json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0]), record)

    def test_guide_links_follow_the_recorded_lean_release(self):
        for toolchain, expected in [('leanprover/lean4:v4.35.0', '4.35.0'), ('4.36.0', '4.36.0'),
                                    (None, 'latest'), ('nightly', 'latest'), ('4.35.0"/bad', 'latest')]:
            with self.subTest(toolchain=toolchain):
                record = {'schema': 1, 'items': [{'role': 'main'}]}
                if toolchain:
                    record['libraries'] = {'lean_toolchain': toolchain}
                page = report.render(record, 'html')
                links = page.split('<section id="reading">', 1)[1].split('</section>', 1)[0]
                self.assertIn('https://lean-lang.org/theorem_proving_in_lean4/', links)
                self.assertIn(f'https://lean-lang.org/doc/reference/{expected}/', links)
                self.assertIn(f'Lean Language Reference ({expected})', links)
                self.assertIn('https://leanprover-community.github.io/mathlib4_docs/', links)
                self.assertEqual(links.count('target="_blank" rel="noopener noreferrer"'), 3)

    def test_math_is_embedded_offline_and_preserves_the_transcription(self):
        record = {'schema': 1, 'items': [{'role': 'main'}]}
        self.assertNotIn('/*! KaTeX', report.render(record, 'html'))
        for value in (r'\(0 < p < 1\)', r'\[\frac{1}{n}\sum_i X_i\]', '$x$'):
            record['items'][0]['review'] = {'book_text': value}
            html = report.render(record, 'html')
            self.assertEqual(html.count('/*! KaTeX'), 1)
            self.assertIn('data:font/woff2;base64,', html)
            self.assertNotIn('url(fonts/', html)
            self.assertNotIn('<script src=', html)
            self.assertNotIn(report.MATH_MARKER, html)
            self.assertEqual(json.loads(html.split('id="data">', 1)[1].split('</script>', 1)[0]), record)

    def test_invalid_template_or_version_never_overwrites_the_reader(self):
        root = Path(self.d)
        existing = root / 'REPORT.html'
        existing.write_text('previous')
        with self.assertRaisesRegex(ValueError, 'version 1'):
            report.render({'schema': 2, 'items': []}, 'html')
        with self.assertRaisesRegex(ValueError, 'no statements'):
            report.render({'schema': 1, 'items': []}, 'html')
        record = {'schema': 1, 'items': [{'role': 'main'}]}
        for count in (0, 2):
            template = root / 'template.html'
            template.write_text(report.MARKER * count)
            with self.assertRaisesRegex(ValueError, 'exactly once'):
                report._render_file(root, record, 'html', template)
        self.assertEqual(existing.read_text(), 'previous')

    def test_report_flags_and_config(self):
        self.assertEqual(config.resolve({})['report_format'], 'html')
        opts = {'report_format': 'html', 'report_template': str(report.TEMPLATE)}
        cfg = config.resolve({'report_format': 'md'}, opts)
        self.assertEqual(cfg['report_template'], str(report.TEMPLATE))
        self.assertEqual(cfg['report_format'], 'html')
        self.assertEqual(config.resolve({}, {'report_format': 'md'})['report_format'], 'md')
        with self.assertRaisesRegex(SystemExit, 'report_format'):
            config.resolve({'report_format': 'pdf'})
        with self.assertRaisesRegex(SystemExit, 'requires HTML'):
            config.resolve({}, {'report_format': 'md', 'report_template': 'custom'})
