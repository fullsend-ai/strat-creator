#!/usr/bin/env bash
# Host post-script for strat-single, strat-batch and strat-resume. fullsend
# runs it only after validate-output.sh passed, with TARGET_REPO_DIR set to
# the trusted checkout the run happened in and REPO_DIR to the downloaded,
# agent-writable repository. Self-contained like the pre-script: helpers come
# from the pinned host clone in STRAT_STATE_DIR.
#   1. copy the artifacts the validated result lists out of REPO_DIR as data
#      (handoff.py) into the target's artifacts/, with the progress record a
#      later strat-resume run reads (artifacts/strat-progress.json);
#   2. build the HTML report and pipeline data with the trusted scripts;
#   3. add the run's telemetry/ folder (agentic-telemetry/v1: usage.json and the
#      gzipped Fullsend metrics/spans), built once, secret-scanned and sealed;
#   4. when RESULTS_REPO_URL is set, push the run to the results repository,
#      and to Org Pulse when ORG_PULSE_URL and ORG_PULSE_API_TOKEN are set.
# Lock release is not done here: the CI cleanup (release-locks.sh) runs
# whether or not this script runs.
set -euo pipefail

: "${TARGET_REPO_DIR:?TARGET_REPO_DIR must be set}"
: "${STRAT_STATE_DIR:?STRAT_STATE_DIR must be set}"
CLONE="${STRAT_STATE_DIR}/strat-creator"
if [[ -z "${STRAT_CREATOR_REF:-}" || "$(git -C "${CLONE}" rev-parse HEAD 2>/dev/null || true)" != "${STRAT_CREATOR_REF}" ]]; then
  echo "ERROR: the host clone of strat-creator at ${CLONE} is missing or not at STRAT_CREATOR_REF" >&2
  exit 1
fi
SHARED="${CLONE}/.fullsend/shared"
: "${FULLSEND_VALIDATED_ITERATION_DIR:?no validated iteration}"
RESULT_FILE="${FULLSEND_VALIDATED_ITERATION_DIR}/agent-result.json"
python3 "${CLONE}/.fullsend/ci/fullsend-redact.py" check "${RESULT_FILE}"

field() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "${RESULT_FILE}" "$1"
}
ACTION="$(field action)"
MODE="$(field mode)"
echo "Result: action=${ACTION} mode=${MODE} run=$(field run_id) dry_run=$(field dry_run)"
echo "Summary: $(field summary | tr -s '[:space:]' ' ' | cut -c1-400)"
if [[ "${ACTION}" != completed ]]; then
  echo "unexpected validated action: ${ACTION}" >&2
  exit 1
fi
if [[ -z "${REPO_DIR:-}" || ! -d "${REPO_DIR}" ]]; then
  echo "ERROR: downloaded repository is unavailable" >&2
  exit 1
fi

PUBLISH_DIR="${STRAT_PUBLISH_DIR:-${FULLSEND_RUN_DIR:-${PWD}}/publish}"
HANDOFF="${PUBLISH_DIR}/handoff"
RESULTS="${PUBLISH_DIR}/results"
BUNDLE="${PUBLISH_DIR}/bundle"
mkdir -p -- "${PUBLISH_DIR}"
# Serialize the whole post-script, including results clone replacement.
exec 9>"${PUBLISH_DIR}/post.lock"
flock -x 9
python3 "${SHARED}/handoff.py" "${REPO_DIR}" "${HANDOFF}" "${RESULT_FILE}" "${HANDOFF}/strat-progress.json"
cp -f "${RESULT_FILE}" "${HANDOFF}/agent-result.json"
python3 "${CLONE}/.fullsend/ci/fullsend-redact.py" check "${HANDOFF}"
# The run's record lives in the target repository: artifacts/ as CI uploads it.
mkdir -p -- "${TARGET_REPO_DIR}/artifacts"
for dir in strat-tasks strat-reviews strat-originals; do rm -rf -- "${TARGET_REPO_DIR}/artifacts/${dir}"; done
cp -R "${HANDOFF}/." "${TARGET_REPO_DIR}/artifacts/"

label=single-rfe
[[ "${MODE}" != batch ]] || label=pipeline-settings
python3 "${SHARED}/prepare_publication.py" "${HANDOFF}" "${BUNDLE}" "${RESULT_FILE}" "${label}"

rm -rf -- "${RESULTS}"
if [[ -n "${RESULTS_REPO_URL:-}" ]]; then
  : "${RESULTS_PUSH_TOKEN:?RESULTS_PUSH_TOKEN is required with RESULTS_REPO_URL}"
  # Process-scoped Git auth: the token never lands in a remote URL or .git/config.
  auth="$(printf '%s:%s' "${RESULTS_GIT_USER:-oauth2}" "${RESULTS_PUSH_TOKEN}" | base64 | tr -d '\n')"
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="http.${RESULTS_REPO_URL}.extraHeader"
  export GIT_CONFIG_VALUE_0="Authorization: Basic ${auth}"
  unset auth
  bash "${SHARED}/publish/clone-data-repo.sh" "${RESULTS_REPO_URL}" "${RESULTS}"
  for dir in strat-tasks strat-reviews strat-originals reports telemetry; do rm -rf -- "${RESULTS:?}/${dir}"; done
  rm -f -- "${RESULTS}/strat-skipped.md" "${RESULTS}/strat-tickets.md" "${RESULTS}/pipeline-data.json"
else
  mkdir -p "${RESULTS}"
fi
cp -R "${BUNDLE}/." "${RESULTS}/"

# Telemetry: the same telemetry/ folder epic-decomposer and rfe-autofixer
# publish; its run_id is the run directory's name (run-<run id>). The run
# directory is immutable, so the telemetry outcome is decided once and sealed in
# $PUBLISH_DIR/telemetry-sealed (the folder, or the explicit "no telemetry"
# outcome); every attempt, retries included, republishes exactly that outcome.
# Fullsend wrote metrics.json before this post-script started; its span log may
# still grow, which the seal also absorbs. Publication refuses binary files
# because it cannot scan them: the uncompressed inputs are scanned before they
# are gzipped, and usage.json after it is written. Building telemetry never
# blocks the results: a failure seals "no telemetry" and publication goes on.
# (A GitLab job retry is a new job, so a new run id and run directory.)
TELEMETRY_SEALED="${PUBLISH_DIR}/telemetry-sealed"
# Fullsend's run directory holds metrics.json and run-telemetry.jsonl. Fullsend
# (v0.55.0) sets FULLSEND_RUN_DIR for validation scripts only; a post-script gets
# FULLSEND_VALIDATED_ITERATION_DIR=<run>/iteration-N/output and starts in <run>.
# The derived <run> is used only when it holds a telemetry input; otherwise the
# starting directory decides. Resolved here, before anything below changes directory.
TELEMETRY_RUN_DIR="${FULLSEND_RUN_DIR:-}"
iteration_layout='^(.+)/iteration-[0-9]+/output$'
if [[ -z "${TELEMETRY_RUN_DIR}" && "${FULLSEND_VALIDATED_ITERATION_DIR%/}" =~ ${iteration_layout} ]] \
   && { [[ -f "${BASH_REMATCH[1]}/metrics.json" ]] || [[ -f "${BASH_REMATCH[1]}/run-telemetry.jsonl" ]]; }; then
  TELEMETRY_RUN_DIR="${BASH_REMATCH[1]}"
fi
TELEMETRY_RUN_DIR="${TELEMETRY_RUN_DIR:-${PWD}}"
# The run's work-item type (run.json .type, rfe-strategy when absent) names the
# data repo folder below and, through its descriptor's org, usage.json "org".
# Read best-effort here so a missing run.json changes neither the seal nor a run
# that publishes nothing; the folder name below still requires it. An org lookup
# that fails passes no --org, so usage.json records "org": null.
TYPE="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("type") or "rfe-strategy")' \
  "${STRAT_STATE_DIR}/run.json" 2>/dev/null || true)"
ORG=""
if [[ -n "${TYPE}" ]]; then
  ORG="$(python3 "${CLONE}/scripts/type_registry.py" get "${TYPE}" org 2>/dev/null || true)"
  if [[ -z "${ORG}" ]]; then
    echo "WARNING: telemetry org not recorded: type_registry.py get ${TYPE} org failed" >&2
  fi
fi
seal_telemetry() {
  # Runs as an `if` condition, where set -e does not apply: return on any failure.
  local inputs="${PUBLISH_DIR}/telemetry-inputs" build="${PUBLISH_DIR}/telemetry-build" name
  rm -rf -- "${inputs}" "${build}" "${TELEMETRY_SEALED}" || return 1
  mkdir -p -- "${inputs}" "${build}" "${TELEMETRY_SEALED}" || return 1
  for name in metrics.json run-telemetry.jsonl; do
    if [[ -f "${TELEMETRY_RUN_DIR}/${name}" ]]; then
      cp -- "${TELEMETRY_RUN_DIR}/${name}" "${inputs}/${name}" || return 1
    else
      echo "WARNING: telemetry: no ${name} in the Fullsend run directory ${TELEMETRY_RUN_DIR}" >&2
    fi
  done
  # Each input is scanned on its own: a hit drops that file and keeps the other.
  for name in metrics.json run-telemetry.jsonl; do
    if [[ -f "${inputs}/${name}" ]] \
       && ! python3 "${CLONE}/.fullsend/ci/fullsend-redact.py" check "${inputs}/${name}"; then
      echo "WARNING: telemetry: ${name} failed the secret scan; dropped, the other inputs are kept" >&2
      rm -f -- "${inputs}/${name}" || return 1
    fi
  done
  python3 "${SHARED}/publish/telemetry_bundle.py" --out "${build}/telemetry" \
    --pipeline strat-pipeline ${ORG:+--org "${ORG}"} --run-id "run-$(field run_id)" \
    --fullsend-run-dir "${inputs}" || return 1
  python3 "${CLONE}/.fullsend/ci/fullsend-redact.py" check "${build}/telemetry/usage.json" \
    || return 1
  mv -- "${build}/telemetry" "${TELEMETRY_SEALED}/telemetry" || return 1
  touch "${TELEMETRY_SEALED}/.sealed"
}
if [[ ! -f "${TELEMETRY_SEALED}/.sealed" ]] && ! seal_telemetry; then
  echo "WARNING: telemetry could not be built; this run publishes no telemetry" >&2
  { rm -rf -- "${TELEMETRY_SEALED}" && mkdir -p -- "${TELEMETRY_SEALED}" \
      && touch "${TELEMETRY_SEALED}/.sealed"; } || true
fi
# Publishing the sealed outcome is part of the publication, like the files above.
rm -rf -- "${RESULTS:?}/telemetry"
if [[ -d "${TELEMETRY_SEALED}/telemetry" ]]; then
  cp -R -- "${TELEMETRY_SEALED}/telemetry" "${RESULTS}/telemetry"
fi

if [[ -z "${RESULTS_REPO_URL:-}" ]]; then
  echo "INFO: RESULTS_REPO_URL not set; results assembled at ${RESULTS}, nothing pushed"
  exit 0
fi

# One data repo folder per work-item type: RHAISTRAT/ for rfe-strategy (the
# dashboard and Org Pulse read it), the type's name for any other type.
if [[ -z "${TYPE}" ]]; then
  echo "ERROR: cannot read the run's type from ${STRAT_STATE_DIR}/run.json" >&2
  exit 1
fi
SUBDIR="${TYPE}"
[[ "${TYPE}" != rfe-strategy ]] || SUBDIR=RHAISTRAT
python3 "${SHARED}/publish/push-results.py" --results-dir "${RESULTS}" \
  --results-repo "${RESULTS_REPO_URL}" --run-id "$(field run_id)" --subdir "${SUBDIR}"
cd -- "${RESULTS}"
generated_at="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["generated_at"])' "${BUNDLE}/pipeline-data.json")"
pushed=false
for attempt in 1 2 3; do
  # A successful rebase may retain our previous derived summary. Recompute
  # from the synchronized run inventory before every push, including retries.
  # A failed synchronization stops publication; never conceal a rebase error.
  git pull --rebase -X theirs origin main
  python3 "${CLONE}/scripts/extract-pipeline-data.py" \
    --data-dir "${RESULTS}/${SUBDIR}" --output "${RESULTS}/${SUBDIR}/summary.json" --no-body \
    --generated-at "${generated_at}"
  git add "${SUBDIR}/summary.json" "${SUBDIR}/summary-production.json"
  if git diff --cached --quiet; then
    echo "Summaries unchanged, nothing to commit."
  else
    git commit -q -m "Update summaries"
  fi
  if git push origin HEAD; then pushed=true; break; fi
  echo "Summary push failed (attempt ${attempt}/3), synchronizing and regenerating..."
done
[[ "${pushed}" == true ]] || { echo "ERROR: summary push failed after 3 attempts" >&2; exit 1; }

if [[ "${SUBDIR}" != RHAISTRAT ]]; then
  echo "INFO: Org Pulse reads RHAISTRAT/ only; nothing sent for ${SUBDIR}/"
elif [[ -n "${ORG_PULSE_URL:-}" && -n "${ORG_PULSE_API_TOKEN:-}" ]]; then
  python3 "${SHARED}/publish/push-to-org-pulse.py" --results-dir "${RESULTS}" \
    || echo "WARNING: Org Pulse push failed (non-blocking)"
else
  echo "INFO: ORG_PULSE_URL or ORG_PULSE_API_TOKEN not set, skipping Org Pulse"
fi
