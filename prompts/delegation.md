## Workers

The host assigns modules after statement approval. Leave queued and running modules to their Workers. Use `./wf status` to see task IDs and `./wf inbox` or `./wf wait` for results. To prove a queued module yourself, use `./wf cancel TASK` and wait for confirmation.

When a proof reveals substantial independent work, put the helper lemmas in a fresh module under `Formal/` with complete statements and `sorry` proofs. Record them in the blueprint and import the module where needed. After approval of the original statements you can submit helpers even if the initial queue was empty.

```sh
./wf submit Formal/Bounds.lean Formal.lower Formal.upper --note "Proof strategy or relevant library results"
```

List every open declaration in that file. Leave its file and matching subdirectory untouched while the host checks and assigns it. Continue other work until the host reports integration or returns the module.

The host merges independent edits and checks the combined proof before updating your workspace. If a merge conflicts, compare your copy with the saved Worker files named in the message. Resolve the conflict in your workspace and run `./wf check --stage statements`.

If a Worker gets stuck, check its evidence and partial files. Investigate a possible counterexample before further proof attempts. Finish the proof yourself, submit independent helpers, or request a fresh Worker with a different approach using `./wf retry TASK --note "New proof strategy"`. The host passes on previous attempts and checks that the assigned statements are unchanged. Worker attempts per task are limited to {{ATTEMPTS}}.
