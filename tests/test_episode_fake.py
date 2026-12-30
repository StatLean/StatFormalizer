"""Test proof runs with scripted sessions and simulated Lean checks."""
import os
import re
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))
from workflow.common import WORKFLOW_DETAILS  # noqa: E402
from workflow.runner import Episode  # noqa: E402
from workflow.sessions.base import SessionResult  # noqa: E402
from fakes import BLOCK, Base, SurfaceVerifier, report, wait_for  # noqa: E402

PROMPTS = Path(__file__).resolve().parents[1] / 'prompts'


def until(s, kind, text, timeout=30):
    """The first message of this kind whose text contains `text`."""
    t = time.time()
    while time.time() - t < timeout:
        for m in s.read_inbox():
            if m['kind'] == kind and text in m['text']:
                return m
        s.sleep(0.02)
    raise TimeoutError(f'{kind}: {text}')


def finish(s):
    s.wf('finish')
    return wait_for(s, ['finish_result'])['text']


class Restarts(Base):
    def test_cold_restart_when_session_ends_without_finish(self):
        runs = []

        def f(s):
            runs.append(s.name)
            s.write('Formal/Progress.lean', str(len(runs)))     # visible progress, so it is not "no progress"
            if len(runs) == 3:
                finish(s)
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report})
        r = ep.run()
        self.assertEqual(runs, ['formalizer-1', 'formalizer-2', 'formalizer-3'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_no_progress_stops(self):
        ep, be = self.episode(0, {'formalizer': lambda s: None}, quick_exit_s=999)
        r = ep.run()
        self.assertEqual(r['terminal'], 'incomplete')
        self.assertEqual(len(be.sessions), 2)

    def test_workspace_continuity_across_restart(self):
        seen = {}

        def f(s):
            if s.name == 'formalizer-1':
                s.write('NOTES.md', 'remember')
            else:
                seen['notes'] = Path(s.workspace, 'NOTES.md').read_text(encoding='utf-8')
                finish(s)
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report})
        ep.run()
        self.assertEqual(seen['notes'], 'remember')

    def test_restart_delivers_pending_inbox(self):
        seen = {}

        def auditor(s):
            s.sleep(0.3)
            report(s)

        def f(s):
            if s.name == 'formalizer-1':
                s.write('Formal/Main.lean', 'initial')
                s.wf('audit')
                s.sleep(0.05)
                return                                   # ended its turn while the audit runs
            seen['restart_saw'] = wait_for(s, ['audit_result'])['text']
            seen['finish'] = finish(s)
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': auditor})
        r = ep.run()
        self.assertIn('Frozen', seen['restart_saw'])
        self.assertIn('Accepted', seen['finish'])
        self.assertEqual(r['terminal'], 'delivered')


class Terminals(Base):
    def test_timeout_terminal(self):
        def f(s):
            while s.sleep(0.05):
                pass
        ep, _ = self.episode(0, {'formalizer': f}, wall_s=1)
        self.assertEqual(ep.run()['terminal'], 'timeout')


class Audits(Base):
    def test_mechanical_failure_rejects_finish_without_spending_an_audit(self):
        msgs = []

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            s.write('Formal/Bad.lean', 'clash')                 # SurfaceVerifier: the build fails
            msgs.append(finish(s))
            s.write('Formal/Bad.lean', 'fixed')
            msgs.append(finish(s))
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': report})
        r = ep.run()
        self.assertIn('mechanical check failed', msgs[0])
        self.assertIn('Accepted', msgs[1])
        self.assertEqual((r['terminal'], r['audits']), ('delivered', 1))

    def test_blocking_statement_audit_then_fix_freezes(self):
        n = {'audits': 0}
        msgs = []

        def auditor(s):
            n['audits'] += 1
            report(s, 'FAIL', [BLOCK]) if n['audits'] == 1 else report(s)

        def f(s):
            for text in ('initial', 'changed'):
                s.write('Formal/Main.lean', text)
                s.wf('audit')
                msgs.append(wait_for(s, ['audit_result'])['text'])
            msgs.append(finish(s))
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': auditor})
        r = ep.run()
        self.assertIn('[ADDRESS] F1', msgs[0])
        self.assertIn('statement rounds left', msgs[0])
        self.assertNotIn('Frozen', msgs[0])
        self.assertIn('Frozen', msgs[1])
        self.assertIn('Accepted', msgs[2])
        self.assertEqual(r['audit_verdicts'], ['FAIL', 'PASS'])
        self.assertEqual((r[WORKFLOW_DETAILS]['statement_rounds'], r[WORKFLOW_DETAILS]['open_findings']), (2, []))
        self.assertEqual(r['terminal'], 'delivered')

    def test_audit_limit_stops_without_freezing(self):
        def f(s):
            for text in ('initial', 'changed'):
                s.write('Formal/Main.lean', text)
                s.wf('audit')
                wait_for(s, ['audit_result'])
        ep, _ = self.episode(0, {'formalizer': f, 'auditor': lambda s: report(s, 'FAIL', [BLOCK])}, max_audits=2)
        r = ep.run()
        self.assertEqual((r['terminal'], r['audits']), ('needs_review', 2))
        self.assertIsNone(r[WORKFLOW_DETAILS]['frozen_hash'])
        self.assertEqual(r[WORKFLOW_DETAILS]['open_findings'], ['F1'])
        self.assertFalse(r[WORKFLOW_DETAILS]['report_verified'])

    def test_invalid_audit_output_blocks_direct_finish(self):
        ep, _ = self.episode(0, {'formalizer': finish, 'auditor': lambda s: s.write(
            '.audit/report.json', '{"verdict": "MAYBE"}')}, max_audits=1)
        r = ep.run()
        self.assertEqual(r['terminal'], 'needs_review')
        self.assertEqual(r['audit_verdicts'], ['INCOMPLETE'])
        self.assertTrue(any(e['event'] == 'audit_done' and e['valid'] is False for e in self.events()))


def module(name, n=3):
    return [{'name': f'Formal.{name}.x{i}', 'module': f'Formal.{name}', 'kind': 'theorem', 'sorry': True}
            for i in range(n)]


class Workers(Base):
    """The Formalizer keeps Formal.Main and delegates the other modules to Workers."""

    def run_with_workers(self, modules, formalizer, worker, lean_lsp=()):
        decls = module('Main', 4)
        for m in modules:
            decls += module(m)

        def f(s):
            s.write('Formal/Main.lean', 'initial')
            for m in modules:
                s.write(f'Formal/{m}.lean', 'stub')
            s.wf('audit')
            text = wait_for(s, ['audit_result'])['text']
            assert 'go to workers' in text, text
            formalizer(s)
        ep, be = self.episode(2, {'formalizer': f, 'auditor': report, 'worker': worker},
                              verifier=SurfaceVerifier(decls=decls))
        ep.lean_lsp = lean_lsp
        return ep.run(), be

    @staticmethod
    def worker_ok(spans, wait=0.4):
        def w(s):
            t0 = time.monotonic()
            s.sleep(wait)
            task = s.spec.name.split('-')[1]
            s.write(f'Formal/{task}.lean', 'proved')
            s.wf('report', '--status', 'done', '--note', 'ok')
            spans[task] = (t0, time.monotonic())
        return w

    def test_two_workers_overlap_in_time_and_integrate(self):
        spans = {}

        def f(s):
            for m in 'AB':
                until(s, 'task_update', f'Task {m} verified and integrated')
                assert 'proved' in Path(s.workspace, f'Formal/{m}.lean').read_text(encoding='utf-8')
            finish(s)
        r, _ = self.run_with_workers('AB', f, self.worker_ok(spans))
        self.assertEqual(r['terminal'], 'delivered')
        a, b = spans['A'], spans['B']
        self.assertLess(max(a[0], b[0]), min(a[1], b[1]), 'workers must overlap in time')
        self.assertEqual(sorted(x['state'] for x in r['tasks']), ['verified', 'verified'])

    def test_lean_style_and_feedback_are_scoped_to_proof_sessions(self):
        def formalizer(s):
            until(s, 'task_update', 'Task A verified and integrated')
            finish(s)
        cmd = ('/bin/lean-lsp-mcp',)
        result, backend = self.run_with_workers('A', formalizer, self.worker_ok({}), lean_lsp=cmd)
        self.assertEqual(result['terminal'], 'delivered')
        self.assertTrue(result['lean_lsp_configured'])
        self.assertEqual({s.spec.role for s in backend.sessions}, {'formalizer', 'worker', 'auditor'})
        style = (PROMPTS / 'lean_style.md').read_text(encoding='utf-8').strip()
        for session in backend.sessions:
            proof = session.spec.role != 'auditor'
            self.assertEqual(session.spec.prompt.count(style), 1 if proof else 0)
            self.assertEqual(session.spec.lean_lsp, cmd if proof else ())
            self.assertEqual('lean_diagnostic_messages' in session.spec.prompt, proof)

    def test_worker_without_report_returns_the_module(self):
        seen = {}

        def worker(s):
            s.write('Formal/A.lean', 'partial')
            return SessionResult('completed', last_message='I got stuck on the measurability goal')

        def f(s):
            seen['update'] = until(s, 'task_update', 'no_report')['text']
            seen['saved'] = os.path.exists(os.path.join(s.workspace, '.wf/inbox/files/A-attempt-1/Formal/A.lean'))
            finish(s)
        r, _ = self.run_with_workers('A', f, worker)
        self.assertIn('measurability', seen['update'])
        self.assertIn('is back with you', seen['update'])
        self.assertTrue(seen['saved'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_edit_outside_ownership_rejected(self):
        seen = {}

        def worker(s):
            s.write('Formal/A.lean', 'proved')
            s.write('Formal/Shared.lean', '-- tampered\n')
            s.wf('report', '--status', 'done')

        def f(s):
            seen['update'] = until(s, 'task_update', 'does not own')['text']
            seen['shared'] = os.path.exists(os.path.join(s.workspace, 'Formal/Shared.lean'))
            finish(s)
        r, _ = self.run_with_workers('A', f, worker)
        self.assertIn('Formal/Shared.lean', seen['update'])
        self.assertFalse(seen['shared'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_conflict_when_formalizer_edits_a_handed_out_module(self):
        seen = {}

        def f(s):
            s.write('Formal/A.lean', '-- formalizer edit\n')
            until(s, 'task_update', 'changed after dispatch')
            seen['kept'] = Path(s.workspace, 'Formal/A.lean').read_text(encoding='utf-8')
            finish(s)
        r, _ = self.run_with_workers('A', f, self.worker_ok({}, wait=0.5))
        self.assertIn('formalizer edit', seen['kept'])
        self.assertEqual(r['terminal'], 'delivered')

    def test_finish_rejected_while_task_running(self):
        release, msgs = [], []

        def worker(s):
            while not release:
                s.sleep(0.02)
            s.write('Formal/A.lean', 'proved')
            s.wf('report', '--status', 'done')

        def f(s):
            msgs.append(finish(s))
            release.append(1)
            until(s, 'task_update', 'Task A verified and integrated')
            msgs.append(finish(s))
        r, _ = self.run_with_workers('A', f, worker)
        self.assertIn('still running', msgs[0])
        self.assertIn('Accepted', msgs[1])
        self.assertEqual(r['terminal'], 'delivered')

    def test_summary_covers_every_session_and_role(self):
        def f(s):
            until(s, 'task_update', 'Task A verified and integrated')
            finish(s)
        r, be = self.run_with_workers('A', f, self.worker_ok({}))
        self.assertEqual(sorted(r['by_role']), ['auditor', 'formalizer', 'worker'])
        self.assertEqual(sum(v['sessions'] for v in r['by_role'].values()), len(be.sessions))


class Prompts(unittest.TestCase):
    """Check that each prompt uses commands available to its role."""

    @staticmethod
    def commands(path):
        return set(re.findall(r'\./wf ([a-z]+)', path.read_text(encoding='utf-8')))

    def test_search_guidance_matches_available_tools(self):
        ep = object.__new__(Episode)
        ep.lean_lsp = ()
        ep.libraries = {'statlean': 'abc'}
        ep.stoogle = SimpleNamespace(commit='abc', mode='lexical')
        for tools in ([], ['loogle'], ['leanexplore'], ['stoogle'], ['stoogle', 'loogle', 'leanexplore']):
            with self.subTest(tools=tools):
                ep.search_tools = tools
                text = ep.proof_prompt('')
                calls = re.findall(r"\./wf search (\w+) '([^']+)'", text)
                self.assertCountEqual([tool for tool, _ in calls], tools)
                self.assertIn('rg -n', text)
                self.assertEqual('mathematical keywords' in text, 'stoogle' in tools)
                self.assertEqual('private source text' in text, bool({'loogle', 'leanexplore'} & set(tools)))

        ep.search_tools = ['stoogle']
        ep.stoogle.mode = 'hybrid'
        text = ep.proof_prompt('')
        self.assertIn('mathematical concept or known Lean name', text)
        self.assertNotIn('mathematical keywords', text)

    def test_named_commands_exist(self):
        wf = (PROMPTS.parent / 'wf' / 'wf').read_text(encoding='utf-8')
        for path in PROMPTS.glob('*.md'):
            for cmd in self.commands(path):
                self.assertIn(f"command('{cmd}'", wf, f'{path.name} mentions ./wf {cmd}')

    def test_role_prompts_name_only_granted_commands(self):
        shared = ('lean_style.md', 'lean_lsp.md')
        for slots in (0, 2):
            allowed = set(Episode._formalizer_commands(SimpleNamespace(worker_slots=slots)))
            names = ['formalizer.md', 'efficiency.md', 'recovery.md', *shared]
            if slots:
                names.append('delegation.md')
            for name in names:
                with self.subTest(prompt=name, worker_slots=slots):
                    self.assertLessEqual(self.commands(PROMPTS / name), allowed)
        for name in ('worker.md', *shared):
            with self.subTest(prompt=name, role='worker'):
                self.assertLessEqual(self.commands(PROMPTS / name), {'status', 'report', 'lean', 'build'})


if __name__ == '__main__':
    unittest.main()
