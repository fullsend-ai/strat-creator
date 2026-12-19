#!/usr/bin/env python3
"""S1 freshness: pin inputs before work, reject changes before reuse or writes.

Shared changes stop the run; batch ticket changes defer that ticket without
deleting artifacts or mutation intent. A later run can reuse a verified push
only under the same source/context and live Jira inputs. Native journal replay
is deliberately not part of this contract.
"""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import type_registry
from artifact_utils import read_frontmatter
from strat_side_effects import HumanGateChanged, checked_labels, digest

CONTRACT = "strat-freshness-v1"
SOURCE_TREES = ("scripts", "config", "workflows", "types", ".claude/skills", ".claude/agents",
                ".fullsend/shared", ".fullsend/plugins", ".fullsend/strat-single", ".fullsend/strat-batch",
                ".fullsend/strat-resume")
SOURCE_FILES = ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude-plugin/plugin.json", "hooks/hooks.json")
OWN_LABELS = {"strat-creator-processing", "strat-creator-auto-created", "strat-creator-auto-refined",
              "strat-creator-rubric-pass", "strat-creator-needs-attention"}


def rfe_fields():
    """The RFE fields freshness digests; Target Versions use the configured custom field."""
    from jira_utils import target_version_field
    return ("summary", "description", "priority", "components", "versions", "fixVersions",
            target_version_field(), "parent", "status", "labels")


class StaleTicket(ValueError):
    """A verified input change belongs to one acquired RFE, not shared code."""

    def __init__(self, rfe, message):
        self.rfe = rfe
        super().__init__(message)


def changed(rfe, message, deferred):
    if deferred is None:
        raise StaleTicket(rfe, message)
    deferred.setdefault(rfe, message)


def source_rfe(root, key, data=None):
    """Resolve a ticket's scope from its actual identity, never a caller's filter."""
    if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", key):
        raise ValueError("freshness: invalid ticket identity")
    path = root / "tmp/strat-input.json"
    if data is None:
        if not path.exists():
            return None  # Interactive, unprepared Skill usage.
        data = json.loads(path.read_text())
    work_type = type_registry.run_type(data)
    if work_type.input_key_re.match(key) and not work_type.strategy_key_re.match(key):
        rfe = key
    else:
        task = root / f"artifacts/strat-tasks/{key}.md"
        if any(p.is_symlink() for p in (task, task.parent, task.parent.parent)):
            raise ValueError("freshness: unsafe strategy identity")
        if not task.is_file():
            raise ValueError(f"freshness: strategy file is missing or symlinked: {key}")
        fm, _ = read_frontmatter(task)
        if fm.get("strat_id") != key:
            raise ValueError("freshness: strategy identity mismatch")
        rfe = fm.get(work_type.source_field)  # an Initiative's is itself
    if rfe not in data.get("acquired_keys", []):
        raise ValueError("freshness: ticket is outside acquired RFEs")
    return rfe


def hashed(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root, relative):
    """Hash every logical file, resolving directory aliases once per traversal.

    DirEntry identifies ordinary files without resolving all their parents for
    every file. Resolve symlinks explicitly; only aliases inside the repository
    are allowed, and ancestry is per branch so sibling aliases remain distinct.
    No hashes or filesystem metadata are cached between checks.
    """
    root = root.resolve()
    result = {}
    top = root / relative
    if not top.exists():
        return result

    def visit(logical, directory, ancestors):
        if not directory.is_relative_to(root):
            raise ValueError("freshness tree resolves outside the repository")
        if directory in ancestors:
            raise ValueError("recursive freshness tree alias")
        ancestors = ancestors | {directory}
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            is_directory = entry.is_dir()
            if is_directory and entry.name in (".git", "__pycache__", ".pytest_cache"):
                continue
            child = logical / entry.name
            if not is_directory and child.suffix == ".pyc":
                continue
            path = Path(entry.path)
            if entry.is_symlink():
                path = path.resolve()
                if not path.is_relative_to(root):
                    raise ValueError("unsafe freshness input")
            if is_directory:
                visit(child, path, ancestors)
            elif entry.is_file():
                result[str(child)] = hashed(path)
            else:
                raise ValueError("unsafe freshness input")

    # os.walk previously ignored a regular file supplied as a tree root.
    if top.is_dir():
        visit(Path(relative), top.resolve(), frozenset())
    return result


def source(root):
    values = {}
    for relative in SOURCE_TREES:
        values.update(tree(root, relative))
    for relative in SOURCE_FILES:
        path = root / relative
        if path.exists():
            if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
                raise ValueError("unsafe instruction file")
            values[relative] = hashed(path)
    return values


def parameters(data):
    return digest({k: v for k, v in data.items() if k not in ("freshness", "prepared_at", "locked_at")})


def staff(markdown):
    from push_strategy import STAFF_INPUT_TEMPLATE, extract_staff_input_section
    value = extract_staff_input_section(markdown) or ""
    value = re.sub(r"<!--.*?-->", "", value, flags=re.S).strip()
    # Recognize only the empty template's alternate dash spelling. Preserve
    # genuine input verbatim rather than applying broad text normalization.
    if value.replace("\u2014", "---") == STAFF_INPUT_TEMPLATE.strip().replace("\u2014", "---"):
        return ""
    return value


def canonical_staff(text):
    """One SME equivalence for write guards, live checks and history evidence."""
    from jira_utils import canonical_adf, markdown_to_adf
    return canonical_adf(markdown_to_adf(text))


def verify_staff(markdown, expected):
    """Managed AI work preserves live SME content, allowing Markdown round trips."""
    if canonical_staff(staff(markdown)) != canonical_staff(expected):
        raise ValueError("freshness: managed pipeline cannot edit SME input")


def _type(work_type):
    return work_type or type_registry.load().get(type_registry.LEGACY_DEFAULT_TYPE)


def own_comment(comment, work_type, me):
    """A comment this station posted, e.g. the review summary: its comment prefix opens it and this
    job's own Jira account wrote it, so a person's comment under the prefix still counts as input."""
    from jira_utils import adf_to_markdown
    body, author = comment["body"], comment.get("author") or {}
    text = adf_to_markdown(body) if isinstance(body, dict) else str(body or "")
    # accountId on Jira Cloud; the emulator's comment authors carry only email and name.
    mine = any(author.get(k) and author.get(k) == me.get(k) for k in ("accountId", "emailAddress", "name"))
    return mine and text.lstrip("*_ ").startswith(work_type.get("conventions.comment_prefix"))


def jira_rfe(key, work_type=None):
    """Digest of the input ticket's fields and comments.

    A same-ticket type's input is also its strategy, which this run labels and
    comments on: those labels and comments are this station's own output, not input.
    """
    from jira_utils import get_comments, get_issue, myself, require_env
    work_type = _type(work_type)
    server, user, token = require_env()
    if not all((server, user, token)):
        raise ValueError("freshness needs Jira credentials to recheck live inputs")
    fields = get_issue(server, user, token, key, fields=list(rfe_fields()))["fields"]
    own = work_type.get("conventions.label_prefix") + "-" if work_type.same_ticket else None
    fields["labels"] = sorted(x for x in checked_labels(fields.get("labels"))
                              if x != "strat-creator-processing" and not x.startswith("strat-creator-owner-")
                              and not (own and x.startswith(own)))
    me = myself(server, user, token) if work_type.same_ticket else None
    comments = [{"id": str(c["id"]), "body": c["body"]} for c in get_comments(server, user, token, key)
                if not (me and own_comment(c, work_type, me))]
    return digest({"fields": fields, "comments": comments})


def live_staff(env, key, fields, work_type):
    """The live SME input of strategy ``key``: its description on a clone or on a same-ticket type
    that keeps its strategy there (``pipeline.strategy_home: description``); on any other same-ticket
    strategy, whose description is its owner's, the newest strategy attachment ("" when none)."""
    from jira_utils import adf_to_markdown, attachment_sort_key, download_attachment
    if work_type.strategy_in_description:
        return staff(adf_to_markdown(fields.get("description")))
    name = work_type.get("pipeline.body_overflow.attachment").format(issue_key=key)
    candidates = [a for a in fields.get("attachment") or [] if a.get("filename") == name]
    if not candidates:
        return ""
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / name
        download_attachment(*env, max(candidates, key=attachment_sort_key)["content"], str(path))
        return staff(path.read_text(encoding="utf-8"))


def jira_human(key, *, root=None, data=None, work_type=None):
    from jira_utils import get_issue, require_env
    from strat_side_effects import HUMAN_GATES, check_human_gates
    env = require_env()
    work_type = type_registry.run_type(data) if data is not None else _type(work_type)
    fields = get_issue(*env, key, fields=["description", "summary", "priority", "status", "labels"]
                       + (["attachment"] if work_type.same_ticket else []))["fields"]
    gates = sorted(set(checked_labels(fields.get("labels"))) & HUMAN_GATES)
    if data is not None:
        check_human_gates(env[0], key, gates, data, root=root)
        gates = []  # Only our exact current-run verdict can pass a present gate.
    return {"staff": live_staff(env, key, fields, work_type),
            "summary": fields.get("summary"), "priority": fields.get("priority"), "status": fields.get("status"),
            "gate_labels": gates}


def jira_published(key):
    from jira_utils import attachment_sort_key, canonical_adf, download_attachment, get_issue, require_env
    env = require_env()
    fields = get_issue(*env, key, fields=["description", "attachment"])["fields"]
    candidates = [a for a in fields.get("attachment", []) if a.get("filename") == f"{key}-strategy.md"]
    attachment = None
    if candidates:
        latest = max(candidates, key=attachment_sort_key)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "strategy.md"
            download_attachment(*env, latest["content"], str(path))
            attachment = hashed(path)
    return {"description": digest(canonical_adf(fields.get("description"))), "attachment": attachment}


def initialize(root, data, *, live=False, trusted_source=None):
    """Called by the host before agent work; fixture callers explicitly use local inputs."""
    if "freshness" in data:
        raise ValueError("cannot replace an existing freshness baseline")
    root = root.resolve()
    baseline = {"contract": CONTRACT, "run_id": data["run_id"], "parameters": parameters(data),
                "source": source(root), "architecture": tree(root, ".context/architecture-context"),
                "live": live, "rfes": {k: jira_rfe(k, type_registry.run_type(data))
                                       for k in data.get("acquired_keys", [])} if live else {},
                "server": None}
    if live and data.get("mode") == "batch":
        from strat_history import initial_evidence
        baseline.update(initial_evidence(data.get('acquired_keys', [])))
    if live:
        from jira_utils import require_env
        baseline["server"] = digest(require_env()[0].rstrip("/"))
    if trusted_source is not None:
        baseline["trusted_instructions"] = source(trusted_source.resolve())
    data["freshness"] = baseline
    return data


def pipeline(root, data):
    """Legacy authored unit fixtures remain usable; deployed S1 always requires the contract."""
    return "freshness" in data or (root / ".strat-creator-vendor.json").exists() \
        or (root / ".claude-plugin/plugin.json").exists()


def verify(root, data=None, *, live=True, trusted_source=None, rfe=None, deferred=None):
    root = root.resolve()
    path = root / "tmp/strat-input.json"
    if data is None:
        if not path.exists():
            if os.environ.get("STRAT_MANAGED_RUN") == "1":
                raise ValueError("managed run is missing tmp/strat-input.json; preserve state and stop")
            return None  # Standalone/local human Skill usage, outside the S1 harness.
        data = json.loads(path.read_text())
    if not pipeline(root, data):
        return None
    if rfe is not None and rfe not in data.get("acquired_keys", []):
        raise ValueError("freshness: ticket is outside acquired RFEs")
    if deferred is not None and data.get("mode") != "batch":
        raise ValueError("freshness: deferral requires a batch")
    base = data.get("freshness", {})
    if not isinstance(base, dict):
        raise ValueError("malformed freshness baseline")
    if base.get("contract") != CONTRACT or base.get("run_id") != data.get("run_id"):
        raise ValueError("missing/legacy freshness baseline; preserve work and start a verified new run")
    if base.get("parameters") != parameters(data):
        raise ValueError("freshness: prepared run parameters changed")
    current = source(root)
    if base["source"] != current:
        changed_files = sorted(k for k in base["source"].keys() | current.keys()
                               if base["source"].get(k) != current.get(k))
        raise ValueError("freshness: pipeline source/instructions changed: " + ", ".join(changed_files[:6]))
    if base["architecture"] != tree(root, ".context/architecture-context"):
        raise ValueError("freshness: architecture files changed")
    if trusted_source is not None and base.get("trusted_instructions") != source(trusted_source.resolve()):
        raise ValueError("freshness: trusted host instructions changed")
    if base["live"] and live:
        from jira_utils import require_env
        server = require_env()[0]
        if not server or base["server"] != digest(server.rstrip("/")):
            raise ValueError("freshness: Jira upstream changed or unavailable")
        for key, expected in base["rfes"].items():
            if rfe is not None and key != rfe:
                continue
            if jira_rfe(key, type_registry.run_type(data)) != expected:
                changed(key, f"freshness: live RFE inputs changed: {key}", deferred)
    for reused_rfe, reuse in data.get("reused_push", {}).items():
        if rfe is not None and reused_rfe != rfe:
            continue
        if base["live"] and live and reuse["proof"].get("published") != jira_published(reuse["key"]):
            changed(reused_rfe, f"freshness: reused published strategy changed: {reuse['key']}", deferred)
        old = reuse.get("context", {})
        if old != {"source": digest(base["source"]), "architecture": digest(base["architecture"]),
                   "rfe": base["rfes"].get(reused_rfe), "server": base["server"],
                   "trusted_instructions": digest(base.get("trusted_instructions"))}:
            raise ValueError("freshness: reusable push and current inputs disagree")
    return base


def strategy(root, key, work_type=None):
    from push_strategy import extract_strategy_section
    path = root / f"artifacts/strat-tasks/{key}.md"
    if path.is_symlink() or not path.is_file():
        raise ValueError("freshness: strategy file is missing or symlinked")
    fm, body = read_frontmatter(path)
    # Our status/counter/diff metadata changes as work progresses. The strategy
    # text and its identity/priority/staff inputs must remain unchanged.
    from jira_utils import canonical_adf, markdown_to_adf, strip_metadata
    # Match the publisher: invisible comments and artifact metadata never reach Jira.
    published = strip_metadata(extract_strategy_section(body) or body.strip())
    # Parse content rather than hashing irrelevant Markdown blank-line changes.
    # ADF preserves lists, links, marks and code while Jira round trips spacing.
    identity = ("strat_id", _type(work_type).source_field, "jira_key", "title", "priority")
    return digest({"identity": {k: fm.get(k) for k in identity},
                   "strategy": canonical_adf(markdown_to_adf(published)),
                   "staff": canonical_adf(markdown_to_adf(staff(body)))})


def originals(root, rfe):
    return {rel: hashed(root / rel) if (root / rel).is_file() else None
            for rel in (f"artifacts/strat-originals/{rfe}.md", f"artifacts/strat-originals/{rfe}-comments.md")}


def bind(data, progress):
    if "freshness" not in data:
        return None
    saved = progress.setdefault("freshness", {"contract": CONTRACT, "baseline": data["freshness"],
                                             "targets": {}, "refined": {}, "pushed": {}, "reviewed": {}})
    if saved.get("contract") != CONTRACT or saved.get("baseline") != data["freshness"]:
        raise ValueError("freshness: progress baseline disagrees with prepared inputs")
    return saved


def strategy_jira_key(root, data, key):
    """Resolve a real strategy identity; only a dry run may use a local task.

    Dry runs still pin/recheck their live RFE and any existing Jira strategy.
    A synthetic task has no remote strategy to snapshot, and must never make
    a real Jira key eligible for the local-only exception.
    """
    work_type = type_registry.run_type(data)
    if not work_type.strategy_key_re.match(key):
        raise ValueError(f"freshness: strategy has no valid Jira identity: {key}")
    path = root / f"artifacts/strat-tasks/{key}.md"
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise ValueError("freshness: strategy identity file is symlinked")
    fm, _ = read_frontmatter(path)
    if fm.get("strat_id") != key:
        raise ValueError(f"freshness: strategy identity does not match its filename: {key}")
    if key.startswith(tuple(work_type.key_prefixes)) and fm.get("jira_key") == key:
        return key
    if data.get("dry_run") is True and re.fullmatch(work_type.local_id_pattern, key) and fm.get("jira_key") is None:
        return None
    raise ValueError(f"freshness: strategy has no valid Jira identity: {key}")


def record(root, data, progress, phase, key, rfe):
    saved = bind(data, progress)
    if saved is None:
        return
    value = {"strategy": strategy(root, key, type_registry.run_type(data)), "originals": originals(root, rfe)}
    jira_key = strategy_jira_key(root, data, key) if data["freshness"]["live"] else None
    human = jira_human(jira_key, root=root, data=data) if jira_key and phase != "review" else None
    if human is not None:
        markdown = read_frontmatter(root / f"artifacts/strat-tasks/{key}.md")[1]
        try:
            verify_staff(markdown, human["staff"])
        except ValueError as error:
            if phase in ("create", "push"):
                # A typed scope claim still needs independent Jira change proof
                # before batch recovery may defer this ticket.
                raise StaleTicket(rfe, f"freshness: {phase} SME input differs from live Jira: {key}") from error
            raise
    if phase == "create":
        saved["targets"][key] = {"rfe": rfe, "human": human}
    else:
        if phase == "push":
            value["published"] = jira_published(jira_key) if jira_key else None
            value["human"] = human
        if phase == "review":
            value["review"] = hashed(root / f"artifacts/strat-reviews/{key}-review.md")
        saved[{"refine": "refined", "push": "pushed", "review": "reviewed"}[phase]][key] = value


def own_summary_change(root, key, summary):
    for path in (root / "tmp/strat-effects").glob("*.json"):
        value = json.loads(path.read_text())
        identity = value.get("identity", {})
        if (identity.get("kind") == "fields" and identity.get("target") == key
                and identity.get("payload_hash") == digest({"summary": summary})):
            return True
    return False


def strategy_changed(root, data, progress, rfe, message, deferred):
    """A saved STRAT snapshot can detect drift, but cannot authorize exclusion."""
    if deferred is not None and rfe not in deferred:
        from strat_history import proves_change
        if not proves_change(root, data, progress, rfe):
            raise ValueError(f"freshness: STRAT deferral lacks host-anchored change evidence: {rfe}")
    changed(rfe, message, deferred)


def verify_progress(root, data, progress, *, live=True, rfe=None, deferred=None):
    base = verify(root, data, live=live, rfe=rfe, deferred=deferred)
    if base is None:
        return
    if not isinstance(progress, dict):
        raise ValueError("freshness: saved progress is not a JSON object")
    saved = progress.get("freshness")
    if saved is None:
        if progress.get("create") or progress.get("refine") or progress.get("push") or progress.get("review"):
            raise ValueError("freshness: saved progress has no provenance")
        return
    if saved.get("contract") != CONTRACT or saved.get("baseline") != base:
        raise ValueError("freshness: progress belongs to different inputs")
    if rfe is not None and any(v["key"] == rfe for v in progress.get("deferred", [])):
        raise StaleTicket(rfe, f"freshness: ticket already deferred in this run: {rfe}")
    jira_keys = {key: strategy_jira_key(root, data, key) for key in saved["targets"]} if base["live"] else {}
    for phase, marks in (("refined", progress.get("refine", {})), ("pushed", (progress.get("push") or {}).get(
            "strategies", [])), ("reviewed", progress.get("review", {}))):
        for key in marks:
            stamp = saved[phase].get(key)
            target = saved["targets"].get(key)
            if not stamp or not target or stamp["strategy"] != strategy(root, key, type_registry.run_type(data)):
                raise ValueError(f"freshness: {phase} strategy changed or lacks provenance: {key}")
            if stamp["originals"] != originals(root, target["rfe"]):
                raise ValueError(f"freshness: cached RFE inputs changed: {key}")
            if phase == "reviewed" and stamp["review"] != hashed(root / f"artifacts/strat-reviews/{key}-review.md"):
                raise ValueError(f"freshness: saved review changed: {key}")
            if (phase == "pushed" and base["live"] and live and jira_keys[key]
                    and (rfe is None or target["rfe"] == rfe)
                    and stamp["published"] != jira_published(jira_keys[key])):
                strategy_changed(root, data, progress, target["rfe"],
                                 f"freshness: published strategy changed: {key}", deferred)
    if base["live"] and live:
        for key, target in saved["targets"].items():
            if rfe is not None and target["rfe"] != rfe:
                continue
            if jira_keys[key] is None:
                if target["human"] is not None:
                    raise ValueError(f"freshness: local strategy has a remote snapshot: {key}")
                continue
            expected = dict(target["human"])
            try:
                current = jira_human(jira_keys[key], root=root, data=data)
            except HumanGateChanged as error:
                strategy_changed(root, data, progress, target["rfe"], str(error), deferred)
                continue
            if (isinstance(expected.get("staff"), str)
                    and canonical_staff(expected["staff"]) == canonical_staff(current["staff"])):
                expected["staff"] = current["staff"]
            if expected.get("summary") != current.get("summary") and own_summary_change(root, key, current["summary"]):
                expected["summary"] = current["summary"]
            if expected != current:
                strategy_changed(root, data, progress, target["rfe"],
                                 f"freshness: live strategy/staff inputs changed: {key}", deferred)
    for rfe, reuse in data.get("reused_push", {}).items():
        pairs = (progress.get("create") or {}).get("strategies", [])
        pair = next((p for p in pairs if p["rfe"] == rfe), None)
        if pair and (pair["strat"] != reuse["key"]
                     or strategy(root, pair["strat"], type_registry.run_type(data)) != reuse["proof"]["strategy"]):
            raise ValueError("freshness: imported strategy differs from the reusable push")


def batch_deferred(root, data, progress, *, live=True):
    """Recompute deferrals from real inputs; local-only hooks check saved state.

    Only typed, ticket-specific live changes can be collected. Missing data,
    malformed responses, shared inputs and artifact/provenance errors still
    raise. The host calls this independently before accepting publication.
    """
    deferred = {} if data.get("mode") == "batch" and live else None
    verify_progress(root, data, progress, live=live, deferred=deferred)
    if deferred is None:
        return progress.get("deferred", []) if not live else []
    previous = progress.get('deferred', [])
    if (not isinstance(previous, list) or any(not isinstance(v, dict) or set(v) != {'key', 'reason'}
            or not isinstance(v['key'], str) or not isinstance(v['reason'], str)
            or not 0 < len(v['reason']) <= 500 for v in previous)
            or len({v['key'] for v in previous}) != len(previous)):
        raise ValueError('freshness: malformed saved deferrals')
    for old in previous:
        if old['key'] not in data.get('acquired_keys', []):
            raise ValueError('freshness: deferred ticket is outside acquired RFEs')
        if old['key'] not in deferred:
            from strat_history import proves_change
            if not data.get('freshness', {}).get('live') or not proves_change(root, data, progress, old['key']):
                raise ValueError("freshness: deferred ticket lacks independent change evidence; use a new prepared run")
        # Reasons describe the first observed change, not publication authority.
        deferred[old['key']] = old['reason']
    return [{"key": key, "reason": reason} for key, reason in sorted(deferred.items())]


def reusable(root, rfe, key, previous, *, trusted_source=None, work_type=None):
    if any(v["key"] == rfe for v in previous.get("deferred", [])):
        return None
    saved = previous.get("freshness") or {}
    base = saved.get("baseline") or {}
    proof = saved.get("pushed", {}).get(key)
    if saved.get("contract") != CONTRACT or base.get("contract") != CONTRACT or not base.get("live") or not proof:
        return None
    if base["source"] != source(root) or base["architecture"] != tree(root, ".context/architecture-context"):
        return None
    if trusted_source is not None and base.get("trusted_instructions") != source(trusted_source.resolve()):
        return None
    from jira_utils import require_env
    if base["server"] != digest(require_env()[0].rstrip("/")) or base["rfes"].get(rfe) != jira_rfe(rfe, work_type):
        return None
    if proof.get("published") != jira_published(key) or proof.get("human") != jira_human(key, work_type=work_type):
        return None
    return {"key": key, "proof": proof, "previous_run_id": previous["run_id"],
            "context": {"source": digest(base["source"]), "architecture": digest(base["architecture"]),
                        "rfe": base["rfes"][rfe], "server": base["server"],
                        "trusted_instructions": digest(base.get("trusted_instructions"))}}
