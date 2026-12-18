<h1 align="center">CLI guide</h1>

<p align="center">Run StatFormalizer from a terminal or a script.</p>

<p align="center">
  <a href="../README.md"><img src="img/home.svg" alt="Home"></a>
  <a href="cli.md"><img src="img/cli-guide-active.svg" alt="CLI guide"></a>
  <a href="configuration.md"><img src="img/configuration.svg" alt="Configuration"></a>
  <a href="workflow.md"><img src="img/workflow-guide.svg" alt="Workflow"></a>
</p>

<p align="center">
  <a href="#check-your-setup">Setup</a>&nbsp;·
  <a href="#formalize-a-result">Run</a>&nbsp;·
  <a href="#resume-a-run">Resume</a>&nbsp;·
  <a href="#verify-proof-edits">Verify</a>&nbsp;·
  <a href="#export-for-submission">Export</a>&nbsp;·
  <a href="#render-a-saved-report">Reports</a>&nbsp;·
  <a href="#manage-skill-links">Skill links</a>
</p>

Run the commands below from the **StatFormalizer folder** containing `install.py`.
You can use the CLI directly without installing the skill.

The CLI defaults to Codex. For Claude Code, add `--backend claude` to `doctor`
and `run`, or [save the setting](configuration.md#model-and-time-limits).
The skill uses your current coding agent.

## Check your setup

`doctor` checks the [required tools](../README.md#quick-start), your coding
agent’s login and the resources available for proofs.

```sh
python3 -m workflow.cli doctor
```

<details>
<summary>Setup messages and troubleshooting</summary>

| Message | What to do |
| --- | --- |
| `Project not initialized` | Start your first run or [prepare Lean in advance](configuration.md#lean-dependencies). |
| `Project build incomplete` | Run `python3 -m workflow.cli init` again with the same library options. |
| `elan`, `lean` or `lake` missing | After installing elan with the official script, run `. "$HOME/.elan/env"` and restart your coding agent from that terminal. |
| `Optional tool missing` | Poppler provides `pdftotext` and `pdftoppm` for PDFs. Ripgrep provides `rg` for local searches. |
| `Lean LSP MCP unavailable` | Proof sessions can use Lean directly. See [interactive Lean feedback](configuration.md#interactive-lean-feedback). |
| `CLI login: check with …` | Check your login with `codex login status` or `claude auth status` in the terminal where you plan to run StatFormalizer. |

If Codex cannot write to its state directory, run `doctor` from a signed-in
terminal with write access to that directory.

</details>

## Formalize a result

This command formalizes Proposition 1 from the [included example](../examples/credible-set.md).
The first run prepares Lean, Mathlib and StatLean.

```sh
python3 -m workflow.cli run --source examples/credible-set.md --target "Proposition 1" --accept
```

| Option | What it does |
| --- | --- |
| `--source FILE` | Reads your paper from a PDF, Markdown, plain text or TeX file. |
| `--target LABEL` | Selects a result by label or description. Repeat it for related results. |
| `--accept` | Rebuilds a copy of the project and [repeats the Lean checks](workflow.md#when-the-project-is-checked-again) before delivery. The skill includes this option automatically. |

This command selects a lemma and two parts of a theorem from the same paper.

```sh
python3 -m workflow.cli run --source /path/to/paper.pdf \
  --target "Lemma 3.1" --target "Theorem 3.2, parts (i) and (ii)" --accept
```

### Find your results

The CLI prints the run folder after `Run:`. If the path ends in
`.statformalizer/proposition-1/`, use `proposition-1` for `NAME` below.
Open `REPORT.html` there to see [which results passed](workflow.md#results)
in a delivered or partial run.

The CLI creates `.statformalizer/` in the directory where you run it. The skill
uses your paper folder. To work with a run from another directory, replace
`NAME` with its full path, such as `/path/to/paper/.statformalizer/proposition-1`.

| Goal | After `python3 -m workflow.cli` |
| --- | --- |
| Continue unfinished work | [`resume NAME --accept`](#resume-a-run) |
| Check a proof you edited after delivery | [`verify NAME`](#verify-proof-edits) |
| Share a verified project | [`export NAME`](#export-for-submission) |
| Recreate a report from saved results | [`report NAME`](#render-a-saved-report) |

<details>
<summary>Test the setup without running Lean or calling a model</summary>

A dry run simulates the workflow with Python, Git and rsync. Add `--verbose`
to inspect the simulated Formalizer prompt.

```sh
python3 -m workflow.cli dry-run --source examples/credible-set.md --target "Proposition 1"
```

</details>

<details>
<summary>Run names, output location and source formats</summary>

- **Run name.** Use `--id NAME` to choose an unused name. Otherwise
  StatFormalizer generates one and adds a number if needed.
- **Location.** Set `LW_ROOT` to the absolute path of your paper folder to
  keep runs and exports there. Use the same setting for later commands.
- **TeX.** Use literal `\input{...}` and `\include{...}` paths relative to the
  main file. If macros load the files, use the compiled PDF.
- **Prepared tasks.** Use `--task DIR` in place of `--source` and `--target`
  for a folder containing `targets.json`, `PROBLEM.md` and `source/`.

</details>

## Resume a run

Use `resume` after an interruption, timeout or partial result. Press Ctrl-C
if you need to stop an active run.

```sh
python3 -m workflow.cli resume NAME --accept
```

StatFormalizer starts a new run alongside the original using the latest
[checkpoint](workflow.md#checkpoints-and-recovery). Use the **new run name**
for subsequent commands. The previous backend, model, search and scheduling
settings carry over unless you override them or supply a new configuration.
To limit the new run, pass `--wall-s` again.

<a id="recheck-a-saved-project"></a>

## Verify proof edits

If you edited a proof in `.statformalizer/NAME/stable/` after delivery, run
`verify` before exporting. Otherwise, [export directly](#export-for-submission).

```sh
python3 -m workflow.cli verify NAME
```

You can replace a proof with a shorter one and reuse the
[approval for the statement](workflow.md#what-an-approval-covers). Lean checks
the new proof. StatFormalizer checks that the approved claim, definitions and
links to the source still match. On success, it commits the edits in `stable/`
and updates the report.

If you changed the source, theorem statement or a definition it relies on,
[start a new run](#formalize-a-result) so the Auditor can review the change.

<details>
<summary>What happens if a check fails?</summary>

A failed recheck blocks export. The previous report moves to
`report/previous/`, while `result.json` retains the original run status.
Check the command output for the failure. Fix proof errors and retry `verify`.
If the new proof leaves an assumption unused and the saved audit does not
cover it, `verify` stops. Restore the previous proof and rerun `verify`, or
[start a new run](#formalize-a-result) for a fresh review.

</details>

## Export for submission

Replace `proposition-1` with your run name, or use `--all` to export every
run with a current verified report.

```sh
python3 -m workflow.cli export proposition-1
```

Share the [export folder](../README.md#3-export-a-verified-result),
`formalizations/proposition-1/` in this example. Your collaborator can open
`REPORT.html` offline and run `lake build` inside `lean/` to check the proofs.
The first build may download Lean and library dependencies.

Export uses the last verified version. To include later changes,
[verify the edits](#verify-proof-edits) first.

| Goal | Add to the export command |
| --- | --- |
| Replace the HTML report with `REPORT.md` | `--report-format md` |
| Include the proof plan and links between the source and Lean in `blueprint/` | `--include-blueprint` |
| Include the blueprint, original input, approvals and verification records | `--include-evidence` |
| Choose another parent folder for the export | `--output DIR` |

**Sharing evidence also shares your original source.** Check `evidence/`
before sending the export. For copies exported with `--include-evidence`,
this command checks the report, evidence and Lean proofs in a temporary folder.

```sh
python3 -m workflow.cli verify formalizations/proposition-1
```

You can refresh an unchanged export in place. If you edited the exported files
or added other files, choose a new folder with `--output DIR`.

## Render a saved report

`report` recreates the report from saved results without rerunning Lean.
Use it to restore `REPORT.html` or add a Markdown copy to the run folder.

```sh
python3 -m workflow.cli report NAME
python3 -m workflow.cli report NAME --format md
```

To request Markdown for a new run or export, use `--report-format md`.
For runs with verified counterexamples, either command above also regenerates
`COUNTEREXAMPLE.md` alongside the report.

<details>
<summary>Customize the HTML report</summary>

Copy [the HTML template](../templates/report.html) and keep one `{{REPORT_JSON}}`
marker in the `application/json` script element. Display evidence as text.
Pass `--report-template FILE` for a new run or `--template FILE` for a saved report.

```sh
python3 -m workflow.cli report NAME --template templates/report.html
```

The default template renders LaTeX offline with [KaTeX](../templates/vendor/katex/LICENSE).
Unsupported formulas remain readable as text.

</details>

## Manage skill links

The installer creates a symbolic link to the [StatFormalizer skill](../skills/statformalizer/SKILL.md)
for each agent it finds on `PATH`. Open a new session after linking.

| Goal | Command |
| --- | --- |
| Link the skill to all detected agents | `python3 install.py` |
| Link the skill to Codex CLI only | `python3 install.py codex` |
| Link the skill to Claude Code only | `python3 install.py claude` |
| Remove this installation’s links | `python3 install.py --uninstall` |

<details>
<summary>Link locations and moving the folder</summary>

| Agent | Default link | Custom location |
| --- | --- | --- |
| Codex CLI | `~/.codex/skills/statformalizer` | `$CODEX_HOME/skills/statformalizer` |
| Claude Code | `~/.claude/skills/statformalizer` | `$CLAUDE_CONFIG_DIR/skills/statformalizer` |

Before moving the repository, run `python3 install.py --uninstall`.
Then run `python3 install.py` in the new folder.

</details>
