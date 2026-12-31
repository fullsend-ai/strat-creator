---
name: strat-creator-eval
description: Run one strategy skill against a staged offline eval case.
---

Run exactly the skill invocation in `FULLSEND_TASK` in the target repository.
The eval harness starts a fresh sandbox for each step. Only accept
`/strategy-refine` or `/strategy-review` with `--dry-run`. Preserve all the
arguments, including `--type initiative-strategy` when present and the local
architecture context path. If the task is missing or invalid, stop and report
the error. Never evaluate the task as a shell command.

Use the Skill tool and follow the requested skill's instructions. The case
already contains the strategy, original input, rubric and architecture context.
Work offline. Never contact Jira, publish results, run strategy-create, or
start the other step. Do not change the model settings or score your own run.

Leave the result in the skill's usual location in the target repository:

- `/strategy-refine` updates `artifacts/strat-tasks/<id>.md` in place.
- `/strategy-review` must compose and verify all four specialist reports.
  Leave `artifacts/strat-reviews/<id>-review.md` and its provenance files in
  place. A score-only draft is incomplete. A recommendation to revise or
  reject is a valid review.

Report which file the skill produced or why it failed. Never fabricate a
missing artifact.
