"""Check the sandbox and declaration inspector against real Lean."""
import os
import sys
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
from lean_fixture import RealLeanCase  # noqa: E402
from workflow.common import atomic_json  # noqa: E402
from workflow.lean.verify import facts_markdown, task_verdict  # noqa: E402
from workflow.review import fidelity  # noqa: E402

GOOD = """import Mathlib.Tactic.Linarith
import Mathlib.Data.Real.Basic
namespace Formal
theorem good (x : ℝ) (h : 0 ≤ x) (unused : x ≤ 5) : 0 ≤ x + x := by linarith
end Formal
"""


class RealVerify(RealLeanCase):
    def test_library_docs_stop_at_imported_declarations(self):
        source = """import Mathlib.MeasureTheory.Measure.Typeclasses.Probability
open MeasureTheory
namespace Formal
variable {Ω : Type*} [MeasurableSpace Ω] (μ : Measure Ω) [IsProbabilityMeasure μ]
theorem total : μ Set.univ = 1 := measure_univ
end Formal
"""
        w = self.workspace('docs', source, {'T1': ['Formal.total']})
        plan = 'blueprint/src/content.tex'
        os.makedirs(os.path.join(w, 'blueprint/src'))
        with open(os.path.join(w, plan), 'w') as f:
            f.write('My proof plan')
        result = self.verifier('docs').check(w, 'final')
        self.assertEqual(result['blueprint'], {plan: 'My proof plan'})
        self.assertTrue(result['passed'], (result['problems'], result['inspect_log_tail']))
        self.assertIn('IsProbabilityMeasure', result['facts']['Formal.total']['signature'])
        docs = {e['name']: e for e in result['library']}
        prob = docs['MeasureTheory.IsProbabilityMeasure']
        self.assertIn('probability measure', prob['doc'])
        self.assertIn('measure_univ', prob['source'])
        self.assertTrue(prob['source'].startswith('class '))
        self.assertEqual(prob['owners'], ['Formal.total'])
        self.assertNotIn('MeasureTheory.OuterMeasure', docs)
        theorem = docs['MeasureTheory.IsProbabilityMeasure.measure_univ']
        self.assertNotIn('source', theorem)
        self.assertIn('Set.univ', theorem['signature'])

    def test_good_passes_and_reports_unused(self):
        w = self.workspace('good', GOOD, {'T1': ['Formal.good']})
        row = {'decl': 'Formal.good', 'classification': 'Source'}
        entry = {'book': 'Test lemma', 'clauses': [dict(row, clause='0 ≤ x + x', evidence='nonnegative sum')],
                 'hypotheses': [dict(row, binder=i, evidence=evidence)
                                for i, evidence in enumerate(('real x', '0 ≤ x', 'x ≤ 5'), 1)]}
        atomic_json(os.path.join(w, fidelity.PATH), {'T1': entry})
        os.makedirs(os.path.join(w, 'blueprint/src'))
        with open(os.path.join(w, 'blueprint/src/content.tex'), 'w') as f:
            f.write(r'\begin{lemma}\label{good}\lean{Formal.good}For $0\le x\le 5$, $0\le x+x$.\end{lemma}'
                    r'\begin{proof}Add the two lower bounds.\end{proof}')
        r = self.verifier('good').check(w, 'final')
        self.assertTrue(r['passed'], r['problems'])
        binders = {b['name']: b for b in r['facts']['Formal.good']['binders']}
        self.assertFalse(binders['unused']['effectively_used'])
        self.assertTrue(binders['h']['effectively_used'])
        self.assertIn('NO', facts_markdown(r))
        self.assertEqual(fidelity.problems(r, [{'id': 'T1'}]), [])
        r['fidelity']['T1']['hypotheses'].pop()
        self.assertIn('omits binder 3 (unused)', str(fidelity.problems(r, [{'id': 'T1'}])))

    def test_sorry_final_fails_statements_passes(self):
        w = self.workspace('s', GOOD.replace('by linarith', 'by sorry'), {'T1': ['Formal.good']})
        v = self.verifier('s')
        self.assertFalse(v.check(w, 'final')['passed'])
        self.assertTrue(v.check(w, 'statements')['passed'])

    def test_transitive_sorry_fails(self):
        src = GOOD.replace('namespace Formal\n', 'namespace Formal\ntheorem aux : (1:ℝ) = 1 := by sorry\n')
        src = src.replace('by linarith', 'by have := aux; linarith')
        r = self.verifier('t').check(self.workspace('t', src, {'T1': ['Formal.good']}), 'final')
        self.assertFalse(r['passed'])
        self.assertTrue(any('sorry' in p for p in r['problems']))

    def test_axiom_fails(self):
        src = GOOD.replace('namespace Formal\n', 'namespace Formal\naxiom cheat : False\n').replace('by linarith', 'cheat.elim')
        r = self.verifier('a').check(self.workspace('a', src, {'T1': ['Formal.good']}), 'statements')
        self.assertFalse(r['passed'])
        self.assertTrue(any('non-standard axioms' in p for p in r['problems']))

    def test_missing_target_fails(self):
        r = self.verifier('m').check(self.workspace('m', GOOD, {'T1': []}), 'final')
        self.assertFalse(r['passed'])
        self.assertTrue(any('no declaration' in p for p in r['problems']))

    def test_orphan_module_fails(self):
        w = self.workspace('o', GOOD, {'T1': ['Formal.good']})
        with open(os.path.join(w, 'Formal.lean'), 'a') as f:
            f.write('\n/-\nimport Formal.Orphan\n-/\n')
        with open(os.path.join(w, 'Formal', 'Orphan.lean'), 'w') as f:
            f.write('theorem bad : False := by sorry\n')
        r = self.verifier('o').check(w, 'final')
        self.assertFalse(r['passed'])
        self.assertTrue(any('not reached' in p for p in r['problems']))

    def test_silent_placeholder_outside_target(self):
        source = ('theorem complete : True := trivial\n'
                  'set_option warn.sorry false in\ntheorem unfinished : False := by sorry\n')
        w = self.workspace('silent', source, {'T1': ['complete']})
        v = self.verifier('silent')
        self.assertTrue(v.check(w, 'statements')['passed'])
        r = v.check(w, 'final')
        self.assertEqual(r['build']['sorry_warnings'], 0)
        self.assertNotIn('sorryAx', r['facts']['complete']['axioms'])
        self.assertIn('unfinished uses sorry', str(r['problems']))
        self.assertFalse(r['passed'])

    def test_target_must_be_a_local_theorem(self):
        source = 'def claim : Prop := True\ntheorem result : claim := trivial\n'
        w = self.workspace('kind', source, {'T1': ['result', 'claim', 'Nat.le_refl']})
        v = self.verifier('kind')
        for stage in ('statements', 'final'):
            r = v.check(w, stage)
            self.assertFalse(r['passed'])
            for name in ('claim', 'Nat.le_refl'):
                self.assertIn(name + ': each target', str(r['problems']))
        atomic_json(Path(w, 'Task/mapping.json'), {'T1': ['result']})
        self.assertTrue(v.check(w, 'final')['passed'])

    def test_lakefile_change_fails(self):
        w = self.workspace('l', GOOD, {'T1': ['Formal.good']})
        with open(os.path.join(w, 'lakefile.toml'), 'a') as f:
            f.write('\n# changed\n')
        r = self.verifier('l').check(w, 'final')
        self.assertTrue(any('lakefile.toml was modified' in p for p in r['problems']))

    def test_statement_change_detected(self):
        w = self.workspace('c', GOOD.replace('by linarith', 'by sorry'), {'T1': ['Formal.good']})
        v = self.verifier('c')
        stub = v.signatures(w, 'Formal/Basic.lean', ['Formal.good'])
        self.assertTrue(stub['ok'])
        changed = os.path.join(self.tmp, 'changed.lean')
        with open(changed, 'w') as f:
            f.write(GOOD.replace('(h : 0 ≤ x)', '(h : 0 < x)'))
        sig = v.signatures(w, 'Formal/Basic.lean', ['Formal.good'], overlay={'Formal/Basic.lean': changed})
        self.assertTrue(any('statement changed' in p for p in task_verdict(sig, stub['facts'], ['Formal.good'])))
        ok = os.path.join(self.tmp, 'ok.lean')
        with open(ok, 'w') as f:
            f.write(GOOD)
        sig2 = v.signatures(w, 'Formal/Basic.lean', ['Formal.good'], overlay={'Formal/Basic.lean': ok})
        self.assertEqual(task_verdict(sig2, stub['facts'], ['Formal.good']), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
