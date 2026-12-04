---
name: strategy-review
description: Adversarial review of a single refined strategy. Scores against rubric, then runs independent forked reviewers for detailed prose. Requires a strategy key argument.
user-invocable: true
allowed-tools: Read, Write, Edit, Glob, Grep, Bash, Skill, Agent
---

You are a strategy review orchestrator. Your job is to score and review a single strategy in `artifacts/strat-tasks/`, producing a review file with numeric scores and detailed prose.

## Dry Run Mode

If `--dry-run` is in `$ARGUMENTS`, skip ALL external writes:
- Do NOT write or update any Jira issues
- Do NOT post review comments to Jira — save them to `artifacts/strat-reviews/{id}-review-comment.md` instead
- DO still read from Jira and local artifacts (reads are safe)
- DO still create local review files in `artifacts/strat-reviews/`

For a prepared pipeline run, `tmp/strat-input.json` determines the mode.
Never add `--dry-run` to work around a live publication error. A prepared live
run rejects that override and requires successful publication before review
completion can be recorded.

## Local Mode

Check if strategy files exist in `local/strat-tasks/`. If they do, this is a local human review session pulled via `/strategy-pull`.

In local mode:
- Read strategy files from `local/strat-tasks/` instead of `artifacts/strat-tasks/`
- Read review files from `local/strat-reviews/` instead of `artifacts/strat-reviews/`
- Write review files to `local/strat-reviews/`
- **Skip ALL Jira writes** — no labels, no comments, no attachments posted to Jira
- **Skip the Pipeline Label Gate** (Step 1a) — the strategy was already processed by CI
- DO still run full scoring and prose reviews locally

Local mode is also active if any strategy file's frontmatter contains `workflow: local`.

If both `local/strat-tasks/` and `artifacts/strat-tasks/` have files, prefer `local/strat-tasks/`.

## Recovery Before Generation

For a pipeline invocation with `tmp/strat-input.json`, first run:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/publish_review.py RHAISTRAT-NNNN --check-only
```

Exit 0 means a current-run composed review and all its source hashes verify.
Run the same command without `--check-only` to finish/reconcile publication,
then return its numeric verdict. Skip scoring, specialist calls and the label
gate in this recovery path. Exit 3 means no review exists; continue below.
Any other failure stops recovery; do not overwrite invalid or changed evidence.
This preserves a review completed before a crash even if its verdict label is
already present. Local mode remains separate and does not publish to Jira.

## Step 1: Verify Artifacts Exist

This skill processes exactly **one strategy per invocation**. `$ARGUMENTS` must contain a strategy key (e.g., `RHAISTRAT-1531` or `STRAT-001`). If no key is provided, **stop with an error**: "No strategy key provided. Usage: /strategy-review RHAISTRAT-NNNN"

Read the strategy file in `artifacts/strat-tasks/`. If it doesn't exist or hasn't been refined yet (no "Strategy" section), tell the user to run `/strategy-refine` first and stop.

Check if a prior review exists in `artifacts/strat-reviews/`. If one exists for this strategy, read it — this is a re-review after revisions.

## Step 1a: Pipeline Label Gate

Read the strategy's frontmatter to get the `jira_key`. If `jira_key` is not null, run the scripted gate check:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/strat_label_gate.py RHAISTRAT-NNNN
```

`RHAISTRAT-NNNN` is the `jira_key`: for a same-ticket type it is the input ticket itself (an Initiative, or the Shop RFE's TSTAPP Story for `react-shopping-cart-strategy`), which the script accepts.

It prints `{"key": ..., "eligible": ..., "gate_label": ..., "gate_labels_present": [...]}`.
Act only on this JSON — do NOT read or interpret the label list yourself. The
script matches `strat-creator-rubric-pass` and `strat-creator-needs-attention`
(the type's `conventions.labels.rubric_pass` / `needs_attention`) exactly; lookalikes such as `rfe-creator-needs-attention` (inherited from the
source RFE) are not gate labels and never stop review. Exit 2 means Jira
credentials are missing: read the labels via MCP and rerun with
`--labels <comma-separated labels>`. Any other non-zero exit stops review.

If `eligible` is `false`, **stop** — it has already been processed by the pipeline:
- Do NOT review it
- Print `[SKIP] RHAISTRAT-NNNN — already has <gate_label>, skipping review`

For an explicit CI reprocess request only, a STRAT whose `gate_labels_present`
is exactly `["strat-creator-rubric-pass"]` may be
reviewed again if this command succeeds for the exact strategy:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/strat_reprocess.py RHAISTRAT-NNNN
```

It verifies the prepared request, acquired RFE, pipeline provenance and current
human gates. A failure stops review. Never override `needs-attention`, human
sign-off, or an active/completed STRAT state. Ordinary resume and discovery
retain their normal approval gate. Do not remove approval labels to bypass it.

## Step 2: Fetch Architecture Context

A type whose `pipeline.context_sources` entry named `architecture-context` has `args` (`react-shopping-cart-strategy`: the storefront's `docs/architecture`) has its own source: `python3 ${CLAUDE_SKILL_DIR}/scripts/type_registry.py arch-source <type>` prints `ARCH_DIR=<dir>` and `ARCH_FETCH_ARGS=<args>` (already shell-quoted; empty for the shared RHOAI checkout). For a type with non-empty `ARCH_FETCH_ARGS`, skip the rest of this step: if `ARCH_DIR` does not exist, run `bash ${CLAUDE_SKILL_DIR}/scripts/fetch-architecture-context.sh <ARCH_FETCH_ARGS>`, pasting the args as printed; with `--architecture-context <path>` in `$ARGUMENTS`, pass `--repo <path>` in place of the entry's `--repo`, plus `--ref <branch>` for `--architecture-ref <branch>`. Everywhere below, read that directory where `.context/architecture-context/` is named (start with its `ARCHITECTURE.md`); there is no `rhoai-*` version, `PLATFORM.md` or overlays.

If `--architecture-context <path>` is in `$ARGUMENTS`, use the local path:

```bash
bash ${CLAUDE_SKILL_DIR}/scripts/fetch-architecture-context.sh <path>
```

Otherwise, fetch from remote:

```bash
bash ${CLAUDE_SKILL_DIR}/scripts/fetch-architecture-context.sh
```

## Step 3: Use the in-repository assess-strat implementation

The scorer agent, rubric, skills, scripts, and tests are versioned in this
repository. The scorer agent is registered from `.claude/agents/strat-scorer.md`
and the scoring scripts live under `scripts/assess-strat/`. No bootstrap or
runtime clone is required.

## Step 4: Score Strategy

### Scores from a caller (`--scores-from <dir>`)

If `--scores-from <dir>` is in `$ARGUMENTS`, the caller has already run the
strat-scorer for this strategy and wrote `<dir>/<KEY>.result.md`. A Workflow
script does this: its agents have no Agent tool, so it launches the scorer as a
workflow agent of its own and passes the result directory here.

In this mode:
- Do NOT launch a scorer agent and do NOT delete or recreate `<dir>`.
- Check that `<dir>/<KEY>.result.md` exists. If it does not, **stop with an
  error**: "No scorer result at <dir>/<KEY>.result.md".
- Use `<dir>` as the run directory everywhere Step 5 says
  `tmp/strat-assess/review`.

Then continue with Step 5. Without the flag, follow the rest of this step.

### Launch the scorer

Launch a strat-scorer agent to produce numeric scores for the strategy. The
in-repository assess-strat implementation provides the rubric and agent
definition.

Create a clean run directory (removes stale result files from prior reviews in the same CI job):

```bash
rm -rf tmp/strat-assess/review
mkdir -p tmp/strat-assess/review
```

Spawn one agent (model: opus, run_in_background: true, subagent_type: strat-scorer) with this prompt:

```
You are a strategy quality assessor. Your task:
1. Read `{PROMPT_PATH}` for the full scoring rubric.
2. Follow its instructions exactly, substituting {KEY} for the strategy key and {RUN_DIR} for the run directory. Read the strategy from {DATA_FILE} (not the path in the rubric's step 1).
3. If architecture context is available at `{ARCH_DIR}`, use Glob and Grep to validate architecture claims against real component docs.
Strategy key: {KEY}
Data file: {DATA_FILE}
Run directory: {RUN_DIR}
```

Substitute all placeholders:
- `{PROMPT_PATH}` → absolute path of `scripts/assess-strat/agent_prompt.md`
- `{DATA_FILE}` → the strategy file path (e.g., `artifacts/strat-tasks/RHAISTRAT-1469.md`)
- `{KEY}` → the strategy key (e.g., `RHAISTRAT-1469`)
- `{RUN_DIR}` → `tmp/strat-assess/review`
- `{ARCH_DIR}` → `.context/architecture-context/`, or the type's own `ARCH_DIR` from `arch-source` (Step 2)

Wait for the scorer agent to complete.

## Step 5: Parse Scores and Apply Verdicts (AUTOMATED — no LLM judgment)

After the scorer agent has completed, run the scoring scripts to deterministically compute the verdict and apply it to the review file. With `--scores-from <dir>`, replace `tmp/strat-assess/review` with `<dir>` in all three commands:

```bash
# Parse .result.md files → scores.csv with deterministic verdicts
python3 scripts/assess-strat/parse_results.py tmp/strat-assess/review/

# Apply scores and verdicts to review file frontmatter
python3 ${CLAUDE_SKILL_DIR}/scripts/apply_scores.py tmp/strat-assess/review/scores.csv \
    --review-dir artifacts/strat-reviews \
    --result-dir tmp/strat-assess/review

# Print summary statistics
python3 scripts/assess-strat/summarize_run.py tmp/strat-assess/review/
```

**Do NOT manually extract scores, compute verdicts, or set frontmatter.** The scripts handle this deterministically. The verdict rules are (recorded as `schema.review.verdict_rules` in the type descriptor; `parse_results.py` applies them):
```
APPROVE:  total >= 6  AND  no zeros       → needs_attention=false
REVISE:   total >= 3  AND  ≤1 zero        → needs_attention=true
REJECT:   total < 3   OR   2+ zeros       → needs_attention=true
```

## Step 6: Run Prose Reviews

Before invoking any reviewer, begin a fresh, target-specific capture session:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/review_composition.py begin {KEY} \
    --scorer-result tmp/strat-assess/review/{KEY}.result.md
```

With --scores-from, substitute the supplied directory here too. This command
checks the score source and prepared review. Loaded plugin PostToolUse hooks bind
this session to the actual caller and save each delivered Skill result. Hook
capture is required; standalone Skill text without the plugin is insufficient.
In an interactive session a Skill call may return only a launch receipt; the
hook records that reviewer and captures its report when the fork delivers it.
Wait until all four reports have been delivered before Step 7.
If compose reports a missing role, its message names the launched reviewer agent and
whether that agent's delivery was rejected (with the reason) or never arrived —
inspect that before assuming a hook failure or re-running reviewers.
Run begin in its own Bash call; do not launch two begin sessions in one call.
Do not substitute transcripts, earlier scorer feedback or invented reports.


Use the **Skill tool** to invoke the type's reviewer skills in parallel — `pipeline.dimensions[]` in `types/<type>/type.yaml` (`<type>` is the `--type` value in `$ARGUMENTS`, default `rfe-strategy`), one `strategy-<name>-review` skill per dimension; today the four below. Each runs in its own isolated `context: fork` — no reviewer sees another's output. Pass the strategy key to each:

```
Skill(skill="strategy-feasibility-review", args="RHAISTRAT-NNNN")
Skill(skill="strategy-testability-review", args="RHAISTRAT-NNNN")
Skill(skill="strategy-scope-review", args="RHAISTRAT-NNNN")
Skill(skill="strategy-architecture-review", args="RHAISTRAT-NNNN")
```

Do NOT use the Agent tool for reviews. Use the Skill tool — the reviewer skills are defined in `.claude/skills/` and contain specific review instructions.

- **`strategy-feasibility-review`**: Can we build this with the proposed approach? Are effort estimates credible?
- **`strategy-testability-review`**: Are acceptance criteria testable? What edge cases are missing?
- **`strategy-scope-review`**: Is the strategy right-sized? Does the effort match the scope?
- **`strategy-architecture-review`** (if architecture context available — `pipeline.dimensions[3].condition.context_exists`): Are dependencies correctly identified? Are integration patterns correct?

Each reviewer resolves only the exact assigned strategy file and its source
(`source_rfe`, or an Initiative strategy's `source_initiative`). A local file for a different ticket does not change its mode.
The loaded strat-creator/strat-pipeline plugin blocks other ticket reads and
checks each completed assessment's target. If any return begins with
`REVIEW_SCOPE_ERROR:`, or any *delivered assessment* (not a launch receipt)
lacks the assigned heading or includes another strategy key, stop with an
error before composition or Jira publication. Do not treat
that result as a review, rewrite it into a valid report, or rerun the reviewer.

## Step 7: Compose the captured reviews (AUTOMATED)

Run the deterministic composer once:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/review_composition.py compose {KEY}
python3 ${CLAUDE_SKILL_DIR}/scripts/review_composition.py verify {KEY}
```

It writes the final review from the four actual delivered Skill results, preserving
all report text unchanged with role, caller/tool and source-hash attribution. It
exports each role report, the separate scorer assessment and a provenance manifest
beside the final file. Do not rewrite, summarize, harmonize or replace these
sections. Scorer feedback is labeled separately and cannot stand in for a missing
specialist. Missing or invalid required reports stop composition and publication.

The **numeric scores remain the sole approval gate**. The composer derives both
recommendation and needs_attention from those scores. Reviewer recommendations
populate reviewers.* from their own reports, remain informational and do not
change the numeric gate. Disagreements with that gate are explicitly listed and
all opposing findings remain in the full reports. Do not change either gate field
or reviewer frontmatter yourself. An architecture skip is recorded as skipped,
never as an invented approval.

A passing numeric gate can coexist with specialist dissent. State both facts to
the human reader; do not describe the review as unanimous or concerns as resolved.

## Step 8: Publish the Verified Review

Use the deterministic publisher. It builds a stable numeric summary with
specialist dissent, saves `{id}-review-comment.md`, reconciles an existing
comment and matching attachment, and applies the numeric verdict label.
Do not post through MCP, curl, inline Python, or another write path.

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/publish_review.py RHAISTRAT-NNNN
```

In dry-run mode use `--dry-run`; it saves the summary and skips external writes.
Standalone use without credentials also saves locally. A prepared live run
requires credentials and verified publication. `record-review` reads back the
exact summary, review attachment and numeric verdict label before recording
completion. A network error must remain a failed publication; do not substitute
dry-run or record it complete. For local human review, skip this step.

A pending or conflicting write stops publication. Preserve `tmp/strat-effects/`
and the verified review. Do not regenerate reports, change the summary, delete
write intent or repeat an uncertain POST to make recovery appear successful.

## Step 9: Advise the User

Based on the result:
- **Approved** (`needs_attention=false`): Tell the user the numeric gate passed and the strategy is ready for sign-off (for a type whose `pipeline.stages` has no `signoff`, `react-shopping-cart-strategy`: ready for a person to type `/fs-code` on the Story, which is its sign-off). Also identify any specialist dissent or skipped architecture assessment, which remains for the human reader.
- **Needs revision** (`needs_attention=true`, verdict=REVISE): List specific issues by dimension. Tell the user to edit the strategy, remove `needs-attention`, and re-run `/strategy-review`.
- **Fundamental problems** (`needs_attention=true`, verdict=REJECT): Recommend revisiting the RFE or re-running `/strategy-refine` with different constraints.

$ARGUMENTS
