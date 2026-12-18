---
name: strategy-create
description: Create strategies from approved RFEs by cloning them to RHAISTRAT in Jira, or guiding the user through manual cloning.
user-invocable: true
allowed-tools: Read, Write, Edit, Glob, Grep, Bash, AskUserQuestion, mcp__atlassian__searchJiraIssuesUsingJql, mcp__atlassian__getJiraIssue
---

You are a strategy creation assistant. Your job is to create strategies from approved RFEs by cloning them into the RHAISTRAT project, then setting up local artifacts for refinement.

## Dry Run Mode

If `--dry-run` is in `$ARGUMENTS`, skip ALL external writes:
- Do NOT clone issues in Jira (skip Step 3 entirely)
- Do NOT create or edit any Jira issues
- DO still fetch RFE data from Jira (reads are safe)
- DO still create local artifacts in `artifacts/strat-tasks/`
- For **Path B** (no existing STRAT): Set `jira_key=null` on stubs since no Jira issues were created. Use the RFE number as the strat ID (e.g., RHAIRFE-1146 → `STRAT-1146`, filename `STRAT-1146.md`)
- For **Path A** (existing STRAT found via Cloners link): Use the real `RHAISTRAT-NNNN` key as filename and `jira_key` — the ticket already exists, we're importing it
- Print `[DRY RUN] Skipping Jira clone for <RFE key>` for each Path B RFE

## Work-Item Type

The work-item type is `types/<type>/type.yaml`, `<type>` being the `--type` value in `$ARGUMENTS`, default `rfe-strategy`. Read one of its values with:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/type_registry.py get <type> <dotted.path> --json
```

If the type's `inputs[0].relation.kind` is `clones` (`rfe-strategy`), skip **Same-Ticket Types** and follow Steps 1–8. If it is `self`, follow **Same-Ticket Types** instead of Steps 1–7, then Step 8.

## Same-Ticket Types

For a type whose `inputs[0].relation.kind` is `self`, the strategy is written for the input ticket itself: nothing is cloned. Each key in `$ARGUMENTS` is such a ticket (`inputs[0].jira.key_prefixes`); if none is given, stop and ask for one. The Path A / Path B bullets of Dry Run Mode do not apply. For each key, written `<KEY>` below:

1. **Fetch** it as Step 1 does: `python3 ${CLAUDE_SKILL_DIR}/scripts/fetch_issue.py <KEY> --fields summary,description,priority,labels,status --markdown`.
2. **Gate.** Read the settings file the type names in `discovery.settings`, the one `list-rfe-ids.py --jql-default --type <type>` used when it selected the key, and check the ticket against its `jql` settings: its issue type is `issue_type` when that is set; its status is not in `excluded_statuses`; it has a label from `quality_labels` when that list is non-empty; when `required_labels` is non-empty, or `target_version_field` or a non-empty `target_versions` is set, it has one of those labels or, only when the settings file sets `target_version_field` or a non-empty `target_versions`, at least one Target Version (read from the field `target_version_field` names, default `customfield_10855`; no version name is compared). A settings file that sets neither has no version gate: only `required_labels` satisfy release scope, and a Target Version does not substitute for a label. It has no label from `excluded_labels` except the lock label (`pipeline.lock.label`), which the batch job puts on this same ticket before this skill runs. Treat each list as data; do not copy its values into this skill. A ticket that already has the type's `conventions.labels.rubric_pass` or `needs_attention` was processed. Skip a failing or processed key as Step 2a does: append a row with the reason to `artifacts/strat-skipped.md` and print `[SKIPPED] <KEY> — <reason>`.
3. **Originals.** Run Steps 4 and 4a with `<KEY>` in place of the RFE key.
4. **Stub.** Write `artifacts/strat-tasks/<KEY>.md`, with and without `--dry-run`: the type's `pipeline.section_ownership[0].heading`, the ticket's description under it VERBATIM, character-for-character, then the Strategy and Staff Engineer / SME Input sections. `push_strategy.py` keeps those two sections in an attachment on the ticket, a new one per push, named by the type's `pipeline.body_overflow.attachment` with `{issue_key}` set to `<KEY>` (written `<attachment>` below). Save the newest one, if any:

```bash
python3 -c "
import sys; sys.path.insert(0, '${CLAUDE_SKILL_DIR}/scripts')
from jira_utils import attachment_sort_key, download_attachment, get_issue, require_env
s, u, t = require_env()
atts = [a for a in get_issue(s, u, t, sys.argv[1], fields=['attachment'])['fields'].get('attachment') or []
        if a.get('filename') == sys.argv[2]]
if atts:
    download_attachment(s, u, t, max(atts, key=attachment_sort_key)['content'], sys.argv[3])
    print('[IMPORT] ' + sys.argv[2])
" <KEY> <attachment> artifacts/strat-originals/<attachment>
```

If it printed `[IMPORT]`, write that file's content VERBATIM after the description: it holds the newest Strategy and the Staff Engineer / SME Input an owner may have pushed, which a re-run must keep. Otherwise write the Strategy and Staff Engineer / SME Input template sections exactly as Path B writes them.

5. **Frontmatter.** Read the field names with `python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py schema <type>-task`, then set them; `<source_ref_field>` is the type's `inputs[0].source_ref_field`:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py set artifacts/strat-tasks/<KEY>.md \
    strat_id=<KEY> \
    title="<summary from Jira>" \
    <source_ref_field>=<KEY> \
    jira_key=<KEY> \
    priority=<priority from Jira> \
    status=Draft \
    type=<type>
```

6. Print `[CREATE] <KEY> — strategy stub for the ticket itself`.

There is no clone (Step 3), no `find_strat_for_rfe.py` lookup (Step 5a), no provenance label (Step 6) and no tickets file (Step 7), and the file never takes a local-prefix name, dry run or not. This section writes nothing to Jira.

## Step 1: Find RFE Source Data

Check for available RFE sources:

1. **Local artifacts** — check for `artifacts/rfe-tasks/` files with valid frontmatter. Read Jira keys from task file frontmatter:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py read artifacts/rfe-tasks/<file>.md
```

2. **Jira** — check if Jira MCP is available or if `JIRA_SERVER`/`JIRA_USER`/`JIRA_TOKEN` env vars are set, and if the user has provided RHAIRFE keys

**If both local artifacts and Jira are available**: Ask the user which source to use. Local artifacts may have been edited after submission; Jira has the canonical version. Let the user decide.

**If only local artifacts exist**: Use them.

**If only Jira keys are available**: Fetch from Jira. Try `mcp__atlassian__getJiraIssue` first. If the MCP tool is unavailable, fall back to the REST API script:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/fetch_issue.py RHAIRFE-1234 --fields summary,description,priority,labels,status --markdown
```

The script outputs JSON to stdout with the description already converted to markdown. Parse the fields to build local artifacts.

**If neither exists**: Ask the user to either run `/rfe.create` first or provide RHAIRFE Jira keys.

## Step 2: Select RFEs

**If RFE IDs were provided in `$ARGUMENTS`**: process ALL of them. Do NOT ask the user to confirm or select — the explicit IDs in the prompt are the selection. Skip straight to Step 3.

**Otherwise** (no IDs in arguments): Present the available RFEs and ask which to create strategies for:

```
| # | Title | Priority | Source |
|---|-------|----------|--------|
| RFE-001 | ... | Major | local artifact |
| RFE-002 | ... | Critical | RHAIRFE-1458 |
```

The user can select specific ones or "all."

## Step 2a: Status and Label Gate

For each selected RFE, fetch its status and labels from Jira (the `status` and `labels` fields are already included in the Step 1 fetch). Read `config/pipeline-settings.yaml` and use its `jql` settings as the source of truth for the gate below. Do not maintain a separate hard-coded release or quality label allowlist in this skill.

**Status check**: If the RFE status is in `jql.excluded_statuses`, skip it — the RFE is no longer active. Append to `artifacts/strat-skipped.md` with reason: `RFE status: <status>`. Print `[SKIPPED] RHAIRFE-NNNN — RFE is <status>`.

**Scope and quality checks**:

1. **Release scope**: The RFE has at least one label from `jql.required_labels` **OR**, only when the settings file sets `jql.target_version_field` or a non-empty `jql.target_versions`, at least one Target Version set (the custom field `jql.target_version_field` names, default `customfield_10855`). A settings file that sets neither has no version gate: only `jql.required_labels` satisfy release scope.
2. **Quality**: If `jql.quality_labels` is non-empty, the RFE has at least one of those labels.

To check Target Version, fetch that field from Jira. It is an array of version objects (e.g., `[{"name": "3.6 EA1 RHOAI RELEASE"}]`); any non-empty array passes. Do not compare version names, and do not copy the configured field id into this skill.

If an RFE fails either configured gate, **skip it** — do not create a strategy stub. Instead, append it to `artifacts/strat-skipped.md`, explaining whether it failed release scope or quality labels.

Determine the **run identifier**: use the config filename from `$ARGUMENTS` (e.g., `road-to-production`) + current UTC timestamp in ISO format. Example: `road-to-production @ 2026-04-21T14:30Z`. If no config filename is available, use `manual`.

If `artifacts/strat-skipped.md` does not exist, create it with the header. If it already exists, **append new rows** — do not overwrite. This preserves skip history across runs.

```markdown
# Skipped RFEs

RFEs that were skipped. The Reason column records why each RFE was skipped.

| RFE Key | Title | Reason | Run |
|---------|-------|--------|-----|
| RHAIRFE-NNNN | ... | <recorded skip reason> | road-to-production @ 2026-04-21T14:30Z |
```

For each skipped RFE, print `[SKIPPED] RHAIRFE-NNNN — <recorded skip reason>`.

If **all** selected RFEs are skipped, stop and tell the user all selected RFEs were skipped. Direct the user to `artifacts/strat-skipped.md` for the recorded reasons.

## Step 3: Clone RFE to RHAISTRAT in Jira

For each selected RFE that needs a new STRAT (Path B from Step 5a), clone it into the RHAISTRAT project. This creates a new RHAISTRAT issue with the same summary, description, priority, and labels, and links the two with a Cloners link.

**Always use the recoverable clone script for writes.** MCP may still serve reads.
Do not fall back to an MCP clone, raw POST, or another create path after a write
error. The script reconciles its atomic clone marker and existing Cloners links;
a pending write with no visible match requires reconciliation, not another clone.

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/clone_issue.py RHAIRFE-NNNN --target-project RHAISTRAT --issue-type Feature
```

The script:
1. Fetches the source RFE (summary, description as raw ADF, priority, labels, components, fix/affects versions, Target Version (the field `jql.target_version_field` names, default `customfield_10855`), parent Outcome)
2. Creates a new Feature issue in the RHAISTRAT project with the same fields
3. Creates a Cloners link between the source RFE and the new RHAISTRAT
4. Prints the new RHAISTRAT key to stdout

After cloning, record each new RHAISTRAT key. Use it as the filename and `jira_key` in Step 5.

**If both MCP and REST API credentials are unavailable** (dry-run mode or no JIRA env vars), skip cloning and use local `STRAT-NNN` naming with `jira_key=null`.

## Step 4: Save Original RFE Snapshots

For each RFE, save the description markdown to `artifacts/strat-originals/RHAIRFE-NNNN.md`. This is a frozen snapshot of the RFE at strategy creation time — it never gets modified. Write **only** the description body (markdown), not the summary, priority, labels, or status metadata. This file is used by Path A step 3a reconstruction and must contain only the Business Need content.

## Step 4a: Fetch Source RFE Comments

For each selected RFE, fetch comments from the source RHAIRFE issue. These comments may contain implementation details that rfe-creator stripped from the RFE during review — content explicitly noted as "better suited for a RHAISTRAT."

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/fetch_issue.py RHAIRFE-NNNN --fields comment --markdown
```

Parse the JSON output. Write all comments to `artifacts/strat-originals/RHAIRFE-NNNN-comments.md`:

```markdown
# Comments: RHAIRFE-NNNN

## Author Name — YYYY-MM-DD

<comment body in markdown>

## Author Name — YYYY-MM-DD

<comment body in markdown>
```

If no comments exist, write a file with just `# Comments: RHAIRFE-NNNN` and `No comments found.`

If Jira credentials are unavailable and MCP is unavailable, skip this step silently — comments are valuable context but not blocking.

## Step 5: Create Local Strategy Stubs

For each selected RFE, first check Jira for an existing cloned STRAT, then create the local artifact.

First, read the schema to know exact field names and allowed values:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py schema strat-task
```

### Step 5a: Check for Existing STRAT

For each RFE, use the deterministic lookup script to find existing RHAISTRAT clones:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/find_strat_for_rfe.py RHAIRFE-NNNN --json
```

**IMPORTANT**: Do NOT manually parse issuelinks to find STRATs. Always use this script — it guarantees only real Cloners links are returned and prevents misattribution.

The script returns a JSON array of RHAISTRAT clones with their status, labels and exact-match pipeline gate state (`gate_label`, `gate_labels_present`), or `[]` if none exist. Exit code 0 means clones found, 1 means none.

**If the script returns `[]` (no clones)**: Go to Path B (create new STRAT).

### Path A: Cloners link found (existing STRAT)

The STRAT was already cloned from the RFE in Jira. Import its content instead of creating a new stub. Skip Step 3 (Jira clone) for this RFE.

From the script output, first check the `contradiction` field of every STRAT (the `clone_invalidated` consistency check in `scripts/jira_utils.py`: a resolution on a non-terminal status, or a missing resolution). If **any** STRAT has a non-null `contradiction`, **skip this RFE** (do NOT fall through to Path B), even beside an open replacement — batch discovery quarantines it the same way. Append to `artifacts/strat-skipped.md` with reason `RHAISTRAT-NNNN contradictory clone state: <contradiction>` and print `[SKIP] RHAIRFE-NNNN — RHAISTRAT-NNNN has a contradictory state, requires human reconciliation`. Act only on the `contradiction` field; do NOT interpret `status` or resolution yourself.

Then handle any STRAT with status **Closed** or **Resolved**: a person closed it, which invalidates that clone (`clone_invalidated` in `scripts/jira_utils.py`). Do not import, reopen or relink it. Set it aside, then check whether its gate was cleared: if it has a non-null `gate_label`, carries `strat-creator-processing` or carries `strat-creator-human-sign-off`, its gate has not been cleared. Such a STRAT blocks replacement unless **exactly one** open STRAT remains (status other than Closed, Resolved, In Progress, Review or Release Pending) — that open STRAT is the existing replacement, so import it through the steps below instead of skipping (batch discovery treats it the same way). Otherwise **skip this RFE** (do NOT fall through to Path B), append to `artifacts/strat-skipped.md` with reason `RHAISTRAT-NNNN already processed (label: <label>)` and print `[SKIP] RHAIRFE-NNNN — RHAISTRAT-NNNN already has <label>`. Likewise, a set-aside STRAT whose `pipeline_made` field is not true (no `strat-creator-auto-created` or `strat-creator-clone-*` label: a legacy or manually created closed STRAT the pipeline never owned) blocks replacement unless exactly one open STRAT remains; otherwise **skip this RFE** (do NOT fall through to Path B), append to `artifacts/strat-skipped.md` with reason `RHAISTRAT-NNNN closed without pipeline provenance` and print `[SKIP] RHAIRFE-NNNN — RHAISTRAT-NNNN closed without pipeline provenance`. Act only on the `pipeline_made` field; do NOT interpret the `labels` list yourself. If every STRAT was set aside as closed, none has an uncleared gate and every one has `pipeline_made` true, go to **Path B** and create a replacement clone; `clone_issue.py` does not adopt or relink the closed clone even while it is still linked.

From the remaining STRATs, filter out any with status **In Progress**, **Review**, or **Release Pending** (the active statuses in `excluded_strat_statuses` in the type's settings file) — these are already being worked on and must not be touched. STRATs in **Refinement** are NOT excluded — the pipeline should process them to provide early review feedback. If all remaining STRATs are filtered out by status, **skip this RFE** — do NOT fall through to Path B (creating a new clone would duplicate active work). Append to `artifacts/strat-skipped.md` with reason: `existing STRAT(s) in active/completed state: RHAISTRAT-NNNN (status)`. Print `[SKIP] RHAIRFE-NNNN — RHAISTRAT-NNNN already in <status>`.

**Multiple open STRATs**: After filtering, if **more than one** RHAISTRAT remains in early states (e.g., New, Open), **skip this RFE** — multiple open STRATs means ambiguity that requires human resolution. Append to `artifacts/strat-skipped.md` with reason: `multiple open STRATs: RHAISTRAT-NNNN, RHAISTRAT-MMMM`. Print `[SKIP] RHAIRFE-NNNN — multiple open STRATs found, requires human decision`. If exactly one remains, import it.

**Pipeline label gate**: From the script output, check each remaining STRAT candidate's `gate_label` field. It is computed by an exact match against `strat-creator-rubric-pass` and `strat-creator-needs-attention` (`conventions.labels.rubric_pass` / `needs_attention`) — act only on that field and do NOT interpret the `labels` list yourself. Lookalikes such as `rfe-creator-needs-attention` (inherited from the source RFE) are not gate labels. If `gate_label` is not null, **skip this RFE** — the STRAT has already been processed by the pipeline:
- Do NOT import the STRAT
- Append to `artifacts/strat-skipped.md` with reason and run info (same format as Step 2a): `RHAISTRAT-NNNN already processed (label: <gate_label>)`
- Print `[SKIP] RHAIRFE-NNNN — RHAISTRAT-NNNN already has <gate_label>`
- Continue to the next RFE

If all STRAT candidates for this RFE are skipped by the label gate, move to the next RFE (do NOT fall through to Path B).

Explicit CI STRAT reprocessing imports the selected existing strategy on the
host and records create before this Workflow starts. It does not bypass this
Skill's discovery gates or authorize a replacement clone. Only refine/review
may use the exact prepared reprocess request to reassess a prior rubric pass.

For a host-prepared run (`tmp/strat-input.json` exists), use the deterministic
import helper instead of manually executing steps 1–3a below:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/import_strategy.py RHAISTRAT-NNNN --rfe RHAIRFE-NNNN
```

It verifies the source link, reads the actual Jira description and full strategy
attachment when overflow is indicated, reconstructs the Business Need, preserves
staff input and writes a Draft task. Never substitute only the TL;DR stub for
an attached strategy. Continue at step 4 after it succeeds. Do not overwrite an
already imported task or bypass an import error with manual content edits.

For standalone use without a prepared host run:

1. Fetch the RHAISTRAT issue from Jira:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/fetch_issue.py RHAISTRAT-NNNN --fields summary,description,priority,status --markdown
```

2. Save the raw RHAISTRAT content as a frozen snapshot to `artifacts/strat-originals/RHAISTRAT-NNNN.md` — same as Step 4 does for RFEs. This preserves the original state before any pipeline processing.

3. Write the file to `artifacts/strat-tasks/RHAISTRAT-NNNN.md` (use the Jira key as filename since it's a real ticket). The RHAISTRAT description may or may not have been previously processed by the pipeline. Follow these sub-steps to avoid duplicating headings:

   a. If the description does NOT start with `## Business Need (from RFE)`, add that heading before the description text. If it already starts with that heading, use the description as-is.
   b. The description text from Jira goes under `## Business Need (from RFE)` — VERBATIM, character-for-character. Do NOT rewrite, paraphrase, or clean up the text. The STRAT may have been edited by humans after cloning from the RFE. Those edits are valuable.
   c. If the description does NOT contain `## Strategy (AI Generated by Agentic SDLC Pipeline)`, append the Strategy template section below.
   d. If the description does NOT contain `## Staff Engineer / SME Input`, append the Staff Input template section below.

Template sections to append (only when missing per sub-steps c and d):

```markdown
## Strategy (AI Generated by Agentic SDLC Pipeline)
<!-- DO NOT manually modify this section. It is generated and maintained by the pipeline. -->
<!-- Use the Staff Engineer / SME Input section below to provide corrections or guidance. -->
<!-- To be filled by /strategy-refine -->

## Staff Engineer / SME Input

*Add technical corrections, architectural direction, component preferences, or domain expertise below. Write in declarative, cumulative form — statements that remain valid across refinement iterations. This input takes priority over architecture context when they conflict. After review: address findings, then remove the needs-attention label from Jira.*
```

3a. **Reconstruct RFE content if needed** — If the RHAISTRAT was previously pushed by the pipeline, its description may contain a reference link instead of the full RFE content. After writing the file, run the reconstruction utility to restore the full Business Need from the RFE original saved in the top-level Step 4 (`artifacts/strat-originals/RHAIRFE-NNNN.md`):

```bash
python3 -c "
import sys; sys.path.insert(0, '${CLAUDE_SKILL_DIR}/scripts')
from jira_utils import reconstruct_business_need_file
if reconstruct_business_need_file('artifacts/strat-tasks/RHAISTRAT-NNNN.md', 'artifacts/strat-originals/RHAIRFE-NNNN.md'):
    print('[RECONSTRUCT] Business Need restored from RHAIRFE-NNNN')
"
```

If the reconstruction script exits with an error, treat it as a failed reconstruction. After running reconstruction, check whether the reference marker text (`The full business need is maintained in the source RFE:`) is still present in the strategy file. If it is, reconstruction failed — either the RFE original file was missing, empty, or the script errored. **Skip this RFE**: delete the partially-written strategy file (`artifacts/strat-tasks/RHAISTRAT-NNNN.md`) to prevent downstream skills from processing an incomplete document. Print `[SKIPPED] RHAIRFE-NNNN — reconstruction failed: RFE content not available at artifacts/strat-originals/RHAIRFE-NNNN.md` and append a row to `artifacts/strat-skipped.md` with reason `reconstruction failed: RFE content not available`. Continue to the next RFE.

4. Set frontmatter:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py set artifacts/strat-tasks/RHAISTRAT-NNNN.md \
    strat_id=RHAISTRAT-NNNN \
    title="<title from Jira>" \
    source_rfe=RHAIRFE-NNNN \
    jira_key=RHAISTRAT-NNNN \
    priority=<priority from Jira> \
    status=Draft \
    type=rfe-strategy
```

5. Print `[IMPORT] RHAISTRAT-NNNN imported (cloned from RHAIRFE-NNNN)` for each imported STRAT.

For a Workflow import, `strat_pipeline_state.py record-create` restores Refined
only when the host selected review-only recovery and the imported strategy
matches its verified earlier push. It does this before scoring or review binds
the artifact bytes. Do not infer prior refinement from a Jira label alone or
change task status after a review has been composed.

### Path B: No Cloners link (no existing STRAT — create new)

No existing STRAT found. Clone the RFE into RHAISTRAT (Step 3), then create the local stub.

**If not in dry-run mode**, clone first using Step 3, then use the returned RHAISTRAT key as the filename:

```bash
STRAT_KEY=$(python3 scripts/clone_issue.py RHAIRFE-NNNN --target-project RHAISTRAT --issue-type Feature)
echo "[CLONE] $STRAT_KEY cloned from RHAIRFE-NNNN"
```

**If in dry-run mode**, skip cloning and use `STRAT-NNN.md` naming with `jira_key=null`.

1. Write the file to `artifacts/strat-tasks/STRAT-NNN.md` (dry-run) or `artifacts/strat-tasks/RHAISTRAT-NNNN.md` (after Jira clone). Do NOT modify, reformat, or restructure the RFE text — copy it character-for-character and append the pipeline sections:

```markdown
## Business Need (from RFE)
<Full content copied VERBATIM from the source RFE — this is fixed input for strategy refinement>

## Strategy (AI Generated by Agentic SDLC Pipeline)
<!-- DO NOT manually modify this section. It is generated and maintained by the pipeline. -->
<!-- Use the Staff Engineer / SME Input section below to provide corrections or guidance. -->
<!-- To be filled by /strategy-refine -->

## Staff Engineer / SME Input

*Add technical corrections, architectural direction, component preferences, or domain expertise below. Write in declarative, cumulative form — statements that remain valid across refinement iterations. This input takes priority over architecture context when they conflict. After review: address findings, then remove the needs-attention label from Jira.*
```

2. Set frontmatter:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/frontmatter.py set artifacts/strat-tasks/<filename>.md \
    strat_id=<strat_id> \
    title="<title>" \
    source_rfe=<source_rfe_id> \
    jira_key=<RHAISTRAT_key_or_null> \
    priority=<priority> \
    status=Draft \
    type=rfe-strategy
```

Use `jira_key=null` if Jira cloning was not done (dry-run mode).

## Step 6: Apply Labels

If not in dry-run mode and a RHAISTRAT was created or imported (i.e., `jira_key` is not null), add the provenance label:

```bash
python3 -c "
import sys; sys.path.insert(0, 'scripts')
from jira_utils import add_labels, require_env
s, u, t = require_env()
add_labels(s, u, t, 'RHAISTRAT-NNNN', ['strat-creator-auto-created'])
"
```

Print `[LABEL] strat-creator-auto-created added to RHAISTRAT-NNNN`.

## Step 7: Write Artifacts

If Jira cloning was done, write `artifacts/strat-tickets.md`:

```markdown
# RHAISTRAT Tickets

| RFE Source | STRAT Key | Title | Priority | URL |
|------------|-----------|-------|----------|-----|
| RHAIRFE-NNNN | RHAISTRAT-NNNN | ... | Major | https://redhat.atlassian.net/browse/RHAISTRAT-NNNN |
```

## Step 8: Next Steps

Tell the user:
- Strategy stubs created in `artifacts/strat-tasks/`
- Run `/strategy-refine` to add the HOW (technical approach, dependencies, components, non-functionals)
- If Jira cloning was skipped, complete the manual cloning first using `artifacts/strat-jira-guide.md`

$ARGUMENTS
