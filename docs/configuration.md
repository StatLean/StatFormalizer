<h1 align="center">Configuration</h1>

<p align="center">Choose a model, set resource limits and configure library search.</p>

<p align="center">
  <a href="../README.md"><img src="img/home.svg" alt="Home"></a>
  <a href="cli.md"><img src="img/cli-guide.svg" alt="CLI guide"></a>
  <a href="configuration.md"><img src="img/configuration-active.svg" alt="Configuration"></a>
  <a href="workflow.md"><img src="img/workflow-guide.svg" alt="Workflow"></a>
</p>

<p align="center">
  <a href="#model-and-time-limits">Models and time</a>&nbsp;·
  <a href="#worker-scheduling">Resources</a>&nbsp;·
  <a href="#lean-dependencies">Lean</a>&nbsp;·
  <a href="#interactive-lean-feedback">Lean tools</a>&nbsp;·
  <a href="#library-search">Library search</a>&nbsp;·
  <a href="#local-search-with-stoogle">Stoogle</a>
</p>

With the skill, describe limits in your request. Workers are extra coding
sessions that can prove parts of a result in parallel.

> Use StatFormalizer to formalize Theorem 3.2 in paper.pdf. Set a two-hour
> limit for the run and use at most two Workers.

For the same limits in a terminal, run this command from the
**StatFormalizer folder**. Replace `/path/to/paper.pdf` with your file path.

```sh
python3 -m workflow.cli run --source /path/to/paper.pdf --target "Theorem 3.2" \
  --wall-s 7200 --workers 2 --accept
```

### Save settings for repeated runs

To reuse those limits, save this file as `local.json` in the StatFormalizer folder.

```json
{
  "workers": 2,
  "limits": { "wall_s": 7200 }
}
```

Pass `--config local.json` to each command that should use these settings.

```sh
python3 -m workflow.cli config --config local.json
python3 -m workflow.cli run --config local.json --source /path/to/paper.pdf \
  --target "Theorem 3.2" --accept
```

`config` prints the effective settings. Command-line options override the file,
and omitted settings use the [project defaults](../configs/default.json).

## Model and time limits

The skill uses your current coding agent. The CLI defaults to Codex. To use
Claude Code, pass `--backend claude` or set `"backend": "claude"` in your
[configuration file](#save-settings-for-repeated-runs).

| Setting | Default | How to change it |
| --- | --- | --- |
| Model | `gpt-6.3-astra` for Codex | `--model MODEL` |
| Formalizer and Worker reasoning effort | `medium` for Codex | `--effort LEVEL` |
| Auditor reasoning effort | `high` for Codex | `--auditor-effort LEVEL` |
| Run time | Unlimited | `--wall-s 7200` for two hours |

Claude Code uses its own model and effort defaults. To set a different effort
for Workers alone, set `worker_effort` in the JSON file.

<details>
<summary>Time limits for individual sessions</summary>

| JSON setting | Applies to |
| --- | --- |
| `limits.wall_s` | All sessions in the run, sharing one deadline |
| `limits.worker_timeout_s` | Each Worker session |
| `limits.auditor_timeout_s` | Each Auditor session |

Use a positive whole number of seconds or `null` for no deadline. The earliest
applicable deadline takes effect.

</details>

The run timer starts after dependency setup and covers statement preparation,
audits and proofs. Cleanup and the final Lean recheck can continue past the deadline.
When you [resume a run](cli.md#resume-a-run), set a new limit if you want one.

The default review budget allows six Auditor sessions in total
(`limits.max_audits`) and up to four statement rounds
(`limits.statement_audits`). For a statement limit of three or more, the
last round is reserved for [a revision that narrows the outstanding findings](workflow.md#independent-audit).

## Worker scheduling

StatFormalizer starts Workers as tasks and resources become available. Use
`doctor` to see how many your machine can support with a given budget.

```sh
python3 -m workflow.cli doctor --memory 32GiB --cpu 50% --workers 2
```

| Resource | Default | Examples |
| --- | --- | --- |
| Memory | `70%` | `--memory 32GiB` for a fixed budget or `--memory 60%` for a share of allocated memory |
| CPU | `75%` | `--cpu 50%` for half the allocated logical CPUs |
| Workers | `auto` | `--workers 2` allows up to two Workers. `--workers 0` disables parallel proof work. |

The Auditor still reviews the statement with `--workers 0`. CPU and memory
budgets guide new launches. Running processes can exceed these estimates.

<details>
<summary>Resource units and scheduling estimates</summary>

StatFormalizer accounts for container and Slurm limits and caps fixed budgets
at the detected allocation. Use whole percentages from 1% to 100%.
`32G` and `32GiB` both mean 32 gibibytes. `32GB` means 32 decimal gigabytes.
Use `auto` for `memory` or `cpu` to restore the default.

The [scheduler](../workflow/sessions/admission.py) uses [resource estimates](../configs/scheduling.json)
for proof sessions, library loading, verification and the operating system.
After a run, `resources.peak_workers` in `result.json` shows the maximum
number of Workers that ran simultaneously.

</details>

## Lean dependencies

The first proof run prepares Lean, Mathlib and StatLean. To prepare them in
advance or continue an interrupted installation, run the following command.

```sh
python3 -m workflow.cli init
```

Use the same library options for `init` and `run`. Each StatLean revision
specifies its Lean toolchain and Mathlib commit.

| Goal | Option |
| --- | --- |
| Use the StatLean revision in [the default configuration](../configs/default.json) | Omit the library options |
| Use the latest StatLean revision | `--statlean latest` |
| Select a specific revision | `--statlean COMMIT` with the full commit hash for a new build |
| Use Mathlib without StatLean | `--no-statlean` uses the versions in `mathlib_only` |

<details>
<summary>Cache location and dependency checks</summary>

Installations share `$XDG_CACHE_HOME/statlean-agent` (default `~/.cache/statlean-agent`).
Set `STATLEAN_CACHE` to change the location. Elan selects the project’s toolchain.

Keep the cached Git checkouts clean. StatFormalizer checks each pinned dependency
for local edits and untracked Lean sources before a run and before final verification.

</details>

## Interactive Lean feedback

[Lean LSP MCP](https://github.com/oOo0oOo/lean-lsp-mcp) lets coding agents
inspect proof goals and try tactics as they work. This tool is optional.
Lean checks the final project separately.

Run `doctor` to see which launcher is available. StatFormalizer looks for
`lean-lsp-mcp` on `PATH`, then tries `uvx`, which may download the server
on first use. Set `LEAN_LSP_MCP_BIN` to choose an executable or pass
`--no-lean-lsp` to disable the server.

## Library search

Loogle and LeanExplore are enabled by default. Queries run inside proof
sessions and need network access there. If the session is offline or a
service is unavailable, agents can still search installed sources and
any local Stoogle index.

Set these options under `search` in your [configuration file](#save-settings-for-repeated-runs).

| Setting | Default | What it does |
| --- | --- | --- |
| `stoogle` | `true` | Search a local StatLean index when available. `false` disables it. `"required"` stops the run if no compatible index is available. |
| `stoogle_device` | `"auto"` | Prefer a CUDA GPU for hybrid search and fall back to CPU. Choose `"cpu"` to keep the GPU free. |
| `loogle` | `true` | Search [Loogle](https://loogle.lean-lang.org/) online by Lean type or signature. |
| `leanexplore` | `true` | Search [LeanExplore](https://www.leanexplore.com/) online by mathematical concept. |

To keep library searches local, pass `--no-loogle --no-leanexplore` to `run`
or save the following settings and use `--config local.json`.

```json
{ "search": { "loogle": false, "leanexplore": false } }
```

## Local search with Stoogle

[Stoogle](https://github.com/StatLean/Stoogle) is optional. Install it with
a local StatLean index and put `stoogle` on `PATH`. After [Lean setup](#lean-dependencies), run
`python3 -m workflow.cli doctor` to see which index is active.

Keyword search uses the CPU. Hybrid search also matches by meaning and can
rerank results on a CUDA GPU. Queries run offline, so cache the embedding
model and any reranker in advance.

The Formalizer and Workers share a local Stoogle server when available.
StatFormalizer manages it automatically and can fall back to the Stoogle CLI.

<details>
<summary>Which StatLean version does Stoogle search?</summary>

StatFormalizer prefers an index for your StatLean revision and tries hybrid
search first. The [default StatLean revision](../configs/default.json)
allows a fallback index. If you choose another revision or `latest`, set
`stoogle_fallback` to a full StatLean commit hash to allow a fallback.
Set it to `null` to disable fallback.

Every index must match your Lean and Mathlib versions. Lean always checks
proofs with your project’s libraries.

</details>

<details>
<summary>Stoogle command-line options</summary>

| `search.stoogle` | Command-line equivalent |
| --- | --- |
| `true` | `--stoogle auto` |
| `false` | `--no-stoogle` or `--stoogle off` |
| `"required"` | `--stoogle required` |

</details>
