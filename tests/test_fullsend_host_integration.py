"""Integration tests for the fullsend host side, against jira-emulator.

Covers what runs on the runner around the sandbox: the pre-script (pinned
clone, vendoring, context check, resume points, human gates, locking), the
validator, the post-script handoff and report, and the CI lock release. The
sandbox side (the strat-pipeline Workflow) is covered by
test_strat_pipeline_workflow.py.

Each test builds a "remote" strat-creator from this working tree (a git repo
with one commit), so the pre-script clones and verifies a real sha.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / ".fullsend" / "shared"
SCHEMA = SHARED / "result.schema.json"
CONTEXT = ROOT / "tests" / "fixtures" / "workflow-smoke" / "architecture-context"
PROCESSING = "strat-creator-processing"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """A strat-creator repository at one commit, built from this working tree."""
    src = tmp_path_factory.mktemp("strat-creator-src")
    files = _git(ROOT, "ls-files", "-co", "--exclude-standard").split("\n")
    for rel in filter(None, files):
        path = ROOT / rel
        if path.is_symlink():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(path), src / rel)
        elif path.is_file():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, src / rel)
    _git(src, "init", "-q")
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "snapshot")
    return src, _git(src, "rev-parse", "HEAD")


@pytest.fixture
def host(tmp_path, source, jira):
    """Environment for one run: an empty consumer repo and a host state dir."""
    src, ref = source
    target, state = tmp_path / "consumer", tmp_path / "state"
    target.mkdir()
    _git(target, "init", "-q")
    (target / "README.md").write_text("consumer repository\n")
    prescript_out = tmp_path / "prescript-output"
    prescript_out.write_text("")
    env = {**os.environ, "TARGET_REPO_DIR": str(target), "STRAT_STATE_DIR": str(state),
           "STRAT_CREATOR_REF": ref, "STRAT_CREATOR_REPO": str(src), "STRAT_RUN_ID": "run-1",
           "STRAT_ARCHITECTURE_CONTEXT_PATH": str(CONTEXT), "STRAT_DRY_RUN": "0",
           "STRAT_PREVIOUS_PROGRESS": "", "FULLSEND_PRESCRIPT_OUTPUT": str(prescript_out),
           "JIRA_SERVER": jira.url, "JIRA_USER": "admin", "JIRA_TOKEN": "admin"}
    env.pop("RFE_SKIP_BOOTSTRAP", None)
    return {"env": env, "target": target, "state": state, "ref": ref, "src": src,
            "prescript_out": prescript_out, "tmp": tmp_path}


def _pre(host, mode, **extra):
    env = {**host["env"], "STRAT_MODE": mode, **extra}
    return subprocess.run(["bash", str(SHARED / "pre-strategy.sh")], env=env,
                          capture_output=True, text=True)


def _labels(jira, key):
    return set(jira.get(key)["fields"].get("labels", []))


def _strat(jira, strat, rfe, labels, status=None):
    jira.create(strat, f"Strategy for {rfe}", "Strategy.", labels=labels, issue_type="Feature",
                status=status)
    jira.request("POST", "/rest/api/3/issueLink", {
        "type": {"name": "Cloners"}, "inwardIssue": {"key": strat}, "outwardIssue": {"key": rfe}})


def _run_record(host):
    return json.loads((host["state"] / "run.json").read_text())


# ── pre-script ────────────────────────────────────────────────────────────────

def test_pre_script_vendors_locks_and_writes_the_input(host, jira):
    jira.create("RHAIRFE-7001", "An approved RFE", "Business need.")
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7001")
    print(result.stdout, result.stderr)
    assert result.returncode == 0, result.stderr

    target = host["target"]
    assert (target / ".claude/skills/strategy-review/SKILL.md").is_file()
    assert (target / ".claude/skills/strategy-review/scripts/apply_scores.py").is_file()
    assert (target / ".claude/agents/strat-scorer.md").is_file()
    assert (target / ".claude/agents/strat-reviewer.md").read_text() == (
        host["src"] / ".claude/agents/strat-reviewer.md").read_text()
    assert (target / "scripts/strat_pipeline_state.py").is_file()
    assert (target / "workflows/strat-pipeline.js").is_file()
    assert not [p for p in target.rglob("*") if p.is_symlink()]
    marker = json.loads((target / ".strat-creator-vendor.json").read_text())
    assert marker["ref"] == host["ref"]

    assert PROCESSING in _labels(jira, "RHAIRFE-7001")
    assert (host["state"] / "owned-rfe-ids.txt").read_text().split() == ["RHAIRFE-7001"]
    run = _run_record(host)
    assert run["acquired_keys"] == ["RHAIRFE-7001"]
    assert run["resume_points"] == {"RHAIRFE-7001": "create"}
    assert run["resume_from"] == "create"
    assert run["architecture_version"] == "rhoai-9.9"
    assert json.loads((target / "tmp/strat-input.json").read_text()) == run
    assert (host["state"] / "strat-creator/.git").is_dir()


def test_pre_script_refuses_an_unpinned_or_wrong_ref(host, jira):
    jira.create("RHAIRFE-7002", "RFE", "Need.")
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7002", STRAT_CREATOR_REF="main")
    assert result.returncode != 0
    assert "full 40-character commit sha" in result.stderr
    wrong = _pre(host, "single", RFE_KEY="RHAIRFE-7002", STRAT_CREATOR_REF="0" * 40)
    assert wrong.returncode != 0
    assert PROCESSING not in _labels(jira, "RHAIRFE-7002")


@pytest.mark.parametrize("missing", ["release", "platform"])
def test_missing_context_fails_before_any_lock(host, jira, tmp_path, missing):
    jira.create("RHAIRFE-7003", "RFE", "Need.")
    empty = tmp_path / "no-context"
    (empty / "architecture").mkdir(parents=True)
    if missing == "platform":
        (empty / "architecture/rhoai-9.9").mkdir()
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7003", STRAT_ARCHITECTURE_CONTEXT_PATH=str(empty))
    assert result.returncode == 1
    if missing == "release":
        assert "no numbered RHOAI release directories" in result.stderr
        assert "architecture context fetch failed; no RFE was locked" in result.stderr
    else:
        assert "architecture context incomplete; no RFE was locked" in result.stderr
    assert PROCESSING not in _labels(jira, "RHAIRFE-7003")
    assert not (host["state"] / "owned-rfe-ids.txt").exists()


def test_strat_at_a_human_gate_is_skipped_without_a_lock(host, jira):
    jira.create("RHAIRFE-7004", "RFE", "Need.")
    _strat(jira, "RHAISTRAT-8004", "RHAIRFE-7004",
           ["strat-creator-auto-created", "strat-creator-auto-refined", "strat-creator-needs-attention"])
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7004")
    print(result.stdout)
    assert result.returncode == 78
    assert "skipped=true" in host["prescript_out"].read_text()
    assert PROCESSING not in _labels(jira, "RHAIRFE-7004")
    run = _run_record(host)
    assert run["skipped"] == [{"key": "RHAIRFE-7004",
                               "reason": "RHAISTRAT-8004 waiting for a human (needs-attention)"}]


def test_resume_from_a_strat_key_after_an_interrupted_review(host, jira, tmp_path):
    jira.create("RHAIRFE-7005", "RFE", "Need.")
    _strat(jira, "RHAISTRAT-8005", "RHAIRFE-7005",
           ["strat-creator-auto-created", "strat-creator-auto-refined"])
    previous = tmp_path / "previous-progress.json"
    previous.write_text(json.dumps({
        "run_id": "run-0",
        "create": {"strategies": [{"rfe": "RHAIRFE-7005", "strat": "RHAISTRAT-8005"}]},
        "refine": {"RHAISTRAT-8005": "2026-10-01T00:00:00Z"},
        "push": {"done_at": "2026-10-01T00:01:00Z", "skipped": False, "strategies": ["RHAISTRAT-8005"]},
        "review": {}}))
    result = _pre(host, "resume", STRAT_RESUME_KEY="RHAISTRAT-8005",
                  STRAT_PREVIOUS_PROGRESS=str(previous))
    print(result.stdout)
    assert result.returncode == 0, result.stderr
    run = _run_record(host)
    assert run["mode"] == "resume"
    assert run["input_keys"] == ["RHAIRFE-7005"]
    assert run["resume_points"] == {"RHAIRFE-7005": "refine"}  # legacy push has no freshness proof
    assert PROCESSING in _labels(jira, "RHAIRFE-7005")


def test_previous_progress_in_the_target_survives_the_clean_up(host, jira):
    jira.create("RHAIRFE-7010", "RFE", "Need.")
    _strat(jira, "RHAISTRAT-8010", "RHAIRFE-7010",
           ["strat-creator-auto-created", "strat-creator-auto-refined"])
    kept = host["target"] / "artifacts" / "strat-progress.json"
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps({
        "run_id": "run-0", "create": {"strategies": [{"rfe": "RHAIRFE-7010", "strat": "RHAISTRAT-8010"}]},
        "refine": {"RHAISTRAT-8010": "t"},
        "push": {"done_at": "t", "skipped": False, "strategies": ["RHAISTRAT-8010"]}, "review": {}}))
    result = _pre(host, "resume", STRAT_RESUME_KEY="RHAISTRAT-8010", STRAT_PREVIOUS_PROGRESS=str(kept))
    assert result.returncode == 0, result.stderr
    assert not kept.exists()  # cleaned from the target...
    assert _run_record(host)["resume_points"] == {"RHAIRFE-7010": "refine"}  # legacy marks cannot authorize reuse


def test_a_dry_run_push_does_not_count_as_pushed(host, jira, tmp_path):
    jira.create("RHAIRFE-7011", "RFE", "Need.")
    _strat(jira, "RHAISTRAT-8011", "RHAIRFE-7011",
           ["strat-creator-auto-created", "strat-creator-auto-refined"])
    previous = tmp_path / "dry-progress.json"
    previous.write_text(json.dumps({
        "run_id": "run-0", "create": {"strategies": [{"rfe": "RHAIRFE-7011", "strat": "RHAISTRAT-8011"}]},
        "refine": {"RHAISTRAT-8011": "t"},
        "push": {"done_at": "t", "skipped": True, "strategies": ["RHAISTRAT-8011"]}, "review": {}}))
    result = _pre(host, "resume", STRAT_RESUME_KEY="RHAISTRAT-8011", STRAT_PREVIOUS_PROGRESS=str(previous))
    assert result.returncode == 0, result.stderr
    assert _run_record(host)["resume_points"] == {"RHAIRFE-7011": "refine"}


def test_expected_create_skips_follow_the_pipeline_gates(host, jira):
    jira.create("RHAIRFE-7012", "In scope", "Need.", labels=["strat-creator-3.7", "tech-reviewed"])
    jira.create("RHAIRFE-7013", "Out of scope", "Need.")
    jira.create("RHAIRFE-7014", "Two open STRATs", "Need.", labels=["strat-creator-3.7", "tech-reviewed"])
    _strat(jira, "RHAISTRAT-8014", "RHAIRFE-7014", [])
    _strat(jira, "RHAISTRAT-8015", "RHAIRFE-7014", [])
    for key in ("RHAIRFE-7012", "RHAIRFE-7013", "RHAIRFE-7014"):
        shutil.rmtree(host["state"], ignore_errors=True)
        # These are independent dry-run preparations, not recovery after
        # deliberately losing the host receipt for an already prepared run.
        shutil.rmtree(host["target"] / "tmp", ignore_errors=True)
        assert _pre(host, "single", RFE_KEY=key, STRAT_DRY_RUN="1").returncode == 0
        expected = {s["key"]: s["reason"] for s in _run_record(host)["expected_skips"]}
        if key == "RHAIRFE-7012":
            assert expected == {}
        elif key == "RHAIRFE-7013":
            assert expected == {key: "release scope: no required label or target version"}
        else:
            assert expected == {key: "multiple open STRATs"}


def test_a_planted_vendor_marker_cannot_reach_outside_the_target(host, jira, tmp_path):
    jira.create("RHAIRFE-7016", "RFE", "Need.")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    (host["target"] / ".strat-creator-vendor.json").write_text(
        json.dumps({"ref": "x", "files": ["../victim.txt"]}))
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7016")
    assert result.returncode == 1
    assert "lists paths outside the target" in result.stderr
    assert victim.read_text() == "keep me\n"
    assert PROCESSING not in _labels(jira, "RHAIRFE-7016")


def test_vendoring_refuses_a_symlinked_directory_in_the_target(host, jira, tmp_path):
    jira.create("RHAIRFE-7017", "RFE", "Need.")
    outside = tmp_path / "outside-config"
    outside.mkdir()
    (host["target"] / "config").symlink_to(outside)
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7017")
    assert result.returncode == 1
    assert "go through a symlink" in result.stderr
    assert not any(outside.iterdir())


def test_resume_after_a_human_cleared_the_gate_refines_again(host, jira):
    jira.create("RHAIRFE-7006", "RFE", "Need.")
    _strat(jira, "RHAISTRAT-8006", "RHAIRFE-7006",
           ["strat-creator-auto-created", "strat-creator-auto-refined"])
    result = _pre(host, "resume", STRAT_RESUME_KEY="RHAISTRAT-8006")
    assert result.returncode == 0, result.stderr
    assert _run_record(host)["resume_points"] == {"RHAIRFE-7006": "refine"}


def test_dry_run_takes_no_lock(host, jira):
    jira.create("RHAIRFE-7007", "RFE", "Need.")
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7007", STRAT_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert "selected (dry run) RHAIRFE-7007:create" in result.stdout
    assert PROCESSING not in _labels(jira, "RHAIRFE-7007")
    assert _run_record(host)["dry_run"] is True


@pytest.mark.parametrize("entry", ["prescript", "prepare"])
@pytest.mark.parametrize("value", [None, "", "1", "0"])
def test_live_preparation_requires_explicit_zero(host, jira, entry, value):
    jira.create("RHAIRFE-7290", "Explicit publication mode", "A distinct business need.")
    env = {**host["env"], "STRAT_MODE": "single", "RFE_KEY": "RHAIRFE-7290"}
    if value is None:
        env.pop("STRAT_DRY_RUN")
    else:
        env["STRAT_DRY_RUN"] = value
    if entry == "prepare":
        shutil.copytree(CONTEXT, host["target"] / ".context/architecture-context")
        command = [sys.executable, str(SHARED / "prepare_run.py"), "single"]
    else:
        command = ["bash", str(SHARED / "pre-strategy.sh")]
    result = subprocess.run(command, cwd=host["target"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _run_record(host)["dry_run"] is (value != "0")
    assert (PROCESSING in _labels(jira, "RHAIRFE-7290")) is (value == "0")


def test_fresh_dry_run_completes_with_live_rfe_freshness(host, jira, monkeypatch):
    """Exercise the host-to-completion boundary, with no synthetic Jira issue."""
    from artifact_utils import write_frontmatter
    from review_composition_support import prepare

    rfe, key = "RHAIRFE-7007", "STRAT-7007"
    need = "Authored source RFE for composition tests.\n"
    jira.create(rfe, "Request cancellation at deadline", need,
                labels=["strat-creator-3.8", "tech-reviewed"])
    selected = _pre(host, "single", RFE_KEY=rfe, STRAT_DRY_RUN="1")
    assert selected.returncode == 0, selected.stderr
    run = _run_record(host)
    assert run["freshness"]["live"] and run["dry_run"] and run["expected_skips"] == []
    repo = host["target"]
    for name in ("JIRA_SERVER", "JIRA_USER", "JIRA_TOKEN"):
        monkeypatch.setenv(name, host["env"][name])
    task = repo / f"artifacts/strat-tasks/{key}.md"
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text("## Business Need\n" + need)
    write_frontmatter(task, {"strat_id": key, "source_rfe": rfe, "jira_key": None,
                            "title": "Request cancellation at deadline", "priority": "Major",
                            "status": "Draft"}, "strat-task")
    original = repo / f"artifacts/strat-originals/{rfe}.md"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_text(need)
    _state(repo, "record-create")
    with task.open("a") as stream:
        stream.write("\n## Strategy\nThe request router cancels work at its configured deadline.\n")
    _frontmatter(repo, str(task.relative_to(repo)), "status=Refined")
    _state(repo, "mark", "refine", key)
    _state(repo, "mark", "push", "--skipped")
    prepare(repo, key, rfe, (2, 2, 2, 2))
    monkeypatch.chdir(repo)
    from publish_review import publish
    assert publish(repo, key)["recommendation"] == "approve"
    _state(repo, "record-review", key)
    _state(repo, "result")
    result = json.loads((repo / "output/agent-result.json").read_text())
    assert result["action"] == "completed", result["errors"]
    assert result["dry_run"] and result["completed_phases"] == ["create", "refine", "push", "review"]
    check = _validate(repo, host["state"] / "run.json", host["env"])
    assert check.returncode == 0, check.stdout + check.stderr
    assert _labels(jira, rfe) == {"strat-creator-3.8", "tech-reviewed"}
    receipt = (repo / "tmp/strat-completion.json").read_bytes()
    jira.request("POST", f"/rest/api/3/issue/{rfe}/comment", {"body": "New SME constraint."})
    changed = subprocess.run([sys.executable, str(ROOT / "scripts/strat_pipeline_state.py"), "read"],
                             cwd=repo, capture_output=True, text=True)
    assert changed.returncode != 0 and "live RFE inputs changed" in changed.stderr
    assert (repo / "tmp/strat-completion.json").read_bytes() == receipt


def test_repeated_pre_script_preserves_recovery_data(host, jira):
    jira.create("RHAIRFE-7021", "Recovery RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7021").returncode == 0
    data = host["target"] / "tmp/strat-effects/fixture.json"
    data.parent.mkdir()
    data.write_text('{"status": "pending"}\n')
    run = _run_record(host)
    repeated = _pre(host, "single", RFE_KEY="RHAIRFE-7021")
    assert repeated.returncode == 0, repeated.stderr
    assert data.read_text() == '{"status": "pending"}\n'
    assert _run_record(host) == run
    assert "recovery data preserved" in repeated.stdout


def test_pre_script_keeps_uncertain_work_when_host_record_is_lost(host, jira):
    jira.create("RHAIRFE-7022", "Recovery RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7022").returncode == 0
    saved = (host["target"] / "tmp/strat-input.json").read_bytes()
    (host["state"] / "run.json").unlink()
    repeated = _pre(host, "single", RFE_KEY="RHAIRFE-7022")
    assert repeated.returncode != 0
    assert (host["target"] / "tmp/strat-input.json").read_bytes() == saved


def test_old_cleanup_cannot_unlock_a_new_owner(host, jira):
    from strat_side_effects import OWNER_PREFIX, owner_label
    jira.create("RHAIRFE-7023", "Recovery RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7023").returncode == 0
    labels = [x for x in _labels(jira, "RHAIRFE-7023") if not x.startswith(OWNER_PREFIX)]
    labels.append(owner_label("different-run"))
    jira.request("PUT", "/rest/api/3/issue/RHAIRFE-7023", {"fields": {"labels": labels}})
    release = host["state"] / "strat-creator/.fullsend/shared/release-locks.sh"
    result = subprocess.run(["bash", str(release), str(host["state"])], env=host["env"],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert PROCESSING in _labels(jira, "RHAIRFE-7023")
    assert owner_label("different-run") in _labels(jira, "RHAIRFE-7023")
    assert (host["state"] / "owned-rfe-ids.txt").is_file()


def test_repeated_pre_script_refuses_changed_source_before_vendoring(host, jira):
    jira.create("RHAIRFE-7024", "Recovery RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7024").returncode == 0
    source = host["target"] / "scripts/strat_pipeline_state.py"
    source.write_text(source.read_text() + "\n# Changed during recovery.\n")
    changed = source.read_bytes()
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7024")
    assert result.returncode != 0
    assert "source/instructions changed" in result.stderr
    assert source.read_bytes() == changed  # Vendoring must not hide the change.


def test_verified_later_resume_reuses_push_only_while_current(host, jira, tmp_path):
    jira.create("RHAIRFE-7025", "Timeout ownership", "Users need bounded latency.")
    _strat(jira, "RHAISTRAT-8025", "RHAIRFE-7025", ["strat-creator-auto-created"])
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7025").returncode == 0
    target = host["target"]
    task = target / "artifacts/strat-tasks/RHAISTRAT-8025.md"
    task.parent.mkdir(parents=True)
    task.write_text("## Strategy (AI Generated by Agentic SDLC Pipeline)\n\n"
                    "### Technical Approach\nThe router enforces request deadlines.\n")
    _frontmatter(target, str(task.relative_to(target)), "strat_id=RHAISTRAT-8025", "source_rfe=RHAIRFE-7025",
                 "jira_key=RHAISTRAT-8025", "title=Timeout ownership", "priority=Major", "status=Refined")
    for args in (("record-create",), ("mark", "refine", "RHAISTRAT-8025")):
        result = subprocess.run([sys.executable, str(target / "scripts/strat_pipeline_state.py"), *args],
                                cwd=target, env=host["env"], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    pushed = subprocess.run([sys.executable, str(target / "scripts/push_refined_strategies.py")],
                            cwd=target, env=host["env"], capture_output=True, text=True)
    assert pushed.returncode == 0, pushed.stderr
    marked = subprocess.run([sys.executable, str(target / "scripts/strat_pipeline_state.py"), "mark", "push"],
                            cwd=target, env=host["env"], capture_output=True, text=True)
    assert marked.returncode == 0, marked.stderr
    previous = tmp_path / "verified-previous.json"
    shutil.copyfile(target / "tmp/strat-progress.json", previous)
    release = host["state"] / "strat-creator/.fullsend/shared/release-locks.sh"
    cleaned = subprocess.run(["bash", str(release), str(host["state"])], env=host["env"],
                             capture_output=True, text=True)
    assert cleaned.returncode == 0, cleaned.stderr
    host["state"] = tmp_path / "next-state"
    host["env"]["STRAT_STATE_DIR"] = str(host["state"])
    resumed = _pre(host, "resume", STRAT_RUN_ID="run-2", STRAT_RESUME_KEY="RHAISTRAT-8025",
                   STRAT_PREVIOUS_PROGRESS=str(previous))
    assert resumed.returncode == 0, resumed.stderr
    assert _run_record(host)["resume_points"] == {"RHAIRFE-7025": "review"}
    assert _run_record(host)["reused_push"]["RHAIRFE-7025"]["previous_run_id"] == "run-1"
    # A changed live RFE after that preparation cannot silently reuse the proof.
    jira.request("PUT", "/rest/api/3/issue/RHAIRFE-7025", {"fields": {"description": "Changed source."}})
    rejected = subprocess.run([sys.executable, str(target / "scripts/strat_pipeline_state.py"), "read"],
                              cwd=target, env=host["env"], capture_output=True, text=True)
    assert rejected.returncode != 0 and "live RFE inputs changed" in rejected.stderr


def test_vendoring_never_overwrites_consumer_files(host, jira):
    jira.create("RHAIRFE-7008", "RFE", "Need.")
    (host["target"] / "scripts").mkdir()
    (host["target"] / "scripts" / "state.py").write_text("# the consumer's own file\n")
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7008")
    assert result.returncode == 1
    assert "refusing to overwrite them" in result.stderr
    assert (host["target"] / "scripts" / "state.py").read_text() == "# the consumer's own file\n"
    assert PROCESSING not in _labels(jira, "RHAIRFE-7008")


def test_release_locks_after_the_run(host, jira):
    jira.create("RHAIRFE-7009", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7009").returncode == 0
    assert PROCESSING in _labels(jira, "RHAIRFE-7009")
    release = host["state"] / "strat-creator/.fullsend/shared/release-locks.sh"
    result = subprocess.run(["bash", str(release), str(host["state"])], env=host["env"],
                            capture_output=True, text=True)
    print(result.stdout)
    assert result.returncode == 0, result.stderr
    assert PROCESSING not in _labels(jira, "RHAIRFE-7009")
    assert (host["state"] / "owned-rfe-ids.txt.released").is_file()
    again = subprocess.run(["bash", str(release), str(host["state"])], env=host["env"],
                           capture_output=True, text=True)
    assert again.returncode == 0 and "no lock record" in again.stdout


@pytest.mark.parametrize("value", ["TRUE", "yes", "false", "tru", "2", " "])
def test_invalid_dry_run_stops_before_preparation(host, jira, value):
    preserved = host["target"] / "tmp/keep.txt"
    preserved.parent.mkdir()
    preserved.write_text("preserve previous work")
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7999", STRAT_DRY_RUN=value)
    assert result.returncode != 0
    assert "STRAT_DRY_RUN" in result.stderr
    assert "Jira" not in result.stderr and "HTTP" not in result.stderr
    assert preserved.read_text() == "preserve previous work"
    assert not host["state"].exists()


@pytest.mark.parametrize("value", ["TRUE", "yes", "false", "tru", "2", " "])
def test_direct_prepare_rejects_bad_dry_run_before_context_or_jira(tmp_path, value):
    state = tmp_path / "host-state"
    env = {**os.environ, "STRAT_DRY_RUN": value, "STRAT_STATE_DIR": str(state),
           "STRAT_RUN_ID": "dry-run-validation", "TARGET_REPO_DIR": str(tmp_path),
           "RFE_KEY": "RHAIRFE-7999", "JIRA_SERVER": "http://127.0.0.1:1"}
    result = subprocess.run([sys.executable, str(SHARED / "prepare_run.py"), "single"],
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0 and "STRAT_DRY_RUN" in result.stderr
    assert "Traceback" not in result.stderr and not state.exists()


@pytest.mark.parametrize("change", ["rfe", "source"])
def test_owned_cleanup_from_target_does_not_require_work_freshness(host, jira, change):
    jira.create("RHAIRFE-7251", "RFE", "Original need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7251").returncode == 0
    if change == "rfe":
        jira.request("PUT", "/rest/api/3/issue/RHAIRFE-7251", {"fields": {"summary": "Changed need"}})
    else:
        (host["target"] / "scripts/state.py").write_text("# changed after preparation\n")
    original = (host["target"] / "tmp/strat-input.json").read_bytes()
    release = host["state"] / "strat-creator/.fullsend/shared/release-locks.sh"
    result = subprocess.run(["bash", str(release), str(host["state"])], cwd=host["target"],
                            env=host["env"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert PROCESSING not in _labels(jira, "RHAIRFE-7251")
    assert (host["target"] / "tmp/strat-input.json").read_bytes() == original


@pytest.mark.parametrize("failure", ["foreign", "missing"])
def test_cleanup_attempts_later_owned_keys_after_one_failure(host, jira, failure):
    from strat_side_effects import owner_label

    keys = ["RHAIRFE-7252", "RHAIRFE-7253"]
    for key in keys:
        jira.create(key, "RFE", "Need.", labels=["strat-creator-3.8", "tech-reviewed"])
    assert _pre(host, "batch", BATCH_EXPECTED_KEYS=" ".join(keys)).returncode == 0
    record = host["state"] / "owned-rfe-ids.txt"
    original = record.read_bytes()
    if failure == "foreign":
        foreign = [PROCESSING, owner_label("another-run")]
        jira.request("PUT", "/rest/api/3/issue/" + keys[0], {"fields": {"labels": foreign}})
    else:
        # A missing earlier key simulates an unreadable issue during cleanup.
        record.write_text("RHAIRFE-7999\n" + original.decode())
        original = record.read_bytes()
    release = host["state"] / "strat-creator/.fullsend/shared/release-locks.sh"
    result = subprocess.run(["bash", str(release), str(host["state"])], env=host["env"],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert PROCESSING not in _labels(jira, keys[1])
    assert not any(x.startswith("strat-creator-owner-") for x in _labels(jira, keys[1]))
    assert record.read_bytes() == original
    assert not record.with_name(record.name + ".released").exists()
    if failure == "foreign":
        assert _labels(jira, keys[0]) == set(foreign)


# ── a downloaded repository as the agent leaves it ──────────────────────────────

def _state(repo, *args):
    env = {**os.environ, "FULLSEND_OUTPUT_DIR": str(repo / "output")}
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "strat_pipeline_state.py"), *args],
                          cwd=repo, env=env, check=True, capture_output=True, text=True).stdout


def _frontmatter(repo, path, *pairs):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "frontmatter.py"), "set", path, *pairs],
                   cwd=repo, check=True, capture_output=True, text=True)


SCORES = {"approve": (2, 2, 1, 2), "revise": (1, 1, 1, 1)}


def _downloaded_repo(tmp_path, run, verdicts):
    """Build what the sandbox leaves behind, through the same helper the Workflow uses."""
    repo = tmp_path / "downloaded"
    (repo / "tmp").mkdir(parents=True)
    from strat_freshness import initialize
    initialize(repo, run, trusted_source=ROOT)
    (repo / "tmp" / "strat-input.json").write_text(json.dumps(run))
    for rfe, (strat, verdict) in verdicts.items():
        task, review = f"artifacts/strat-tasks/{strat}.md", f"artifacts/strat-reviews/{strat}-review.md"
        comments = f"artifacts/strat-originals/{rfe}-comments.md"
        for rel in (task, review, comments):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text("## Strategy\nDone.\n")
        _frontmatter(repo, task, f"strat_id={strat}", "title=T", f"source_rfe={rfe}",
                     "priority=Major", "status=Refined", f"jira_key={strat}")
        f, t, s, a = SCORES[verdict]
        _frontmatter(repo, review, f"strat_id={strat}", f"recommendation={verdict}",
                     f"needs_attention={'false' if verdict == 'approve' else 'true'}",
                     f"scores.feasibility={f}", f"scores.testability={t}", f"scores.scope={s}",
                     f"scores.architecture={a}", f"scores.total={f + t + s + a}",
                     *(f"reviewers.{d}={verdict}" for d in ("feasibility", "testability", "scope",
                                                            "architecture")))
        from review_composition_support import prepare
        prepare(repo, strat, rfe, (f, t, s, a))
    _state(repo, "record-create")
    for strat, _ in verdicts.values():
        _state(repo, "mark", "refine", strat)
    _state(repo, "mark", "push")
    for strat, _ in verdicts.values():
        subprocess.run([sys.executable, str(ROOT / "scripts/publish_review.py"), strat],
                       cwd=repo, check=True, capture_output=True, text=True)
        _state(repo, "record-review", strat)
    _state(repo, "result")
    return repo


def _validate(repo, run_path, env):
    return subprocess.run([sys.executable, str(SHARED / "validate_result.py"),
                           "--result", str(repo / "output" / "agent-result.json"), "--repo", str(repo),
                           "--schema", str(SCHEMA), "--run", str(run_path)],
                          env=env, capture_output=True, text=True)


@pytest.fixture
def validated_run(tmp_path, jira, monkeypatch):
    from strat_side_effects import owner_label
    for name, value in {"JIRA_SERVER": jira.url, "JIRA_USER": "admin", "JIRA_TOKEN": "admin"}.items():
        monkeypatch.setenv(name, value)
    claimed = [PROCESSING, owner_label("run-2")]
    jira.create("RHAIRFE-7101", "RFE one", "Need.", labels=claimed)
    jira.create("RHAIRFE-7102", "RFE two", "Need.", labels=claimed)
    # The real publisher below supplies the verdict labels and their intent.
    _strat(jira, "RHAISTRAT-8101", "RHAIRFE-7101", ["strat-creator-auto-created",
                                                    "strat-creator-auto-refined"])
    _strat(jira, "RHAISTRAT-8102", "RHAIRFE-7102", ["strat-creator-auto-created",
                                                    "strat-creator-auto-refined"])
    run = {"run_id": "run-2", "lock_owner": "run-2", "mode": "batch", "dry_run": False,
           "input_keys": ["RHAIRFE-7101", "RHAIRFE-7102", "RHAIRFE-7103"],
           "acquired_keys": ["RHAIRFE-7101", "RHAIRFE-7102"],
           "skipped": [{"key": "RHAIRFE-7103", "reason": "blocked by label(s): strat-creator-processing"}],
           "resume_points": {"RHAIRFE-7101": "create", "RHAIRFE-7102": "create"}, "resume_from": "create",
           "expected_skips": [],
           "architecture_context": "available", "architecture_version": "rhoai-9.9"}
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run))
    repo = _downloaded_repo(tmp_path, run, {"RHAIRFE-7101": ("RHAISTRAT-8101", "approve"),
                                            "RHAIRFE-7102": ("RHAISTRAT-8102", "revise")})
    run_path.write_text(json.dumps(run))
    env = {**os.environ, "JIRA_SERVER": jira.url, "JIRA_USER": "admin", "JIRA_TOKEN": "admin"}
    return repo, run_path, env


def test_validator_passes_a_consistent_run_and_reads_jira_back(validated_run):
    repo, run_path, env = validated_run
    result = json.loads((repo / "output" / "agent-result.json").read_text())
    assert result["action"] == "completed"
    # A human gate (needs_attention) is a successful run, not a failure.
    assert {s["strat"]: s["needs_attention"] for s in result["strategies"]} == {
        "RHAISTRAT-8101": False, "RHAISTRAT-8102": True}
    check = _validate(repo, run_path, env)
    print(check.stdout)
    assert check.returncode == 0, check.stdout
    assert check.stdout.strip().endswith("PASS: result matches the run record, progress, artifacts and scores")


def test_validator_rejects_a_claimed_verdict_the_scores_do_not_give(validated_run):
    repo, run_path, env = validated_run
    path = repo / "output" / "agent-result.json"
    result = json.loads(path.read_text())
    result["strategies"][1].update(recommendation="approve", needs_attention=False)
    path.write_text(json.dumps(result))
    check = _validate(repo, run_path, env)
    print(check.stdout)
    assert check.returncode == 1
    assert "RHAISTRAT-8102 is reported approve, its review says revise" in check.stdout
    assert "Resume: call the Workflow tool" in check.stdout


def test_validator_rejects_a_missing_jira_label(validated_run, jira):
    repo, run_path, env = validated_run
    jira.request("PUT", "/rest/api/3/issue/RHAISTRAT-8101",
                 {"update": {"labels": [{"remove": "strat-creator-rubric-pass"}]}})
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "RHAISTRAT-8101 is missing Jira label(s) strat-creator-rubric-pass" in check.stdout


def test_validator_rejects_progress_and_record_mismatches(validated_run):
    repo, run_path, env = validated_run
    progress = json.loads((repo / "tmp" / "strat-progress.json").read_text())
    del progress["review"]["RHAISTRAT-8102"]
    (repo / "tmp" / "strat-progress.json").write_text(json.dumps(progress))
    run = json.loads(run_path.read_text())
    run["acquired_keys"] = ["RHAIRFE-7101"]
    run_path.write_text(json.dumps(run))
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "review of RHAISTRAT-8102 is not recorded" in check.stdout
    assert "acquired_keys is" in check.stdout


def test_validator_rejects_a_symlinked_artifact(validated_run, tmp_path):
    repo, run_path, env = validated_run
    review = repo / "artifacts" / "strat-reviews" / "RHAISTRAT-8101-review.md"
    outside = tmp_path / "outside.md"
    outside.write_text(review.read_text())
    review.unlink()
    review.symlink_to(outside)
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "artifacts/strat-reviews/RHAISTRAT-8101-review.md is not a regular file" in check.stdout


def _claim_skip(repo, key, reason):
    path = repo / "output" / "agent-result.json"
    result = json.loads(path.read_text())
    result["skipped"].append({"key": key, "reason": reason})
    path.write_text(json.dumps(result))


def _with_expected(run_path, expected, acquire=None):
    run = json.loads(run_path.read_text())
    run["expected_skips"] = expected
    if acquire:
        run["acquired_keys"] += [acquire]
        run["input_keys"] += [acquire]
        run["resume_points"][acquire] = "create"
    run_path.write_text(json.dumps(run))


def _also_acquired(repo, key):
    path = repo / "output" / "agent-result.json"
    result = json.loads(path.read_text())
    result["acquired_keys"] += [key]
    result["input_keys"] += [key]
    path.write_text(json.dumps(result))


@pytest.mark.parametrize("expected,reason,message", [
    ([{"key": "RHAIRFE-7104", "reason": "release scope: no required label or target version"}],
     "missing release scope label", None),
    ([], "missing release scope label", "RHAIRFE-7104 is reported skipped by strategy-create"),
    (None, "missing release scope label", "the host could not compute strategy-create's expected skips"),
    ([], "reconstruction failed: RFE content not available for RHAISTRAT-8104",
     "STRAT RHAISTRAT-8104 references a business need the run could not restore; restore the RFE "
     "original or fix the STRAT description, then rerun"),
])
def test_claimed_create_skips_must_match_the_host_gate_check(validated_run, expected, reason, message):
    repo, run_path, env = validated_run
    _with_expected(run_path, expected, acquire="RHAIRFE-7104")
    _also_acquired(repo, "RHAIRFE-7104")
    _claim_skip(repo, "RHAIRFE-7104", reason)
    if message is None:
        # Valid completion now needs the skip in the actual run/progress and a
        # fresh deterministic receipt, not only an edited result claim.
        from strat_freshness import initialize
        run = json.loads(run_path.read_text())
        run.pop("freshness")
        initialize(repo, run, trusted_source=ROOT)
        run_path.write_text(json.dumps(run))
        (repo / "tmp/strat-input.json").write_text(run_path.read_text())
        progress = json.loads((repo / "tmp/strat-progress.json").read_text())
        progress["freshness"]["baseline"] = run["freshness"]
        progress["create"]["skipped"].append({"key": "RHAIRFE-7104", "reason": reason})
        (repo / "tmp/strat-progress.json").write_text(json.dumps(progress))
        _state(repo, "result")
    check = _validate(repo, run_path, env)
    print(check.stdout)
    if message is None:
        assert check.returncode == 0, check.stdout
    else:
        assert check.returncode == 1
        assert message in check.stdout


def test_a_strategy_created_against_the_gate_fails(validated_run):
    repo, run_path, env = validated_run
    _with_expected(run_path, [{"key": "RHAIRFE-7101", "reason": "quality: no quality label"}])
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "RHAIRFE-7101 fails strategy-create's gate (quality: no quality label) but a strategy was created" \
        in check.stdout


@pytest.mark.parametrize("artifacts,message", [
    ([], "artifacts/strat-tasks/RHAISTRAT-8101.md is not in the result's artifacts list"),
    (["artifacts/reports/report.html"], "artifacts/reports/report.html is not a path the handoff publishes"),
])
def test_validator_requires_the_artifacts_the_handoff_will_copy(validated_run, artifacts, message):
    repo, run_path, env = validated_run
    path = repo / "output" / "agent-result.json"
    result = json.loads(path.read_text())
    result["artifacts"] = artifacts
    path.write_text(json.dumps(result))
    if artifacts:
        (repo / artifacts[0]).parent.mkdir(parents=True, exist_ok=True)
        (repo / artifacts[0]).write_text("<html></html>\n")
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert message in check.stdout


def test_validator_reports_a_wrongly_typed_progress_field(validated_run):
    repo, run_path, env = validated_run
    progress = json.loads((repo / "tmp" / "strat-progress.json").read_text())
    progress["review"] = []
    (repo / "tmp" / "strat-progress.json").write_text(json.dumps(progress))
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "field 'review' has the wrong type" in check.stdout


def test_a_failed_run_is_reported_to_the_next_attempt(validated_run):
    repo, run_path, env = validated_run
    progress = json.loads((repo / "tmp/strat-progress.json").read_text())
    del progress["review"]["RHAISTRAT-8102"]
    (repo / "tmp/strat-progress.json").write_text(json.dumps(progress))
    _state(repo, "result", "--failed", "review:RHAISTRAT-8102")
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "the run reports failure: review: RHAISTRAT-8102 returned no result" in check.stdout


def test_host_requires_completion_receipt_even_when_output_and_jira_agree(validated_run):
    repo, run_path, env = validated_run
    (repo / "tmp/strat-completion.json").unlink()
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "final business completion" in check.stdout


def test_reporting_recovery_keeps_completed_work_and_host_validation(validated_run):
    repo, run_path, env = validated_run
    receipt = (repo / "tmp/strat-completion.json").read_bytes()
    progress = (repo / "tmp/strat-progress.json").read_bytes()
    (repo / "output/agent-result.json").unlink()
    _state(repo, "result", "--failed", "workflow")
    assert (repo / "tmp/strat-completion.json").read_bytes() == receipt
    assert (repo / "tmp/strat-progress.json").read_bytes() == progress
    assert _validate(repo, run_path, env).returncode == 0


# ── post-script ─────────────────────────────────────────────────────────────────

FULLSEND_METRICS = {"num_turns": 4, "total_cost_usd": 7.72, "tool_calls": 6,
                    "token_usage": {"input": 246, "output": 122385, "reasoning": 54968,
                                    "cache_creation": 788344, "cache_read": 6649249}}


def _fullsend_run_dir(host):
    """What Fullsend leaves in FULLSEND_RUN_DIR before it starts the post-script."""
    run = host["tmp"] / "run"
    run.mkdir(exist_ok=True)
    (run / "metrics.json").write_text(json.dumps(FULLSEND_METRICS))
    (run / "run-telemetry.jsonl").write_text('{"resourceSpans": []}\n')
    return run


def test_post_script_hands_off_regular_files_and_builds_the_report(host, jira, validated_run):
    jira.create("RHAIRFE-7201", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7201").returncode == 0
    repo, _, _ = validated_run
    (repo / "artifacts" / "strat-tasks" / "planted.md").symlink_to("/etc/hosts")
    (repo / "artifacts" / "strat-reviews" / "unlisted-review.md").write_text("not in the validated result\n")
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    _fullsend_run_dir(host)
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(host["tmp"] / "run"), "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "",
           "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": ""}
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, capture_output=True, text=True)
    print(result.stdout, result.stderr)
    assert result.returncode == 0, result.stderr
    target = host["target"] / "artifacts"
    assert (target / "strat-tasks" / "RHAISTRAT-8101.md").is_file()
    assert not (target / "strat-tasks" / "planted.md").exists()
    assert not (target / "strat-reviews" / "unlisted-review.md").exists()
    assert (target / "strat-originals" / "RHAIRFE-7101-comments.md").is_file()
    assert json.loads((target / "strat-progress.json").read_text())["run_id"] == "run-2"
    results = host["tmp"] / "run" / "publish" / "results"
    assert (results / "reports" / "report.html").is_file()
    assert (results / "pipeline-data.json").is_file()
    assert not (results / "agent-result.json").exists()
    assert "RESULTS_REPO_URL not set" in result.stdout
    usage = json.loads((results / "telemetry" / "usage.json").read_text())
    assert (usage["schema"], usage["pipeline"], usage["org"], usage["run_id"], usage["source"]) == (
        "agentic-telemetry/v1", "strat-pipeline", "rhai", "run-run-2", "fullsend-metrics")
    assert list(usage)[:3] == ["schema", "pipeline", "org"]
    assert "telemetry org not recorded" not in result.stderr
    assert usage["totals"]["cost_usd"] == 7.72
    assert sorted(p.name for p in (results / "telemetry" / "raw").iterdir()) == [
        "fullsend-metrics.json.gz", "fullsend-telemetry.jsonl.gz"]


@pytest.mark.parametrize("run_type", ["unknown", "missing"])
def test_post_script_records_a_null_org_when_the_type_lookup_fails(host, jira, validated_run, run_type):
    """The org comes from the run type's descriptor; a lookup that fails records "org": null
    and changes neither the telemetry seal nor a run that publishes nothing."""
    jira.create("RHAIRFE-7205", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7205").returncode == 0
    run_json = host["state"] / "run.json"
    if run_type == "missing":
        run_json.unlink()
    else:
        record = json.loads(run_json.read_text())
        run_json.write_text(json.dumps({**record, "type": "no-such-type"}))
    repo, _, _ = validated_run
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(run), "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "",
           "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": ""}
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESULTS_REPO_URL not set" in result.stdout
    assert "telemetry could not be built" not in result.stderr
    if run_type == "unknown":
        assert "WARNING: telemetry org not recorded: type_registry.py get no-such-type org failed" in result.stderr
        assert "unknown type" not in result.stderr  # the registry's own stderr is not echoed
    usage = json.loads((run / "publish" / "results" / "telemetry" / "usage.json").read_text())
    assert usage["org"] is None
    assert usage["source"] == "fullsend-metrics"
    assert (run / "publish" / "telemetry-sealed" / ".sealed").is_file()


def test_post_script_finds_the_run_dir_the_way_fullsend_runs_it(host, jira, validated_run):
    # Fullsend v0.55.0 starts a post-script in the run directory with
    # FULLSEND_VALIDATED_ITERATION_DIR=<run>/iteration-N/output and no FULLSEND_RUN_DIR.
    jira.create("RHAIRFE-7206", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7206").returncode == 0
    repo, _, _ = validated_run
    run = _fullsend_run_dir(host)
    spans = [{"name": "sandbox_create", "parentSpanId": "d6fc", "startTimeUnixNano": "1795648586248000000",
              "endTimeUnixNano": "1795648600000000000"},
             {"name": "agent", "parentSpanId": "d6fc", "startTimeUnixNano": "1795648600000000000",
              "endTimeUnixNano": "1795650434089000000"}]
    (run / "run-telemetry.jsonl").write_text(
        json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}) + "\n")
    # the sweep validated a later iteration; Fullsend joins paths, a caller may add "/"
    iteration = run / "iteration-2" / "output"
    iteration.mkdir(parents=True)
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    publish = host["tmp"] / "publish"
    elsewhere = host["tmp"] / "elsewhere"  # proves the derived path is used, not only the cwd
    elsewhere.mkdir()
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration) + "/",
           "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "", "ORG_PULSE_URL": "",
           "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": str(publish)}
    env.pop("FULLSEND_RUN_DIR", None)
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, cwd=elsewhere,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    usage = json.loads((publish / "results" / "telemetry" / "usage.json").read_text())
    assert (usage["source"], usage["totals"]["cost_usd"]) == ("fullsend-metrics", 7.72)
    assert (usage["started_at"], usage["finished_at"]) == ("2026-11-25T23:16:26.248Z", "2026-11-25T23:47:14.089Z")
    assert sorted(p.name for p in (publish / "results" / "telemetry" / "raw").iterdir()) == [
        "fullsend-metrics.json.gz", "fullsend-telemetry.jsonl.gz"]


def test_post_script_prefers_an_explicit_run_dir_over_the_derived_one(host, jira, validated_run):
    jira.create("RHAIRFE-7207", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7207").returncode == 0
    repo, _, _ = validated_run
    derived = host["tmp"] / "derived-run"
    iteration = derived / "iteration-1" / "output"
    iteration.mkdir(parents=True)
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    (derived / "metrics.json").write_text(json.dumps({**FULLSEND_METRICS, "total_cost_usd": 1.25}))
    run = _fullsend_run_dir(host)  # cost 7.72
    publish = host["tmp"] / "publish-explicit"
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(run), "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "",
           "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": str(publish)}
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, cwd=derived,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    usage = json.loads((publish / "results" / "telemetry" / "usage.json").read_text())
    assert usage["totals"]["cost_usd"] == 7.72


@pytest.mark.parametrize("layout", ["iteration-x/bar/output", "iteration-1/output"],
                         ids=["path-does-not-match", "derived-dir-has-no-telemetry"])
def test_post_script_falls_back_to_its_starting_directory(host, jira, validated_run, layout):
    jira.create("RHAIRFE-7208", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7208").returncode == 0
    repo, _, _ = validated_run
    # The validated output lives outside the run directory: it must not decide.
    elsewhere = host["tmp"] / "elsewhere"
    iteration = elsewhere / layout
    iteration.mkdir(parents=True)
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    publish = host["tmp"] / "publish-cwd"
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "", "ORG_PULSE_URL": "",
           "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": str(publish)}
    env.pop("FULLSEND_RUN_DIR", None)
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, cwd=run,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    usage = json.loads((publish / "results" / "telemetry" / "usage.json").read_text())
    assert (usage["source"], usage["totals"]["cost_usd"]) == ("fullsend-metrics", 7.72)


def test_post_script_names_the_run_dir_when_it_has_no_telemetry(host, jira, validated_run):
    jira.create("RHAIRFE-7205", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7205").returncode == 0
    repo, _, _ = validated_run
    run = host["tmp"] / "empty-run"
    iteration = run / "iteration-1" / "output"
    iteration.mkdir(parents=True)
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "", "ORG_PULSE_URL": "",
           "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": str(host["tmp"] / "publish-empty")}
    env.pop("FULLSEND_RUN_DIR", None)
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, cwd=run,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"no metrics.json in the Fullsend run directory {run}" in result.stderr


def test_post_script_drops_only_the_telemetry_input_that_fails_the_secret_scan(host, jira, validated_run):
    jira.create("RHAIRFE-7202", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7202").returncode == 0
    repo, _, _ = validated_run
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    secret = "telemetry-secret-value-1234567890"
    (run / "run-telemetry.jsonl").write_text(json.dumps({"leak": secret}) + "\n")
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(run), "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": secret,
           "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": ""}
    result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run-telemetry.jsonl failed the secret scan" in result.stderr
    assert "metrics.json failed" not in result.stderr
    telemetry = run / "publish" / "results" / "telemetry"
    usage = json.loads((telemetry / "usage.json").read_text())
    # the cost still comes from metrics.json; the dropped span log takes the dates with it
    assert (usage["source"], usage["totals"]["cost_usd"]) == ("fullsend-metrics", 7.72)
    assert (usage["started_at"], usage["finished_at"]) == (None, None)
    assert [p.name for p in (telemetry / "raw").iterdir()] == ["fullsend-metrics.json.gz"]
    assert secret not in (telemetry / "usage.json").read_text()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 file")
def test_post_script_publishes_when_telemetry_inputs_cannot_be_copied(host, jira, validated_run):
    jira.create("RHAIRFE-7203", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7203").returncode == 0
    repo, _, _ = validated_run
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output" / "agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    (run / "metrics.json").chmod(0)  # exists, cannot be copied
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(run), "RESULTS_REPO_URL": "", "RESULTS_PUSH_TOKEN": "",
           "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": "", "STRAT_PUBLISH_DIR": ""}
    try:
        result = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env,
                                capture_output=True, text=True)
    finally:
        (run / "metrics.json").chmod(0o644)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "telemetry could not be built" in result.stderr
    results = run / "publish" / "results"
    assert (results / "pipeline-data.json").is_file()  # the results are still assembled
    assert not (results / "telemetry").exists()  # the sealed "no telemetry" outcome
    sealed = run / "publish" / "telemetry-sealed"
    assert (sealed / ".sealed").is_file() and not (sealed / "telemetry").exists()


def test_retry_republishes_the_sealed_telemetry_outcome(host, jira, validated_run):
    """A telemetry build failure on the first attempt seals "no telemetry". The run is
    published, then the attempt fails later (here: the summary push). On retry the failure
    is gone and telemetry would build, but the retry must republish the sealed outcome: the
    immutable run directory would otherwise reject it and block recovery."""
    jira.create("RHAIRFE-7204", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7204").returncode == 0
    repo, _, _ = validated_run
    remote, initial = host["tmp"] / "results.git", host["tmp"] / "initial"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=main")
    _git(host["tmp"], "clone", str(remote), str(initial))
    (initial / "README.md").write_text("Isolated result publication.\n")
    _git(initial, "add", "README.md")
    _git(initial, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
    _git(initial, "push", "origin", "main")
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output/agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(run), "RESULTS_REPO_URL": str(remote),
           "RESULTS_PUSH_TOKEN": "isolated-local-placeholder", "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": ""}
    # First attempt: the telemetry build fails (a CI secret value that usage.json would
    # contain: its run id), and the summary push (the second push) fails.
    binary = host["tmp"] / "bin"
    binary.mkdir()
    (binary / "git").write_text('''#!/usr/bin/env bash
if [[ "${1:-}" == push && -f "$FAIL_SECOND_PUSH" ]]; then
  count=$(cat "$FAIL_SECOND_PUSH"); echo $((count + 1)) > "$FAIL_SECOND_PUSH"
  if [[ "$count" -ge 1 ]]; then echo "simulated push failure" >&2; exit 1; fi
fi
exec "$REAL_GIT" "$@"
''')
    (binary / "git").chmod(0o755)
    marker = host["tmp"] / "pushes"
    marker.write_text("0")
    failing = {**env, "REAL_GIT": shutil.which("git"), "FAIL_SECOND_PUSH": str(marker),
               "PATH": str(binary) + os.pathsep + env["PATH"], "TELEMETRY_TEST_TOKEN": "run-run-2"}
    first = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=failing,
                           capture_output=True, text=True)
    assert first.returncode != 0, first.stdout + first.stderr  # failed after the run was pushed
    published = set(_git(remote, "ls-tree", "-r", "--name-only", "main").split())
    assert "RHAISTRAT/run-run-2/.publication.json" in published
    assert not any("/telemetry/" in p for p in published)
    # Retry: everything works now, and telemetry could be built from the readable inputs.
    second = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env,
                            capture_output=True, text=True)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "immutable run already published" not in second.stdout + second.stderr
    published = set(_git(remote, "ls-tree", "-r", "--name-only", "main").split())
    assert not any("/telemetry/" in p for p in published)  # still the sealed outcome
    assert "RHAISTRAT/summary.json" in published


@pytest.mark.parametrize("concurrent", [False, True])
def test_post_script_retry_does_not_duplicate_remote_run_or_summary(host, jira, validated_run, concurrent):
    jira.create("RHAIRFE-7221", "RFE", "Need.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7221").returncode == 0
    repo, _, _ = validated_run
    remote, initial = host["tmp"] / "results.git", host["tmp"] / "initial"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=main")
    _git(host["tmp"], "clone", str(remote), str(initial))
    (initial / "README.md").write_text("Isolated result publication.\n")
    _git(initial, "add", "README.md")
    _git(initial, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
    _git(initial, "push", "origin", "main")
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    shutil.copy(repo / "output/agent-result.json", iteration / "agent-result.json")
    run = _fullsend_run_dir(host)
    env = {**host["env"], "REPO_DIR": str(repo), "FULLSEND_VALIDATED_ITERATION_DIR": str(iteration),
           "FULLSEND_RUN_DIR": str(host["tmp"] / "run"), "RESULTS_REPO_URL": str(remote),
           "RESULTS_PUSH_TOKEN": "isolated-local-placeholder", "ORG_PULSE_URL": "", "ORG_PULSE_API_TOKEN": ""}
    if concurrent:
        # Insert a real competing publication between our generation and push.
        # The two publishers have distinct workspaces and share only bare Git.
        competitor = host["tmp"] / "competitor.py"
        competitor.write_text('''
import json, os, shutil, subprocess, sys
from datetime import datetime, timedelta
from pathlib import Path
root, remote, publish = map(Path, sys.argv[1:])
env = {**os.environ, "PATH": os.environ["ORIGINAL_PATH"]}
other = publish.parent / "other-results"
def command(*args):
    subprocess.run(args, cwd=other, env=env, check=True, capture_output=True)
subprocess.run([os.environ["REAL_GIT"], "clone", str(remote), str(other)], env=env, check=True, capture_output=True)
shutil.copytree(publish / "bundle", other, dirs_exist_ok=True)
data = other / "pipeline-data.json"
value = json.loads(data.read_text())
value["timestamp"] = (datetime.fromisoformat(value["timestamp"]) + timedelta(seconds=1)).isoformat()
data.write_text(json.dumps(value))
command(sys.executable, str(root / ".fullsend/shared/publish/push-results.py"),
        "--results-dir", str(other), "--results-repo", str(remote), "--run-id", "concurrent")
command(sys.executable, str(root / "scripts/extract-pipeline-data.py"),
        "--data-dir", str(other / "RHAISTRAT"), "--output", str(other / "RHAISTRAT/summary.json"), "--no-body")
command("git", "add", "RHAISTRAT/summary.json", "RHAISTRAT/summary-production.json")
command("git", "commit", "-m", "Concurrent summaries")
command("git", "push", "origin", "HEAD")
''')
        binary = host["tmp"] / "bin"
        binary.mkdir()
        wrapper = binary / "git"
        wrapper.write_text('''#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == push && "${2:-}" == origin && "${3:-}" == HEAD && ! -f "$RACE_MARKER" ]]; then
  touch "$RACE_MARKER"
  "$TEST_PYTHON" "$COMPETITOR" "$SOURCE_ROOT" "$RACE_REMOTE" "$RACE_PUBLISH"
fi
exec "$REAL_GIT" "$@"
''')
        wrapper.chmod(0o755)
        env.update(REAL_GIT=shutil.which("git"), ORIGINAL_PATH=env["PATH"],
                   PATH=str(binary) + os.pathsep + env["PATH"], TEST_PYTHON=sys.executable,
                   COMPETITOR=str(competitor), SOURCE_ROOT=str(ROOT), RACE_REMOTE=str(remote),
                   RACE_PUBLISH=str(host["tmp"] / "run/publish"), RACE_MARKER=str(host["tmp"] / "raced"))
    first = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stdout + first.stderr
    accepted = _git(remote, "rev-parse", "main")
    sealed = (host["tmp"] / "run/publish/bundle.json").read_bytes()
    # Fullsend keeps appending spans after the post-script starts; a retry must
    # still republish the frozen, byte-identical telemetry.
    with open(run / "run-telemetry.jsonl", "a") as spans:
        spans.write('{"resourceSpans": [{"late": true}]}\n')
    second = subprocess.run(["bash", str(SHARED / "post-strategy.sh")], env=env, capture_output=True, text=True)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _git(remote, "rev-parse", "main") == accepted
    assert (host["tmp"] / "run/publish/bundle.json").read_bytes() == sealed
    results = host["tmp"] / "run/publish/results/RHAISTRAT"
    summary = json.loads((results / "summary-production.json").read_text())
    assert summary["summary"]["total_strategies"] == 2
    expected_runs = {"run-run-2", "run-concurrent"} if concurrent else {"run-run-2"}
    assert {r["run_id"] for r in summary["runs"]} == expected_runs
    assert {s["run_id"] for s in summary["summary"]["strategies"]} == {
        "run-concurrent" if concurrent else "run-run-2"}
    assert {p.name for p in results.iterdir() if p.is_dir() and not p.is_symlink()} == expected_runs
    published = set(_git(remote, "ls-tree", "-r", "--name-only", "main").split())
    assert {"RHAISTRAT/run-run-2/telemetry/usage.json",
            "RHAISTRAT/run-run-2/telemetry/raw/fullsend-metrics.json.gz",
            "RHAISTRAT/run-run-2/telemetry/raw/fullsend-telemetry.jsonl.gz"} <= published
    assert not any(p.startswith("telemetry/") for p in published)
    if concurrent:
        assert (host["tmp"] / "raced").exists()
        assert "Summary push failed" in first.stdout


def test_jira_lookup_failure_is_reported_without_a_traceback(host):
    result = _pre(host, "single", RFE_KEY="RHAIRFE-7999")  # not in the emulator
    assert result.returncode == 1
    assert "reading Jira state failed, no RFE was locked" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (host["state"] / "owned-rfe-ids.txt").exists()


@pytest.mark.parametrize("content,message", [
    ("{not json", "tmp/strat-progress.json is unreadable"),
    ("[1, 2]", "tmp/strat-progress.json is not a JSON object"),
])
def test_validator_reports_a_malformed_progress_file(validated_run, content, message):
    repo, run_path, env = validated_run
    (repo / "tmp" / "strat-progress.json").write_text(content)
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert f"FAIL: {message}" in check.stdout
    assert "Traceback" not in check.stderr


def test_expected_skip_mirrors_the_path_a_label_gate(monkeypatch):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", lambda *a, **k: {"fields": {
        "status": {"name": "New"}, "labels": ["strat-creator-3.7", "tech-reviewed"]}})
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: [
        {"key": "RHAISTRAT-1", "status": "New", "labels": ["strat-creator-rubric-pass"]}])
    settings = {"jql": {"required_labels": ["strat-creator-3.7"], "quality_labels": ["tech-reviewed"],
                        "excluded_statuses": ["Closed"]}}
    rfe = prepare_run.load_types().get("rfe-strategy")
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) == \
        "RHAISTRAT-1 already processed (label: strat-creator-rubric-pass)"
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: [
        {"key": "RHAISTRAT-1", "status": "New", "labels": ["strat-creator-auto-created"]}])
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) is None


def test_expected_skip_release_scope_is_a_label_or_any_target_version(monkeypatch):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    fields = {"status": {"name": "New"}, "labels": ["tech-reviewed"]}
    requested = []

    def fake_issue(*args, **kwargs):
        requested.append(kwargs["fields"])
        return {"fields": dict(fields)}

    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", fake_issue)
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: [])
    settings = {"jql": {"required_labels": ["strat-creator-3.7"], "target_version_field": 12345,
                        "quality_labels": ["tech-reviewed"]}}
    rfe = prepare_run.load_types().get("rfe-strategy")
    skip = "release scope: no required label or target version"
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) == skip
    assert "customfield_12345" in requested[-1]
    # Any Target Version counts, whatever its name; so does a required label.
    fields["customfield_12345"] = [{"name": "an unlisted version"}]
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) is None
    fields["customfield_12345"] = []
    fields["labels"] = ["tech-reviewed", "strat-creator-3.7"]
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) is None


def test_expected_skip_release_scope_gate_follows_the_settings_file(monkeypatch):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    fields = {"status": {"name": "New"}, "labels": ["opt-in-quality"], "issuetype": {"name": "Initiative"},
              "customfield_10855": [{"name": "an unlisted version"}], "customfield_12345": []}
    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", lambda *a, **k: {"fields": dict(fields)})
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: [])
    initiative = prepare_run.load_types().get("initiative-strategy")
    skip = "release scope: no required label or target version"

    # (a) Label-only config: a Target Version does not substitute for the opt-in label.
    label_only = {"jql": {"issue_type": "Initiative", "required_labels": ["opt-in"]}}
    assert prepare_run.expected_create_skip("RHAISTRAT-1", label_only, initiative) == skip
    fields["labels"] = ["opt-in-quality", "opt-in"]
    assert prepare_run.expected_create_skip("RHAISTRAT-1", label_only, initiative) is None
    fields["labels"] = ["opt-in-quality"]

    # (b) A same-ticket type whose settings set target_version_field is gated on that field alone.
    by_field = {"jql": {"issue_type": "Initiative", "target_version_field": 12345}}
    assert prepare_run.expected_create_skip("RHAISTRAT-1", by_field, initiative) == skip
    fields["customfield_12345"] = [{"name": "any version"}]
    assert prepare_run.expected_create_skip("RHAISTRAT-1", by_field, initiative) is None

    # (c) The static override narrows JQL discovery only: the gate still passes an unlisted version.
    override = {"jql": {"issue_type": "Initiative", "required_labels": ["opt-in"],
                        "target_versions": ["3.7 GA RHOAI RELEASE"]}}
    fields["customfield_10855"] = [{"name": "3.6 EA1 RHOAI RELEASE"}]
    assert prepare_run.expected_create_skip("RHAISTRAT-1", override, initiative) is None


PIPELINE_MADE = ["strat-creator-auto-created"]


@pytest.mark.parametrize("clones,expected", [
    # #136: a pipeline-made closed clone is invalidated, so Path B builds a replacement; no skip.
    ([("Closed", PIPELINE_MADE)], None),
    ([("Closed", ["strat-creator-clone-0123abcd"])], None),
    ([("Resolved", PIPELINE_MADE), ("Closed", PIPELINE_MADE)], None),
    # A legacy or manually created closed clone (no provenance) keeps blocking, as in batching.
    ([("Closed", [])], "RHAISTRAT-0 closed without pipeline provenance"),
    ([("Closed", PIPELINE_MADE), ("Resolved", [])], "RHAISTRAT-1 closed without pipeline provenance"),
    ([("Closed", ["unrelated"]), ("New", []), ("New", [])], "RHAISTRAT-0 closed without pipeline provenance"),
    # ...unless exactly one open clone already exists: that is the replacement.
    ([("Closed", []), ("New", [])], None),
    # A closed clone whose gate was never cleared keeps blocking replacement, as in batching.
    ([("Resolved", ["strat-creator-rubric-pass"]), ("Closed", [])],
     "RHAISTRAT-0 already processed (label: strat-creator-rubric-pass)"),
    ([("Closed", ["strat-creator-needs-attention"])],
     "RHAISTRAT-0 already processed (label: strat-creator-needs-attention)"),
    ([("Closed", []), ("Resolved", ["strat-creator-human-sign-off"])],
     "RHAISTRAT-1 already processed (label: strat-creator-human-sign-off)"),
    # A stale lock label on a closed clone blocks replacement too, as skip_labels does in batching.
    ([("Closed", ["strat-creator-processing"])],
     "RHAISTRAT-0 already processed (label: strat-creator-processing)"),
    # Exactly one open clone beside a gated closed one is the replacement batching already picked.
    ([("Closed", ["strat-creator-rubric-pass"]), ("New", [])], None),
    ([("Closed", ["strat-creator-needs-attention"]), ("New", [])], None),
    ([("Closed", ["strat-creator-processing"]), ("New", [])], None),
    ([("Resolved", ["strat-creator-human-sign-off"]), ("New", [])], None),
    # ...but a gated closed clone still blocks beside two open ones, and the open gate still applies.
    ([("Closed", ["strat-creator-rubric-pass"]), ("New", []), ("New", [])],
     "RHAISTRAT-0 already processed (label: strat-creator-rubric-pass)"),
    ([("Closed", ["strat-creator-rubric-pass"]), ("New", ["strat-creator-needs-attention"])],
     "RHAISTRAT-1 already processed (label: strat-creator-needs-attention)"),
    # Live work beside a closed clone still skips.
    ([("Closed", PIPELINE_MADE), ("In Progress", [])], "existing STRAT(s) in active/completed state"),
    ([("Review", [])], "existing STRAT(s) in active/completed state"),
    ([("Closed", PIPELINE_MADE), ("New", []), ("New", [])], "multiple open STRATs"),
])
def test_expected_skip_treats_a_closed_clone_as_invalidated(monkeypatch, clones, expected):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", lambda *a, **k: {"fields": {
        "status": {"name": "New"}, "labels": ["strat-creator-3.7", "tech-reviewed"]}})
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: [
        {"key": f"RHAISTRAT-{n}", "status": status, "labels": labels} for n, (status, labels) in enumerate(clones)])
    settings = {"jql": {"required_labels": ["strat-creator-3.7"], "quality_labels": ["tech-reviewed"],
                        "excluded_statuses": ["Closed"], "target_versions": []}}
    rfe = prepare_run.load_types().get("rfe-strategy")
    assert prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe) == expected


@pytest.mark.parametrize("clones", [
    # A Release Pending clone resolved Done beside one open replacement: batching excludes the RFE.
    [("Release Pending", "Done"), ("New", None)],
    # A lone open clone that carries a resolution.
    [("New", "Done")],
])
def test_a_contradictory_clone_stops_the_explicit_and_resume_paths(monkeypatch, clones):
    """#136: explicit single-RFE and resume runs quarantine what batch discovery quarantines."""
    sys.path.insert(0, str(SHARED))
    import prepare_run

    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", lambda *a, **k: {"fields": {
        "status": {"name": "New"}, "labels": ["strat-creator-3.7", "tech-reviewed"]}})
    found = [{"key": f"RHAISTRAT-{n}", "status": status, "labels": [],
              "contradiction": f"clone candidate RHAISTRAT-{n}: resolution set but status {status!r} is not terminal"
              if resolution and status != "Closed" else None}
             for n, (status, resolution) in enumerate(clones)]
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: found)
    settings = {"jql": {"required_labels": ["strat-creator-3.7"], "quality_labels": ["tech-reviewed"],
                        "excluded_statuses": ["Closed"], "target_versions": []}}
    rfe = prepare_run.load_types().get("rfe-strategy")
    reason = prepare_run.expected_create_skip("RHAIRFE-1", settings, rfe)
    assert reason.startswith("RHAISTRAT-") and "contradictory clone state" in reason
    step, resume_reason = prepare_run.resume_point("RHAIRFE-1", {}, rfe)
    assert step is None and "contradictory clone state" in resume_reason


def test_reprocess_refuses_a_contradictory_clone(monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    import strat_reprocess

    monkeypatch.setattr(strat_reprocess, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(strat_reprocess, "get_issue", lambda *a, **k: {"fields": {
        "labels": ["strat-creator-auto-created"], "status": {"name": "New"},
        "issuelinks": [{"type": {"name": "Cloners"}, "inwardIssue": {"key": "RHAIRFE-1"}}]}})
    monkeypatch.setattr(strat_reprocess, "find_strat_clones", lambda *a: [
        {"key": "RHAISTRAT-5", "status": "New", "labels": [], "contradiction": "resolution set"}])
    with pytest.raises(ValueError, match="resolution set"):
        strat_reprocess.inspect_strategy("RHAISTRAT-5")


def test_same_ticket_gates_read_the_initiative_itself(monkeypatch):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    initiative = prepare_run.load_types().get("initiative-strategy")
    labels, kind = ["initiative-autofix-rubric-pass"], ["Initiative"]
    monkeypatch.setattr(prepare_run, "require_env", lambda: ("s", "u", "t"))
    monkeypatch.setattr(prepare_run, "get_issue", lambda *a, **k: {"fields": {
        "status": {"name": "New"}, "labels": list(labels), "issuetype": {"name": kind[0]}}})
    monkeypatch.setattr(prepare_run, "find_strat_clones", lambda *a: pytest.fail("an Initiative has no clones"))
    settings = {"jql": {"issue_type": "Initiative", "quality_labels": ["initiative-autofix-rubric-pass"],
                        "excluded_statuses": ["Closed"]}}
    # No required labels or target versions: release scope is not checked, and nothing is cloned.
    assert prepare_run.expected_create_skip("RHAISTRAT-1", settings, initiative) is None
    # RHAISTRAT also holds RFE strategies: a Feature given as RFE_KEY is skipped, never written over.
    kind[0] = "Feature"
    assert prepare_run.expected_create_skip("RHAISTRAT-1", settings, initiative) == \
        "issue type: Feature, not Initiative"
    kind[0] = "Initiative"
    labels[:] = ["other"]
    assert prepare_run.expected_create_skip("RHAISTRAT-1", settings, initiative) == "quality: no quality label"
    labels[:] = ["initiative-autofix-rubric-pass"]
    assert prepare_run.resume_point("RHAISTRAT-1", {}, initiative) == ("create", None)
    labels.append("strat-creator-auto-refined")
    assert prepare_run.resume_point("RHAISTRAT-1", {}, initiative) == ("refine", None)
    labels.append("strat-creator-rubric-pass")
    assert prepare_run.resume_point("RHAISTRAT-1", {}, initiative) == \
        (None, "RHAISTRAT-1 already approved (rubric-pass)")


@pytest.mark.parametrize("extra,error", [
    ({"STRAT_TYPE": "nope"}, "STRAT_TYPE must be one of"),
    ({"STRAT_TYPE": "initiative-strategy", "RFE_KEY": "RHAIRFE-1"}, "must be a initiative-strategy input key"),
    ({"STRAT_TYPE": "initiative-strategy", "CONFIG_FILE": "config/x.yaml"}, "single or default-JQL batch mode only"),
])
def test_type_selection_is_checked_before_jira(monkeypatch, tmp_path, capsys, extra, error):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    (tmp_path / "target" / ".context/architecture-context").mkdir(parents=True)
    (tmp_path / "target" / ".context/architecture-context/LATEST_VERSION").write_text("rhoai-9.9\n")
    monkeypatch.setattr(prepare_run, "require_env", lambda: pytest.fail("read Jira"))
    env = {"STRAT_RUN_ID": "r", "STRAT_STATE_DIR": str(tmp_path / "state"),
           "TARGET_REPO_DIR": str(tmp_path / "target"), "RFE_KEY": "RHAISTRAT-1", **extra}
    assert prepare_run.main(["prepare_run.py", "single"], env) == 1
    assert error in capsys.readouterr().err


def test_created_strategies_need_the_host_gate_check(validated_run):
    repo, run_path, env = validated_run
    _with_expected(run_path, None)
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "the host could not compute strategy-create's expected skips" in check.stdout


def test_gate_check_failure_locks_nothing(monkeypatch, tmp_path):
    sys.path.insert(0, str(SHARED))
    import prepare_run

    (tmp_path / "target" / ".context/architecture-context").mkdir(parents=True)
    (tmp_path / "target" / ".context/architecture-context/LATEST_VERSION").write_text("rhoai-9.9\n")
    locked = []
    monkeypatch.setattr(prepare_run, "resume_point", lambda key, previous, desc: ("create", None))
    monkeypatch.setattr(prepare_run, "lock", lambda *a: locked.append(a) or [])

    def unreachable(*_):
        raise OSError("Jira unreachable")

    monkeypatch.setattr(prepare_run, "expected_create_skip", unreachable)
    env = {"STRAT_RUN_ID": "r", "STRAT_STATE_DIR": str(tmp_path / "state"),
           "TARGET_REPO_DIR": str(tmp_path / "target"), "RFE_KEY": "RHAIRFE-1"}
    assert prepare_run.main(["prepare_run.py", "single"], env) == 1
    assert locked == []


def test_handoff_works_below_a_symlinked_directory(validated_run, tmp_path):
    repo, _, _ = validated_run
    link = tmp_path / "linked-repo"
    link.symlink_to(repo)
    out = tmp_path / "handoff"
    proc = subprocess.run([sys.executable, str(SHARED / "handoff.py"), str(link), str(out),
                           str(repo / "output" / "agent-result.json")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert (out / "strat-tasks" / "RHAISTRAT-8101.md").is_file()


def test_validator_refuses_a_symlinked_directory_inside_the_repo(validated_run):
    repo, run_path, env = validated_run
    tasks = repo / "artifacts" / "strat-tasks"
    tasks.rename(repo / "artifacts" / "real-tasks")
    tasks.symlink_to("real-tasks")
    check = _validate(repo, run_path, env)
    assert check.returncode == 1
    assert "artifacts/strat-tasks/RHAISTRAT-8101.md is not a regular file in the repository" in check.stdout


def test_failed_validation_preserves_recovery_data_without_post_script(host, jira):
    jira.create("RHAIRFE-7001", "Recovery visibility", "Retain failed strategy progress.")
    assert _pre(host, "single", RFE_KEY="RHAIRFE-7001").returncode == 0
    progress = host["target"] / "tmp/strat-progress.json"
    progress.write_text('{"run_id":"run-1","refine":{"RHAISTRAT-7001":"saved"}}')
    iteration = host["tmp"] / "iteration"
    iteration.mkdir()
    result = subprocess.run(["bash", str(SHARED / "validate-output.sh")], cwd=iteration,
                            env={**host["env"], "FULLSEND_OUTPUT_SCHEMA": str(SCHEMA)},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 1 and "not found" in result.stdout
    snapshots = list((host["state"] / "recovery").glob("failed-*"))
    assert len(snapshots) == 1
    assert (snapshots[0] / "tmp/strat-progress.json").read_bytes() == progress.read_bytes()
    assert "tmp/strat-progress.json" in json.loads((snapshots[0] / "manifest.json").read_text())["files"]
