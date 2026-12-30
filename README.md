<h1 align="center">StatFormalizer</h1>

<p align="center">Formalize statistical results in Lean 4 and compare each statement with your paper.</p>

<p align="center">
  <a href="#quick-start"><img src="docs/img/quick-start.svg" alt="Quick start"></a>
  <a href="#how-it-works"><img src="docs/img/how-it-works.svg" alt="How it works"></a>
  <a href="#documentation"><img src="docs/img/documentation.svg" alt="Documentation"></a>
  <a href="docs/cli.md"><img src="docs/img/cli-guide.svg" alt="CLI guide"></a>
</p>

StatFormalizer is a skill for **Codex CLI** and **Claude Code**. Given a paper
and a theorem number, it translates the statement into Lean and searches
for a proof. It uses the author’s argument as a guide and may find a
different proof of the same statement.

An **interactive report** displays the source text and the Lean statement
side by side. You can review the formalization offline without writing Lean code.

**[Open the interactive report](https://statlean.github.io/StatFormalizer/#t0/0/b14)** · [Offline HTML](docs/index.html)

[![The words “a measurable graph” and the matching Lean assumption hG highlighted side by side, with the definition and proof usage below.](docs/img/credible-set.png)](https://statlean.github.io/StatFormalizer/#t0/0/b14)

The report opens with **a measurable graph** and its Lean counterpart
`hG` highlighted. Select **Proof** to see where the argument uses it.

## Why StatFormalizer?

- **Check the translation.** A separate AI session compares the Lean statement and
  its definitions with your paper. Lean checks the proof of that statement.
- **Inspect assumptions.** Select a Lean assumption to see why it appears
  and whether the proof uses it.
- **Work in parallel.** Additional sessions can prove independent lemmas
  while the main proof is in progress.
- **Share a reproducible result.** Coauthors can rebuild the exported project
  with the same Lean and library versions.

## Quick start

### 1. Install the skill

On macOS or Linux, sign in to Codex CLI or Claude Code. Install **Python 3.9
or later**, Git, rsync and [elan](https://lean-lang.org/install/manual/),
the version manager for Lean. Poppler is optional for extracting text and
page images from PDFs.

<details>
<summary>macOS · Install tools with Homebrew</summary>

```sh
brew install python git rsync elan-init
brew install poppler  # Optional for PDF input
```

</details>

<details>
<summary>Ubuntu or Debian · Install tools with apt</summary>

```sh
sudo apt update
sudo apt install python3 git rsync curl ca-certificates
sudo apt install poppler-utils  # Optional for PDF input
```

Run the [elan installer](https://lean-lang.org/install/manual/) as your regular user.

```sh
curl -fsSL https://elan.lean-lang.org/elan-init.sh | sh -s -- -y --default-toolchain none
. "$HOME/.elan/env"
```

</details>

Clone StatFormalizer and install the skill.

```sh
git clone https://github.com/StatLean/StatFormalizer.git
cd StatFormalizer
python3 install.py
```

The installer [links the skill](docs/cli.md#manage-skill-links) to each
supported agent on your `PATH`. Keep the StatFormalizer folder in place
and use the same installation for all your papers.

StatFormalizer sets up the Lean project for you. The first run can use
**more than 12 GB** of disk space for Lean, Mathlib and
[StatLean](https://github.com/StatLean/Stat-Lean). Proof and review sessions
count toward your coding agent’s usage quota.

<details>
<summary>Try the included example</summary>

Start a new agent session in the StatFormalizer folder. A dry run simulates
the workflow without requiring Lean or starting additional model sessions.

> Use StatFormalizer to dry-run Proposition 1 in examples/credible-set.md.

For a real proof, ask the same agent to formalize Proposition 1 in
`examples/credible-set.md` with a two-hour limit. You can also
[inspect the example output](#example-output).

</details>

### 2. Formalize a result from your paper

Start a new Codex CLI or Claude Code session **in your paper folder**.
Specify the file (PDF, TeX, Markdown or plain text), the result and any
parts to include.

By default, proof sessions may send search terms to Loogle and LeanExplore.
For [local searches](docs/configuration.md#library-search), add “Use only
local library search” to your request.

> Use StatFormalizer to formalize Theorem 3.2 in paper.pdf, including parts (i) and (ii).
> Set a two-hour limit for the run. Verify the result and link me to the report.

Runs have no time limit by default. The [two-hour limit](docs/configuration.md#model-and-time-limits)
in this example starts after setup and includes the review. Final checks can
finish later.

### 3. Inspect the report

Your agent gives you the run name (`NAME`) and links to the report at
`.statformalizer/NAME/REPORT.html` when available. You can inspect a
preview while work continues and refresh it when the run ends.

Select a linked phrase and open **Explanation** to see how Lean represents
it. **View changes** highlights revisions to the statement, its definitions
and its links to the paper since the AI reviewer’s first approval.

<details>
<summary>What if the run stops or a statement looks wrong?</summary>

| Situation | What to ask your agent |
| --- | --- |
| **Needs review** | Explain the unresolved findings in run NAME and suggest a correction. |
| **Partial** | Show me which results were proved, which have verified counterexamples and which remain open. |
| Interrupted or unfinished work | Resume NAME with a new two-hour limit and tell me the new run name. |
| A questionable assumption | Trace this assumption to the paper and explain how it affects the result. |

[Resume](docs/cli.md#resume-a-run) continues from a checkpoint. Specify a
new time limit if you want one. [Revise](docs/cli.md#revise-a-formalization)
requests a fresh review of the interpretation. Both preserve the original run.

</details>

### 4. Export a verified result

When the report shows **Verified**, replace `NAME` with the run name your
agent provided.

> Use StatFormalizer to export NAME for submission.

Share `formalizations/NAME/`, which contains the report and Lean project
from the same verified version. Keep `.statformalizer/` private because it
contains the paper, prompts and session logs.

```text
your-paper/
├── paper.pdf
├── .statformalizer/NAME/       # Private run files and logs
└── formalizations/NAME/        # Share this folder
    ├── REPORT.html             # Open in a browser
    └── lean/                   # Lean project and proofs
```

Coauthors can open the report in a browser and run `lake build` inside
`lean/` to rebuild the proofs. To let them [check the project against the
saved audit records](docs/cli.md#verify-an-export-with-evidence), ask for an
export with evidence. **This also shares your original source.**

## How it works

The **Formalizer** writes the Lean statement. The **Auditor** compares its
assumptions, definitions and conclusions with the paper and can request
corrections. Once the Auditor approves the statement, the run continues
automatically.

The Formalizer can delegate groups of lemmas to **Workers** and records
substantial changes to the author’s proof strategy in `DEVIATIONS.md`.
StatFormalizer checks each contribution against the approved statements
and builds the complete project with Lean.

<p align="center">
  <a href="docs/workflow.md#architecture">
    <img src="docs/img/architecture.svg" alt="The Auditor can request revisions. Once the statement is approved, the Formalizer and optional Workers build the proof. Lean checks it before StatFormalizer delivers the project and report.">
  </a>
</p>

StatFormalizer builds on the hypothesis-disciplined formalization workflow
introduced in [Wei et al. (2026)](https://arxiv.org/abs/2606.20642), extending
it to the formalization and interactive review of statistical research papers.

## Example output

The [credible set example](examples/credible-set.md) illustrates why the
choice of probability measure matters. Open the [conclusion **P(G) ≥ 1 − γ**](https://statlean.github.io/StatFormalizer/#t0/0/c1)
in the report. The Lean expression `π ⊗ₘ K` denotes the joint law of the
parameter and the data.
The coverage bound averages over the prior. A bound for every fixed
parameter would be stronger.

<details>
<summary>How to read the report</summary>

| Question | Where to look |
| --- | --- |
| How does a source phrase translate into Lean? | **Explanation** for the selected phrase or name |
| Which quantities can a constant depend on? | Select its linked symbol in the report to inspect its type and quantifier order |
| Which assumptions does the proof use? | **Parameters** for each parameter’s type, origin and use in the proof |
| What did Lean infer? | **Types** for elaborated statements or **Full type** for implicit arguments |
| How does the proof work? | **Proof** for the Lean code and StatLean references |
| What did the Auditor review? | **Checks** for a statement or the run status in the upper right for all targets |
| How can I inspect a verified counterexample? | In a partial report, select **View counterexample** for the Lean proof or **Download explanation (.md)** for the construction. |

Use **Find** to locate a declaration and **Lean guide** to look up notation.

</details>

## What is verified?

| Question | What the check covers |
| --- | --- |
| What does **Verified** mean? | Every result listed in the run has an approved Lean statement and a checked proof. StatFormalizer rejects unfinished proofs (`sorry`) anywhere in the project. Each target theorem may depend only on the axioms `propext`, `Classical.choice` and `Quot.sound`. |
| Who checks that the statement matches the paper? | The AI Auditor reviews the translation. Changes to the statement, its definitions or its links to the paper require [fresh approval](docs/workflow.md#what-an-approval-covers) before delivery. |
| What does **Counterexample verified** mean? | Lean checked a proof of the negation of the displayed statement. Check the witness against the paper, especially where the statement depends on an interpretation or a boundary convention. |
| What if I edit a proof after delivery? | Edit the proof in `.statformalizer/NAME/stable/` and ask your agent to [verify the edits](docs/cli.md#verify-proof-edits) before exporting again. Lean checks the new proof. StatFormalizer checks whether the original approval still applies. |

## More example prompts

| Goal | Ask your coding agent |
| --- | --- |
| Check setup | Use StatFormalizer to check my setup. |
| Prove related results together | Use StatFormalizer to formalize Lemma 3.1 and Theorem 3.2 in paper.pdf in one run. |
| Formalize a whole paper | Use StatFormalizer to list and formalize all theorems, lemmas, propositions and corollaries in paper.pdf, including all parts and appendices. |
| Limit resources | Use StatFormalizer to formalize Theorem 3.2 in paper.pdf with a 32 GiB memory budget and 50% of the CPUs. |
| Inspect an assumption | In run NAME, show me where the source assumes measurability and how Lean uses it. |
| Request a correction | Revise NAME. Check whether the constant in Theorem 3.2 may depend on the sample size. Correct the quantifiers if needed. |

## Documentation

- [Command line](docs/cli.md) · Run StatFormalizer directly, resume work and [choose what to export](docs/cli.md#export-for-submission).
- [Configuration](docs/configuration.md) · Choose models, set resource budgets and configure library search.
- [Workflow and verification](docs/workflow.md) · Explore statement approval, parallel proofs and recovery.

## License

StatFormalizer uses the [Apache License 2.0](LICENSE).
The bundled [KaTeX](templates/vendor/katex/LICENSE) files carry their own license.
