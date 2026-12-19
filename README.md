# strat-creator

Takes approved RFEs, which describe the WHAT and WHY, and produces the HOW: actionable implementation strategies grounded in real platform architecture. The pipeline checks technical feasibility against architecture context and scores every strategy so the team knows what's ready and what needs attention.

## What This Does

Given an approved RFE (from the `rfe-creator` pipeline), this pipeline:

1. **Creates** a strategy stub from the RFE data (`strategy-create`)
2. **Refines** the stub into a structured strategy using architecture context (`strategy-refine`)
3. **Reviews** the strategy across 4 dimensions — feasibility, testability, scope, architecture (`strategy-review`)
4. **Human sign-off** — a staff engineer or architect reviews the approved strategy and marks it feature-ready (`strategy-signoff`)

Steps 1–3 run in CI. Step 4 is a human workflow using a separate `local/` workspace.

## Workflows

### CI Pipeline (automated)

The CI pipeline runs `strategy-create` → `strategy-refine` → `strategy-review` in sequence. Each step runs in its own Claude session with artifacts on disk as the handoff. Output lands in `artifacts/`.

Strategies that score **6+ total (no zeros)** get `strat-creator-rubric-pass`. Everything else gets `strat-creator-needs-attention` and waits for a human.

### Human Review (local)

After CI finishes, humans use a separate `local/` workspace to review and iterate without interfering with CI:

```
/strategy-pull RHAISTRAT-1520     # Pull post-CI strategy into local/
/strategy-refine                  # Iterate locally (reads from local/, skips Jira writes)
/strategy-review                  # Re-score locally
/strategy-push RHAISTRAT-1520    # Resubmit needs-attention strategies to CI
/strategy-signoff RHAISTRAT-1520  # Sign off rubric-pass strategies as feature-ready
```

**Two paths depending on CI verdict:**

| CI Verdict | Label | Human Workflow |
|------------|-------|----------------|
| Approved | `strat-creator-rubric-pass` | pull → review locally → `/strategy-signoff` |
| Needs attention | `strat-creator-needs-attention` | pull → fix inputs → refine/review locally → `/strategy-push` → wait for CI → `/strategy-signoff` |

The `strategy-refine` and `strategy-review` skills auto-detect local mode when files are in `local/` — they skip Jira writes and the pipeline label gate.

See [Human Review Guide](docs/human-review-guide.md) for the full walkthrough.

## RFE Discovery and Filtering

The pipeline supports two modes for selecting which RFEs to process:

1. **JQL mode** (`--jql-default` or `--jql`): Queries Jira using labels and statuses defined in the work type's settings file (`discovery.settings` in `types/<type>/type.yaml`: `config/pipeline-settings.yaml` for `rfe-strategy`, the default; `--type` picks the type). Handles batching and pre-filtering automatically.
2. **Config file mode** (`--config`): Reads RFE IDs from a manually curated YAML batch file.

### JQL Pre-Filtering

In JQL mode, RFEs go through a two-stage filter before reaching the skills:

**Stage 1 — Jira-side (JQL query):**
- Must be in `RHAIRFE` project
- Must have at least one label in `jql.required_labels` or at least one Target Version set (`cf[<jql.target_version_field>] is not EMPTY`; the field number defaults to 10855). No version name is listed, so a Jira rename cannot drop RFEs. A non-empty `jql.target_versions` list is an optional narrowing override that replaces this with `cf[...] in (...)`. The override narrows JQL discovery only: the per-ticket gates still accept any Target Version (including `single`-mode runs where the JQL never ran), and using it re-introduces the rename hazard. A typo'd `jql.target_version_field` number fails silently in Jira (an unknown `cf[N]` matches nothing)
- Must have at least one label in `jql.quality_labels` when that list is configured
- Must NOT have a status in `jql.excluded_statuses`
- Ordered by `key ASC` for deterministic batching

**Stage 2 — Pre-filter (before batching):**
Queries RHAISTRAT to find RFEs that already have processed or active strategies, then removes them so batch slots aren't wasted. An RFE is excluded if any of its STRATs (via Cloners links):
- Have a skip label: `strat-creator-rubric-pass`, `strat-creator-needs-attention` or `strat-creator-processing`
- Are in an active/completed status: `In Progress`, `Review`, `Release Pending`, `Closed`, `Resolved`

A `Closed`/`Resolved` STRAT is one a person invalidated, so its status alone no longer excludes the RFE. If none of the RFE's STRATs has a skip label, a `strat-creator-human-sign-off` label, an active status or an open status, and every closed STRAT carries pipeline provenance (`strat-creator-auto-created` or a `strat-creator-clone-*` label), the RFE stays batchable and `strategy-create` builds a replacement, even if the closed STRAT is still linked. Legacy or manually created closed STRATs keep excluding their RFE; explicit single-RFE and resume runs apply the same rule (the host's expected create skip and `strategy-create` Path A). A STRAT whose resolution contradicts its status (for example `Release Pending` with resolution `Done`) never stops discovery: its RFE stays excluded, even beside an open replacement, and a warning naming the STRAT goes to stderr.

After both stages, the first `batch_size` (default 10) remaining RFEs are selected.

### Known Pre-Filter Gaps

The pre-filter is conservative but not perfectly aligned with skill-level gates:

| Scenario | Pre-filter | Skill | Impact |
|---|---|---|---|
| Multiple open STRATs (both New) | Passes | Skips | Wastes a batch slot (rare — 1-2 known cases) |
| Mixed-status STRATs (one Closed + one New, no skip labels) | Passes (the lone open STRAT is the replacement) | Imports the New one | None |
| Just-created STRAT, not yet refined | Passes | Re-imports (idempotent) | Only if pipeline crashes mid-run |

Use `--include-processed` to bypass pre-filtering when needed.

### Configuration

All filter parameters are externalized in `config/pipeline-settings.yaml` (the settings file `types/rfe-strategy/type.yaml` names) — no hardcoded labels in code. Work types are described in [`types/README.md`](types/README.md); `--type` selects one (default `rfe-strategy`), and each type names its own settings file. `react-shopping-cart-strategy` writes the HOW for Shop RFEs of the React demo storefront [fullsend-ai/react-shopping-cart](https://github.com/fullsend-ai/react-shopping-cart) and is run by hand with the skills only (the managed CI pipeline does not process its TSTAPP Stories).

```bash
# List all matching RFEs
python3 scripts/list-rfe-ids.py --jql-default

# First batch of 10
python3 scripts/list-rfe-ids.py --jql-default --batch-size 10

# Next batch of 10
python3 scripts/list-rfe-ids.py --jql-default --batch-size 10 --batch-offset 10

# Raw JQL override
python3 scripts/list-rfe-ids.py --jql 'project = RHAIRFE AND labels = "strat-creator-3.5"'

# Config file mode (legacy)
python3 scripts/list-rfe-ids.py --config config/road-to-production/batch-07.yaml
```

## Implementation Status

| Component | Type | Description |
|-----------|------|-------------|
| `strategy-create` | Skill | Creates strategy stubs from approved RFEs, saves original RFE snapshots |
| `strategy-refine` | Skill | Adds technical approach using architecture context, size-scaled templates |
| `strategy-review` | Skill | Scores via `strat-scorer` agents, then runs 4 independent prose reviewers |
| `strategy-feasibility-review` | Skill | Technical viability and effort credibility |
| `strategy-testability-review` | Skill | Measurable criteria and edge cases |
| `strategy-scope-review` | Skill | Right-sizing and scope boundaries |
| `strategy-architecture-review` | Skill | Platform fit and dependency correctness |
| `strategy-pull` | Skill | Pull a post-CI strategy from Jira into `local/` for human review |
| `strategy-push` | Skill | Resubmit a needs-attention strategy to CI after local fixes |
| `strategy-signoff` | Skill | Sign off a rubric-pass strategy as feature-ready |
| `assess-strat` | Skill | Score a single strategy or directory against the in-repository quality rubric |
| `export-rubric` | Skill | Export scoring rubric to `artifacts/strat-rubric.md` |
| `strat-scorer` | Agent | Restricted agent (Read/Write/Glob/Grep only) for scoring strategies |
| `strat-reviewer` | Agent | Isolated reviewer used by the four forked review skills, scoped to one strategy |
| `generate-report.py` | Script | HTML report with summary table and drill-down details |
| `generate-dashboard.py` | Script | Dashboard with aggregate stats across batch runs |

## Project Structure

```
strat-creator/
├── scripts/                # Python/shell scripts (Jira, frontmatter, state, reports)
│   ├── frontmatter.py          # YAML frontmatter read/write/schema
│   ├── state.py                # State persistence for long-running skills
│   ├── apply_scores.py         # Apply scorer results to review frontmatter
│   ├── fetch_issue.py          # Jira REST API fallback
│   ├── jira_utils.py           # Jira API, JQL search, pre-filtering
│   ├── list-rfe-ids.py         # RFE discovery (JQL, config, batching)
│   ├── find_strat_for_rfe.py   # Deterministic STRAT lookup via Cloners links
│   ├── pull_strategy.py        # Pull RHAISTRAT from Jira into local/
│   ├── fetch-architecture-context.sh
│   ├── assess-strat/                # In-repository scoring rubric and scripts
│   ├── generate-report.py      # Per-run HTML report
│   └── generate-dashboard.py   # Aggregate dashboard across runs
├── types/                  # Work-item type descriptors (rfe-strategy, initiative-strategy, react-shopping-cart-strategy) — see types/README.md
├── .claude/
│   ├── skills/                 # Claude Code skills (pipeline steps + reviewers)
│   └── agents/                 # Agent definitions
│       ├── strat-scorer.md         # Restricted scorer agent
│       └── strat-reviewer.md       # Isolated reviewer for the four review skills
├── config/                 # Pipeline config and batch files
│   ├── pipeline-settings.yaml  # JQL filters, batch size, skip labels, excluded statuses
│   ├── road-to-production/     # Road-to-production batch YAML files
│   ├── engineering35-batches/  # Engineering 3.5 batch YAML files
│   ├── jen-batches/            # Jen batch files for dry runs
│   └── *.yaml                  # Individual RFE lists
├── .context/               # Fetched at runtime (gitignored)
│   └── architecture-context/   # RHOAI platform architecture docs
├── local/                  # Human review workspace (gitignored, mirrors artifacts/ structure)
│   ├── strat-tasks/            # Pulled strategy files (workflow: local)
│   ├── strat-reviews/          # Pulled/generated review files
│   └── strat-originals/        # RFE context for pulled strategies
└── artifacts/              # Pipeline output (gitignored)
    ├── strat-tasks/            # Strategy documents with YAML frontmatter
    ├── strat-reviews/          # Review files + review comments
    ├── strat-originals/        # Original RFE snapshots
    ├── strat-rubric.md         # Exported scoring rubric
    └── pipeline-report.html    # Latest HTML report
```

## Documentation

- [Human Review Guide](docs/human-review-guide.md) — How staff engineers and architects handle strategies flagged by the pipeline
- [strat-creator on fullsend](.fullsend/README.md) — The `strat-single`, `strat-batch` and `strat-resume` agents, the `strat-pipeline` Workflow, and how to run or install them
- [Dashboard](https://strat-dashboard-0f1209.gitlab.io/) — Live dashboard with aggregate stats, per-run trends, and pipeline diagram
- [JSON API](https://strat-dashboard-0f1209.gitlab.io/summary.json) — Aggregated pipeline data for external consumers
  - Per-run data: `https://strat-dashboard-0f1209.gitlab.io/runs/<timestamp>.json` (e.g. `runs/20260419-093253.json`)

## Development

### Setup

```bash
uv sync
```

### Running Tests

```bash
# All tests
make test

# By category
make test-unit          # All offline checks, including emulator integration and E2E
make test-integration   # Integration tests (jira-emulator)
make test-e2e           # E2E pipeline replay (two scenarios)
make test-mermaid       # Mermaid workflow diagram validation
make test-workflow-smoke # Explicit opt-in: calls the model, requires paid-run authorization

# Or directly via pytest
uv run pytest tests/ -v --tb=short
```

Integration and E2E tests use [jira-emulator](https://github.com/jctanner/jira-emulator) — a real HTTP server started in-process — so no external Jira instance is needed.

### CI

Tests run automatically on PRs and pushes to `main` via GitHub Actions (Python 3.11 + 3.12 matrix). See `.github/workflows/tests.yml`.

## Related Projects

- **rfe-creator** — Phase 1: RFE assessment pipeline (upstream). Has `strat.*` skill stubs that these skills were forked from.
- **strat-pipeline** (GitLab) — CI runner for this pipeline
- **strat-pipeline-data** (GitLab) — Data repo with timestamped run artifacts and JSON outputs
- **strat-dashboard** (GitLab) — GitLab Pages site serving the dashboard and JSON API
