
## Delivery requirements

- Provide a public Lean version of every target. Preserve the source objects, definitions, domains, quantifiers, stated conditions, applicable standing assumptions and every conclusion clause.
- Keep explicit source conditions even when unused. Remove extra assumptions, including derivable ones, and prove any needed consequences internally.
- Explain how each Lean encoding preserves the source meaning. Give a distinct name to any internal variant of a source concept.
- When using a stronger internal theorem, include the Lean derivation of the public version.
- Finish with a successful `lake build`, no `sorry` anywhere in the project and no target axioms beyond `propext`, `Classical.choice` and `Quot.sound`.

## Files

- Write Lean code under `Formal/` and import it through `Formal.lean`. Keep `lakefile.toml`, `lake-manifest.json` and `lean-toolchain` unchanged.
- In `Task/mapping.json`, map each target ID to a list of fully qualified Lean declaration names.
- Keep the proof plan in `blueprint/src/content.tex` and the source correspondence for each clause and binder in `blueprint/fidelity.json`.
- Record ambiguities, suspected source errors and disputed findings in `DEVIATIONS.md` with evidence for your reading.

## Environment

- Search `.lake/packages/mathlib` with `rg`. Use only the external services listed in your session instructions.
- Use `lake build` and `lake env lean <file>` or the session's Lean commands.
