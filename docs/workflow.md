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
  <a href="#testing">Testing</a>
</p>

## Architecture

A proof can pass Lean’s checks even if the translation missed a condition in
the paper. The **Formalizer** writes the Lean statement. In a separate
session, the **Auditor** compares it with the source. After approval, the
Formalizer can assign parts of the proof to **Workers**.

![The Auditor can return a draft for revision. After approval, the Formalizer and optional Workers develop proofs. StatFormalizer checks Worker changes before integration and verifies the complete project.](img/architecture.svg)

The [coordinator](../workflow/runner.py) manages separate workspaces for the
agents. It records an **approval** for the statement, definitions and links to
the source. Each **checkpoint** saves a version of the project in `stable/`.
Several proof revisions can share one approval.

For setup and commands, see the [CLI guide](cli.md).

## Statement formalization

Each requested result is a **target**. For a whole paper, the
[skill](../skills/statformalizer/SKILL.md#formalize-a-result) lists the results
in the main text and appendices. The CLI assigns each target an ID such as
`T1`. The Formalizer links each Lean statement to its source. Verification
covers the listed targets.

For [Proposition 1](../examples/credible-set.md), the mapping links `T1` to
`Formal.prior_averaged_coverage`. The conclusion measures the probability of
an event defined by `Formal.credibleGraph`. Changing that definition could
change the claim even if the theorem’s printed statement stayed identical.
The [Lean inspector](../checks/WfSurface.lean) follows these local dependencies
so the Auditor can examine them too.

### How assumptions are matched

In the [example report](../README.md#example-output), “a measurable graph”
corresponds to the Lean assumption `hG`. The Formalizer accounts for every
parameter, including those Lean infers. The Auditor checks the explanation
against the paper.

| Classification | Example or consequence |
| --- | --- |
| `Source` | The paper states the assumption, either in the result itself or earlier in the text. |
| `Encoding` | Lean needs a type for the sample space. The record explains how the type represents the objects in the paper. |
| `Drift` | A missing, extra or altered condition changes the claim. The Formalizer restores the original scope and proves any extra condition internally if needed. |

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

The [correspondence check](../workflow/review/fidelity.py) blocks review if
a parameter entry is missing or marked `Drift`. For a phrase linked to code
inside a definition, it checks that the statement uses the definition and
that the quoted code occurs once. The Auditor checks the meaning in context.

Select a linked symbol in the report to inspect its scope. **Quantified in Lean**
lists variables with implicit or ambiguous notation. See the
[record format and example](../prompts/formalizer.md#blueprint).

</details>

## Independent audit

The Formalizer and [Auditor](../prompts/auditor.md) use the same [configured
model](configuration.md#model-and-time-limits) in separate sessions. Each
audit starts with the source, Lean files, correspondence records, deviations
and earlier reviews. The proof plan stays with the proof team.

The Auditor checks that the Lean statements and definitions cover every
requested part. For each assumption, the Auditor identifies its source
in the paper or checks that it faithfully represents a mathematical object
in Lean.

| Verdict | What happens next |
| --- | --- |
| `PASS` | The coordinator validates coverage of every assigned target and review item, then records the approval. |
| `FAIL` | The Auditor identifies a discrepancy. The Formalizer corrects it or responds with source evidence in `DEVIATIONS.md`. |
| `INCOMPLETE` | The review leaves evidence or coverage unresolved. Approval waits for a complete review. |

The [default limits](../configs/default.json) allow three statement rounds.
A fourth is available if the last two reviews were complete, both failed
and the revised submission narrowed the set of disputed targets. The Auditor
checks the full submission again. A run that reaches the review limit
without approval stops with `needs_review`.

### What an approval covers

StatFormalizer records a [fingerprint](../workflow/review/fidelity.py) of the
source, Lean statements, relevant definitions and correspondence records.
The [Lean inspector](../checks/WfSurface.lean) excludes theorem proofs from
this fingerprint. Lean checks each new proof.

| Change after approval | Effect |
| --- | --- |
| Rewrite a proof without changing the claim | Lean checks the proof. The existing statement approval still applies. |
| Change the definition of `Formal.credibleGraph` | Restore the approved definition or request another audit. |
| Change which Lean theorem represents a result or revise the source evidence | The Auditor reviews the revised correspondence. |
| Stop using an assumption | StatFormalizer checks whether the Auditor already reviewed the unused assumption. If it needs a new review, `verify` stops. |

After delivery, use [`verify`](cli.md#verify-proof-edits) for proof edits.
Use [`revise`](cli.md#revise-a-formalization) to question a statement or its
correspondence with the paper.

### User revisions

A revision starts from the checkpoint in a new folder and can reuse proofs.
Before Workers start, the Auditor reviews all targets and answers each
question. Open or missing answers prevent approval. Resuming an interrupted
revision preserves its questions and any approval it earned.

## Proof construction

The Formalizer follows the author's proof when possible and records
substantial changes of strategy in `DEVIATIONS.md`. It groups related
lemmas in a module so independent arguments can proceed in parallel.

### How modules are assigned

By default, the coordinator starts a queue after statement approval if at
least two modules each have three or more unfinished proofs. The Formalizer
keeps the module with the most unfinished proofs. It can also
[delegate a module](../prompts/delegation.md) later, even if the initial queue
was empty.

The [scheduler](../workflow/coordination/blueprint.py) uses `\uses` links
in the proof plan to alternate between shared prerequisites and large
modules. [Available CPU and memory](configuration.md#worker-scheduling)
determine when queued Workers can start.

A Worker can use a lemma whose statement passed review while another
session proves it. Final verification requires both proofs to be complete
and rejects dependencies on refuted claims.

### How a Worker’s changes enter the project

Each Worker edits its assigned module and helpers in a separate workspace.
The [coordinator](../workflow/coordination/workers.py) integrates one result
at a time.

1. It combines the edits with the latest project. If both sessions changed a
   file, it uses the Worker’s starting copy as the base for a three-way merge.
2. It builds the project in a temporary folder, checks the assigned proofs
   and confirms that the approved statements and definitions are unchanged.
3. It saves a checkpoint on success. If the project advanced during the
   check, it retries against the newer checkpoint.

On a conflict or failed check, the Formalizer receives the edits and
diagnostics. It can revise the proof or retry the assignment, with up to
three Worker attempts per task by default.

## Verification

Once Workers have returned, the [verifier](../workflow/lean/verify.py) and
[coordinator](../workflow/runner.py) check the entire project.

| Check | Required for a verified result |
| --- | --- |
| Build and coverage | Lake builds the project. Every project module is reachable from `Formal.lean` and each target maps to a theorem declared in the project. |
| Complete proofs | No project declaration uses `sorry`, including helpers outside the target proofs. |
| Axioms | Each target may depend only on `propext`, `Classical.choice` and `Quot.sound` as axioms. |
| Approved claim | The current fingerprint matches the approval. A complete project submitted without a prior approval receives a full final audit. |
| Unused hypotheses | The Auditor reviews the affected targets and records a decision for each flagged hypothesis. |
| Proof plan | Every target has a statement and proof sketch. Included files stay within `blueprint/src` and all `\uses` references resolve. |

### When the project is checked again

The skill uses `run --accept` to [rebuild a copy](../workflow/review/acceptance.py)
in a temporary folder with the recorded libraries before delivery. After
delivery, [`verify NAME`](cli.md#verify-proof-edits) repeats this check on
the current files in `stable/`.

Both checks compare the fingerprint with the approval, confirm that the
Auditor reviewed any unused assumptions and record the outcome in
`acceptance.json`. They make no model calls.

For an independent kernel check on Linux with bubblewrap, run `lake check`
inside `formalizations/NAME/lean/`. See [Lake’s documentation](https://lean-lang.org/doc/reference/latest/Build-Tools-and-Distribution/Lake/)
for sandbox requirements.

## Results

When the statement preview appears, open `REPORT.html` to compare the Lean
statements with the paper while proofs are pending. Refresh the same file
after the run. A submission with finished proofs can go straight to the
final report.

**View changes** compares the first approval with the final statements,
definitions and source links. Resuming preserves the original comparison.
For a revision, **Previous** refers to the parent checkpoint. **Revision
review** explains the Auditor's decisions even when the statements stayed
the same.

Check `terminal` in `result.json` for the run status.

| Run status | What to do next |
| --- | --- |
| `delivered` | Every target passed verification. [Export](cli.md#export-for-submission) the project once its verified report is available. |
| `partial` | Check which targets were proved, refuted or left open. [Resume](cli.md#resume-a-run) unfinished work. Only a delivered project can be exported. |
| `needs_review` | Read `review_reason` in `result.json` and open the statement preview if available. |
| `interrupted`, `timeout` or `incomplete` | [Resume from the latest checkpoint](#checkpoints-and-recovery) if available. |

A [failed recheck](cli.md#verify-proof-edits) blocks export even though the
original run status stays the same. If only report rendering failed,
[regenerate the report](cli.md#render-a-saved-report).

### Verified counterexamples

A failed proof attempt leaves a claim open. To refute it, the Formalizer
proves the negation of the full statement in a separate Lean declaration.
For example, a single sample size where the bound fails for every constant
refutes `∀ n, ∃ C, …`.

In the partial report, select **View counterexample** to inspect the proof.
`COUNTEREXAMPLE.md` explains the construction.

<details>
<summary>Files in a run folder</summary>

| Path | Contents |
| --- | --- |
| `REPORT.html` or `REPORT.md` | Interactive HTML report (default) or a Markdown record of statements and reviews |
| `COUNTEREXAMPLE.md` | Witness and Lean references for verified counterexamples, when present |
| `stable/` | Lean project, its Git history, proof plan and links to the source |
| `result.json` | Outcomes and library versions. `workflow.report_file` names the report and `workflow.report_verified` indicates a verified delivery. |
| `acceptance.json` and `acceptance-facts.md` | Results of the independent Lean recheck requested by the skill, `--accept` or `verify` |
| `input/` | Task instructions and the original files in `input/source/` |
| `sessions/` | Prompts, logs and individual workspaces |
| `audits/*.json` | Auditor verdicts and findings. The field `workflow.approved_audit` in `result.json` identifies the approval. |
| `report/initial.json` | Approved statements and source links used for comparison |
| `report/verified.json` or `report/partial.json` | Saved evidence for the delivered or partial report |
| `resume.json` | Checkpoint, approval reference and unfinished assignments |

Keep this folder private. It contains the paper, prompts and session logs.
Use [export](cli.md#export-for-submission) to share a verified project.

</details>

## Checkpoints and recovery

The Formalizer records proof decisions and failed approaches in `NOTES.md`.
The coordinator saves checked versions in the private Git repository under
`stable/`. To inspect them, run this command from the run folder.

```sh
git -C stable log --reverse --oneline --name-status
```

[Resuming](cli.md#resume-a-run) creates a new folder alongside the original.
StatFormalizer uses `resume.json` to find the latest checkpoint and
[checks whether its approval still applies](../workflow/workspace/recovery.py).

| Saved state | Recovery |
| --- | --- |
| Matching source, dependencies and approval | Restore the checkpoint, validate the saved review and recompute the fingerprint before reusing the approval. |
| No approval or an older fingerprint format | Restore the project and request a fresh statement audit. |
| Changed input, mismatched dependencies or a failed integrity check | Stop recovery and report the mismatch. |

Uncommitted edits from interrupted sessions arrive separately as drafts.
The Formalizer receives its progress notes and drafts. Returning Workers
receive drafts for their assignments. Changes enter `stable/` after verification.

<details>
<summary>How work is saved during a long proof</summary>

Successful `./wf lean` and `./wf build` commands in the Formalizer workspace
request a background project check. By default the coordinator runs at most
one every five minutes. It saves changes when the check passes and the
approved statements and correspondence still match.

The Formalizer can compare and restore individual files from earlier
checkpoints. A restore keeps the displaced copy in the inbox and preserves
the review and task state.

</details>

## Testing

Run the tests from the StatFormalizer folder. They use scripted model sessions
and run Lean checks when the local project is ready.

```sh
python3 -m unittest discover -s tests
```

To require the Lean checks, prepare the dependencies first.

```sh
python3 -m workflow.cli init
TEST_LOCAL_LEAN=1 python3 -m unittest discover -s tests -v
```
