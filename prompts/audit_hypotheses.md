For each hypothesis in the audit note, check whether the assumptions can hold together, whether the conclusion follows trivially and whether the source meaning is preserved. Distinguish a vacuous premise from a condition the proof can omit. Check any example against the complete proposition, including both sides of an equivalence.

For `PASS`, include exactly one entry in `reviewed_hypotheses` per flagged binder. Use its full declaration name and one-based binder number from `.audit/facts.md`. Cite the source and explain why the statement retains its meaning. Follow the audit note's effective-use labels. Use `retain` for a justified condition marked `unused`, even if the proof passes it to a lemma. Use `resolved` only for `now used`.

    {"declaration":"Formal.bound","binder":3,"decision":"retain","reason":"The lemma states positivity explicitly. The proof establishes the bound even at zero.","source":"Lemma 2, p. 5"}
