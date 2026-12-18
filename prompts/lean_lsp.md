## Lean feedback

Use the `statlean_lsp` tools with absolute paths in this workspace. For repeated edits to one file, use `lean_diagnostic_messages`, `lean_goal` or `lean_term_goal`. Use `lean_hover_info` for signatures and `lean_multi_attempt` to try tactics.
If a tool is unavailable, fails or returns incomplete diagnostics, check the file with `./wf lean <file>`. After an imported module changes, use `./wf build <module>` to rebuild it and `./wf lean <file>` for downstream checks. The open server may still have the previous imports.
