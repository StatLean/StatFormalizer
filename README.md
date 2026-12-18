<h1 align="center">StatFormalizer</h1>

<p align="center">Faithful formalization of statistical results in Lean 4.</p>

<p align="center">
  <a href="#quick-start"><img src="docs/img/quick-start.svg" alt="Quick start"></a>
  <a href="#how-it-works"><img src="docs/img/how-it-works.svg" alt="How it works"></a>
  <a href="#documentation"><img src="docs/img/documentation.svg" alt="Documentation"></a>
  <a href="docs/cli.md"><img src="docs/img/cli-guide.svg" alt="CLI guide"></a>
</p>

StatFormalizer is an agent harness designed for [StatLean](https://github.com/StatLean/Stat-Lean).
The Formalizer translates a result from your paper into Lean. An independent
Auditor compares its assumptions, definitions and conclusions with the original
text. Lean checks the proof.

<p align="center">
  <a id="how-it-works" href="docs/workflow.md#architecture">
    <img src="docs/img/architecture.svg" alt="The Auditor can request revisions. Once the statement is approved, the Formalizer and optional Workers build the proof. Lean checks it before StatFormalizer delivers the project and report.">
  </a>
</p>

Each [verified result](#what-is-verified) includes a Lean project and an offline report.

Use StatFormalizer as a [**skill**](#quick-start) in your coding agent (Codex CLI or
Claude Code), or run it directly from the [**command line**](docs/cli.md).

## Quick start

### 1. Install the skill

On macOS or Linux, you’ll need **Python 3.9 or later** and a supported coding agent.

| Task | Additional tools |
| --- | --- |
| Simulate a run | Git and rsync |
| Run a proof | Git, rsync, [elan](https://lean-lang.org/install/manual/) for Lean and Lake, and a signed-in coding agent |
| Extract text and page images from PDFs | Poppler (optional) |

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

Download this repository and run these commands in the **StatFormalizer folder**
containing this README.

```sh
python3 --version
python3 install.py
```

The installer looks for `codex` and `claude` on your `PATH`. It links the
[StatFormalizer skill](skills/statformalizer/SKILL.md) to each agent it finds.
Keep this folder in place so the links keep working.
[Manage the links or move the folder](docs/cli.md#manage-skill-links).

<details>
<summary>Optional · Test the skill with the included example</summary>

Start a new session in the StatFormalizer folder. A dry run simulates the workflow
without running Lean or starting additional model sessions.

> Use StatFormalizer to dry-run Proposition 1 in examples/credible-set.md.

[Run the full example](docs/cli.md#formalize-a-result) · [View the example output](#example-output)

</details>

### 2. Formalize a result from your paper

Open a **new coding agent session in your paper folder**. Give the file name
(PDF, Markdown, plain text or TeX), the result label and any parts to include.

> Use StatFormalizer to formalize Theorem 3.2 in paper.pdf, including parts (i) and (ii).
> Limit proof work to two hours. Verify the result and link me to the report.

The first run can use **more than 12 GB** of disk space for Lean, Mathlib and
StatLean. Proof and audit sessions count toward your coding agent’s usage quota.

Replace `NAME` with the run name from your agent’s reply. For a delivered or
partial run, open `.statformalizer/NAME/REPORT.html` in your paper folder to
compare each Lean statement with the original text.

If the result is **partial**, check the report for completed proofs, verified
counterexamples and open questions. `COUNTEREXAMPLE.md` explains any refuted
claims. You can [resume unfinished work](docs/cli.md#resume-a-run).

### 3. Export a verified result

Once every requested result has passed verification, ask your agent to export it.

> Use StatFormalizer to export NAME for submission.

Share `formalizations/NAME/`. It contains the Lean project and report from
the same verified version.

```text
your-paper/
├── paper.pdf
├── .statformalizer/NAME/       # Private run files and logs
└── formalizations/NAME/        # Share this folder
    ├── REPORT.html             # Open in a browser
    └── lean/                   # Run lake build here
        ├── Formal.lean
        ├── Formal/             # Theorem statements and proofs
        ├── lakefile.toml
        ├── lake-manifest.json
        ├── lean-toolchain
        └── .gitignore
```

To share the full report as `REPORT.md`, [choose Markdown when exporting](docs/cli.md#export-for-submission).

## Example output

The interactive report (`REPORT.html`) pairs each result with its Lean statement.
In the [Bayesian credible set example](examples/credible-set.md), the highlighted
phrase “a measurable graph” corresponds to the Lean assumption `hG`.

![The report pairs the original proposition with its Lean statement and highlights the measurability assumption.](docs/img/credible-set.png)

<details>
<summary>How to read the report</summary>

In `REPORT.html`, select “a measurable graph” and open **Explanation** to inspect
the definition of `credibleGraph C`. Open **Proof** to see where the argument uses `hG`.

| Question | Where to look |
| --- | --- |
| How does a source phrase translate into Lean? | **Explanation** for the selected phrase or name |
| Which quantities can a constant depend on? | Select its symbol in the paper or Lean to inspect its type and quantifier order |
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
| Does the proof establish the Lean statement? | Lean checks the proof. StatFormalizer rejects unfinished proofs, checks which axioms each theorem uses and confirms that the approved statements are unchanged. |
| Does the Lean statement match the paper? | A separate AI agent (the Auditor) compares assumptions, definitions and conclusions with the source. Changes to approved statements or definitions require another review. |
| What if I edit a proof after delivery? | Ask your agent to [verify the edits](docs/cli.md#verify-proof-edits) before exporting. Lean checks the new proof, and StatFormalizer confirms that the [original approval](docs/workflow.md#what-an-approval-covers) still applies. |

When [reviewing the translation](docs/workflow.md#independent-audit), compare the
quantifiers, domains and assumptions with the paper. In the credible set example,
the bound holds on average over the prior. A bound for every fixed parameter would
be a stronger claim.

## What to expect

- **Time and cost.** Runs have no deadline by default. [Set a time limit](docs/configuration.md#model-and-time-limits)
  to control usage.
- **Interruptions.** [Resume by run name](docs/cli.md#resume-a-run) to continue
  from the last checkpoint. See [run statuses](docs/workflow.md#results) for other outcomes.
- **Privacy.** Your coding agent reads the paper. Proof sessions can send search
  terms to Loogle and LeanExplore. [Local library search](docs/configuration.md#library-search)
  disables those queries. Keep `.statformalizer/` private. It contains the source,
  prompts and session logs.

## More example prompts

| Goal | Ask your coding agent |
| --- | --- |
| Check setup | Use StatFormalizer to check my setup. |
| Prove related results together | Use StatFormalizer to formalize Lemma 3.1 and Theorem 3.2 in paper.pdf in one run. |
| Formalize a whole paper | Use StatFormalizer to formalize all theorems, lemmas, propositions and corollaries in paper.pdf, including all parts and appendices. |
| Limit resources | Use StatFormalizer to formalize Theorem 3.2 in paper.pdf with a 32 GiB memory budget and 50% of the CPUs. |
| Limit search | Use StatFormalizer to formalize Theorem 3.2 in paper.pdf using only local library search. |
| Inspect an assumption | In run NAME, show me where the source assumes measurability and how Lean uses it. |
| Continue work | Use StatFormalizer to resume the interrupted run NAME. |
| Check an edit | I edited a proof in `.statformalizer/NAME/stable/`. Use StatFormalizer to recheck it and refresh the report. |

## Documentation

- [Command line](docs/cli.md) · Check your setup, run, resume, verify and export.
- [Configuration](docs/configuration.md) · Choose models, set resource budgets and configure library search.
- [Workflow and verification](docs/workflow.md) · Explore statement approval, parallel proofs and recovery.
