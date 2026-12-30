## Lean style

Give declarations and modules descriptive mathematical names. Avoid names based on paper numbering or proof-step indices.

- Use `snake_case` for theorems and lemmas.
- Use `UpperCamelCase` for types, structures, predicates and file names.
- Use `lowerCamelCase` for functions returning data and for other values.

Name theorems after their conclusions, adding hypotheses with `_of_` when useful. When uncertain, consult the [Mathlib naming conventions](https://mathlib.org/contribute/naming.html).

Extract self-contained lemmas at natural points in the author's argument. Prefer standard mathematical objects. Give each helper only the assumptions it needs and generalize it when straightforward.
