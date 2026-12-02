# ADR-0002: Multi-Clone RFE Exclusion Override

## Status

Accepted. Amended by the
[2026-12-02 addendum](#addendum-2026-12-02-invalidation-based-release).

## Context

`find_processed_rfe_ids` in `scripts/jira_utils.py` decides which RFEs the
`batch-jql` pipeline should skip. It queries RHAISTRAT for clones that have
pipeline skip labels (`strat-creator-rubric-pass`, `strat-creator-needs-attention`,
`strat-creator-processing`) or are in an excluded status (`In Progress`, `Review`,
`Release Pending`, `Closed`, `Resolved`), traces their Cloners links back to
RHAIRFE keys, and adds those keys to an exclusion set. The implicit assumption is
one RHAISTRAT clone per RFE.

That assumption breaks in two scenarios:

1. **Strategy reject flow.** A user reviews a pipeline-generated strategy, decides
   it is inadequate, closes the original STRAT, and uses the skill locally to
   create a replacement with direct human feedback. This is the primary use case --
   it enables a deliberate reject-and-replace workflow where the pipeline's output
   is discarded and a human-guided strategy takes its place.
2. **Release-cycle rollover.** A STRAT is closed at the end of release N and a new
   clone is created for release N+1.

In both cases, the old closed clone triggers exclusion and the pipeline never sees
the replacement. RHAIRFE-2100 was stranded for 24+ days because of this -- its old
clone (RHAISTRAT-1755, Closed with `strat-creator-rubric-pass`) blocked the new
clone (RHAISTRAT-2210, New, no labels) from ever being processed.

Three approaches were considered:

- **Exclude only when all clones are terminal.** Correct semantics for any number
  of clones, but requires fetching all RHAISTRAT issues to build a complete
  RFE-to-clones map. Broader queries and more complex logic than the bug warrants.
- **Consider only the most recent clone.** Simple heuristic that handles the
  release-cycle-rollover case but is fragile if multiple active clones exist
  simultaneously.
- **Override when exactly one open clone needs processing.** Keeps the existing
  exclusion as the default and adds a narrow override for the replacement-clone
  case. Rejects the self-split antipattern (2+ open clones) by design.

## Decision

Keep the existing exclusion logic as the default. After building the exclusion
set, run two additional queries:

1. Count all open clones per RFE -- RHAISTRAT issues not in any excluded status,
   regardless of labels.
2. Identify which RFEs have at least one open clone without skip labels.

Override the exclusion (remove the RFE from the processed set) only when both
conditions hold:

- The RFE has **exactly one** open RHAISTRAT clone (total, including labeled ones).
- That sole open clone has **no skip labels**.

This means:

| Open clones (total) | Unlabeled among them | Override? | Rationale |
|-|-|-|-|
| 0 | 0 | No | All clones are terminal; work is done |
| 1 | 1 | **Yes** | Replacement clone needs processing |
| 1 | 0 | No | Sole open clone already has a skip label |
| 2+ | any | No | Multiple open clones; ambiguous, let humans sort it out |

The "exactly one" constraint is load-bearing: it prevents the pipeline from
repeatedly re-discovering an RFE that has multiple open clones. Without it, an
RFE with two unlabeled open clones would pass the override, enter `batch-jql`,
and be picked up by `strategy-create`, which checks for multiple open STRATs and
skips the RFE as ambiguous. The RFE would then be rediscovered on the next
6-hour cycle, consuming a batch slot without processing either clone -- the same
silent pipeline starvation this fix aims to prevent.

The two-query separation (count all open clones, then check labels) is also
load-bearing: a single query that filters out skip-labeled clones before counting
would make an RFE with one unlabeled clone and one labeled clone look like it has
exactly one open clone, triggering a false override.

## Consequences

Positive:

- Unblocks the replacement-clone case with minimal change to the existing
  exclusion logic. The two original queries are unchanged; the override is
  additive.
- Rejects the self-split antipattern by design -- 2+ open clones stay excluded.
- Two extra Jira queries only fire when the processed set is non-empty, so no
  cost on runs that find nothing to exclude.

Negative:

- Does not handle a legitimate need for multiple open clones from the same RFE.
  If that need arises, this rule must be revisited.
- An RFE with zero open clones and only terminal clones without skip labels (e.g.
  a STRAT closed without ever reaching `rubric-pass`) will not be excluded by the
  original queries and will re-enter the pipeline, potentially triggering a new
  clone. This is acceptable -- if no clone completed successfully, the RFE
  genuinely needs reprocessing.

## Related

- [Bug report](../bugs/open/find-processed-rfe-ids-over-excludes.md)
- `scripts/jira_utils.py`: `find_processed_rfe_ids`, `_count_rfe_clones_from_issues`

## Addendum (2026-12-02): Invalidation-based release

The sections above are kept as the original record. This addendum records the
behavior added by #137 (for #136) and names the parts of the original rules it
supersedes. The code is authoritative where the two differ.

### What changed

A person who closes a STRAT without removing its Cloners link no longer
deadlocks the RFE. A clone is **invalidated** when `clone_invalidated()` in
`scripts/jira_utils.py` says so: its status is `Closed` or `Resolved`
(`CLONE_TERMINAL_STATUSES`), or it has a resolution. An invalidated clone is a
human rejection, not completed work. `create_clone()` never adopts or relinks
it, so a fresh create can build a replacement. A retained same-run clone effect
(pending or verified) still stops for reconciliation instead of authorizing
another creation.

A clone is **contradictory** when it has a resolution on a non-terminal status
(for example `Release Pending` + `Done`), or when the resolution or status
field is missing. A contradictory clone is neither live nor invalidated.

### Release conditions in batch discovery

`find_processed_rfe_ids()` now has a second override beside the original
exactly-one-open-clone override. It removes an RFE from the processed set when
all of these hold:

- At least one clone excludes the RFE, and every excluding clone is invalidated.
  An unresolved clone in an active status (`In Progress`, `Review`,
  `Release Pending`) still excludes.
- No clone linked to the RFE, closed or open, has a skip label
  (`strat-creator-rubric-pass`, `strat-creator-needs-attention`,
  `strat-creator-processing`).
- No invalidated clone has `strat-creator-human-sign-off`.
- Every invalidated clone was made by the pipeline (`pipeline_made()`: the
  `strat-creator-auto-created` label or a `strat-creator-clone-*` marker
  label). Legacy or manually created closed STRATs keep excluding the RFE.
- The RFE has no open clone. Invalidated clones are never counted as the open
  replacement.

After both overrides, a contradictory clone from either search keeps its RFE
excluded, even beside an open replacement. This quarantine is per RFE: it does
not stop discovery, and a warning naming the clone goes to stderr.

Explicit single-RFE and resume runs apply the same rules:
`expected_create_skip()` in `.fullsend/shared/prepare_run.py` and
`strategy-create` Step 5a (Path A). Closed and Resolved clones are set aside. A
closed clone with a gate label (`rubric-pass`, `needs-attention`,
`human-sign-off`) or `strat-creator-processing`, or one without pipeline
provenance, blocks replacement unless exactly one open STRAT remains. That
open STRAT is the existing replacement and is imported. If every clone was set
aside and none blocks, the RFE is eligible for a replacement on a fresh create
(Path B). A retained pending or verified clone effect from the same run does
not authorize another creation: `perform()` in `scripts/strat_side_effects.py`
raises `UncertainWrite`, and if the verified clone was since closed,
`create_clone()` stops for reconciliation. A contradictory clone skips the RFE.

### Superseded parts of the original rules

- **"Override ... only when both conditions hold"** (Decision). The
  exactly-one-open-unlabeled-clone override is no longer the only release. The
  invalidation-based release above is a second, independent one. Both are
  subject to the contradictory-clone quarantine.
- **The `0 | 0 | No` row ("All clones are terminal; work is done").** "Terminal"
  now means invalidated, and invalidated is not "work done". With zero open
  clones, the RFE is released when the conditions above hold. It stays excluded
  when any clone is active, skip-labeled or contradictory, or when an
  invalidated clone is signed off or lacks pipeline provenance. The `1 | 1 | Yes`
  row still applies, but contradictory open clones are not counted and still
  quarantine the RFE.
- **"Two extra Jira queries only fire when the processed set is non-empty"**
  (Consequences). The open-clone search now runs whenever
  `excluded_strat_statuses` is configured. It classifies every open clone, so
  a lone contradictory open clone is quarantined even when its RFE was not
  otherwise excluded. The excluded-status search also fetches `status`,
  `resolution` and `labels`.
- **The negative consequence about zero open clones and terminal clones without
  skip labels** (Consequences). A `Closed`/`Resolved` clone is in
  `excluded_strat_statuses`, so it does exclude the RFE through the original
  queries. Re-entry now happens only through the release above, which requires
  pipeline provenance and no human sign-off.

### Unresolved decisions

- #145: whether `Release Pending` is terminal (`CLONE_TERMINAL_STATUSES`).
  Until it is decided, `Release Pending` + resolution (the normal state of a
  shipped strategy) is contradictory and keeps its RFE excluded.
- #146: how to treat a closed STRAT that still has a verdict label
  (`rubric-pass` or `needs-attention`). Until it is decided, such a clone keeps
  its RFE excluded, unless exactly one open unlabeled clone exists. Closing a
  STRAT as rejected therefore also needs the verdict label removed, or the clone
  delinked, before a replacement is created.

Related: #136, #137, #140; `scripts/jira_utils.py`: `clone_invalidated`,
`_split_invalidated_clones`, `pipeline_made`.
