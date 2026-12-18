For each hypothesis in the audit note, check whether the assumptions can hold together, whether the conclusion follows trivially and whether the source meaning is preserved. Distinguish a vacuous premise from a condition the proof can omit. Check any example against the complete proposition, including both sides of an equivalence.

For `PASS`, include exactly one entry in `reviewed_hypotheses` per flagged binder. Use its full declaration name and one-based binder number from `.audit/facts.md`. Use `retain` for a justified unused condition and `resolved` when the proof now uses it. Cite the source and explain briefly why the statement retains its meaning.

    {"declaration":"Formal.bound","binder":3,"decision":"retain","reason":"The lemma states positivity explicitly. The proof establishes the bound even at zero.","source":"Lemma 2, p. 5"}
