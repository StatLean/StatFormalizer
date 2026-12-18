Describe explicit task restrictions in the item's optional `task_scope` field, separate from `book_text`. List the one-based numbers of binders introduced by those restrictions in `task_binders`, using the order in `.audit/facts.md`. Use `[]` for a restriction without a corresponding binder. A restriction without authorization in the task is `Drift`.

In `items`, list each target declaration, local definition, structure and instance in `.audit/surface.md` exactly once. Use the full Lean names. This example shows a single target with no local dependencies.

```json
{
  "verdict": "PASS",
  "summary": "The public declaration covers the entire lemma.",
  "reviewed_targets": ["T1"],
  "items": [
    {
      "name": "Formal.square_nonneg",
      "verdict": "ok",
      "classification": "Source",
      "book_ref": "Lemma 1, p. 2",
      "book_text": "For every real x, the square of x is nonnegative."
    }
  ],
  "findings": []
}
```

For `Source`, transcribe the relevant statement or definition in `book_text`. For `Encoding`, cite the concept represented and explain the representation in `book_text`. Use `\\(...\\)` for inline LaTeX and `\\[...\\]` for displayed equations in JSON. Mark a confirmed discrepancy `mismatch` and an unresolved item `open`.
