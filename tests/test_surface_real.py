"""Check the trusted surface and worker integration against real Lean."""
import os
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
from lean_fixture import RealLeanCase  # noqa: E402
from workflow.review import trusted  # noqa: E402

BASE = """import Mathlib.Data.Real.Basic
import Mathlib.Tactic.Ring
import Mathlib.Tactic.Linarith
import Mathlib.Tactic.NormNum
namespace Formal
structure Model where
  μ : ℝ
  σ : ℝ
def Model.Valid (m : Model) : Prop := 0 < m.σ
instance : Inhabited Model := ⟨⟨0, 1⟩⟩
theorem aux (x : ℝ) : x ≤ x + 1 := by linarith
def shift (m : Model) : Model := ⟨m.μ + 1, m.σ⟩
noncomputable def score (m : Model) (x : ℝ) : ℝ := (x - m.μ) / SCALE
theorem unrelated : (1 : ℝ) ≤ 2 := by norm_num
theorem main (m : Model) (h : m.Valid) (x : ℝ) : score (shift m) (x + 1) = score m x ∧ (default : Model).σ = 1 := by
  PROOF
end Formal
"""
PROOF_A = "refine ⟨?_, rfl⟩\n  simp only [score, shift]\n  congr 1\n  ring"
PROOF_B = "constructor\n  · unfold score shift\n    congr 1\n    ring\n  · rfl"


def src(scale='m.σ', proof=PROOF_A):
    return BASE.replace('SCALE', scale).replace('PROOF', proof)


class RealSurface(RealLeanCase):
    def test_only_verified_negations_block_proof_dependencies(self):
        from workflow.lean.verify import task_verdict
        w = self.workspace('refuted', """theorem bad : False := by sorry
theorem pending : True := by sorry
theorem other : True := by sorry
""", {'T1': ['bad']})
        # The witness is in a sibling module, outside both the task and the entry point.
        Path(w, 'Formal/Negations.lean').write_text("""import Formal.Basic
theorem bad_counterexample : ¬ False := id
theorem pending_counterexample : ¬ True := by sorry
theorem other_counterexample : ¬ False := id
""")
        helper = 'Formal/Bounds/Bridge.lean'
        Path(w, helper).parent.mkdir()
        Path(w, helper).write_text("""import Formal.Basic
theorem bridge : True := False.elim bad
""")
        file = 'Formal/Bounds.lean'
        Path(w, file).write_text("""import Formal.Bounds.Bridge
theorem result : True := bridge
""")
        good = 'Formal/Good.lean'
        Path(w, good).write_text("""import Formal.Basic
theorem valid : True ∧ True := ⟨pending, other⟩
""")
        v = self.verifier('refuted')
        batch = v.build_tree(w, roots=['bad'], files_decls={file: ['result'], helper: [], good: ['valid']})
        self.assertTrue(batch['ok'], batch['build'])
        self.assertEqual({d['name'] for d in batch['surface']['decls'] if d.get('refuted_by')}, {'bad'})
        def verdict(path):
            sig = batch['per'][path]
            return task_verdict(sig, {}, list(sig['facts']), foreign_sorry_ok=True)
        self.assertIn('result → bridge → bad', str(verdict(file)))
        self.assertIn('bridge → bad', str(verdict(helper)))
        self.assertEqual(verdict(good), [])
        self.assertIn('result → bridge → bad', str(trusted.problems(batch['surface'], 'partial')))

    def test_private_definition_requires_a_review_and_a_complete_body(self):
        src = 'private def helper : Prop := True\ntheorem Formal.main : helper := trivial\n'
        check = self.run_check('private', src)
        self.assertTrue(check['passed'], check['problems'])
        surface = check['surface']
        helper, = [i for i in surface['items'] if i.get('display_name') == 'helper']
        self.assertIn(helper['name'], trusted.audit_items(surface))
        self.assertIn('private def helper', helper['source'])
        self.assertEqual(helper['line'], 1)
        self.assertIn(helper['name'], surface['dependencies']['Formal.main'])
        incomplete = src.replace('True', 'by sorry').replace('trivial', 'by sorry')
        check = self.run_check('private-sorry', incomplete, 'statements')
        self.assertFalse(check['passed'])
        self.assertIn('helper uses sorry', str(check['problems']))

    def test_proof_aliases_and_partial_applications(self):
        src = """theorem aux (h : 2 = 2) : True := trivial
def via (h : 2 = 2) : True := aux h
theorem prefixAux (_ : True) (h : 2 = 2) : True := aux h
theorem aliasProof : (2 = 2) → True := aux
theorem explicitProof : (2 = 2) → True := fun h => aux h
theorem wrapperProof : (2 = 2) → True := via
theorem localProof : (2 = 2) → True := fun h => let g := via; g h
theorem partialProof : (2 = 2) → True := prefixAux trivial
theorem betaProof : (2 = 2) → True := (fun _ : True => aux) trivial
theorem keep (h : 2 = 2) : 2 = 2 := h
theorem usedProof : (2 = 2) → 2 = 2 := keep
"""
        unused = ['aliasProof', 'explicitProof', 'wrapperProof', 'localProof', 'partialProof', 'betaProof']
        work = self.workspace('aliases', src, {'T1': unused + ['usedProof']})
        check = self.verifier('aliases').check(work, 'final')
        self.assertTrue(check['passed'], check['problems'])
        self.assertCountEqual(trusted.unused_hypotheses(check), [(name, 1) for name in unused])

    def test_integration_preserves_roots_and_checks_the_assignment(self):
        w = self.workspace('integration', 'import Formal.Helper\ntheorem Formal.main : True := by sorry\n',
                           {'T1': ['Formal.main']})
        helper = 'Formal/Helper.lean'
        Path(w, helper).write_text('theorem Formal.helper : True := trivial\n')
        v = self.verifier('integration')
        roots = ['Formal.main']
        ref = v.build_tree(w, roots=roots)['surface']
        with patch.object(v.sb, 'run', wraps=v.sb.run) as run:
            check = v.build_tree(w, roots=roots, files_decls={helper: ['Formal.helper']})
            self.assertEqual(run.call_count, 2)  # One build and one Lean inspection.
        self.assertEqual(ref['hash'], check['surface']['hash'])
        self.assertEqual(check['surface']['roots'], roots)
        sig = check['per'][helper]
        self.assertEqual(sig['own_sorry'], [])
        self.assertEqual(sig['facts']['Formal.helper']['axioms'], [])
        # The downstream module is visible from Formal but not from the assigned file.
        wrong = v.build_tree(w, roots=roots, files_decls={helper: roots})
        self.assertTrue(wrong['per'][helper]['facts']['Formal.main']['missing'])
        detached = 'Formal/Helper/Detached.lean'
        Path(w, detached).parent.mkdir()
        Path(w, detached).write_text('theorem Formal.pending : True := by sorry\n')
        batch = v.build_tree(w, roots=roots, files_decls={helper: ['Formal.helper'], detached: []})
        self.assertEqual(batch['surface']['hash'], ref['hash'])
        self.assertEqual(batch['per'][detached]['own_sorry'], ['Formal.pending'])

    def test_expression_identity_is_shared_by_audit_and_workers(self):
        src = 'theorem Formal.main : (1 : Nat) = 18446744073709551617 := by sorry\n'
        w = self.workspace('literal', src, {'T1': ['Formal.main']})
        v = self.verifier('literal')
        initial = v.check(w, 'statements')
        self.assertTrue(initial['passed'], initial['problems'])
        before = initial['surface']
        self.assertEqual(initial['facts']['Formal.main']['type_hash'], before['hashes']['Formal.main'][1])
        self.assertNotIn('type_key', initial['facts']['Formal.main'])
        Path(w, 'Formal/Basic.lean').write_text('theorem Formal.main : (1 : Nat) = 1 := rfl\n')
        after = v.build_tree(w, roots=before['roots'])
        self.assertTrue(after['ok'], after)
        self.assertNotEqual(before['hash'], after['surface']['hash'])
        sig = v.signatures(w, 'Formal/Basic.lean', before['roots'])
        from workflow.lean.verify import task_verdict
        self.assertIn('statement changed', str(task_verdict(sig, initial['facts'], before['roots'])))

    def run_check(self, name, basic, stage='final'):
        work = self.workspace(name, basic, {'T1': ['Formal.main']})
        return self.verifier(name).check(work, stage)

    def test_surface(self):
        a = self.run_check('a', src())
        self.assertTrue(a['passed'], (a['problems'], a['build']['first_errors'], a.get('inspect_log_tail')))
        s = a['surface']
        names = {i['name']: i for i in s['items']}
        for n in ('Formal.main', 'Formal.Model', 'Formal.Model.Valid', 'Formal.shift', 'Formal.score'):
            self.assertIn(n, names, sorted(names))
        self.assertNotIn('Formal.aux', names)
        self.assertNotIn('Formal.unrelated', names)
        self.assertTrue(any(i['role'] == 'instance' for i in s['items']), sorted(names))
        self.assertIn('def score', names['Formal.score']['source'])
        self.assertIn('(m : Formal.Model)', names['Formal.score']['lean_signature'])
        self.assertIn('(x : ℝ)', names['Formal.score']['lean_signature'])
        self.assertIn('Real', ' '.join(s['external']))
        md = trusted.surface_markdown(s)
        self.assertIn('Formal.score', md)
        self.assertIn(names['Formal.score']['lean_signature'], md)
        rep = trusted.render_report(s, 'status line', notes=[])
        self.assertIn('Formal.main', rep)
        self.assertIn(names['Formal.score']['lean_signature'], rep)
        self.assertNotIn('## Attention', rep)

        b = self.run_check('b', src(proof=PROOF_B))
        self.assertTrue(b['passed'], b['problems'])
        self.assertEqual(a['surface']['hash'], b['surface']['hash'], 'a proof change must not change the surface hash')

        c = self.run_check('c', src(scale='(2 * m.σ)', proof="sorry"), stage='statements')
        self.assertNotEqual(a['surface']['hash'], c['surface']['hash'], 'a definition change must change the hash')
        self.assertTrue(c['passed'], c['problems'])

        # a module whose proof uses an unproved lemma of another module: own sorry is empty, axioms show sorryAx
        w = os.path.join(self.tmp, 'a')
        with open(os.path.join(w, 'Formal', 'Other.lean'), 'w') as f:
            f.write('import Mathlib.Data.Real.Basic\nnamespace Formal\ntheorem other (x : ℝ) : x = x := by sorry\nend Formal\n')
        with open(os.path.join(w, 'Formal', 'User.lean'), 'w') as f:
            f.write('import Formal.Other\nnamespace Formal\ntheorem user (x : ℝ) : x = x := other x\nend Formal\n')
        v = self.verifier('sig')
        sig = v.signatures(w, 'Formal/User.lean', ['Formal.user'])
        self.assertTrue(sig['ok'], sig.get('log_tail'))
        self.assertIn('sorryAx', sig['facts']['Formal.user']['axioms'])
        self.assertEqual(sig['own_sorry'], [])
        from workflow.lean.verify import task_verdict
        self.assertEqual(task_verdict(sig, {}, ['Formal.user'], foreign_sorry_ok=True), [])
        self.assertTrue(task_verdict(sig, {}, ['Formal.user']))
        sig2 = v.signatures(w, 'Formal/Other.lean', ['Formal.other'])
        self.assertEqual(sig2['own_sorry'], ['Formal.other'])
        # A duplicate declaration breaks the full build.
        self.assertTrue(v.build_tree(w)['ok'])
        dup = os.path.join(self.tmp, 'dup.lean')
        with open(dup, 'w') as f:
            f.write(Path(w, 'Formal', 'Basic.lean').read_text(encoding='utf-8').replace('end Formal', 'theorem aux : True := trivial\nend Formal'))
        bad = v.build_tree(w, {'Formal/Basic.lean': dup})
        self.assertFalse(bad['ok'])
        self.assertTrue(any('already been declared' in e for e in bad['build']['first_errors']), bad['build'])
        # Batched inspection returns the same facts.
        many = v.signatures_many(w, {'Formal/User.lean': ['Formal.user'], 'Formal/Other.lean': ['Formal.other']})
        self.assertTrue(many['ok'], many.get('reason'))
        self.assertEqual(many['per']['Formal/User.lean']['own_sorry'], [])
        self.assertEqual(many['per']['Formal/Other.lean']['own_sorry'], ['Formal.other'])
        self.assertEqual(many['per']['Formal/User.lean']['facts']['Formal.user']['type_hash'],
                         sig['facts']['Formal.user']['type_hash'])

        d = self.run_check('d', src(scale='sorry', proof='sorry'), stage='statements')
        self.assertFalse(d['passed'])
        self.assertTrue(any('Formal.score uses sorry' in p for p in d['problems']), d['problems'])


if __name__ == '__main__':
    unittest.main()
