## Checking your work

- Run `./wf build Formal.Module` to build a module and its imports. Use `./wf lean Formal/Module.lean` for a fresh file check.
- Run `./wf build` for the whole project before finishing.
- The file check builds imports and displays `#check` results. The commands show the first errors in full and summarize the rest. Read `.wf-out/last-lean.log` for the full log.
- Use `./wf status` for the last checkpoint and `./wf status --details` for individual declarations and tasks. When an inbox message summarizes a longer report, open the linked evidence before acting on it.
- Use `./wf wait` for inbox messages. Its default timeout is {{WAIT}} seconds. Set the tool timeout higher.
