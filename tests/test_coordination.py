"""Exercise the statement freeze, worker assignment, integration and delivery."""
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))
from workflow.common import WORKFLOW_DETAILS, atomic_json, read_json  # noqa: E402
from workflow.coordination import blueprint as bp  # noqa: E402
from fakes import BLOCK, Base, SurfaceVerifier, report, wait_for  # noqa: E402


class Coordination(Base):
    def test_freeze_then_finish_writes_verified_report(self):
        msgs = {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            msgs['audit'] = wait_for(s, ['audit_result'])['text']
            s.write('Formal/Proof.lean', 'proved')
            s.wf('finish')
            msgs['finish'] = wait_for(s, ['finish_result'])['text']
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report}, verifier=SurfaceVerifier())
        r = ep.run()
        self.assertEqual(r['terminal'], 'delivered', msgs)
        self.assertIn('Frozen', msgs['audit'])
        self.assertIn('you prove everything yourself', msgs['audit'])
        self.assertEqual(r[WORKFLOW_DETAILS]['statement_rounds'], 1)
        self.assertEqual(r['audits'], 1, 'no audit after the freeze when nothing changed')
        self.assertEqual(r[WORKFLOW_DETAILS]['frozen_hash'], r[WORKFLOW_DETAILS]['final_hash'])
        text = Path(self.d, 'run', 'REPORT.html').read_text(encoding='utf-8')
        self.assertIn('book text of Formal.main', text)
        record = read_json(Path(self.d, 'run', 'report/verified.json'))
        self.assertEqual(record['hash'], r[WORKFLOW_DETAILS]['frozen_hash'])
        self.assertIn(record['hash'], text)

    def test_no_new_round_without_a_change(self):
        msgs = []
        rounds = {'n': 0}

        def auditor(s):
            rounds['n'] += 1
            report(s, 'FAIL' if rounds['n'] == 1 else 'PASS', [BLOCK] if rounds['n'] == 1 else [])

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            msgs.append(wait_for(s, ['audit_result'])['text'])
            s.wf('audit')                                   # nothing changed
            msgs.append(wait_for(s, ['audit_result'])['text'])
            s.write('DEVIATIONS.md', 'F1: the book allows it because ...')
            s.wf('audit')
            msgs.append(wait_for(s, ['audit_result'])['text'])
            s.wf('finish')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': auditor}, verifier=SurfaceVerifier())
        r = ep.run()
        self.assertIn('ADDRESS', msgs[0])
        self.assertIn('No audit was run', msgs[1])
        self.assertIn('Frozen', msgs[2])
        self.assertEqual(r[WORKFLOW_DETAILS]['statement_rounds'], 2)
        self.assertEqual(r['terminal'], 'delivered')

    def test_surface_change_after_freeze_needs_a_change_audit(self):
        msgs = []

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.write('Formal/Main.lean', 'changed')               # a frozen item changes
            s.wf('finish')
            msgs.append(wait_for(s, ['finish_result'])['text'])
            s.wf('audit', '--note', 'the definition needed a positivity guard')
            msgs.append(wait_for(s, ['audit_result'])['text'])
            s.wf('finish')
            msgs.append(wait_for(s, ['finish_result'])['text'])
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report}, verifier=SurfaceVerifier())
        r = ep.run()
        self.assertIn('trusted surface changed after the freeze', msgs[0])
        self.assertIn('change is accepted', msgs[1])
        self.assertIn('Accepted', msgs[2])
        self.assertEqual(r[WORKFLOW_DETAILS]['change_rounds'], 1)
        self.assertEqual(r['terminal'], 'delivered')

    def test_missing_item_verdicts_get_one_retry(self):
        calls = {'n': 0}

        def auditor(s):
            calls['n'] += 1
            report(s, items=('Formal.main',) if calls['n'] == 1 else ('Formal.main', 'Formal.score'))

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': auditor}, verifier=SurfaceVerifier())
        r = ep.run()
        self.assertEqual(calls['n'], 2)
        self.assertEqual(r[WORKFLOW_DETAILS]['statement_rounds'], 1, 'the retry is not a new round')
        self.assertTrue(any(e['event'] == 'audit_coverage_retry' for e in self.events()))
        self.assertIn('Approve statements (audit 2)', ep.history.listing())

    def test_unused_hypothesis_triggers_one_alarm_audit(self):
        stages = []
        entry = {'declaration': 'Formal.main', 'binder': 1, 'decision': 'retain',
                 'reason': 'Explicit source condition.', 'source': 'Lemma 1, p. 1'}

        def auditor(s):
            stages.append(s.spec.prompt)
            if len(stages) == 1:
                report(s)
            else:
                atomic_json(Path(s.workspace, '.audit/report.json'), {
                    'verdict': 'PASS', 'items': [], 'findings': [], 'reviewed_targets': ['T1'],
                    'reviewed_hypotheses': [entry]})

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': auditor}, verifier=SurfaceVerifier(unused=True))
        r = ep.run()
        self.assertEqual(r[WORKFLOW_DETAILS]['alarm_rounds'], 1)
        self.assertIn('Omit `reviewed_hypotheses`', stages[0])
        self.assertIn('"name": "Formal.square_nonneg"', stages[0])
        self.assertNotIn('"declaration":"Formal.bound"', stages[0])
        self.assertIn('Formal.main: h', stages[1])
        self.assertIn('`items: []`', stages[1])
        self.assertIn('"declaration":"Formal.bound"', stages[1])
        self.assertNotIn('"name": "Formal.square_nonneg"', stages[1])
        data = read_json(Path(ep.root, 'report/verified.json'))
        self.assertEqual(data['checks']['unused_review']['verdict'], 'PASS')
        self.assertEqual(data['checks']['unused_review']['reviewed_targets'], ['T1'])
        self.assertEqual(data['checks']['unused_review']['reviewed_hypotheses'], [entry])
        self.assertNotEqual(data['checks']['unused_review']['auditor'], data['auditor'])
        self.assertIn('book text of Formal.main', Path(ep.root, 'REPORT.html').read_text())
        self.assertEqual(r['terminal'], 'delivered')
        self.assertTrue(any(e['event'] == 'alarm' for e in self.events()))

    def test_branches_go_to_workers(self):
        source = Path(self.task, 'source')
        source.mkdir()
        (source / 'book.pdf').write_bytes(b'paper')

        decls = [{'name': 'Formal.main', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True}]
        decls += [{'name': f'Formal.Main.l{i}', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True} for i in range(3)]
        decls += [{'name': f'Formal.PartA.a{i}', 'module': 'Formal.PartA', 'kind': 'theorem', 'sorry': True} for i in range(4)]
        decls += [{'name': 'Formal.PartA.a0._proof_1', 'module': 'Formal.PartA', 'kind': 'theorem', 'sorry': True}]
        decls += [{'name': f'Formal.Small.s{i}', 'module': 'Formal.Small', 'kind': 'theorem', 'sorry': True} for i in range(2)]
        msgs = {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/PartA.lean', 'stub')
            s.write('blueprint/src/content.tex', '\\begin{lemma}\\label{a0}\\lean{Formal.PartA.a0}\\uses{}A zero.\\end{lemma}'
                    '\\begin{proof}By induction.\\end{proof}')
            s.wf('audit')
            msgs['audit'] = wait_for(s, ['audit_result'])['text']
            msgs['task'] = wait_for(s, ['task_update'], timeout=30)['text']
            s.wf('finish')
            msgs['finish'] = wait_for(s, ['finish_result'])['text']

        def worker(s):
            msgs['card'] = Path(s.workspace, '.wf', 'task.md').read_text(encoding='utf-8')
            paper = Path(s.workspace, 'Task/source/book.pdf')
            msgs['paper'] = paper.read_bytes()
            msgs['shared'] = paper.samefile(Path(ep.live, 'Task/source/book.pdf'))
            msgs['initial_status'] = s.wf('status').stdout
            s.write('Formal/PartA.lean', 'proved')
            s.write('.wf-out/last-lean.log', 'log of ./wf build')     # Build logs are outside the assigned module.
            s.wf('report', '--status', 'done', '--note', 'ok')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker},
                             verifier=SurfaceVerifier(decls=decls), queue_min=0, worker_timeout_s=60)
        r = ep.run()
        self.assertEqual(r[WORKFLOW_DETAILS]['mode'], 'L', msgs)
        self.assertIn('Formal/PartA.lean', msgs['audit'])
        self.assertNotIn('Formal/Small.lean', msgs['audit'])
        self.assertEqual(msgs['paper'], b'paper')
        self.assertFalse(msgs['shared'])
        self.assertEqual(list(Path(ep.root).rglob('book.pdf')), [Path(ep.task_dir, 'source/book.pdf')])
        self.assertIn('By induction', msgs['card'])
        self.assertIn('"seconds_left": 60', msgs['initial_status'])
        self.assertIn('verified and integrated', msgs['task'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_large_downstream_module_can_start_before_its_prerequisites(self):
        decls = [{'name': f'Formal.{m}.x{i}', 'module': f'Formal.{m}', 'kind': 'theorem', 'sorry': True}
                 for m, size in [('Main', 4), ('C', 3), ('B', 2), ('A', 1)] for i in range(size)]
        started_c = threading.Event()
        overlap = []

        def f(s):
            for m in ('Main', 'A', 'B', 'C'):
                s.write(f'Formal/{m}.lean', 'stub')
            s.write('blueprint/src/content.tex', r"""
\begin{lemma}\label{first}\lean{Formal.A.x0}\end{lemma}
\begin{lemma}\label{second}\lean{Formal.B.x0}\end{lemma}
\begin{theorem}\label{result}\lean{Formal.C.x0}\uses{first}\end{theorem}
\begin{proof}\uses{second} Combine the lemmas.\end{proof}
""")
            s.wf('audit')
            wait_for(s, ['audit_result'])
            for _ in 'ABC':
                wait_for(s, ['task_update'])
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            m = s.spec.name.split('-')[1]
            if m == 'B':
                overlap.append(started_c.wait(10))
            if m == 'C':
                started_c.set()
            s.write(f'Formal/{m}.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')

        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker},
                             verifier=SurfaceVerifier(decls=decls))
        self.assertEqual(ep.run()['terminal'], 'delivered')
        events = self.events()
        starts = [e['task'] for e in events if e['event'] == 'session_start' and e['role'] == 'worker']
        self.assertEqual(starts, ['C', 'B', 'A'])
        self.assertEqual(overlap, [True], 'C should start while B is still proving its statement')

    def test_worker_integration_temp_file_is_not_lean_source(self):
        Path(self.env, 'Formal/C.lean.lw-tmp').write_text('clash')
        self.assertTrue(SurfaceVerifier().build_tree(self.env)['ok'])

    def test_queue_hands_out_every_open_module_and_take_back(self):
        decls = [{'name': f'Formal.Main.l{i}', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True} for i in range(5)]
        for m, n in (('A', 4), ('B', 3), ('C', 2), ('D', 1)):
            decls += [{'name': f'Formal.{m}.x{i}', 'module': f'Formal.{m}', 'kind': 'theorem', 'sorry': True}
                      for i in range(n)]
        msgs, started = {'task': []}, []

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            for m in 'ABCD':
                s.write(f'Formal/{m}.lean', 'stub')
            s.wf('audit')
            msgs['audit'] = wait_for(s, ['audit_result'])['text']
            s.wf('cancel', 'D')                            # still queued: two slots, A and B start first
            msgs['task'].append(wait_for(s, ['task_update'])['text'])
            while 'A' not in started:
                s.sleep(0.02)
            s.wf('cancel', 'A')                            # running: refused
            msgs['task'].append(wait_for(s, ['task_update'])['text'])
            for _ in range(3):
                msgs['task'].append(wait_for(s, ['task_update'], timeout=60)['text'])
            s.wf('finish')
            msgs['finish'] = wait_for(s, ['finish_result'])['text']

        def worker(s):
            task = s.spec.name.split('-')[1]
            started.append(task)
            if task in ('A', 'B'):
                s.sleep(1.0)
            s.write(f'Formal/{task}.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker},
                             verifier=SurfaceVerifier(decls=decls))
        r = ep.run()
        self.assertEqual(r[WORKFLOW_DETAILS]['mode'], 'L', msgs)
        for m in 'ABCD':
            self.assertIn(f'Formal/{m}.lean', msgs['audit'])
        self.assertIn('wait in a queue', msgs['audit'])
        self.assertIn('D cancelled: Formal/D.lean is yours now', msgs['task'][0])
        self.assertIn('cannot be taken back', msgs['task'][1])
        self.assertEqual(sorted(started), ['A', 'B', 'C'])
        self.assertEqual([e['ok'] for e in self.events() if e['event'] == 'stub_batch'], [True])
        self.assertEqual(sum('verified and integrated' in t for t in msgs['task']), 3, msgs['task'])
        self.assertEqual(r['terminal'], 'delivered', msgs)

    def test_broken_stub_is_restored_to_the_audited_version(self):
        decls = [{'name': f'Formal.Main.m{i}', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True} for i in range(4)]
        decls += [{'name': f'Formal.PartA.a{i}', 'module': 'Formal.PartA', 'kind': 'theorem', 'sorry': True} for i in range(3)]
        v = SurfaceVerifier(decls=decls)
        v.fail_broken = True
        msgs, seen = {}, {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/PartA.lean', 'stub')
            s.wf('audit')
            while not any(c[0] == 'check' for c in v.calls):
                s.sleep(0.02)
            s.write('Formal/PartA.lean', 'broken half-edit')    # Edited during the audit.
            wait_for(s, ['audit_result'])
            msgs['restored'] = wait_for(s, ['task_update'])['text']
            msgs['done'] = wait_for(s, ['task_update'])['text']
            seen['kept'] = Path(s.workspace, '.wf/inbox/files/PartA-your-edits/Formal/PartA.lean').read_text(encoding='utf-8')
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            seen['seed'] = Path(s.workspace, 'Formal/PartA.lean').read_text(encoding='utf-8')
            s.write('Formal/PartA.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v)
        r = ep.run()
        self.assertIn('put back the version the statements audit built', msgs['restored'])
        self.assertEqual([e['ok'] for e in self.events() if e['event'] == 'stub_batch'], [False])
        self.assertEqual(seen['seed'], 'stub')
        self.assertEqual(seen['kept'], 'broken half-edit')
        self.assertIn('verified and integrated', msgs['done'])
        self.assertTrue(any(e['event'] == 'stub_restored' for e in self.events()))
        self.assertEqual(r['terminal'], 'delivered')

    def _two_modules(self):
        decls = [{'name': f'Formal.Big.m{i}', 'module': 'Formal.Big', 'kind': 'theorem', 'sorry': True} for i in range(4)]
        decls += [{'name': f'Formal.PartA.a{i}', 'module': 'Formal.PartA', 'kind': 'theorem', 'sorry': True} for i in range(3)]
        return decls

    def test_half_edited_import_does_not_block_a_worker(self):
        """A concurrent edit in another module must not break the worker's stub check."""
        v = SurfaceVerifier(decls=self._two_modules())
        v.fail_broken = True
        msgs, seen = {}, {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Big.lean', 'big stub')
            s.write('Formal/PartA.lean', 'stub')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.write('Formal/Big.lean', 'broken half-edit')        # the Formalizer keeps working on its module
            msgs['done'] = wait_for(s, ['task_update'], timeout=60)['text']
            s.write('Formal/Big.lean', 'big proved')
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            seen['big'] = Path(s.workspace, 'Formal/Big.lean').read_text(encoding='utf-8')
            s.write('Formal/PartA.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v, stub_verifier=v)
        r = ep.run()
        self.assertIn('verified and integrated', msgs['done'], msgs)
        self.assertEqual(seen['big'], 'big stub', 'the worker sees the audited version of the other modules')
        self.assertFalse(any(e['event'] == 'stub_restored' for e in self.events()))
        self.assertEqual(r['terminal'], 'delivered')

    def test_scratch_files_do_not_reject_a_result(self):
        msgs = {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Big.lean', 'big stub')
            s.write('Formal/PartA.lean', 'stub')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            msgs['done'] = wait_for(s, ['task_update'], timeout=60)['text']
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            s.write('scratch/t1.lean', 'example : True := trivial')
            s.write('Formal/PartA.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
        v = SurfaceVerifier(decls=self._two_modules())
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v, stub_verifier=v)
        r = ep.run()
        self.assertIn('verified and integrated', msgs['done'], msgs)
        rep = [e for e in self.events() if e['event'] == 'worker_report'][0]
        self.assertEqual(rep['ignored'], ['scratch/t1.lean'])
        self.assertEqual(rep['outside'], [])
        self.assertEqual(r['terminal'], 'delivered')

    def test_module_without_sorry_needs_no_worker(self):
        msgs, started = {}, []

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Big.lean', 'big stub')
            s.write('Formal/PartA.lean', 'proved during the audit')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            msgs['done'] = wait_for(s, ['task_update'], timeout=60)['text']
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            started.append(s.spec.name)
            s.wf('report', '--status', 'done', '--note', 'ok')
        v = SurfaceVerifier(decls=self._two_modules())
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v, stub_verifier=v)
        r = ep.run()
        self.assertIn('no worker was needed', msgs['done'])
        self.assertEqual(started, [])
        self.assertEqual(r['terminal'], 'delivered')

    def test_unchanged_final_check_is_reused_at_finish(self):
        v = SurfaceVerifier()
        msgs = {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('check', '--stage', 'final')
            msgs['check'] = wait_for(s, ['check_result'])['text']
            s.wf('finish')
            msgs['finish'] = wait_for(s, ['finish_result'])['text']
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report}, verifier=v)
        r = ep.run()
        self.assertEqual(r['terminal'], 'delivered', msgs)
        self.assertEqual(sum(1 for c in v.calls if c == ('check', 'final')), 1, v.calls)
        self.assertTrue(any(e['event'] == 'check_reused' for e in self.events()))

    def _three_modules(self):
        decls = [{'name': f'Formal.Big.m{i}', 'module': 'Formal.Big', 'kind': 'theorem', 'sorry': True} for i in range(4)]
        for m, n in (('A', 3), ('B', 2)):
            decls += [{'name': f'Formal.{m}.x{i}', 'module': f'Formal.{m}', 'kind': 'theorem', 'sorry': True}
                      for i in range(n)]
        return decls

    def test_refill_one_slot_before_the_previous_proof_is_integrated(self):
        started_b = threading.Event()
        builds, overlap, seeds = [], [], []

        class Checks(SurfaceVerifier):
            def build_tree(self, live, overlay=None, *, roots=(), files_decls=None):
                builds.append(tuple(Path(live, f'Formal/{m}.lean').read_text() for m in 'AB'))
                if len(builds) == 1:
                    overlap.append(started_b.wait(5))
                return super().build_tree(live, overlay, roots=roots, files_decls=files_decls)

        def formalizer(s):
            for m in ('Main', 'Big', 'A', 'B'):
                s.write(f'Formal/{m}.lean', 'stub')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            for _ in 'AB':
                wait_for(s, ['task_update'])
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            task = s.name.split('-')[1]
            if task == 'B':
                seeds.append(Path(s.workspace, 'Formal/A.lean').read_text())
                started_b.set()
            s.write(f'Formal/{task}.lean', 'proved')
            s.wf('report', '--status', 'done')

        v = Checks(decls=self._three_modules())
        ep, _ = self.episode(1, {'formalizer': formalizer, 'auditor': report, 'worker': worker},
                             verifier=v, stub_verifier=v)
        ep.admission = Mock(peak_workers=0)
        ep.admission.decide.return_value = 'start'
        ep.admission.summary.return_value = {}
        self.assertEqual(ep.run()['terminal'], 'delivered')
        self.assertEqual(ep.admission.peak_workers, 1)
        self.assertEqual(overlap, [True])
        self.assertEqual(seeds, ['stub'])
        self.assertEqual(builds, [('proved', 'stub'), ('proved', 'proved')])

    def test_downstream_clash_keeps_both_workspaces_unchanged(self):
        """A helper lemma conflicts with a declaration downstream."""
        v = SurfaceVerifier(decls=self._three_modules())
        msgs, gate = {'task': []}, {'a_done': False}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Big.lean', 'big stub')
            for m in 'AB':
                s.write(f'Formal/{m}.lean', 'stub')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            for _ in range(2):
                msgs['task'].append(wait_for(s, ['task_update'], timeout=60)['text'])
            msgs['live_A'] = Path(s.workspace, 'Formal/A.lean').read_text()
            msgs['stable_A'] = Path(self.d, 'run', 'stable', 'Formal', 'A.lean').read_text(encoding='utf-8')
            s.write('Formal/A.lean', 'proved renamed')               # the Formalizer resolves the clash
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            task = s.spec.name.split('-')[1]
            if task == 'B':
                while not gate['a_done']:
                    s.sleep(0.02)
                s.sleep(0.5)
            s.write(f'Formal/{task}.lean', 'proved' + (' clash' if task == 'A' else ''))
            s.wf('report', '--status', 'done', '--note', 'ok')
            if task == 'A':
                gate['a_done'] = True
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v, stub_verifier=v)
        r = ep.run()
        self.assertTrue(any(e['event'] == 'task_rejected' for e in self.events()), self.events())
        self.assertTrue(any('no longer builds' in t for t in msgs['task']), msgs)
        self.assertEqual(msgs['live_A'], 'stub')
        self.assertEqual(msgs['stable_A'], 'stub')
        self.assertEqual(sum('verified and integrated' in t for t in msgs['task']), 1, msgs)
        self.assertEqual(r['terminal'], 'delivered')

    def test_stable_tree_that_does_not_build_falls_back_to_the_workspace(self):
        v = SurfaceVerifier(decls=self._two_modules())
        v.fail_broken = True
        msgs, seen = {}, {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Big.lean', 'big broken')
            s.write('Formal/PartA.lean', 'stub')
            s.wf('audit')
            while not any(c[0] == 'check' for c in v.calls):
                s.sleep(0.02)
            s.write('Formal/Big.lean', 'big fixed')                # the audited version did not build after all
            wait_for(s, ['audit_result'])
            msgs['done'] = wait_for(s, ['task_update'], timeout=60)['text']
            s.wf('check', '--stage', 'statements')
            wait_for(s, ['check_result'])
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            seen['big'] = Path(s.workspace, 'Formal/Big.lean').read_text(encoding='utf-8')
            s.write('Formal/PartA.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker}, verifier=v, stub_verifier=v)
        r = ep.run()
        ev = self.events()
        self.assertIn('verified and integrated', msgs['done'], msgs)
        self.assertEqual(seen['big'], 'big fixed')
        self.assertTrue(any(e['event'] == 'stable_fallback' for e in ev))
        self.assertTrue(any(e['event'] == 'stable_refreshed' for e in ev))
        self.assertEqual(Path(self.d, 'run', 'stable', 'Formal', 'Big.lean').read_text(encoding='utf-8'), 'big fixed')
        self.assertEqual(r['terminal'], 'delivered')

    def test_task_ids_are_unique(self):
        from workflow.coordination.scheduler import task_id
        used = set()
        a = task_id('Formal.OneSample.Block', used)
        used.add(a)
        b = task_id('Formal.OneSample.Block', used)
        self.assertEqual(a, 'OneSample_Block')
        self.assertNotEqual(a, b)
        self.assertEqual(task_id('Formal.2x', set()), 'M2x')

    def test_blocked_module_comes_back(self):
        decls = [{'name': f'Formal.Main.m{i}', 'module': 'Formal.Main', 'kind': 'theorem', 'sorry': True} for i in range(4)]
        decls += [{'name': f'Formal.PartA.a{i}', 'module': 'Formal.PartA', 'kind': 'theorem', 'sorry': True} for i in range(3)]
        msgs = {}

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/PartA.lean', 'stub')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            msgs['back'] = wait_for(s, ['task_update'])['text']
            s.wf('finish')
            wait_for(s, ['finish_result'])

        def worker(s):
            s.wf('report', '--status', 'blocked', '--note', 'a1 is false: take x = 0')
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker},
                             verifier=SurfaceVerifier(decls=decls))
        r = ep.run()
        self.assertIn('is back with you', msgs['back'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_small_task_stays_single(self):
        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('finish')
            wait_for(s, ['finish_result'])
        ep, _ = self.episode(2, {'formalizer': f, 'auditor': report}, verifier=SurfaceVerifier())
        r = ep.run()
        self.assertEqual(r[WORKFLOW_DETAILS]['mode'], 'S')
        self.assertEqual(r['by_role'].get('worker'), None)


class Priority(unittest.TestCase):
    def test_worker_results_go_before_stub_checks(self):
        import threading
        from workflow.runner import PriorityExecutor
        ex, order, gate = PriorityExecutor(), [], threading.Event()
        first = ex.submit(gate.wait, 1)
        a = ex.submit(lambda: order.append('stub'), 1)
        b = ex.submit(lambda: order.append('result'), 0)
        gate.set()
        for fut in (first, a, b):
            fut.result(timeout=5)
        self.assertEqual(order, ['result', 'stub'])
        late = ex.submit(lambda: order.append('late'), 1)
        gate2 = threading.Event()
        ex.submit(gate2.wait, 0)
        ex.shutdown(wait=False)
        gate2.set()
        ex.t.join(5)
        self.assertTrue(late.done())


class BlueprintParse(unittest.TestCase):
    def test_large_plan_with_nested_inputs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, 'blueprint/src')
            src.mkdir(parents=True)
            (src / 'content.tex').write_text('\\include \n {0}')
            for n in range(201):
                (src / f'{n}.tex').write_text(r'\input {' + str(n + 1) + '}')
            (src / '201.tex').write_text(
                r'\begin{theorem}\label {a}\lean {Formal.main} Main.\end{theorem}\begin{proof}Sketch.\end{proof}')
            plan = bp.snapshot(d, ['Formal.main'])
            self.assertEqual(plan['plan_problems'], [])
            self.assertEqual(len(plan['blueprint']), 203)

    def test_snapshot_reports_broken_inclusions_and_references(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, 'blueprint/src')
            src.mkdir(parents=True)
            (src / 'content.tex').write_text(r'\input {chapter}\input{missing}\input{../outside}\include{link}')
            (src / 'link.tex').symlink_to(src / 'chapter.tex')
            (src / 'chapter.tex').write_text(
                r'\input {content}\begin{lemma}\label{x}\uses {absent}X.\end{lemma}'
                r'\begin{lemma}\label{x}\uses {absent}Y.\end{lemma}')
            plan = bp.snapshot(d, [])
            for text in ['chapter.tex: circular inclusion', 'missing.tex', '../outside', 'link.tex',
                         'duplicate label x', 'unknown label absent']:
                self.assertIn(text, str(plan['plan_problems']))
            self.assertEqual(len(plan['blueprint']), 2)

    def test_worker_order_handles_missing_labels_and_cycles(self):
        modules = [{'module': m, 'decls': [m]} for m in 'CBA']
        self.assertEqual(bp.worker_order({'nodes': {}}, modules), modules)
        nodes = {m: {'lean': [m], 'uses': uses, 'proof_uses': []}
                 for m, uses in [('C', ['B']), ('B', ['A']), ('A', ['A', 'unknown'])]}
        self.assertEqual(bp.worker_order({'nodes': nodes}, modules), [modules[i] for i in (1, 2, 0)])
        nodes['A']['uses'] = ['C']
        self.assertEqual(bp.worker_order({'nodes': nodes}, modules), modules)

    def test_worker_order_prefers_shared_prerequisites_then_size(self):
        modules = [{'module': m, 'decls': [m]} for m in 'EDCBA']
        nodes = {m: {'lean': [m], 'uses': uses, 'proof_uses': []}
                 for m, uses in [('E', ['A', 'B']), ('D', ['A']), ('B', []), ('A', [])]}
        result = bp.worker_order({'nodes': nodes}, modules)
        self.assertEqual([b['module'] for b in result], list('ABEDC'))

    def test_shared_inputs_alternate_with_large_modules(self):
        modules = [{'module': m, 'decls': [m] + [m + str(i) for i in range(n - 1)]}
                   for m, n in [('Main', 8), ('Big', 7), ('Large', 6), ('A', 1), ('B', 1)]]
        nodes = {m: {'lean': [m], 'uses': uses, 'proof_uses': uses}
                 for m, uses in [('Main', ['A', 'B']), ('Big', ['A']), ('Large', ['B']), ('A', []), ('B', [])]}
        result = bp.worker_order({'nodes': nodes}, modules, keep='Main')
        self.assertEqual([b['module'] for b in result], ['A', 'Big', 'B', 'Large'])

    def test_parse_and_modes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'blueprint', 'src', 'ch'))
            with open(os.path.join(d, 'blueprint', 'src', 'content.tex'), 'w') as f:
                f.write('\\input{ch/one}\n% \\begin{lemma}\\label{commented}\\end{lemma}\n')
            with open(os.path.join(d, 'blueprint', 'src', 'ch', 'one.tex'), 'w') as f:
                f.write('\\begin{definition}\\label{def:s}\\lean{Formal.score}\\leanok Score.\\end{definition}\n'
                        '\\begin{theorem}\\label{thm:main}\\lean{Formal.main}\\uses{def:s} Main.\\end{theorem}\n'
                        '\\begin{proof}\\uses{lem:x} Sketch.\\end{proof}\n'
                        '\\begin{lemma}\\label{lem:x}\\lean{Formal.A.x, Formal.A.y}\\end{lemma}\n')
            b = bp.parse(d)
            Path(d, 'blueprint/src/draft.tex').write_text('unfinished')
            plan = bp.snapshot(d, ['Formal.main'])
            self.assertEqual(sorted(plan['blueprint']), ['blueprint/src/ch/one.tex', 'blueprint/src/content.tex'])
            self.assertEqual(plan['plan_problems'], [])
            self.assertIn('target theorem', str(bp.snapshot(d, ['Formal.score'])['plan_problems']))
            failed = bp.snapshot(d, ['Formal.A.x', 'Formal.absent'])
            self.assertEqual(len(failed['plan_problems']), 2)
        self.assertEqual(sorted(b['nodes']), ['def:s', 'lem:x', 'thm:main'])
        self.assertEqual(b['nodes']['thm:main']['proof_uses'], ['lem:x'])
        self.assertEqual(b['nodes']['lem:x']['lean'], ['Formal.A.x', 'Formal.A.y'])
        self.assertEqual(b['problems'], [])
        self.assertEqual(bp.decide_mode([]), 'S')
        self.assertEqual(bp.decide_mode([{'module': 'A', 'decls': [1, 2, 3]}]), 'S')
        self.assertEqual(bp.decide_mode([{'module': 'A', 'decls': [1, 2, 3]}, {'module': 'B', 'decls': [1, 2, 3]}]), 'L')
        self.assertEqual(bp.user_name('Formal.A.x._proof_1'), 'Formal.A.x')


if __name__ == '__main__':
    unittest.main()
