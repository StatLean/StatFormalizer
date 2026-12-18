"""Exercise private checkpoints and concurrent edits with real Git and the session client."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow.common import atomic_json
from workflow.coordination import contracts
from workflow.workspace import history
from fakes import Base, SurfaceVerifier, report, wait_for
from test_episode_fake import finish, module, until

MAIN = 'Formal/Main.lean'
FILE = 'Formal/A.lean'
STUB = '-- header\n\n-- statement\nstub\n'
PROOF = STUB.replace('stub', 'proved')


class Checkpoints(Base):
    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(Path(self.d, 'run/stable')), *args], text=True).strip()

    def test_history_diff_restore_without_workers(self):
        def formalizer(s):
            s.write(MAIN, 'original\n')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('history')
            rev = wait_for(s, ['history_result'])['text'].split()[0]
            s.write(MAIN, 'new\n')
            s.wf('diff', rev, MAIN)
            diff = wait_for(s, ['diff_result'])['text']
            self.assertIn('-original', diff)
            self.assertIn('+new', diff)
            s.wf('restore', rev, MAIN)
            response = wait_for(s, ['restore_result'])['text']
            self.assertIn('Restored', response)
            self.assertEqual(Path(s.workspace, MAIN).read_text(), 'original\n')
            backup, = Path(s.workspace, '.wf/inbox/files').glob('restore-*/Formal/Main.lean')
            self.assertEqual(backup.read_text(), 'new\n')
            s.write(FILE, 'new module')
            s.wf('check', '--stage', 'statements')
            wait_for(s, ['check_result'])
            Path(s.workspace, FILE).unlink()
            finish(s)

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report}, max_formalizer_sessions=1)
        with patch.dict(os.environ, GIT_DIR=str(Path(self.d, 'unrelated')), GIT_INDEX_FILE=str(Path(self.d, 'index'))):
            result = ep.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in ep.sessions])
        self.assertFalse(Path(self.d, 'unrelated').exists())
        self.assertFalse(Path(self.d, 'index').exists())
        self.assertEqual(self.git('rev-parse', 'HEAD'), result['checkpoint'])
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.git('log', '--format=%s').splitlines(), [
            'Complete formalization', 'Check statements', 'Approve statements (audit 1)',
            'Initialize formalization project'])
        self.assertEqual(self.git('show', f'HEAD~1:{FILE}'), 'new module')
        self.assertFalse(Path(self.d, 'run/stable', FILE).exists())
        self.assertNotIn('.wf/', self.git('ls-files'))
        self.assertFalse(Path(self.d, 'run/final').exists())

    def test_titles_across_review_retry_and_final_check(self):
        helper = 'Formal/Moments/Bounds.lean'

        def formalizer(s):
            for text in ('initial', 'revised'):
                s.write(MAIN, text)
                s.wf('audit')
                wait_for(s, ['audit_result'])
            s.write(helper, 'stub')
            s.wf('submit', helper, 'Formal.bound')
            until(s, 'task_update', 'is back with you', timeout=10)
            s.wf('retry', 'Moments_Bounds', '--note', 'apply the upper bound')
            until(s, 'task_update', 'verified and integrated', timeout=10)
            s.write(FILE, 'proved')
            for _ in range(2):
                s.wf('check', '--stage', 'final')
                wait_for(s, ['check_result'])
            finish(s)

        def worker(s):
            if s.name.endswith('-1'):
                s.wf('report', '--status', 'blocked')
            else:
                s.write(helper, 'proved')
                s.wf('report', '--status', 'done')

        ep, _ = self.episode(1, {'formalizer': formalizer, 'worker': worker, 'auditor': report},
                             max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in ep.sessions])
        titles = self.git('log', '--reverse', '--format=%s').splitlines()
        self.assertEqual(titles, [
            'Initialize formalization project', 'Approve statements (audit 1)',
            'Approve revised statements (audit 2)', 'Integrate Formal.Moments.Bounds (attempt 2)',
            'Check final proofs', 'Complete formalization'])
        self.assertEqual(titles, [e['title'] for e in self.events() if e['event'] == 'checkpoint'])

    def test_invalid_path_revision_and_role(self):
        msg = dict(kind='restore', rev='a' * 12, file=FILE, expected=None)
        for fields in [dict(file='Formal/../A.lean'), dict(file='Formal/.git/x.lean'),
                       dict(file='lakefile.toml'), dict(rev='HEAD'), dict(expected='invalid')]:
            with self.subTest(fields=fields), self.assertRaises(contracts.Rejected):
                contracts.validate_outgoing({**msg, **fields}, ['restore'])
        with self.assertRaises(contracts.Rejected):
            contracts.validate_outgoing(msg, ['report'])

    def test_symlink_and_stale_restore(self):
        def formalizer(s):
            s.write(MAIN, 'original')
            s.wf('audit')
            wait_for(s, ['audit_result'])
            s.wf('history')
            rev = wait_for(s, ['history_result'])['text'].split()[0]
            s.write(MAIN, 'later')
            atomic_json(Path(s.workspace, '.wf/outbox/restore.json'),
                        dict(kind='restore', rev=rev, file=MAIN, expected=None))
            self.assertIn('changed since', wait_for(s, ['restore_result'])['text'])
            self.assertEqual(Path(s.workspace, MAIN).read_text(), 'later')
            s.write(MAIN, 'original')
            finish(s)

        ep, _ = self.episode(0, {'formalizer': formalizer, 'auditor': report}, max_formalizer_sessions=1)
        self.assertEqual(ep.run()['terminal'], 'delivered', [s.result() for s in ep.sessions])
        Path(self.env, FILE).symlink_to(Path(self.env, 'Formal.lean'))
        with self.assertRaises(ValueError):
            history.read_current(self.env, FILE)

    def exercise(self, edit, expected, response, *, verifier=None, late=None):
        start, release = threading.Event(), threading.Event()
        def formalizer(s):
            s.write(MAIN, 'initial')
            s.write(FILE, STUB)
            s.wf('audit')
            wait_for(s, ['audit_result'])
            self.assertTrue(start.wait(10))
            s.wf('history')
            rev = wait_for(s, ['history_result'])['text'].split()[0]
            s.wf('restore', rev, FILE)
            self.assertIn('active task', wait_for(s, ['restore_result'])['text'])
            s.write(FILE, edit)
            s.write('Formal/Unrelated.lean', 'draft')
            release.set()
            if late:
                self.assertTrue(late[0].wait(10))
                s.write(FILE, expected)
                late[1].set()
            until(s, 'task_update', response, timeout=10)
            self.assertEqual(Path(s.workspace, FILE).read_text(), expected)
            self.assertFalse(Path(self.d, 'run/stable/Formal/Unrelated.lean').exists())
            self.assertEqual(Path(self.d, 'run/stable', FILE).read_text(),
                             expected if 'integrated' in response else STUB)
            s.write(FILE, PROOF)
            finish(s)

        def worker(s):
            start.set()
            self.assertTrue(release.wait(10))
            s.write(FILE, PROOF)
            s.wf('report', '--status', 'done')

        verifier = verifier or SurfaceVerifier()
        verifier.decls = module('Main', 4) + module('A')
        ep, _ = self.episode(1, {'formalizer': formalizer, 'auditor': report, 'worker': worker},
                             verifier=verifier, max_formalizer_sessions=1)
        result = ep.run()
        self.assertEqual(result['terminal'], 'delivered', [s.result() for s in ep.sessions])
        titles = self.git('log', '--format=%s').splitlines()
        self.assertEqual('Integrate Formal.A' in titles, 'integrated' in response)

    def test_disjoint_edits(self):
        self.exercise(STUB.replace('header', 'ours'), PROOF.replace('header', 'ours'), 'verified and integrated')
        self.assertEqual(self.git('show', f'HEAD~1:{FILE}'), PROOF.replace('header', 'ours').strip())

    def test_conflicting_edits(self):
        edit = STUB.replace('stub', 'alternative')
        self.exercise(edit, edit, 'merge conflict')

    def test_clean_merge_that_does_not_compile(self):
        edit = STUB.replace('header', 'broken')
        v = SurfaceVerifier()
        v.fail_broken = True
        self.exercise(edit, edit, 'verification failed', verifier=v)

    def test_worker_cannot_replace_an_approved_definition(self):
        class Drift(SurfaceVerifier):
            def build_tree(self, *args, **kwargs):
                result = super().build_tree(*args, **kwargs)
                result['surface']['hashes']['Formal.score'][2] = 'new body'
                result['surface']['hash'] = 'different'
                return result
        self.exercise(STUB, STUB, 'Formal.score (changed)', verifier=Drift())

    def test_edit_during_lean_verification(self):
        entered, release = threading.Event(), threading.Event()
        class Delayed(SurfaceVerifier):
            def build_tree(self, *args, **kwargs):
                entered.set()
                release.wait(10)
                return super().build_tree(*args, **kwargs)
        self.exercise(STUB, 'late edit', 'changed during verification', verifier=Delayed(), late=(entered, release))

    def test_two_different_additions_are_not_merged(self):
        with self.assertRaises(ValueError):
            history.merge(self.d, FILE, None, b'ours', b'theirs')
