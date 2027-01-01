#!/usr/bin/env python3
"""Run state for the strat-pipeline Workflow, inside the sandbox.

The Workflow script (workflows/strat-pipeline.js) has no shell of its
own: each step agent calls this helper to read the run's input, record what
finished, and assemble the agent result. Progress lives in
tmp/strat-progress.json in the repository, so an explicitly prepared recovery can verify saved work and reporting can
restore an empty $FULLSEND_OUTPUT_DIR without repeating business steps. The
host validator reads the same file from the downloaded repository.

Commands (run from the repository root):
  read                      input and progress as one JSON object
  record-create             strategies created for this run's RFEs
  refine-status             verified refinement readiness for this run
  mark refine KEY | mark push [--skipped | --partial]
                            (push covers each refined strategy the push script
                            pushed; --partial after it exited nonzero)
  record-review KEY         verdict from the review file (first finishes a skipped
                            compose/publish from captured reviewer reports)
  result [--failed STEP[:KEY]]...
                            validate and write result plus saved completion receipt
  completion-status         check whether saved completion can be recovered

The host pre-script writes tmp/strat-input.json; this helper never locks or
unlocks Jira ownership. Its long-running commands
perform live freshness checks; short hooks explicitly use local verification.
"""

import argparse
import contextlib
import fcntl
import functools
import io
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import type_registry  # noqa: E402
from artifact_utils import read_frontmatter, read_frontmatter_validated, update_frontmatter  # noqa: E402

INPUT = Path("tmp/strat-input.json")
PROGRESS = Path("tmp/strat-progress.json")
PROGRESS_LOCK = Path("tmp/strat-progress.lock")
PUSH_OUTCOMES = Path("tmp/strat-push-outcomes.json")
TASKS = Path("artifacts/strat-tasks")
REVIEWS = Path("artifacts/strat-reviews")
ORIGINALS = Path("artifacts/strat-originals")
SKIPPED_MD = Path("artifacts/strat-skipped.md")
TICKETS_MD = Path("artifacts/strat-tickets.md")
SCORE_ROOT = Path("tmp/strat-assess")

STEPS = ("create", "refine", "push", "score", "review", "workflow")
RESUME_STEPS = ("create", "refine", "push", "review")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@functools.cache
def run_type():
    """The run's work-item type (tmp/strat-input.json `type`; none recorded is rfe-strategy).

    Its input keys stand where an RFE key did ("rfe" in a pair) and its own ids where a
    STRAT key did; a same-ticket type pairs a key with itself.
    """
    return type_registry.run_type(json.loads(INPUT.read_text()) if INPUT.is_file() else {})


def is_input(key):
    return isinstance(key, str) and bool(run_type().input_key_re.match(key))


def is_strategy(key):
    return isinstance(key, str) and bool(run_type().strategy_key_re.match(key))


def is_tracker_strategy(key):
    """A strategy key Jira holds (not a local draft)."""
    return is_strategy(key) and key.startswith(tuple(run_type().key_prefixes))


def die(message):
    print(f"strat_pipeline_state: ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def _read_input():
    if not INPUT.is_file():
        die(f"{INPUT} not found; the host pre-script writes it")
    data = json.loads(INPUT.read_text())
    for key in data.get("acquired_keys", []):
        if not is_input(key):
            die(f"invalid key in {INPUT}: {key!r}")
    return data


def load_input(*, live=True, rfe=None):
    data = _read_input()
    from strat_freshness import verify
    verify(Path.cwd(), data, live=live, rfe=rfe)
    return data


def _read_progress(run_id):
    if PROGRESS.is_file():
        progress = json.loads(PROGRESS.read_text())
        if progress.get("run_id") == run_id:
            return progress, True
    return {"run_id": run_id, "create": None, "refine": {}, "push": None,
            "review": {}}, False


def load_progress(run_id, *, live=True, rfe=None):
    progress, recorded = _read_progress(run_id)
    if recorded:
        from strat_freshness import verify_progress
        verify_progress(Path.cwd(), json.loads(INPUT.read_text()), progress, live=live, rfe=rfe)
    return progress


def load_state(*, live=True, batch=False):
    """Verify prepared inputs and saved progress together, with one full scan.

    Callers that need a consistent checkpoint hold progress_lock. Even absent
    progress still validates the prepared baseline; no trusted/cached shortcut
    can bypass content, provenance or live-input verification.
    """
    data = _read_input()
    progress, _ = _read_progress(data["run_id"])
    from strat_freshness import batch_deferred, verify_progress
    if batch:
        deferred = batch_deferred(Path.cwd(), data, progress, live=live)
        if deferred != progress.get("deferred", []):
            progress["deferred"] = deferred
            save_progress(progress)
    else:
        verify_progress(Path.cwd(), data, progress, live=live)
    return data, progress


def save_progress(progress):
    PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=PROGRESS.parent, prefix=".strat-progress.", suffix=".tmp")
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(progress, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, PROGRESS)


@contextlib.contextmanager
def progress_lock():
    """Serialise read-modify-write of the progress file.

    The Workflow runs refine and review agents in parallel, and each records
    its own step; without the lock two of them can read the same snapshot and
    one entry is lost.
    """
    PROGRESS_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(PROGRESS_LOCK, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def pushed(progress):
    """Strategies a recorded push covered (dry-run pushes are recorded as skipped)."""
    return sorted((progress.get("push") or {}).get("strategies", []))


def pushable(key):
    path = TASKS / f"{key}.md"
    if path.is_symlink() or not path.is_file():
        return False
    try:  # push_refined_strategies.py skips a file whose frontmatter fails the schema
        fm, _ = read_frontmatter_validated(path, "strat-task")
    except Exception:
        return False
    return is_tracker_strategy(key) and fm.get("status") == "Refined" and fm.get("jira_key") == key


def push_outcomes(run_id, *, required):
    """Per-strategy outcomes push_refined_strategies.py saved for this run.

    None when it saved none (only acceptable after it exited 0); after a
    nonzero exit (`required`) a missing record means nothing is proven pushed.
    """
    if PUSH_OUTCOMES.is_file() and not PUSH_OUTCOMES.is_symlink():
        saved = json.loads(PUSH_OUTCOMES.read_text())
        if isinstance(saved, dict) and saved.get("run_id") == run_id \
                and isinstance(saved.get("outcomes"), dict):
            return saved["outcomes"]
    return {} if required else None


def review_only(data):
    """RFEs whose host-computed resume point is review: refine and push are skipped."""
    points = data.get("resume_points", {})
    return [k for k in data.get("acquired_keys", []) if points.get(k) == "review"]


def check_strat(key):
    if not is_strategy(key):
        die(f"not a strategy key: {key!r}")
    return key


def score_dir(key):
    return SCORE_ROOT / check_strat(key)


def prepare_score_dir(key, clean):
    """Create repository tmp/strat-assess/<KEY>, refusing symlinks.

    Check each parent so an indirect path cannot redirect scorer writes.
    """
    path = score_dir(key)
    for part in (SCORE_ROOT.parent, SCORE_ROOT, path):
        if part.is_symlink():
            die(f"{part} is a symlink; refusing to use it")
    SCORE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if clean and path.exists():
        shutil.rmtree(path)
    path.mkdir(mode=0o700, exist_ok=True)


def skipped_reasons():
    """RFE key -> reason, from the skip table strategy-create appends to."""
    reasons = {}
    if not SKIPPED_MD.is_file():
        return reasons
    for line in SKIPPED_MD.read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and is_input(cells[0]):
            reasons[cells[0]] = cells[2][:500] or "skipped by strategy-create"
    return reasons


def created_strategies(acquired):
    """(rfe, strat) pairs for this run's RFEs, from the task frontmatter."""
    pairs = []
    if not TASKS.is_dir():
        return pairs
    for path in sorted(TASKS.glob("*.md")):
        if path.is_symlink() or not path.is_file():
            continue
        data, _ = read_frontmatter(path)
        rfe, strat = data.get(run_type().source_field), data.get("strat_id")
        if rfe in acquired and is_strategy(strat) \
                and path.name == f"{strat}.md":
            pairs.append({"rfe": rfe, "strat": strat})
    return sorted(pairs, key=lambda p: (acquired.index(p["rfe"]), p["strat"]))


def refinement_error(pair, data):
    """Check identity, schema and completion evidence, not strategy quality."""
    key, rfe = pair["strat"], pair["rfe"]
    if rfe not in data.get("acquired_keys", []) or not is_strategy(key):
        return "strategy is outside this run's created targets"
    path = TASKS / f"{key}.md"
    if not path.is_file() or any(part.is_symlink() for part in (path, TASKS, TASKS.parent)):
        return "strategy artifact is missing or symlinked"
    try:
        fm, body = read_frontmatter_validated(path, "strat-task")
    except Exception:
        return "strategy frontmatter is invalid"
    if fm.get("strat_id") != key or fm.get(run_type().source_field) != rfe:
        return "strategy identity/source does not match the recorded target"
    if is_tracker_strategy(key) and fm.get("jira_key") != key:
        return "strategy Jira key does not match the recorded target"
    if fm.get("status") not in ("Refined", "Reviewed"):
        return "strategy is not Refined or Reviewed"
    section = re.search(r"^## Strategy(?:[ \t][^\n]*)?\r?\n(.*?)(?=^##\s|\Z)", body, re.M | re.S)
    content = re.sub(r"<!--.*?-->", "", section.group(1), flags=re.S).strip() if section else ""
    if not content or "To be filled by /strategy-refine" in body:
        return "strategy section is missing, empty or still a placeholder"
    return None


def refinement_status(data, progress):
    """Current-run readiness requires both a saved mark and a valid artifact."""
    refined, rejected = [], []
    skip = set(review_only(data))
    pairs = sorted((progress.get("create") or {}).get("strategies", []), key=lambda p: p["strat"])
    deferred = {v["key"] for v in progress.get("deferred", [])}
    for pair in pairs:
        if pair["rfe"] in skip:
            continue
        key = pair["strat"]
        if pair["rfe"] in deferred:
            rejected.append({"key": key, "reason": "input_changed"})
            continue
        record = progress.get("refine", {}).get(key)
        try:
            recorded = isinstance(record, str) and datetime.fromisoformat(record).tzinfo is not None
        except ValueError:
            recorded = False
        if not recorded:
            rejected.append({"key": key, "reason": "not_recorded"})
        elif refinement_error(pair, data):
            rejected.append({"key": key, "reason": "invalid_artifact"})
        else:
            refined.append(key)
    return {"kind": "strat-refine-readiness", "run_id": data["run_id"],
            "refined": refined, "rejected": rejected}


def cmd_refine_status(_args):
    with progress_lock():
        data, progress = load_state(batch=True)
        status = refinement_status(data, progress)
    print(json.dumps(status))


def cmd_read(_args):
    from strat_pipeline_outcome import creation_complete
    with progress_lock():
        data, progress = load_state(batch=True)
    create = progress.get("create") or {}
    deferred = {v["key"] for v in progress.get("deferred", [])}
    strategies = create.get("strategies", [])
    reviewed = sorted(progress.get("review", {}))
    # A create skip the host did not expect (expected_skips) stays pending, so a
    # retry runs strategy-create for it again instead of carrying the claim.
    expected = {s["key"] for s in data.get("expected_skips") or []}
    resolved = {p["rfe"] for p in strategies} | {s["key"] for s in create.get("skipped", []) if s["key"] in expected}
    pending = [k for k in data.get("acquired_keys", []) if k not in resolved and k not in deferred]
    for pair in strategies:
        if pair["strat"] not in reviewed and pair["rfe"] not in deferred:
            prepare_score_dir(pair["strat"], clean=False)
    print(json.dumps({
        "cwd": os.getcwd(),
        "run_id": data["run_id"],
        "type": run_type().name,
        "mode": data["mode"],
        "dry_run": bool(data.get("dry_run")),
        "acquired_keys": data.get("acquired_keys", []),
        "review_only": review_only(data),
        "create_done": creation_complete(data, progress),
        "pending_create": pending,
        "strategies": strategies,
        "refined": refinement_status(data, progress)["refined"],
        "pushed": pushed(progress),
        "reviewed": reviewed,
        "deferred": progress.get("deferred", []),
    }, indent=2))


def cmd_ticket_status(args):
    from strat_freshness import StaleTicket, source_rfe, verify_progress
    with progress_lock():
        data = _read_input()
        progress, _ = _read_progress(data["run_id"])
        rfe = source_rfe(Path.cwd(), args.key, data)
        try:
            verify_progress(Path.cwd(), data, progress, rfe=rfe)
        except StaleTicket:
            if data["mode"] != "batch":
                raise
            data, progress = load_state(batch=True)
        reason = next((v["reason"] for v in progress.get("deferred", []) if v["key"] == rfe), None)
    print(json.dumps({"key": args.key, "eligible": reason is None, "reason": reason or ""}))


def restore_review_import(data, pair, progress):
    """Restore verified prior refinement before any current-run review snapshot.

    Path A imports start as Draft. Only a matching host-verified pushed artifact
    may regain Refined without refinement; a Jira label alone is insufficient.
    Never repair metadata after a current-run review has bound its input bytes.
    """
    rfe, key = pair["rfe"], pair["strat"]
    if data.get("resume_points", {}).get(rfe) != "review":
        return
    path = TASKS / f"{key}.md"
    if any(p.is_symlink() for p in (path, TASKS, TASKS.parent)):
        die(f"cannot restore review-only import {key}: unsafe artifact path")
    fm, _ = read_frontmatter_validated(path, "strat-task")
    if fm["status"] in ("Refined", "Reviewed"):
        return
    from strat_freshness import strategy
    reused = data.get("reused_push", {}).get(rfe, {})
    if (not data.get("freshness", {}).get("live") or reused.get("key") != key
            or reused.get("proof", {}).get("strategy") != strategy(Path.cwd(), key, run_type())):
        die(f"cannot restore review-only import {key}: matching verified push required")
    if (key in progress.get("review", {}) or (REVIEWS / f"{key}-review-provenance.json").exists()
            or (Path("tmp/review-composition") / key / "active.json").exists()):
        die(f"cannot restore review-only import {key}: review already binds the task bytes")
    update_frontmatter(path, {"status": "Refined"}, "strat-task")


def defer_created_ticket(data, progress, pair, error):
    """Verify an unbound candidate without inventing its missing human snapshot."""
    from jira_utils import require_env
    from strat_freshness import StaleTicket
    from strat_history import proves_change
    from strat_side_effects import HumanGateChanged, check_owner

    if data["mode"] != "batch" or not data.get("freshness", {}).get("live"):
        raise error
    if isinstance(error, StaleTicket) and error.rfe != pair["rfe"]:
        raise error
    try:
        check_owner(*require_env(), pair["strat"], data, expected_rfe=pair["rfe"])
    except HumanGateChanged:
        pass  # Unique source and ownership were verified before the gate.
    if not proves_change(Path.cwd(), data, progress, pair["rfe"]):
        raise ValueError(f"freshness: create deferral lacks independent change evidence: {pair['rfe']}") from error
    progress.setdefault("deferred", []).append({"key": pair["rfe"], "reason": str(error)[:500]})


def cmd_record_create(_args):
    """Record what strategy-create produced; done only when every RFE is resolved.

    An RFE with neither a strategy nor a skip row stays pending, so the next
    attempt runs strategy-create again for the pending keys only.
    """
    with progress_lock():
        data, progress = load_state(batch=True)
        acquired = data.get("acquired_keys", [])
        deferred = {v["key"] for v in progress.get("deferred", [])}
        known = {p["strat"] for p in (progress.get("create") or {}).get("strategies", [])}
        strategies = created_strategies(acquired)
        with_strategy = {p["rfe"] for p in strategies}
        reasons = skipped_reasons()
        skipped = [{"key": k, "reason": reasons[k]} for k in acquired
                   if k not in with_strategy and k in reasons]
        expected = {s["key"] for s in data.get("expected_skips") or []}
        pending = [k for k in acquired if k not in deferred and k not in with_strategy
                   and not (k in reasons and k in expected)]
        progress["create"] = {"done_at": None if pending else now(), "strategies": strategies,
                              "skipped": skipped, "pending": pending}
        from strat_freshness import StaleTicket, batch_deferred, bind, record
        from strat_side_effects import HumanGateChanged
        bind(data, progress)
        for pair in strategies:
            if pair["rfe"] in deferred:
                continue
            try:
                restore_review_import(data, pair, progress)
                if pair["strat"] not in known:
                    prepare_score_dir(pair["strat"], clean=True)
                record(Path.cwd(), data, progress, "create", pair["strat"], pair["rfe"])
            except (StaleTicket, HumanGateChanged) as error:
                defer_created_ticket(data, progress, pair, error)
                deferred.add(pair["rfe"])
        if data["mode"] == "batch":
            progress["deferred"] = batch_deferred(Path.cwd(), data, progress)
            deferred = {v["key"] for v in progress["deferred"]}
            pending = [key for key in pending if key not in deferred]
            progress["create"].update(pending=pending, done_at=None if pending else now())
        save_progress(progress)
    print(json.dumps({"strategies": strategies, "skipped": skipped, "pending": pending}, indent=2))


def cmd_mark(args):
    if args.step == "refine":
        if not args.key:
            die("mark refine needs a strategy key")
        check_strat(args.key)
    with progress_lock():
        if args.step == "push":
            data, progress = load_state(batch=True)
        else:
            from strat_freshness import source_rfe
            rfe = source_rfe(Path.cwd(), args.key)
            data = load_input(rfe=rfe)
            progress = load_progress(data["run_id"], rfe=rfe)
        recorded = _mark(args, progress, data)
    out = {"recorded": recorded}
    if recorded == "push":
        out["strategies"] = pushed(progress)
        if args.partial:
            out["partial"] = True
    print(json.dumps(out))


def _mark(args, progress, data):
    if args.step == "refine":
        if not args.key:
            die("mark refine needs a strategy key")
        strategy = check_strat(args.key)
        pairs = [p for p in (progress.get("create") or {}).get("strategies", [])
                 if p["strat"] == strategy]
        if len(pairs) != 1:
            die(f"{strategy} is not one unique created target in this run")
        error = refinement_error(pairs[0], data)
        if error:
            die(f"cannot record refine {strategy}: {error}")
        progress["refine"][strategy] = now()
        from strat_freshness import record
        record(Path.cwd(), data, progress, "refine", strategy, pairs[0]["rfe"])
        recorded = strategy
    elif args.step == "push":
        # push_refined_strategies.py pushes every artifacts/strat-tasks/<tracker key>.md
        # whose frontmatter says status Refined with that jira_key, skips the rest,
        # and exits nonzero when any push fails (a write-guard violation also
        # stops its loop). In a prepared run it saves each strategy's outcome
        # as it completes; only those pushed and labelled are covered, so a
        # partial batch keeps the coverage it earned. Verified review-only
        # imports are never pushed.
        # A strategy refined later (a retried create) needs a push of its own.
        # A dry run pushes nothing.
        if args.skipped and args.partial:
            die("mark push takes --skipped or --partial, not both")
        refined_now = set(progress.get("refine", {}))
        deferred = {v["key"] for v in progress.get("deferred", [])}
        refined_now -= {p["strat"] for p in (progress.get("create") or {}).get("strategies", [])
                        if p["rfe"] in deferred}
        if not args.skipped:
            refined_now = {k for k in refined_now if pushable(k)}
            outcomes = push_outcomes(data["run_id"], required=args.partial)
            if outcomes is not None:
                refined_now = {k for k in refined_now if outcomes.get(k) == "pushed"}
        covered = set(pushed(progress))
        failures = []
        from strat_freshness import StaleTicket, batch_deferred, record
        from strat_side_effects import HumanGateChanged
        for pair in (progress.get("create") or {}).get("strategies", []):
            if pair["strat"] in refined_now:
                try:
                    record(Path.cwd(), data, progress, "push", pair["strat"], pair["rfe"])
                except (StaleTicket, HumanGateChanged) as error:
                    if (data["mode"] != "batch"
                            or isinstance(error, StaleTicket) and error.rfe != pair["rfe"]):
                        raise
                    failures.append((pair, error))
                    covered.discard(pair["strat"])
                else:
                    covered.add(pair["strat"])
        # Only successful snapshots enter coverage. A typed error is a claim,
        # not permission to exclude a ticket; independently reconcile all inputs
        # before saving, including changes after an earlier snapshot succeeded.
        progress["push"] = {"done_at": now(), "skipped": bool(args.skipped), "strategies": sorted(covered)}
        if data["mode"] == "batch":
            progress["deferred"] = batch_deferred(Path.cwd(), data, progress)
            deferred = {v["key"] for v in progress["deferred"]}
            for pair, error in failures:
                if pair["rfe"] not in deferred:
                    raise error
            excluded = {p["strat"] for p in (progress.get("create") or {}).get("strategies", [])
                        if p["rfe"] in deferred}
            progress["push"]["strategies"] = sorted(covered - excluded)
        recorded = "push"
    else:
        die(f"cannot mark {args.step!r}")
    save_progress(progress)
    return recorded


def complete_skipped_composition(key, data):
    """Finish a skipped compose, and the publication that needs it, from captured reports.

    A review step can capture all four reviewer reports and then call
    record-review without compose/publish, for example after reading review
    files left by an earlier run. recover() composes only from this session's
    verified captured reports; publish() reconciles each Jira effect before
    writing. Nothing is regenerated, and without the reports this stops with
    the step that is missing.
    """
    root = Path.cwd().resolve()
    provenance = root / REVIEWS / f"{key}-review-provenance.json"
    if provenance.exists() or provenance.is_symlink():
        return
    progress, _ = _read_progress(data["run_id"])
    if not any(pair["strat"] == key for pair in (progress.get("create") or {}).get("strategies", [])):
        return  # The inventory check while recording reports this target.
    from publish_review import publish
    from review_composition import recover
    if recover(root, key) is None:
        die(f"cannot record review {key}: compose was not run and this session has not captured all "
            f"four reviewer reports; after they are delivered run "
            f"`python3 scripts/review_composition.py compose {key}` and "
            f"`python3 scripts/publish_review.py {key}`, then record-review")
    print(f"strat_pipeline_state: composed {key} from its captured reviewer reports; publishing it",
          file=sys.stderr)
    publish(root, key, dry_run=data.get("dry_run", False))


def cmd_record_review(args):
    from review_composition import verify_review
    from strat_freshness import StaleTicket, source_rfe
    from strat_side_effects import HumanGateChanged
    key = check_strat(args.key)
    rfe = source_rfe(Path.cwd(), key)
    data = load_input(rfe=rfe)
    try:
        complete_skipped_composition(key, data)
        manifest = verify_review(Path.cwd().resolve(), key)
        if manifest.get("workflow_run_id") != data["run_id"]:
            die("review composition belongs to another workflow run")
    except (StaleTicket, HumanGateChanged):
        raise
    except Exception as error:
        die(f"cannot record review {key}: {error}")
    if not data.get("dry_run"):
        from publish_review import verify_publication
        try:
            verify_publication(Path.cwd().resolve(), key)
        except (StaleTicket, HumanGateChanged):
            raise
        except (OSError, ValueError, RuntimeError) as error:
            die(f"cannot record review {key}: live publication is incomplete: {error}")
    path = REVIEWS / f"{key}-review.md"
    if path.is_symlink() or not path.is_file():
        die(f"{path} not found")
    fm, _ = read_frontmatter(path)
    recommendation = fm.get("recommendation")
    if recommendation not in ("approve", "revise", "reject"):
        die(f"{path} has no recommendation")
    verdict = {"recommendation": recommendation,
               "needs_attention": bool(fm.get("needs_attention")),
               "composition_session": manifest["session_id"],
               "done_at": now()}
    with progress_lock():
        progress = load_progress(data["run_id"], rfe=rfe)
        pairs = [pair for pair in (progress.get("create") or {}).get("strategies", []) if pair["strat"] == key]
        if len(pairs) != 1:
            die(f"cannot record review {key}: not in this run's create inventory as one unique target")
        pair = pairs[0]
        progress["review"][key] = verdict
        from strat_freshness import record
        record(Path.cwd(), data, progress, "review", key, pair["rfe"])
        save_progress(progress)
    print(json.dumps({"key": key, "recommendation": recommendation,
                      "needs_attention": verdict["needs_attention"]}))


def cmd_prepare_reviews(_args):
    """Recover verified compositions/publication before scheduling any scorers."""
    from publish_review import publish
    from review_composition import recover
    from strat_side_effects import HumanGateChanged
    with progress_lock():
        data, progress = load_state(batch=True)
    reviewed = set(progress.get("review", {}))
    pairs = (progress.get("create") or {}).get("strategies", [])
    covered = set(pushed(progress))
    for pair in pairs:
        key = pair["strat"]
        if pair["rfe"] in {v["key"] for v in progress.get("deferred", [])}:
            continue
        if key in reviewed or (pair["rfe"] not in review_only(data) and key not in covered):
            continue
        from strat_freshness import StaleTicket
        try:
            recover(Path.cwd().resolve(), key)
            if publish(Path.cwd().resolve(), key, check_only=True) is not None:
                publish(Path.cwd().resolve(), key, dry_run=data.get("dry_run", False))
                with contextlib.redirect_stdout(io.StringIO()):
                    cmd_record_review(argparse.Namespace(key=key))
                reviewed.add(key)
        except (StaleTicket, HumanGateChanged):
            if data["mode"] != "batch":
                raise
            with progress_lock():
                _, progress = load_state(batch=True)
            if pair["rfe"] not in {v["key"] for v in progress.get("deferred", [])}:
                raise
    with progress_lock():
        _, progress = load_state(batch=True)
    deferred = progress.get("deferred", [])
    excluded = {p["strat"] for p in pairs if p["rfe"] in {v["key"] for v in deferred}}
    print(json.dumps({"reviewed": sorted(reviewed - excluded), "deferred": deferred}))


def parse_failed(values):
    failed = []
    for value in values or []:
        step, _, key = value.partition(":")
        if step not in STEPS or (key and not (is_strategy(key) or is_input(key))):
            die(f"invalid --failed value: {value!r}")
        failed.append((step, key))
    return failed


def existing(paths):
    return [str(p) for p in paths if p.is_file() and not p.is_symlink()]


def assemble(data, progress, failed):
    from strat_pipeline_outcome import creation_complete
    acquired = data.get("acquired_keys", [])
    create = progress.get("create") or {}
    deferred = progress.get("deferred", [])
    excluded = {v["key"] for v in deferred}
    strategies = [p for p in create.get("strategies", []) if p["rfe"] not in excluded]
    refined, reviews = progress.get("refine", {}), progress.get("review", {})
    skip_refine = set(review_only(data))
    needs_refine = [p for p in strategies if p["rfe"] not in skip_refine]
    errors = [f"{step}: {key or 'step'} returned no result" for step, key in failed]

    if not create and set(acquired) - excluded:
        errors.append("create: not recorded")
    created = {p["rfe"] for p in strategies}
    skipped_create = {s["key"] for s in create.get("skipped", [])}
    for key in acquired:
        if key in excluded:
            continue
        if create and key not in created and key not in skipped_create:
            errors.append(f"create: no strategy recorded for {key}")
    for pair in strategies:
        if pair in needs_refine and pair["strat"] not in refined:
            errors.append(f"refine: {pair['strat']} not recorded")
        if pair["strat"] not in reviews:
            errors.append(f"review: {pair['strat']} not recorded")
    covered = set(pushed(progress))
    for pair in needs_refine:
        if pair["strat"] in refined and pair["strat"] not in covered:
            errors.append(f"push: {pair['strat']} not recorded")
    errors = list(dict.fromkeys(errors))

    phases = []
    if creation_complete(data, progress):
        phases.append("create")
    if (create or excluded) and all(p["strat"] in refined for p in needs_refine):
        phases.append("refine")
    if (create or excluded) and all(p["strat"] in covered for p in needs_refine):
        phases.append("push")
    if (create or excluded) and all(p["strat"] in reviews for p in strategies):
        phases.append("review")

    results = [{"rfe": p["rfe"], "strat": p["strat"],
                "recommendation": reviews[p["strat"]]["recommendation"],
                "needs_attention": reviews[p["strat"]]["needs_attention"]}
               for p in strategies if p["strat"] in reviews]
    artifacts = []
    for pair in strategies:  # a same-ticket pair names one key twice: list its originals once
        artifacts += existing(dict.fromkeys([TASKS / f"{pair['strat']}.md",
                               REVIEWS / f"{pair['strat']}-review.md",
                               REVIEWS / f"{pair['strat']}-review-provenance.json",
                               REVIEWS / f"{pair['strat']}-review-scorer.md",
                               REVIEWS / f"{pair['strat']}-review-comment.md",
                               ORIGINALS / f"{pair['rfe']}.md",
                               ORIGINALS / f"{pair['rfe']}-comments.md",
                               ORIGINALS / f"{pair['strat']}.md"]))
        artifacts += existing([REVIEWS / f"{pair['strat']}-review-{role}.md"
                               for role in ("feasibility", "testability", "scope", "architecture")])
    artifacts += existing([SKIPPED_MD, TICKETS_MD])

    action = "failed" if errors else "completed"
    active_skips = [v for v in create.get("skipped", []) if v["key"] not in excluded]
    summary = (f"{len(results)} of {len(strategies)} strategies reviewed for "
               f"{len(acquired)} locked RFE(s); "
               f"{len(active_skips)} skipped by strategy-create; "
               f"{len(deferred)} deferred for input changes")
    if errors:
        summary += f"; {len(errors)} error(s)"
    return {
        "action": action,
        "mode": data["mode"],
        "run_id": data["run_id"],
        "summary": summary + ".",
        "input_keys": data.get("input_keys", []),
        "acquired_keys": acquired,
        "skipped": data.get("skipped", []) + active_skips,
        "deferred": deferred,
        "strategies": results,
        "completed_phases": phases,
        "artifacts": artifacts,
        "architecture_context": data.get("architecture_context", "missing"),
        "dry_run": bool(data.get("dry_run")),
        "errors": errors,
    }


def cmd_result(args):
    from strat_pipeline_outcome import finalize
    data = _read_input()
    out_dir = os.environ.get("FULLSEND_OUTPUT_DIR")
    if not out_dir:
        die("FULLSEND_OUTPUT_DIR is not set")
    path = Path(out_dir) / "agent-result.json"
    with progress_lock():
        progress, _ = _read_progress(data["run_id"])
        try:
            data, progress = load_state(batch=True)
        except (OSError, ValueError, KeyError, TypeError):
            # Finalize records the validation failure without authorizing any
            # work or publication. Do not let stale inputs suppress reporting.
            pass
        if not PROGRESS.is_file():
            save_progress(progress)
        # A failed handoff is reconciled with actual saved work. Missing work
        # remains failed; complete verified work is not repeated to fix a receipt.
        result = assemble(data, progress, [])
        completion = finalize(Path.cwd().resolve(), data, progress, result, parse_failed(args.failed), path)
    print(json.dumps(completion))


def cmd_completion_status(_args):
    from strat_pipeline_outcome import summary, verify_completion
    root = Path.cwd().resolve()
    try:
        with progress_lock():
            receipt = verify_completion(root)
        status = {"kind": "strat-completion-status", "work_complete": True, "completion": summary(root, receipt)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        status = {"kind": "strat-completion-status", "work_complete": False, "reason": str(error)}
    print(json.dumps(status))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("read").set_defaults(func=cmd_read)
    sub.add_parser("record-create").set_defaults(func=cmd_record_create)
    sub.add_parser("refine-status").set_defaults(func=cmd_refine_status)
    sub.add_parser("prepare-reviews").set_defaults(func=cmd_prepare_reviews)
    sub.add_parser("completion-status").set_defaults(func=cmd_completion_status)
    status = sub.add_parser("ticket-status")
    status.add_argument("key")
    status.set_defaults(func=cmd_ticket_status)
    mark = sub.add_parser("mark")
    mark.add_argument("step", choices=["refine", "push"])
    mark.add_argument("key", nargs="?")
    mark.add_argument("--skipped", action="store_true",
                      help="push: recorded as skipped (dry run)")
    mark.add_argument("--partial", action="store_true",
                      help="push: the push script exited nonzero; cover only the "
                           "strategies its saved outcomes list as pushed")
    mark.set_defaults(func=cmd_mark)
    review = sub.add_parser("record-review")
    review.add_argument("key")
    review.set_defaults(func=cmd_record_review)
    result = sub.add_parser("result")
    result.add_argument("--failed", action="append",
                        help="STEP[:KEY] the Workflow saw return no result")
    result.set_defaults(func=cmd_result)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        die(str(error))


if __name__ == "__main__":
    main()
