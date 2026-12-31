"""Check the eval package and the handoff between independent step sandboxes."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FULLSEND = ROOT / ".fullsend"
NAME = "strat-creator-eval"
AGENT = yaml.safe_load((FULLSEND / NAME / f"{NAME}.yaml").read_text())
GOOGLE_FILES = ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GHA_CREDS_PATH", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE")


def test_eval_uses_staged_inputs_and_suite_models():
    prompt = (FULLSEND / AGENT["agent"]).read_text()
    assert yaml.safe_load(prompt.split("---", 2)[1])["name"] == NAME
    assert AGENT["providers"] == ["vertex-ai"]
    assert not yaml.safe_load((FULLSEND / AGENT["policy"]).read_text()).get("network_policies")
    assert AGENT["plugins"] == ["plugins/strat-pipeline"]
    assert not {"base", "host_files", "pre_script", "model", "trigger"} & AGENT.keys()
    sandbox = AGENT["env"]["sandbox"]
    assert sandbox["FULLSEND_TASK"] == "${FULLSEND_TASK}"
    assert sandbox["CLAUDE_CODE_SUBAGENT_MODEL"] == "${AGENT_EVAL_SUBAGENT_MODEL}"
    assert not any(k.startswith("JIRA_") for env in AGENT["env"].values() for k in env)
    assert all(AGENT["env"]["runner"][key] == "" for key in GOOGLE_FILES)


def test_staging_does_not_inherit_judge_credentials(tmp_path):
    hooks = yaml.safe_load((ROOT / "eval/strat-refine.yaml").read_text())["hooks"]
    scripts = tmp_path / "eval/scripts"
    scripts.mkdir(parents=True)
    credentials = (*GOOGLE_FILES, "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL")
    env = dict.fromkeys(credentials, "sentinel")
    env.update(PATH=os.environ["PATH"], AGENT_EVAL_PROJECT_ROOT=str(tmp_path))
    for phase, name in [("before_all", "stage-assets.sh"), ("before_each", "stage-case.sh")]:
        (scripts / name).write_text("echo staged\nenv\n")
        result = subprocess.check_output(["bash", "-c", hooks[phase][0]["command"]], env=env, cwd=tmp_path, text=True)
        assert result.startswith("staged\n")
        assert "sentinel" not in result


def collect(task, sandbox, workspace, **env):
    return subprocess.run(
        [FULLSEND / AGENT["post_script"]],
        env={"PATH": os.environ["PATH"], "FULLSEND_TASK": task,
             "REPO_DIR": str(sandbox), "TARGET_REPO_DIR": str(workspace), **env},
        capture_output=True, text=True, check=False,
    )


def stage_case(tmp_path, execution, key, source):
    project = tmp_path / "project"
    shutil.copytree(ROOT / ".claude/skills", project / ".claude/skills", symlinks=True)
    assets = project / "eval/.assets"
    (assets / "assess-strat").mkdir(parents=True)
    docs = assets / "architecture-context/architecture/rhoai-3.1"
    docs.mkdir(parents=True)
    (docs / "platform.md").write_text("Staged docs")
    workspace = tmp_path / "case"
    workspace.mkdir()
    (workspace / "input.yaml").write_text(f"strat_id: {key}\nrfe_key: {source}\n")
    (workspace / "stub.md").write_text("stub")
    (workspace / "rfe-original.md").write_text("Source description")
    subprocess.run(["bash", ROOT / "eval/scripts/stage-case.sh"], check=True, cwd=workspace,
                   env={"PATH": os.environ["PATH"], "CASE_WORKSPACE": str(workspace),
                        "AGENT_EVAL_PROJECT_ROOT": str(project)})
    # Fullsend materializes the harness's default scripts/ and suite links before upload.
    for name in ["scripts", *execution.get("symlinks", [])]:
        shutil.copytree(ROOT / name, workspace / name)
    project.rename(tmp_path / "offline")
    return workspace


def run_hooks(sandbox, event, **fields):
    plugin = FULLSEND / AGENT["plugins"][0]
    hooks = json.loads((plugin / "hooks/hooks.json").read_text())["hooks"][event]
    payload = {"cwd": str(sandbox), "session_id": "eval", "hook_event_name": event, **fields}
    for group in hooks:
        if re.search(group["matcher"], fields.get("tool_name") or fields["agent_type"]):
            for hook in group["hooks"]:
                command = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)) for arg in shlex.split(hook["command"])]
                result = subprocess.run(command, cwd=sandbox, input=json.dumps(payload),
                                        text=True, capture_output=True, check=True)
                assert json.loads(result.stdout or "{}").get("decision") != "block", result.stdout


def compose_review(sandbox, key, task, workspace):
    # Only the model outputs are fixtures. Use the skill's actual scoring,
    # hook delivery, composition and verification commands.
    scripts = sandbox / ".claude/skills/strategy-review/scripts"
    scores = sandbox / "tmp/strat-assess/review"
    scores.mkdir(parents=True)
    scorer = scores / f"{key}.result.md"
    roles = ("feasibility", "testability", "scope", "architecture")
    scorer.write_text("## Scores\n| Criterion | Score |\n| --- | --- |\n" +
                      "".join(f"| {role.title()} | 1/2 |\n" for role in roles))
    subprocess.run([sys.executable, scripts / "assess-strat/parse_results.py", scores], cwd=sandbox, check=True)
    subprocess.run([sys.executable, scripts / "apply_scores.py", scores / "scores.csv",
                    "--review-dir", "artifacts/strat-reviews"], cwd=sandbox, check=True)
    draft = collect(task, sandbox, workspace)
    assert draft.returncode != 0 and "provenance" in draft.stderr
    assert not (workspace / f"artifacts/strat-reviews/{key}-review.md").exists()

    composer = [sys.executable, scripts / "review_composition.py"]
    receipt = subprocess.check_output([*composer, "begin", key, "--scorer-result", scorer], cwd=sandbox, text=True)
    run_hooks(sandbox, "PostToolUse", tool_name="Bash", tool_response={"stdout": receipt})
    for role in roles:
        skill = f"strategy-{role}-review"
        run_hooks(sandbox, "PostToolUse", tool_name="Skill", tool_use_id=f"call-{role}",
                  tool_input={"skill": skill, "args": key},
                  tool_response={"success": True, "status": "forked", "commandName": skill, "agentId": role})
        transcript = scores / f"{role}.jsonl"
        prompt = f"REVIEW_SCOPE_TARGET: {key}\nREVIEW_SCOPE_ROLE: {role}"
        transcript.write_text(json.dumps({"type": "user", "message": {"content": prompt}}))
        report = f"### {key}: Strategy\n**{role.title()} assessment**: finding\n**Recommendation**: revise"
        run_hooks(sandbox, "SubagentStop", agent_type="strat-reviewer", agent_id=role,
                  agent_transcript_path=str(transcript), last_assistant_message=report)
    for action in ("compose", "verify"):
        subprocess.run([*composer, action, key], cwd=sandbox, check=True)


@pytest.mark.parametrize("suite,key,source", [
    ("strat-refine.yaml", "STRAT-9001", "RHAIRFE-9001"),
    ("strat-refine-initiative.yaml", "RHAISTRAT-101", "RHAISTRAT-101"),
])
def test_refine_then_review_across_sandboxes(tmp_path, suite, key, source):
    execution = yaml.safe_load((ROOT / "eval" / suite).read_text())["execution"]
    workspace = stage_case(tmp_path, execution, key, source)
    strategy = Path("artifacts/strat-tasks") / f"{key}.md"
    review = Path("artifacts/strat-reviews") / f"{key}-review.md"
    metadata = f"type: initiative-strategy\nsource_initiative: {source}" if key == source else f"source_rfe: {source}"
    refined = f"---\nstrat_id: {key}\n{metadata}\n---\n## Strategy\nRefined strategy.\n"

    for step in execution["steps"]:
        sandbox = shutil.copytree(workspace, tmp_path / step["id"], symlinks=True)
        args = step["arguments"].replace("{{ input.strat_id }}", key)
        task = f"/{step['skill']} {args}"
        helper = sandbox / ".claude/skills" / step["skill"] / "scripts/fetch-architecture-context.sh"
        argv = shlex.split(args)
        subprocess.run(["bash", helper, argv[argv.index("--architecture-context") + 1]], cwd=sandbox, check=True)
        context = sandbox / ".context/architecture-context"
        assert (context / "LATEST_VERSION").read_text().strip() == "rhoai-3.1"
        assert (context / "architecture/rhoai-3.1/platform.md").read_text() == "Staged docs"
        if step["skill"] == "strategy-refine":
            assert (sandbox / strategy).read_text() == "stub"
            (sandbox / strategy).write_text(refined)
        else:
            assert (sandbox / strategy).read_text() == refined
            compose_review(sandbox, key, task, workspace)
            (sandbox / strategy).write_text("review must not overwrite the strategy")
        (sandbox / "artifacts/other.md").write_text("unrelated")
        result = collect(task, sandbox, workspace)
        assert result.returncode == 0, result.stderr

    assert (workspace / strategy).read_text() == refined
    final = (workspace / review).read_bytes()
    assert final == (sandbox / review).read_bytes()
    assert list((workspace / review.parent).iterdir()) == [workspace / review]
    assert not (workspace / "artifacts/other.md").exists()

    (sandbox / review).write_bytes(final + b"changed")
    assert collect(task, sandbox, workspace).returncode != 0
    (sandbox / review).write_bytes(final)
    provenance = (sandbox / review).with_name(f"{key}-review-provenance.json")
    provenance.rename(tmp_path / "outside.json")
    provenance.symlink_to(tmp_path / "outside.json")
    assert collect(task, sandbox, workspace).returncode != 0
    assert (workspace / review).read_bytes() == final


@pytest.mark.parametrize("problem", [
    "unchanged", "missing", "empty", "symlink", "parent-link", "live", "other", "failed", "bad-id",
])
def test_failed_refine_preserves_the_case(tmp_path, problem):
    workspace = tmp_path / "case"
    strategy = Path("artifacts/strat-tasks/STRAT-1.md")
    (workspace / strategy.parent).mkdir(parents=True)
    (workspace / strategy).write_text("stub")
    sandbox = shutil.copytree(workspace, tmp_path / "sandbox")
    src = sandbox / strategy
    task = "/strategy-refine STRAT-1 --dry-run"
    if problem != "unchanged":
        src.write_text("refined")
    if problem == "missing":
        src.unlink()
    elif problem == "empty":
        src.write_text("")
    elif problem == "symlink":
        src.rename(tmp_path / "outside")
        src.symlink_to(tmp_path / "outside")
    elif problem == "parent-link":
        src.parent.rename(tmp_path / "outside")
        src.parent.symlink_to(tmp_path / "outside")
    elif problem == "live":
        task = "/strategy-refine STRAT-1"
    elif problem == "other":
        task = "/strategy-create STRAT-1 --dry-run"
    elif problem == "bad-id":
        task = "/strategy-refine ../STRAT-1 --dry-run"

    env = {"FULLSEND_AGENT_EXIT_CODE": "1"} if problem == "failed" else {}
    assert collect(task, sandbox, workspace, **env).returncode != 0
    assert (workspace / strategy).read_text() == "stub"
