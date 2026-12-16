export const meta = {
  name: 'strat-pipeline',
  description: 'Create, refine, push and review strategies for the tickets the host pre-script locked',
  whenToUse: 'The strat-single, strat-batch and strat-resume fullsend agents run it; reads tmp/strat-input.json',
  phases: [
    { title: 'Read', detail: 'run input and progress' },
    { title: 'Create', detail: '/strategy-create over the locked RFEs' },
    { title: 'Refine', detail: 'one /strategy-refine per strategy' },
    { title: 'Push', detail: 'scripts/push_refined_strategies.py' },
    { title: 'Score', detail: 'one strat-scorer per strategy' },
    { title: 'Review', detail: 'one /strategy-review --scores-from per strategy' },
    { title: 'Result', detail: 'agent-result.json from the recorded progress' },
  ],
}

// The order lives here; the work lives in the skills and helpers. A workflow
// has no shell, so every command runs in a step agent, and each step records
// its outcome in tmp/strat-progress.json through scripts/strat_pipeline_state.py.
// A later host-prepared run can reuse verified saved work. A failed receipt
// is terminal within the current invocation; automatic fullsend retries are disabled. Workflow agents have no Agent tool, so the
// strat-scorer that /strategy-review would launch runs here as its own agent
// and the review consumes its result with --scores-from.
//
// Steps: create, refine, push, review. The host pre-script gives each RFE a
// resume point (resume_points, from Jira labels and the previous run's
// progress). create always runs: the sandbox starts with no artifacts, and for
// an RFE that already has a STRAT, strategy-create imports it (Path A) instead
// of cloning. An RFE whose resume point is review skips refine and push.

// Two copies of this file ship, byte for byte the same (a test checks it):
// .fullsend/plugins/strat-pipeline/workflows/ for fullsend, where the
// pre-script has vendored the skills into the target repository under their
// own names, and workflows/ in the strat-creator plugin for interactive use,
// where the skills and the scorer are namespaced: pass args
// {"namespace": "strat-creator:"} there.
const NS = (args && args.namespace) || ''
if (NS && !/^[a-z0-9-]+:$/.test(NS)) throw new Error(`namespace must look like "strat-creator:", got ${NS}`)

const HEADLESS =
  'You are one step of an automated pipeline running headless in a sandbox. Nobody can ' +
  'answer questions: never use AskUserQuestion, and decide from the skill\'s own rules. ' +
  'Never lock or unlock Jira issues and never run scripts/lock_issues.py; the host owns ' +
  'the locks. Run commands from the repository root exactly as written.\n\n'
  + 'A freshness/input-change error ends that ticket assignment. Preserve all files and intent; ' +
  'never refresh the baseline, repair inputs or retry the Skill after that error.\n\n'

// Any Jira or local key: scripts/strat_pipeline_state.py checks each against the
// run's work-item type (an RFE and its STRAT, or an Initiative paired with itself).
const STRAT = '^[A-Z][A-Z0-9]*-[0-9]+$'
const RFE = STRAT
const PAIR = {
  type: 'object',
  required: ['rfe', 'strat'],
  properties: { rfe: { type: 'string', pattern: RFE }, strat: { type: 'string', pattern: STRAT } },
}
const READ = {
  type: 'object',
  required: ['cwd', 'run_id', 'mode', 'dry_run', 'acquired_keys', 'review_only', 'create_done',
    'pending_create', 'strategies', 'refined', 'pushed', 'reviewed', 'deferred'],
  properties: {
    cwd: { type: 'string', minLength: 1 },
    run_id: { type: 'string', minLength: 1 },
    type: { type: 'string', pattern: '^[a-z0-9-]+$' },
    mode: { type: 'string', enum: ['single', 'batch', 'resume'] },
    dry_run: { type: 'boolean' },
    acquired_keys: { type: 'array', items: { type: 'string', pattern: RFE } },
    review_only: { type: 'array', items: { type: 'string', pattern: RFE } },
    create_done: { type: 'boolean' },
    pending_create: { type: 'array', items: { type: 'string', pattern: RFE } },
    strategies: { type: 'array', items: PAIR },
    refined: { type: 'array', items: { type: 'string', pattern: STRAT } },
    pushed: { type: 'array', items: { type: 'string', pattern: STRAT } },
    reviewed: { type: 'array', items: { type: 'string', pattern: STRAT } },
    deferred: { type: 'array', items: { type: 'object', required: ['key', 'reason'],
      properties: { key: { type: 'string', pattern: RFE }, reason: { type: 'string' } } } },
  },
}
const CREATE = {
  type: 'object',
  required: ['strategies'],
  properties: { strategies: { type: 'array', items: PAIR } },
}
const RECORDED = {
  type: 'object',
  required: ['recorded'],
  properties: {
    recorded: { type: 'string' },
    strategies: { type: 'array', items: { type: 'string', pattern: STRAT } },
    partial: { type: 'boolean' },
  },
}
const refineReceipt = (key) => ({
  type: 'object',
  additionalProperties: false,
  required: ['recorded'],
  properties: { recorded: { type: 'string', enum: [key, 'none'] } },
})

async function refinementCheckpoint(run, keys) {
  const key = { type: 'string', enum: keys }
  const snapshot = await agent(
    HEADLESS + 'Run `python3 scripts/strat_pipeline_state.py refine-status` once. ' +
      'Return its JSON field for field. This verifies current-run saved progress and ' +
      'the actual refined artifacts. Do not mark, edit or rerun refinement here. ' +
      'The plugin checks this structured result against the saved state.',
    { label: 'verify refinement progress', phase: 'Refine', effort: 'low', schema: {
      type: 'object', additionalProperties: false,
      required: ['kind', 'run_id', 'refined', 'rejected'],
      properties: {
        kind: { type: 'string', const: 'strat-refine-readiness' },
        run_id: { type: 'string', const: run.run_id },
        refined: { type: 'array', items: key, uniqueItems: true },
        rejected: { type: 'array', items: {
          type: 'object', additionalProperties: false, required: ['key', 'reason'],
          properties: { key, reason: { type: 'string', enum: ['not_recorded', 'invalid_artifact', 'input_changed'] } },
        } },
      },
    } },
  )
  if (!snapshot || snapshot.kind !== 'strat-refine-readiness' || snapshot.run_id !== run.run_id) return null
  const covered = [...snapshot.refined, ...snapshot.rejected.map((item) => item.key)]
  if (covered.length !== keys.length || new Set(covered).size !== keys.length ||
      covered.some((value) => !keys.includes(value))) return null
  return snapshot
}
// Observed on the tested Opus endpoint, Claude Code 2.1.296, run markov-run-687db37c:
// API Error: 400 tools.9.custom.input_schema: input_schema does not support
// oneOf, allOf, or anyOf at the top level. This is the tool-input boundary.
// Keep object roots; check cross-field consistency after each handoff.
// A deferral carries no recommendation, so recommendation cannot be required
// here; the review step checks it and gives an invalid verdict one reconcile.
const VERDICT = {
  type: 'object',
  required: ['key'],
  additionalProperties: false,
  properties: {
    key: { type: 'string', pattern: STRAT },
    recommendation: { type: 'string', enum: ['approve', 'revise', 'reject'],
      description: 'Required unless deferred is true: the recommendation record-review printed' },
    needs_attention: { type: 'boolean',
      description: 'Required unless deferred is true: false exactly when recommendation is approve' },
    deferred: { type: 'boolean' },
  },
}
const validVerdict = (verdict, key) => Boolean(verdict) && verdict.key === key &&
  ['approve', 'revise', 'reject'].includes(verdict.recommendation) &&
  verdict.needs_attention === (verdict.recommendation !== 'approve')
const deferredVerdict = (verdict, key) => Boolean(verdict) && verdict.key === key && verdict.deferred === true
const RESULT = {
  type: 'object',
  additionalProperties: false,
  required: ['kind', 'run_id', 'action', 'check_exit', 'receipt_id', 'receipt_sha256'],
  properties: {
    kind: { type: 'string', const: 'strat-completion' },
    run_id: { type: 'string', minLength: 1 },
    action: { type: 'string', enum: ['completed', 'failed'] },
    check_exit: { type: 'integer', enum: [0, 1] },
    receipt_id: { type: 'string', pattern: '^[a-f0-9]{32}$' },
    receipt_sha256: { type: 'string', pattern: '^[a-f0-9]{64}$' },
    deferred_rfes: { type: 'array', items: { type: 'string', pattern: RFE }, uniqueItems: true },
  },
}

const failed = []
const fail = (step, key) => {
  failed.push(key ? `${step}:${key}` : step)
  log(`${step}${key ? ' ' + key : ''}: no result`)
  return null
}

phase('Read')
const run = await agent(
  HEADLESS + 'Run `python3 scripts/strat_pipeline_state.py read` once and return the JSON it ' +
    'prints, field for field. If it exits nonzero, stop and report its error.',
  { label: 'read input', phase: 'Read', schema: READ, effort: 'low' },
)
if (!run) throw new Error('read: strat_pipeline_state.py read returned no result')
// rfe-strategy is the skills' default type, so its prompts stay as they were.
const dry = (run.type && run.type !== 'rfe-strategy' ? ` --type ${run.type}` : '') + (run.dry_run ? ' --dry-run' : '')
log(`run ${run.run_id}: ${run.acquired_keys.length} locked RFE(s)${run.dry_run ? ', dry run' : ''}`)

let strategies = run.strategies
// A partial create from an earlier attempt leaves the unresolved RFEs pending;
// only those go to strategy-create again.
if (!run.create_done && run.pending_create.length) {
  phase('Create')
  const created = await agent(
    HEADLESS +
      `Use the Skill tool to run the ${NS}strategy-create skill with args "${run.pending_create.join(' ')}${dry}". ` +
      'The keys are the selection; do not ask which RFEs or which source to use (use Jira). ' +
      'A ticket-specific freshness error defers that RFE: continue the remaining keys without repairing ' +
      'or retrying the changed ticket. Shared-input or unverifiable-input errors stop the assignment. ' +
      'When the skill has finished, run `python3 scripts/strat_pipeline_state.py record-create` ' +
      'and return the strategies list it prints.',
    { label: 'strategy-create', phase: 'Create', schema: CREATE },
  )
  if (created) strategies = created.strategies
  else {
    const recoveredCreate = await agent(
      HEADLESS + 'Run `python3 scripts/strat_pipeline_state.py record-create` once, then ' +
        '`python3 scripts/strat_pipeline_state.py read` once. Return the read JSON exactly. ' +
        'This reconciles saved creation and verified deferrals. Do not repeat creation or repair artifacts.',
      { label: 'reconcile creation', phase: 'Create', schema: READ, effort: 'low' },
    )
    if (!recoveredCreate || recoveredCreate.run_id !== run.run_id || recoveredCreate.cwd !== run.cwd ||
        JSON.stringify(recoveredCreate.acquired_keys) !== JSON.stringify(run.acquired_keys)) fail('create')
    else {
      Object.assign(run, recoveredCreate)
      strategies = run.strategies
      run.pending_create.forEach((key) => fail('create', key))
    }
  }
}

const reviewOnly = new Set(run.review_only)
const refined = new Set(run.refined)
const receipts = new Map()
const initialDeferred = new Set((run.deferred || []).map((v) => v.key))
const toRefine = strategies.filter((p) => !initialDeferred.has(p.rfe) && !refined.has(p.strat) && !reviewOnly.has(p.rfe))
if (reviewOnly.size) log(`resume point review: refine and push skipped for ${[...reviewOnly].join(' ')}`)
if (toRefine.length) {
  phase('Refine')
  const results = await parallel(
    toRefine.map((p) => () =>
      agent(
        HEADLESS +
          `First run \`python3 scripts/strat_pipeline_state.py ticket-status ${p.strat}\`. ` +
          'If eligible is false, return {"recorded":"none"} immediately. Otherwise ' +
          `use the Skill tool to run the ${NS}strategy-refine skill with args "${p.strat}${dry}". ` +
          `When it has finished and artifacts/strat-tasks/${p.strat}.md holds the refined strategy, ` +
          `run \`python3 scripts/strat_pipeline_state.py mark refine ${p.strat}\` and return what it prints. ` +
          'If the skill stopped without refining (for example a label gate), do not run the command; ' +
          'return {"recorded": "none"}.',
        { label: `refine ${p.strat}`, phase: 'Refine', schema: refineReceipt(p.strat) },
      ),
    ),
  )
  results.forEach((r, i) => {
    receipts.set(toRefine[i].strat, r)
  })
}

// A missing/malformed handoff is not proof that work failed, and a plausible
// handoff is not proof it finished. Reconcile disk evidence before push/review.
const refineKeys = strategies.filter((p) => !reviewOnly.has(p.rfe)).map((p) => p.strat)
if (refineKeys.length) {
  const snapshot = await refinementCheckpoint(run, refineKeys)
  refined.clear()
  if (snapshot) snapshot.refined.forEach((key) => refined.add(key))
  refineKeys.forEach((key) => {
    if (!refined.has(key)) fail('refine', key)
    else if (receipts.has(key) && (!receipts.get(key) || receipts.get(key).recorded !== key)) {
      log(`refine ${key}: receipt rejected/missing; completion verified from saved progress`)
    }
  })
}

const ready = strategies.filter((p) => refined.has(p.strat) || reviewOnly.has(p.rfe))
// A refined strategy is reviewed only once a recorded push covers it:
// strategy-review posts to Jira, and a review of text Jira does not show
// would be posted again by the resume run. Push coverage is per strategy, so
// a strategy refined after an earlier attempt's push gets a push of its own.
const pushed = new Set(run.pushed)
if (strategies.some((p) => refined.has(p.strat) && !pushed.has(p.strat))) {
  phase('Push')
  const pushPrompt = run.dry_run
    ? 'This is a dry run, so nothing is pushed to Jira. Run ' +
      '`python3 scripts/strat_pipeline_state.py mark push --skipped` once and return what it prints, ' +
      'including its strategies list.'
    : 'Run `python3 scripts/push_refined_strategies.py` once and do not retry it. If it exits 0, run ' +
      '`python3 scripts/strat_pipeline_state.py mark push`; if it exits nonzero, run ' +
      '`python3 scripts/strat_pipeline_state.py mark push --partial` instead. Return what that ' +
      'command prints, including its strategies list and partial flag. If that command exits ' +
      'nonzero, return {"recorded": "none"}.'
  const push = await agent(HEADLESS + pushPrompt, { label: 'push', phase: 'Push', schema: RECORDED, effort: 'low' })
  // Coverage is what `mark push` recorded: only strategies the push script
  // actually pushed (status Refined, matching jira_key, valid frontmatter).
  // A partial push saves coverage for the strategies pushed before the
  // failure, so the next prepared run resumes them at review instead of
  // refining again; this run fails and holds back every refined review.
  if (push && push.recorded === 'push' && push.partial !== true) (push.strategies || []).forEach((k) => pushed.add(k))
  else fail('push')
}

// One shell-capable step recovers verified saved work before restricted scorers.
const recovered = await agent(
  HEADLESS + 'Run `python3 scripts/strat_pipeline_state.py prepare-reviews` once and return its JSON. ' +
    'This recovers completed compositions/publication and records reviews without rescoring. ' +
    'If it fails, stop; do not repair or delete saved review evidence.',
  { label: 'prepare reviews', phase: 'Score', effort: 'low', schema: {
    type: 'object', required: ['reviewed', 'deferred'], additionalProperties: false,
    properties: {
      reviewed: { type: 'array', items: { type: 'string', pattern: STRAT } },
      deferred: { type: 'array', items: { type: 'object', required: ['key', 'reason'],
        properties: { key: { type: 'string', pattern: RFE }, reason: { type: 'string' } } } },
    },
  } },
)
if (!recovered || !Array.isArray(recovered.reviewed)) throw new Error('review preparation failed')
const reviewed = new Set([...run.reviewed, ...recovered.reviewed])
const deferred = new Set((recovered.deferred || []).map((v) => v.key))
const toReview = ready.filter((p) => !deferred.has(p.rfe) && !reviewed.has(p.strat) && (reviewOnly.has(p.rfe) || pushed.has(p.strat)))
const unpushed = ready.filter((p) => !reviewed.has(p.strat) && !toReview.includes(p))
if (unpushed.length) log(`not reviewed, no recorded push: ${unpushed.map((p) => p.strat).join(' ')}`)
if (toReview.length) {
  log(`${toReview.length} strateg${toReview.length === 1 ? 'y' : 'ies'} to score and review`)
  await pipeline(
    toReview,
    async (p) => {
      const runDir = `${run.cwd}/tmp/strat-assess/${p.strat}`
      const scored = await agent(
        'You are a strategy quality assessor. The shell-capable preparation step already checked ' +
          'for recoverable completed reviews. Use only your Read, Write, Glob and Grep tools.\n' +
          `1. Read \`${run.cwd}/scripts/assess-strat/agent_prompt.md\` for the full scoring rubric.\n` +
          '2. Follow its instructions exactly, substituting {KEY} for the strategy key and {RUN_DIR} for ' +
          "the run directory. Read the strategy from the data file below (not the path in the rubric's step 1).\n" +
          `3. If architecture context is available at \`${run.cwd}/.context/architecture-context/\`, use Glob ` +
          'and Grep to validate architecture claims against real component docs.\n' +
          `Strategy key: ${p.strat}\n` +
          `Data file: ${run.cwd}/artifacts/strat-tasks/${p.strat}.md\n` +
          `Run directory: ${runDir}`,
        { label: `score ${p.strat}`, phase: 'Score', agentType: `${NS}strat-scorer` },
      )
      if (scored === null) {
        fail('score', p.strat)
        throw new Error(`score ${p.strat}`)
      }
      return runDir
    },
    async (runDir, p) => {
      let verdict = await agent(
        HEADLESS +
          `First run \`python3 scripts/strat_pipeline_state.py ticket-status ${p.strat}\`. ` +
          `If eligible is false, return {"key":"${p.strat}","deferred":true} immediately. Otherwise ` +
          `use the Skill tool to run the ${NS}strategy-review skill with args "${p.strat} --scores-from ${runDir}${dry}". ` +
          `The scorer already wrote ${runDir}/${p.strat}.result.md. Review files already present before ` +
          'this skill began are stale; the skill must compose and publish this session\'s review. ' +
          `When the skill has finished, run ` +
          `\`python3 scripts/strat_pipeline_state.py record-review ${p.strat}\` and return what it prints. ` +
          `If a freshness error occurs, stop and return {"key":"${p.strat}","deferred":true}; do not launch more reviewers.`,
        { label: `review ${p.strat}`, phase: 'Review', schema: VERDICT },
      )
      if (!deferredVerdict(verdict, p.strat) && !validVerdict(verdict, p.strat)) {
        // A missing or inconsistent handoff is not proof the review failed:
        // record-review finishes a skipped compose/publish from the captured
        // reports and verifies them, so one bounded reconcile saves the batch.
        log(`review ${p.strat}: invalid verdict handoff; reconciling with record-review`)
        verdict = await agent(
          HEADLESS +
            `Run \`python3 scripts/strat_pipeline_state.py record-review ${p.strat}\` once and return what it ` +
            'prints. It composes and publishes only from the reviewer reports this run already captured, ' +
            'then verifies them. Do not run the review Skill, reviewers or scoring, and do not edit or delete ' +
            `review files. If it reports a freshness error, return {"key":"${p.strat}","deferred":true}. ` +
            `If it exits nonzero for any other reason, return {"key":"${p.strat}"}.`,
          { label: `reconcile review ${p.strat}`, phase: 'Review', schema: VERDICT, effort: 'low' },
        )
      }
      if (deferredVerdict(verdict, p.strat)) {
        log(`review ${p.strat}: deferred; final helper verifies live inputs independently`)
        return null
      }
      if (!validVerdict(verdict, p.strat)) {
        fail('review', p.strat)
        return null
      }
      reviewed.add(p.strat)
      return verdict
    },
  )
}

phase('Result')
const failedArgs = failed.map((f) => ` --failed ${f}`).join('')
const result = await agent(
  HEADLESS +
    `Run \`python3 scripts/strat_pipeline_state.py result${failedArgs}\` once. ` +
    'It validates actual input coverage, progress, artifacts and numeric review provenance, ' +
    'writes agent-result.json and tmp/strat-completion.json, and prints a completion receipt. ' +
    'Return that JSON exactly; never invent a successful check. The plugin verifies it against disk. ' +
    'Do not rerun skills, scoring or publication to repair a missing handoff.',
  { label: 'write result', phase: 'Result', schema: {
    ...RESULT, properties: { ...RESULT.properties, run_id: { type: 'string', const: run.run_id } },
  }, effort: 'low' },
)
if (!result) throw new Error('result: strat_pipeline_state.py result returned no result')
// Only the checked final receipt may reconcile a ticket failure as deferred.
// Invalid handoffs for fresh tickets retain the existing strict behavior.
const verifiedDeferred = new Set(result.deferred_rfes || [])
const unresolved = failed.filter((entry) => {
  const [, key] = entry.split(':')
  const rfe = key && (key.startsWith('RHAIRFE-') ? key : strategies.find((p) => p.strat === key)?.rfe)
  return !rfe || !verifiedDeferred.has(rfe)
})
if (unresolved.length || result.kind !== 'strat-completion' || result.run_id !== run.run_id ||
    result.action !== 'completed' || result.check_exit !== 0 ||
    !/^[a-f0-9]{32}$/.test(result.receipt_id || '') || !/^[a-f0-9]{64}$/.test(result.receipt_sha256 || '')) {
  throw new Error(`result: business completion not verified (${result.action || 'missing'}, check ${result.check_exit})`)
}
return result
