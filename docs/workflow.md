<h1 align="center">Workflow and verification</h1>

<p align="center">How StatFormalizer preserves an approved theorem as its proof evolves.</p>

<p align="center">
  <a href="../README.md"><img src="img/home.svg" alt="Home"></a>
  <a href="cli.md"><img src="img/cli-guide.svg" alt="CLI guide"></a>
  <a href="configuration.md"><img src="img/configuration.svg" alt="Configuration"></a>
  <a href="workflow.md"><img src="img/workflow-guide-active.svg" alt="Workflow"></a>
</p>

<p align="center">
  <a href="#architecture">Architecture</a>&nbsp;·
  <a href="#statement-formalization">Statements</a>&nbsp;·
  <a href="#independent-audit">Audit</a>&nbsp;·
  <a href="#proof-construction">Proofs</a>&nbsp;·
  <a href="#verification">Verification</a>&nbsp;·
  <a href="#results">Results</a>&nbsp;·
  <a href="#checkpoints-and-recovery">Recovery</a>&nbsp;·
  <a href="#development">Development</a>
</p>

## Architecture

A proof can pass Lean’s checks even if the translation missed a condition in
the paper. The **Formalizer** writes the Lean statement and an independent
**Auditor** compares it with the source. After approval, the Formalizer can
assign parts of the proof to **Workers**.

![The Auditor can return a draft for revision. After approval, the Formalizer and optional Workers develop proofs. StatFormalizer checks Worker changes before integration and verifies the complete project.](img/architecture.svg)

The [coordinator](../workflow/runner.py) manages separate workspaces for the
agents. It records an **approval** for the statement, definitions and links to
the source. Each **checkpoint** saves a version of the project in `stable/`.
Several proof revisions can share one approval.

The `./wf` commands below run inside agent workspaces. For commands you can
run yourself, see the [CLI guide](cli.md).

## Statement formalization

Each requested result is a **target**. StatFormalizer saves a copy of the
input and assigns each target an ID such as `T1`. The Formalizer writes the
Lean statements and links each one to the passage it represents.

For [Proposition 1](../examples/credible-set.md), the mapping links `T1` to
`Formal.prior_averaged_coverage`. The conclusion measures the probability of
an event defined by `Formal.credibleGraph`. Changing that definition could
change the claim even if the theorem’s printed statement stayed identical.
The [Lean inspector](../checks/WfSurface.lean) follows these local dependencies
so the Auditor can examine them too.

### How assumptions are matched

In the [example report](../README.md#example-output), the phrase “a measurable
graph” corresponds to the Lean assumption `hG`. The Auditor also checks
parameters that Lean fills in automatically. Each parameter needs an explanation
of where it comes from.

| Classification | Example or consequence |
| --- | --- |
| `Source` | The paper states the assumption, either in the result itself or earlier in the text. |
| `Encoding` | Lean needs a type for the sample space. The record explains how the type represents the objects in the paper. |
| `Drift` | An extra assumption restricts the claim. The Formalizer must remove it and prove it internally if needed. |

Quantifier order matters too. A bound of the form `∀ n, ∃ C, …` allows the
constant `C` to depend on the sample size `n`. Reversing the order to
`∃ C, ∀ n, …` requires a single constant that works for every sample size.

<details>
<summary>How the Formalizer records statements and assumptions</summary>

The Formalizer writes declarations under `Formal/` and imports them through
`Formal.lean`. At this stage, named theorem proofs may use `sorry`, Lean’s
placeholder for an unfinished proof. Definitions must be complete.

| Record | What it connects |
| --- | --- |
| `Task/mapping.json` | Each target to one or more public Lean theorems |
| `blueprint/fidelity.json` | Source passages to assumptions, conclusions and quantified variables |
| `blueprint/src/content.tex` | Each planned result to a proof sketch and its dependencies |

`./wf check --stage statements` lists parameters in declaration order. In
Proposition 1, `hG` is parameter 14 of 15, counting implicit ones. The
[correspondence check](../workflow/review/fidelity.py) blocks review if a
parameter entry is missing or marked `Drift`.

For variables bound by `∀` or `∃`, the Formalizer records the source symbol and
meaning in `variables`. In the HTML report, select a symbol to inspect its
scope. Look under **Quantified in Lean** for implicit or ambiguous symbols.
See the [record format and example](../prompts/formalizer.md#blueprint).

</details>

## Independent audit

The Formalizer requests a review with `./wf audit`. A fresh
[Auditor](../prompts/auditor.md) compares the statement and its definitions
with the source in both directions.

- Does the Lean statement cover every requested part of the result?
- Does the source or the Lean representation justify every assumption?

| Verdict | What happens next |
| --- | --- |
| `PASS` | The coordinator validates coverage of every assigned target and review item, then records the approval. |
| `FAIL` | The Auditor identifies a discrepancy. The Formalizer corrects it or responds with source evidence in `DEVIATIONS.md`. |
| `INCOMPLETE` | The review leaves evidence or coverage unresolved. Approval waits for a complete review. |

The [review limits](../configs/default.json) allow three initial statement
review rounds and six Auditor sessions overall. If a required review cannot
finish within the budget, the run stops with `needs_review`.

### What an approval covers

**The Auditor approves the statement. Lean checks the proof.** For example,
you can replace a long sequence of tactics with a single lemma without asking
the Auditor to compare the same statement with the paper again.

StatFormalizer records a [fingerprint](../workflow/review/fidelity.py) of the
source, the Lean statements and their definitions, and the records linking
them. The [fingerprint excludes theorem proofs](../checks/WfSurface.lean).
Changing a definition can trigger review even if the theorem still compiles.

| Change after approval | Effect |
| --- | --- |
| Rewrite a proof without changing the claim | Lean checks the proof. The existing statement approval still applies. |
| Change the definition of `Formal.credibleGraph` | Restore the approved definition or request another audit. |
| Change which Lean theorem represents a result or revise the source evidence | The Auditor reviews the revised correspondence. |
| Stop using an assumption | StatFormalizer checks whether the Auditor already reviewed the unused assumption. If it needs a new review, `verify` stops. |

During a run, the Formalizer can request a change audit with
`./wf audit --note "reason for the change"`. After a run, the
[`verify` command](cli.md#verify-proof-edits) checks proof edits against the
saved approval. A new source or theorem statement needs a new run.

## Proof construction

The Formalizer follows the author’s proof when possible and records substantial
changes of strategy in `DEVIATIONS.md`. It can work alone or assign modules to
[Workers](configuration.md#worker-scheduling) after statement approval.

### How modules are assigned

By default, the Formalizer can start parallel work when two or more modules
each have at least three unfinished proofs. It keeps the largest module and
can assign the others to Workers.

A Worker may rely on a lemma whose proof is still in progress elsewhere.
The final check requires every proof to be complete.

### How a Worker’s changes enter the project

The coordinator checks the Worker’s proofs and combines them with the current
project in a temporary workspace. It builds the whole project to catch errors
in files that depend on the changed module. It also checks that the approved
statements and definitions are intact.

If the checks pass, the coordinator saves a checkpoint. On conflict or failure,
it sends the changes and diagnostics to the Formalizer.

<details>
<summary>Task order, merge conflicts and retries</summary>

The [scheduler](../workflow/coordination/blueprint.py) reads `\uses` links in the
proof plan and alternates between shared prerequisites and large modules.
Smaller modules can enter the queue once parallel work starts.

If both agents edit a file, the [coordinator](../workflow/coordination/workers.py)
uses the Worker’s starting copy for a three-way merge. If the checkpoint changes
during verification, it retries against the latest checkpoint. The Formalizer
can [delegate helpers](../prompts/delegation.md) with `./wf submit` or retry
a failed task with `./wf retry`. The default is three attempts per task.

</details>

## Verification

Once Workers have returned, `./wf finish` requests a check of the entire project.
The [verifier](../workflow/lean/verify.py) and [run coordinator](../workflow/runner.py)
enforce the following conditions.

| Check | Required for a verified result |
| --- | --- |
| Build and coverage | Lake builds the project. Every project module is reachable from `Formal.lean` and each target maps to a theorem declared in the project. |
| Complete proofs | No project declaration uses `sorry`, including helpers outside the target proofs. |
| Axioms | Each target may depend only on `propext`, `Classical.choice` and `Quot.sound` as axioms. |
| Approved claim | The current fingerprint matches the approval. A complete project submitted without a prior approval receives a full final audit. |
| Unused hypotheses | The Auditor reviews the affected targets and records a decision for each flagged hypothesis. |
| Proof plan | Every target has a statement and proof sketch. Included files stay within `blueprint/src` and all `\uses` references resolve. |

### When the project is checked again

The skill uses `run --accept` to recheck the completed project before delivery.
After delivery, [`verify NAME`](cli.md#verify-proof-edits) runs the
[same check](../workflow/review/acceptance.py) on the current files in `stable/`.

StatFormalizer builds a copy in a temporary folder using the recorded library
versions. It repeats the final Lean checks, compares the fingerprint with the
saved approval and checks the audit records for any unused assumptions.
It records the outcome in `acceptance.json`. This step uses no model calls.

## Results

Check the run status in `result.json`. For a delivered or partial run, the
report also shows the outcome of each requested result.

| Run status | What to do next |
| --- | --- |
| `delivered` | Every target passed verification. [Export](cli.md#export-for-submission) the project once its verified report is available. |
| `partial` | Check which targets were proved, refuted or left open. [Resume](cli.md#resume-a-run) unfinished work. Only a delivered project can be exported. |
| `needs_review` | Read `review_reason` in `result.json` and the latest audit findings. |
| `interrupted`, `timeout` or `incomplete` | [Resume from the latest checkpoint](#checkpoints-and-recovery) if available. |

A [failed recheck](cli.md#verify-proof-edits) blocks export even though the
original run status stays the same. If only report rendering failed,
[regenerate the report](cli.md#render-a-saved-report).

### Verified counterexamples

A failed proof attempt leaves a claim open. To refute it, the Formalizer
must prove the negation of the full statement in Lean, including all quantifiers.
For example, a single sample size where the bound fails for every constant
refutes `∀ n, ∃ C, …`.

The partial report distinguishes `counterexample_verified` from `incomplete`
and `proved`. Select **View counterexample** to inspect the Lean proof.
`COUNTEREXAMPLE.md` explains the construction for each refuted claim.

<details>
<summary>How the Formalizer records a counterexample</summary>

For a claim `Foo.claim` stating `P`, the Formalizer leaves the original proof
open and proves `Foo.claim_counterexample : ¬ P` using the allowed axioms.
It records the witness in `DEVIATIONS.md` and explains it in the Lean
docstring. After statement approval, `./wf finish --partial` checks the project
and generates the partial report.

</details>

<details>
<summary>Files in a run folder</summary>

| Path | Contents |
| --- | --- |
| `REPORT.html` or `REPORT.md` | Full report for all targets, in HTML (default) or Markdown |
| `COUNTEREXAMPLE.md` | Witness and Lean references for verified counterexamples, when present |
| `stable/` | Lean project, its Git history, proof plan and links to the source |
| `result.json` | Outcomes and library versions. `workflow.report_file` names the report. `workflow.report_verified` is true only for a current verified delivery. |
| `acceptance.json` and `acceptance-facts.md` | Results of the independent Lean recheck requested by the skill, `--accept` or `verify` |
| `input/` | Task instructions and the original files in `input/source/` |
| `seeds/` | Starting files for each session |
| `sessions/` | Prompts, logs and individual workspaces |
| `audits/*.json` | Auditor verdicts and findings. The field `workflow.approved_audit` in `result.json` identifies the approval. |
| `report/verified.json` or `report/partial.json` | Saved evidence for the delivered or partial report |
| `resume.json` | Checkpoint, approval reference and unfinished assignments |

Each active session reads a private copy of the paper in `Task/source/`.
When the session finishes, StatFormalizer removes unchanged copies. The
original stays in `input/source/` for review, recovery and export.

Use [export](cli.md#export-for-submission) to share a verified project. The run
folder also contains source files, prompts and private session logs.

</details>

## Checkpoints and recovery

[Resuming a run](cli.md#resume-a-run) creates a new folder alongside the
original. StatFormalizer uses `resume.json` to locate the latest checkpoint
in `stable/` and [checks whether the approval still applies](../workflow/workspace/recovery.py).

| Saved state | Recovery |
| --- | --- |
| Matching source, dependencies and approval | Restore the checkpoint, validate the saved review and recompute the fingerprint before reusing the approval. |
| No approval or an older fingerprint format | Restore the project and request a fresh statement audit. |
| Changed input, mismatched dependencies or a failed integrity check | Stop recovery and report the mismatch. |

Uncommitted edits from interrupted sessions arrive separately as drafts.
The Formalizer receives its progress notes and the drafts for comparison.
Returning Workers receive drafts from their own assignments. A draft enters
`stable/` only after the corresponding checks pass.

## Development

<details>
<summary>Checkpoint history and file recovery</summary>

From the run folder, inspect the private Git history of the checked project.

```sh
git -C stable log --reverse --oneline --name-status
```

Successful `./wf lean` and `./wf build` commands in the Formalizer session request
a background project check. StatFormalizer groups these requests and runs at most
one background check every five minutes by default (`limits.checkpoint_interval_s`).
A successful check saves changes if the approved statements and correspondence
still match.

Inside its workspace, the Formalizer can list checkpoints with `./wf history`,
compare a file with `./wf diff REV FILE` and recover it with `./wf restore REV FILE`.
A restore saves the displaced copy in the inbox and preserves the review and task state.

</details>

<details>
<summary>Code layout</summary>

Start with [cli.py](../workflow/cli.py) for commands and [runner.py](../workflow/runner.py)
for the lifecycle of a proof run.

| Package | Responsibility |
| --- | --- |
| [sessions](../workflow/sessions/) | Start and stop CLI sessions, log events and check available resources |
| [lean](../workflow/lean/) | Prepare dependencies, search libraries, build projects and inspect declarations |
| [coordination](../workflow/coordination/) | Read the blueprint, schedule Workers and check their changes before merging |
| [review](../workflow/review/) | Compare statements with the source, check approvals and generate reports |
| [workspace](../workflow/workspace/) | Capture inputs, save Git checkpoints, resume runs and export verified projects |

</details>

<details>
<summary>Independent verification and tests</summary>

The second build uses the locked library revisions and reuses compiled dependencies.
Lake recomputes build hashes. Set `TMPDIR` to put temporary builds on local disk
when working on a shared filesystem.

For an independent kernel check on Linux with bubblewrap, run `lake check` inside
`formalizations/NAME/lean/`. See [Lake’s documentation](https://lean-lang.org/doc/reference/latest/Build-Tools-and-Distribution/Lake/)
for sandbox requirements.

Run the tests from the StatFormalizer folder. Tests use scripted model sessions.
Lean checks run when the Lean project is ready.

```sh
python3 -m unittest discover -s tests
```

To require the Lean checks, prepare the dependencies first.

```sh
python3 -m workflow.cli init
TEST_LOCAL_LEAN=1 python3 -m unittest discover -s tests -v
```

</details>
