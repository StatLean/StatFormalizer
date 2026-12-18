---
name: statformalizer
description: Formalize statistical results from papers, books or notes in Lean with StatLean. Use for StatFormalizer setup, proof runs and questions about source fidelity or saved verification reports. Export verified results for submission on request.
---

# StatFormalizer

In a Formalizer, Worker or Auditor session, follow the assigned role and use `./wf`. Only the user's session starts a run.

Work in the user's project directory. Set `SKILL_DIR` to the absolute directory containing this file. Use the current CLI (`codex` or `claude`) as `BACKEND` unless the user specifies another.

## Read an existing result

Look in `.statformalizer/NAME/`. Use the report named by `workflow.report_file` in `result.json` (`REPORT.html` or `REPORT.md`), the audit records and the recorded commit to explain the source wording, Lean statement and assumptions. The working files in `stable/` may contain later edits. For a delivered run, verify proof edits and refresh the report with `python3 "$SKILL_DIR/run.py" verify "$NAME"`.

## Check setup or preview a task

Keep automatic scheduling unless the user requests a budget or Worker ceiling. Pass the requested options to `doctor` and `run`, such as `--memory 32GiB` or `--memory 60%`, `--cpu 50%` and `--workers 2`. Budgets guide new launches. On `resume`, keep the saved settings unless the user requests changes.

Use `doctor` for setup checks. For a requested preview, use `dry-run` with the source and targets. It simulates the workflow without Lean or model calls.

```sh
python3 "$SKILL_DIR/run.py" doctor --backend "$BACKEND"
python3 "$SKILL_DIR/run.py" dry-run --source "$SOURCE" --target "$TARGET" --backend "$BACKEND"
```

## Formalize a result

For a whole paper, list the results in the main text and appendices. Check the list against the source for omissions, including individual parts of a result.

Locate each requested statement and check that its definitions and standing assumptions are available. Check the rendered pages for missing formulas in extracted text. Clarify any ambiguity that changes the mathematical scope. Pass each result as a separate `--target` in the same run.

`run` checks the CLI login and prepares the Lean project on first use. Initial setup can use over 12 GB of disk space. Use `init` to resume an interrupted setup. If the session has no CLI login or read-only CLI state, use the CLI's normal approval flow to run from a signed-in terminal. If unavailable, give the user the exact terminal command.

Loogle and LeanExplore receive search queries by default. For local-only library search, add `--no-loogle --no-leanexplore`. Lean LSP MCP is optional and can be disabled with `--no-lean-lsp`.

Start one run and wait for completion. There is no default run deadline. Pass `--wall-s SECONDS` when the user requests a time limit. The host manages all proof and audit sessions.

```sh
python3 "$SKILL_DIR/run.py" run --source "$SOURCE" --target "$TARGET" --backend "$BACKEND" --accept
```

Read `result.json` and, after delivery, `acceptance.json` in the printed run directory. Report the completed targets, audit findings, mechanical recheck and any unresolved issues. Give the run name and link to `stable/` and any current report. For partial results, identify proved declarations, verified counterexamples and open targets. For verified counterexamples, also link to `COUNTEREXAMPLE.md` in the run folder. If only report rendering fails, retry with `python3 "$SKILL_DIR/run.py" report "$RUN_DIR"`.

If `stable/DEVIATIONS.md` records a change to the author's proof strategy, briefly explain the reason and link to the note.

## Export for submission

When the user requests a clean copy, run `python3 "$SKILL_DIR/run.py" export "$NAME"`. Use `export --all` for all runs with a current verified report. Link the resulting `formalizations/NAME/` with its `lean/` project and reader. Export uses the verified commit. If the user wants to include new proof edits, verify them first.

Add `--include-blueprint` for the proof plan and correspondence. Add `--include-evidence` only when requested because it includes the source and audits. To recheck that copy, use `verify "formalizations/$NAME"`. Preserve local edits by exporting to a different parent with `--output DIR`.

## Resume a run

For an interrupted or partial run, use `python3 "$SKILL_DIR/run.py" resume "$RUN_DIR" --backend "$BACKEND" --accept`. Follow the new run directory. Check the old session files for any drafts the checkpoint did not include.
