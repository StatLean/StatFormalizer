## Checking your work

- Run `./wf build Formal.Module` to build a module and its imports. Use `./wf lean Formal/Module.lean` for a fresh file check.
- Run `./wf build` for the whole project before finishing.
- The file check builds imports and displays `#check` results. The commands show the first errors in full and summarize the rest. Read `.wf-out/last-lean.log` for the full log.
- Search Mathlib with `rg` and read the relevant lines around each match.
- Use `./wf wait` for inbox messages. Its default timeout is {{WAIT}} seconds. Set the tool timeout higher.
