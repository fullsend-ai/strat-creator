"""Check the eval package and the handoff between independent step sandboxes."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FULLSEND = ROOT / ".fullsend"
NAME = "strat-creator-eval"
AGENT = yaml.safe_load((FULLSEND / NAME / f"{NAME}.yaml").read_text())


def test_eval_uses_staged_inputs_and_suite_models():
    prompt = (FULLSEND / AGENT["agent"]).read_text()
    assert yaml.safe_load(prompt.split("---", 2)[1])["name"] == NAME
    assert AGENT["providers"] == ["vertex-ai"]
    assert not yaml.safe_load((FULLSEND / AGENT["policy"]).read_text()).get("network_policies")
    assert not {"base", "host_files", "pre_script", "plugins", "model", "trigger"} & AGENT.keys()
    sandbox = AGENT["env"]["sandbox"]
    assert sandbox["FULLSEND_TASK"] == "${FULLSEND_TASK}"
    assert sandbox["CLAUDE_CODE_SUBAGENT_MODEL"] == "${AGENT_EVAL_SUBAGENT_MODEL}"
    assert not any(k.startswith("JIRA_") for env in AGENT["env"].values() for k in env)


def collect(task, sandbox, workspace, **env):
    return subprocess.run(
        [FULLSEND / AGENT["post_script"]],
        env={"PATH": os.environ["PATH"], "FULLSEND_TASK": task,
             "REPO_DIR": str(sandbox), "TARGET_REPO_DIR": str(workspace), **env},
        capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("suite,key", [
    ("strat-refine.yaml", "STRAT-9001"),
    ("strat-refine-initiative.yaml", "RHAISTRAT-101"),
])
def test_refine_then_review_across_sandboxes(tmp_path, suite, key):
    execution = yaml.safe_load((ROOT / "eval" / suite).read_text())["execution"]
    workspace = tmp_path / "case"
    strategy = Path("artifacts/strat-tasks") / f"{key}.md"
    review = Path("artifacts/strat-reviews") / f"{key}-review.md"
    for artifact in (strategy, review):
        (workspace / artifact.parent).mkdir(parents=True)
    (workspace / strategy).write_text("stub")

    for step in execution["steps"]:
        sandbox = shutil.copytree(workspace, tmp_path / step["id"])
        args = step["arguments"].replace("{{ input.strat_id }}", key)
        if step["skill"] == "strategy-refine":
            (sandbox / strategy).write_text("refined")
        else:
            assert (sandbox / strategy).read_text() == "refined"
            (sandbox / strategy).write_text("review must not overwrite the strategy")
            (sandbox / review).write_text("revise")
        (sandbox / "artifacts/other.md").write_text("unrelated")
        result = collect(f"/{step['skill']} {args}", sandbox, workspace)
        assert result.returncode == 0, result.stderr

    assert (workspace / strategy).read_text() == "refined"
    assert (workspace / review).read_text() == "revise"
    assert not (workspace / "artifacts/other.md").exists()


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
