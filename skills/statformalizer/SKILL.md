---
name: statformalizer
description: Formalize statistical results in Lean with StatLean. Use for StatFormalizer setup, proof runs, questions about source fidelity, revisions, troubleshooting and exporting verified projects.
---

# StatFormalizer

In a Formalizer, Worker or Auditor session, follow the assigned role and use `./wf`. Only the user's session starts a run.

Work in the user's project directory. Set `SKILL_DIR` to the absolute directory containing this file. Use the current CLI (`codex` or `claude`) as `BACKEND` unless the user specifies another.

## Read an existing result

Look in `.statformalizer/NAME/`. Use the report named by `workflow.report_file` in `result.json` (`REPORT.html` or `REPORT.md`), the audit records and the recorded commit to explain the source wording, Lean statement and assumptions. The working files in `stable/` may contain later edits. When asked to check proof edits after delivery, refresh the report with `python3 "$SKILL_DIR/run.py" verify "$NAME"`.

## Investigate a concern

For a question, compare the passage and standing assumptions in `input/source/` with the recorded Lean statement, its definitions, `blueprint/fidelity.json` and the audit. Cite the source and Lean locations. Explain any mismatch and its impact before proposing edits. Leave the run intact during discussion.

## Revise a formalization

When the user requests a correction or fresh review of the same source and targets, use `revise`. Clarify only ambiguities that change the intended mathematics. For a different edition or scope, start a new run with the updated input.

Pass one concise question per `--feedback`, naming the result and disputed condition. Include relevant source references. Omit unrelated conversation. If the user wants to switch an active run to revision, stop it gracefully and wait for its checkpoint first.

```sh
python3 "$SKILL_DIR/run.py" revise "$NAME" --feedback "$QUESTION" --accept
```

Follow the new run through verification. Read the approved audit's `revision_responses` and explain each correction or retained reading. Link the new report and identify unresolved questions. Use the new name for further work.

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

Prefer the main TeX file for the requested revision. When its rendered PDF is available, add `--pdf FILE.pdf` to the TeX command. For a PDF alone, pass it as `--source`.

`run` checks the CLI login and prepares the Lean project on first use. Initial setup can use over 12 GB of disk space. Use `init` to resume an interrupted setup. If the session has no CLI login or read-only CLI state, use the CLI's normal approval flow to run from a signed-in terminal. If unavailable, give the user the exact terminal command.

Loogle and LeanExplore are enabled by default and require network access from proof sessions. For local-only library search, add `--no-loogle --no-leanexplore`. Lean LSP MCP is optional and can be disabled with `--no-lean-lsp`.

Start one run and wait for completion. Link the statement preview in the run folder when it appears and keep the run going. Label pending proofs and any unresolved review findings. There is no default run deadline. Pass `--wall-s SECONDS` when the user requests a time limit. The host manages all proof and audit sessions.

```sh
python3 "$SKILL_DIR/run.py" run --source "$SOURCE" --target "$TARGET" --backend "$BACKEND" --accept
```

Read `result.json` and, after delivery, `acceptance.json` in the printed run directory. Report the completed targets, audit findings, mechanical recheck and any unresolved issues. Give the run name and link to `stable/` and any current report. For partial results, identify proved declarations, verified counterexamples and open targets. For verified counterexamples, also link to `COUNTEREXAMPLE.md` in the run folder.

If the report includes **View changes**, summarize the changes from the version shown. If `stable/DEVIATIONS.md` records a change to the author's proof strategy, briefly explain the reason and link to the note.

## Export for submission

When the user requests a clean copy, run `python3 "$SKILL_DIR/run.py" export "$NAME"`. Use `export --all` for all runs with a current verified report. Link the resulting `formalizations/NAME/` with its `lean/` project and reader. Export uses the verified commit. If the user wants to include new proof edits, verify them first.

Add `--include-blueprint` for the proof plan and correspondence. Add `--include-evidence` only when requested because it includes the source and audits. To recheck that copy, use `verify "formalizations/$NAME"`. Preserve local edits by exporting to a different parent with `--output DIR`.

## Troubleshoot or resume a run

Check the run status and latest diagnostics first. Let the host handle session restarts while it is running.

- For setup failures, run `doctor` and repair the reported dependency or resume initialization with `init`.
- For a missing or broken display, check the saved data. Recreate a delivered or partial reader with `python3 "$SKILL_DIR/run.py" report "$NAME"`. A wrong transcription or link in the data requires `revise`.
- For an interrupted or partial run, use `python3 "$SKILL_DIR/run.py" resume "$NAME" --accept`. Add `--feedback "$SUGGESTION"` for proof strategy only. Follow the new run directory and check for drafts outside the checkpoint.
- For `needs_review`, read `review_reason` and the latest findings. Resolve missing evidence with the user if needed and pass the agreed issues to `revise`.
