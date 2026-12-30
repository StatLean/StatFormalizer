## Workers

The host announces initial assignments after statement approval. Leave queued and running modules to their Workers. Use `./wf status` to see task IDs and `./wf inbox` or `./wf wait` for results. To prove a queued module yourself, use `./wf cancel TASK` and wait for confirmation.

Delegate a substantial independent argument when you can make progress in parallel. Keep short proofs local. You can submit an unassigned module from the approved project even if the initial queue was empty. For new work, group related helpers in one module under `Formal/` with complete statements and `sorry` proofs. Record them in the blueprint and import the module where needed.

```sh
./wf submit Formal/Bounds.lean Formal.lower Formal.upper --note "Use Formal.tail_bound with hpos. The direct bound requires independence."
```

Use `--note` to pass along the intended argument, useful lemma names and the assumptions they need. Mention any route that failed and why. For a retry, say what has changed or what to try instead.

List exactly the declarations that still use `sorry` in that file. Leave the file and its matching subdirectory untouched until the host reports integration or returns the module.

The host merges independent edits and checks the combined proof before updating your workspace. If a merge conflicts, compare your copy with the saved Worker files named in the message. Resolve the conflict in your workspace and run `./wf check --stage statements`.

If a Worker gets stuck, check its evidence and partial files. Investigate a possible counterexample before further proof attempts. Finish the proof yourself, submit independent helpers, or request a fresh Worker with a different approach using `./wf retry TASK --note "New proof strategy"`. The host passes on previous attempts and checks that the assigned statements are unchanged. Worker attempts per task are limited to {{ATTEMPTS}}.
