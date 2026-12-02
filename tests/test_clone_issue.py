"""Integration tests for clone_issue.py against jira-emulator."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import clone_issue  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402
from jira_utils import find_processed_rfe_ids  # noqa: E402
from strat_side_effects import digest  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "clone_issue.py")


def _env(jira):
    return {
        **os.environ,
        "JIRA_SERVER": jira.url,
        "JIRA_USER": "admin",
        "JIRA_TOKEN": "admin",
    }


def _run(jira, args, env_override=None, cwd=None):
    env = env_override if env_override is not None else _env(jira)
    return subprocess.run(
        [sys.executable, SCRIPT] + args,
        capture_output=True, text=True, env=env, cwd=cwd,
    )


class TestCloneIssue:

    def test_clones_issue_with_summary_priority_and_link(self, jira):
        jira.create("RHAIRFE-1000", "GPU sharing for notebooks",
                     "Enable time-sliced GPU sharing.")

        result = _run(jira, ["RHAIRFE-1000", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        assert new_key.startswith("RHAISTRAT-"), f"unexpected key: {new_key}"

        clone = jira.get(new_key)
        assert clone["fields"]["summary"] == "[DRAFT] GPU sharing for notebooks"

        source = jira.get("RHAIRFE-1000")
        source_priority = source["fields"].get("priority")
        clone_priority = clone["fields"].get("priority")
        if isinstance(source_priority, dict) and isinstance(clone_priority, dict):
            assert clone_priority["name"] == source_priority["name"]

        links = clone["fields"].get("issuelinks", [])
        cloner_links = [
            lk for lk in links
            if lk.get("type", {}).get("name") == "Cloners"
        ]
        assert len(cloner_links) >= 1
        linked_keys = []
        for lk in cloner_links:
            for direction in ("inwardIssue", "outwardIssue"):
                issue = lk.get(direction)
                if issue:
                    linked_keys.append(issue["key"])
        assert "RHAIRFE-1000" in linked_keys

    def test_labels_are_copied_to_clone(self, jira):
        jira.create("RHAIRFE-1001", "Model serving autoscaler",
                     "Autoscale model serving pods.",
                     labels=["strat-creator-3.5", "tech-reviewed"])

        result = _run(jira, ["RHAIRFE-1001", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        clone_labels = clone["fields"].get("labels", [])
        assert "strat-creator-3.5" in clone_labels
        assert "tech-reviewed" in clone_labels

    def test_rfe_creator_and_processing_labels_are_not_copied(self, jira):
        jira.create("RHAIRFE-1010", "Flagged RFE", "Description.",
                     labels=["rfe-creator-needs-attention",
                             "rfe-creator-autofix-rubric-pass",
                             "strat-creator-processing", "foo"])

        result = _run(jira, ["RHAIRFE-1010", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        clone = jira.get(result.stdout.strip())
        clone_labels = [label for label in clone["fields"].get("labels", [])
                        if not label.startswith("strat-creator-clone-")]
        assert clone_labels == ["foo"]

    def test_components_and_affects_versions_are_copied(self, jira):
        jira.create("RHAIRFE-1002", "Pipeline orchestration",
                     "Orchestrate ML pipelines.",
                     components=["Dashboard", "Model Registry"],
                     fix_versions=["2.12", "2.13"],
                     affects_versions=["2.10"])

        result = _run(jira, ["RHAIRFE-1002", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        clone_fields = clone["fields"]

        comp_names = sorted(c["name"] for c in clone_fields.get("components", []))
        assert comp_names == ["Dashboard", "Model Registry"]

        assert clone_fields.get("fixVersions", []) == []

        aff_names = [v["name"] for v in clone_fields.get("versions", [])]
        assert aff_names == ["2.10"]

    def test_target_version_is_copied_to_clone(self, jira):
        # Seed versions into RHAISTRAT so they can be resolved.
        jira.create("RHAISTRAT-599", "Version seed",
                     "Seeds versions into RHAISTRAT.",
                     issue_type="Feature",
                     fix_versions=["3.6 EA1 RHOAI RELEASE",
                                   "3.6 GA RHOAI RELEASE"])

        jira.create("RHAIRFE-1003", "Model registry GA",
                     "Promote model registry to GA.",
                     target_versions=["3.6 EA1 RHOAI RELEASE",
                                      "3.6 GA RHOAI RELEASE"])

        result = _run(jira, ["RHAIRFE-1003", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        target = clone["fields"].get("customfield_10855") or []
        # Versions are resolved by id against RHAISTRAT; verify both present.
        project = jira.request("GET", "/rest/api/3/project/RHAISTRAT")
        tp_ids = {v["name"]: v["id"] for v in project["versions"]}
        clone_ids = sorted(v["id"] for v in target)
        expected_ids = sorted([tp_ids["3.6 EA1 RHOAI RELEASE"],
                               tp_ids["3.6 GA RHOAI RELEASE"]])
        assert clone_ids == expected_ids

    def test_target_version_resolves_by_name_in_target_project(self, jira):
        # Seed "3.6 GA RHOAI RELEASE" into RHAISTRAT as a project version.
        jira.create("RHAISTRAT-600", "Version seed",
                     "Exists only to seed a version into RHAISTRAT.",
                     issue_type="Feature",
                     fix_versions=["3.6 GA RHOAI RELEASE"])

        # Fetch the target-project version id so we can assert against it.
        project = jira.request("GET",
                               "/rest/api/3/project/RHAISTRAT")
        tp_ids = {v["name"]: v["id"] for v in project["versions"]}
        expected_id = tp_ids["3.6 GA RHOAI RELEASE"]

        # Source RFE has two target versions; only one exists in RHAISTRAT.
        jira.create("RHAIRFE-1004", "Serving GA",
                     "Promote serving to GA.",
                     target_versions=[
                         {"id": "107606", "name": "3.6 GA RHAII RELEASE"},
                         {"id": "107607", "name": "3.6 GA RHOAI RELEASE"}])

        result = _run(jira, ["RHAIRFE-1004", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        target = clone["fields"].get("customfield_10855") or []
        assert len(target) == 1
        assert target[0]["id"] == expected_id
        assert "3.6 GA RHAII RELEASE" not in [v.get("name", "") for v in target]
        assert "omitting" in result.stderr.lower()

    def test_target_version_all_unmatched_omits_field(self, jira):
        # No versions seeded into RHAISTRAT for this test — both should be
        # omitted, and customfield_10855 should not be set.
        jira.create("RHAIRFE-1006", "No matching versions",
                     "Neither source version exists in RHAISTRAT.",
                     target_versions=[
                         {"id": "999998", "name": "NONEXISTENT-A"},
                         {"id": "999999", "name": "NONEXISTENT-B"}])

        result = _run(jira, ["RHAIRFE-1006", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        target = clone["fields"].get("customfield_10855") or []
        assert target == []

    def test_target_version_without_name_is_omitted(self, jira):
        jira.create("RHAIRFE-1007", "Nameless version test",
                     "Version object with only id, no name.",
                     target_versions=[
                         {"id": "999999"}])

        result = _run(jira, ["RHAIRFE-1007", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        target = clone["fields"].get("customfield_10855") or []
        assert target == []

    def test_clone_inherits_parent_outcome_from_rfe(self, jira):
        jira.create("RHAISTRAT-500", "AI Hub Delivery",
                     "Top-level Outcome.", issue_type="Outcome")
        jira.create("RHAIRFE-1003", "Agent catalog search",
                     "Search for agents in the catalog.",
                     parent_key="RHAISTRAT-500")

        result = _run(jira, ["RHAIRFE-1003", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        assert clone["fields"]["parent"]["key"] == "RHAISTRAT-500"
        assert "Setting parent Outcome: RHAISTRAT-500" in result.stderr

    def test_clone_skips_closed_parent_outcome(self, jira):
        jira.create("RHAISTRAT-501", "Old Outcome",
                     "Deprecated.", issue_type="Outcome", status="Closed")
        jira.create("RHAIRFE-1004", "Legacy feature",
                     "Should not inherit closed parent.",
                     parent_key="RHAISTRAT-501")

        result = _run(jira, ["RHAIRFE-1004", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        assert clone["fields"].get("parent") is None
        assert "Closed" in result.stderr

    def test_clone_no_parent_on_rfe(self, jira):
        jira.create("RHAIRFE-1005", "Standalone feature",
                     "No parent Outcome on the RFE.")

        result = _run(jira, ["RHAIRFE-1005", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        assert clone["fields"].get("parent") is None
        assert "No parent Outcome found" in result.stderr

    def test_does_not_double_draft_prefix(self, jira):
        jira.create("RHAIRFE-1008", "[DRAFT] Already prefixed feature",
                     "Source RFE already has [DRAFT] in summary.")

        result = _run(jira, ["RHAIRFE-1008", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"

        new_key = result.stdout.strip()
        clone = jira.get(new_key)
        assert clone["fields"]["summary"] == "[DRAFT] Already prefixed feature"

    def test_refuses_an_initiative_which_runs_on_its_own_ticket(self, jira):
        jira.create("RHAISTRAT-900", "Initiative for GPU sharing",
                     "Initiative body.", issue_type="Initiative")

        result = _run(jira, ["RHAISTRAT-900", "--target-project", "RHAISTRAT"])
        assert result.returncode == 1
        assert "refusing to clone" in result.stderr
        assert [issue["key"] for issue in jira.search("project = RHAISTRAT")] == ["RHAISTRAT-900"]  # no clone

    def test_missing_env_vars_exits_with_code_2(self, jira):
        env = {k: v for k, v in os.environ.items()
               if k not in ("JIRA_SERVER", "JIRA_USER", "JIRA_TOKEN")}

        result = _run(jira, ["RHAIRFE-1000", "--target-project", "RHAISTRAT"],
                       env_override=env)
        assert result.returncode == 2


class TestCloneLabels:

    def test_strips_rfe_creator_processing_and_owner_labels(self):
        labels = ["rfe-creator-needs-attention", "rfe-creator-autofix-rubric-pass",
                  "strat-creator-processing", "strat-creator-owner-abc", "foo",
                  "strat-creator-3.5"]
        assert clone_issue.clone_labels(labels) == ["foo", "strat-creator-3.5"]


SETTINGS = os.path.join(os.path.dirname(__file__), "..", "config", "pipeline-settings.yaml")


def _marker(jira, rfe_key):
    """The clone marker create_clone() puts on every RHAISTRAT clone of rfe_key."""
    return "strat-creator-clone-" + digest({"server": jira.url.rstrip("/"), "source": rfe_key,
                                            "project": "RHAISTRAT"})[:32]


def _link(jira, strat_key, rfe_key):
    jira.request("POST", "/rest/api/3/issueLink", {
        "type": {"name": "Cloners"},
        "inwardIssue": {"key": strat_key},
        "outwardIssue": {"key": rfe_key},
    })


def _cloners(jira, key):
    """Keys joined to key by Cloners links, one entry per link."""
    return sorted(link[side]["key"] for link in jira.get(key)["fields"].get("issuelinks", [])
                  if link.get("type", {}).get("name") == "Cloners"
                  for side in ("inwardIssue", "outwardIssue") if side in link)


def _strats(jira):
    return sorted(issue["key"] for issue in jira.search("project = RHAISTRAT"))


def _close_obsolete(jira, key):
    """A person closes the STRAT through the workflow with resolution Obsolete."""
    transitions = jira.request("GET", f"/rest/api/3/issue/{key}/transitions")["transitions"]
    closing = next(t for t in transitions if t["to"]["name"] == "Closed")
    jira.request("POST", f"/rest/api/3/issue/{key}/transitions",
                 {"transition": {"id": closing["id"]}, "fields": {"resolution": {"name": "Obsolete"}}})
    fields = jira.get(key)["fields"]
    assert (fields["status"]["name"], fields["resolution"]["name"]) == ("Closed", "Obsolete")


def _delink(jira, strat_key, rfe_key):
    """A person removes the STRAT's Cloners link from the RFE."""
    for link in jira.get(rfe_key)["fields"].get("issuelinks", []):
        if link.get("type", {}).get("name") == "Cloners" and strat_key in (
                link.get("inwardIssue", {}).get("key"), link.get("outwardIssue", {}).get("key")):
            jira.request("DELETE", f"/rest/api/3/issueLink/{link['id']}")
    assert strat_key not in _cloners(jira, rfe_key)


def _processed(jira):
    """find_processed_rfe_ids() with the pipeline's own skip labels and statuses."""
    with open(SETTINGS) as stream:
        settings = yaml.safe_load(stream)
    return find_processed_rfe_ids(jira.url, "admin", "admin", settings["skip_labels"],
                                  excluded_strat_statuses=settings["excluded_strat_statuses"])


class TestHumanInvalidatedClone:
    """#133: a resolved clone is a human invalidation, not a crash-lost write."""

    def test_closed_obsolete_delinked_clone_gets_a_replacement(self, jira):
        # The RHAIRFE-3983 / RHAISTRAT-3937 sequence: clone, close Obsolete, delink, re-create.
        jira.create("RHAIRFE-7000", "Edited RFE", "Re-approved after its STRAT was rejected.")
        first = _run(jira, ["RHAIRFE-7000", "--target-project", "RHAISTRAT"])
        assert first.returncode == 0, f"stderr: {first.stderr}"
        old = first.stdout.strip()
        _close_obsolete(jira, old)
        _delink(jira, old, "RHAIRFE-7000")

        result = _run(jira, ["RHAIRFE-7000", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        new = result.stdout.strip()

        assert new != old
        assert _cloners(jira, "RHAIRFE-7000") == [new]  # the PM's delink stands
        assert _cloners(jira, old) == []
        assert jira.get(old)["fields"]["resolution"]["name"] == "Obsolete"
        new_fields = jira.get(new)["fields"]
        assert new_fields["resolution"] is None
        assert _marker(jira, "RHAIRFE-7000") in new_fields["labels"]
        assert "RHAIRFE-7000" not in _processed(jira)  # no batching deadlock

    def test_retry_after_replacement_resolves_uniquely_to_it(self, jira, tmp_path):
        # Old (closed) and new both carry the deterministic marker. Each run has its own
        # side-effect ledger; the replacement run's retries reuse its pending/verified intent.
        jira.create("RHAIRFE-7010", "Edited RFE", "Description.")
        env = {**_env(jira), "STRAT_EFFECTS_DIR": str(tmp_path / "effects-1"), "STRAT_RUN_ID": "run-7010-1"}
        old = _run(jira, ["RHAIRFE-7010", "--target-project", "RHAISTRAT"], env, cwd=tmp_path).stdout.strip()
        _close_obsolete(jira, old)
        _delink(jira, old, "RHAIRFE-7010")
        env.update(STRAT_EFFECTS_DIR=str(tmp_path / "effects-2"), STRAT_RUN_ID="run-7010-2")
        replaced = _run(jira, ["RHAIRFE-7010", "--target-project", "RHAISTRAT"], env, cwd=tmp_path)
        assert replaced.returncode == 0, f"stderr: {replaced.stderr}"
        new = replaced.stdout.strip()
        assert new != old

        for _ in range(2):
            retry = _run(jira, ["RHAIRFE-7010", "--target-project", "RHAISTRAT"], env, cwd=tmp_path)
            assert retry.returncode == 0, f"stderr: {retry.stderr}"
            assert retry.stdout.strip() == new

        assert _strats(jira) == sorted([old, new])  # no third clone, no ambiguity error
        assert _cloners(jira, "RHAIRFE-7010") == [new]  # linked once, old not relinked

    def test_invalidation_inside_the_creating_run_stops_for_reconciliation(self, jira, tmp_path):
        # The run that created the clone has a verified intent for it. A person closing it
        # mid-run must neither resurrect (relink) the old key nor silently clone again.
        jira.create("RHAIRFE-7015", "RFE", "Description.")
        env = {**_env(jira), "STRAT_EFFECTS_DIR": str(tmp_path / "effects"), "STRAT_RUN_ID": "run-7015"}
        old = _run(jira, ["RHAIRFE-7015", "--target-project", "RHAISTRAT"], env, cwd=tmp_path).stdout.strip()
        _close_obsolete(jira, old)
        _delink(jira, old, "RHAIRFE-7015")

        result = _run(jira, ["RHAIRFE-7015", "--target-project", "RHAISTRAT"], env, cwd=tmp_path)
        assert result.returncode != 0
        # #136: the write is visible; the message names the clone a person closed.
        assert (f"clone RHAIRFE-7015: previously verified clone {old} was closed by a human "
                "(status 'Closed', resolution 'Obsolete'); reconcile before repeating") in result.stderr
        assert "previous write is not visible" not in result.stderr
        assert _strats(jira) == [old]
        assert _cloners(jira, "RHAIRFE-7015") == []

    def test_replacement_whose_link_was_lost_is_adopted(self, jira):
        # The replacement was created, then the process died before linking it.
        marker = _marker(jira, "RHAIRFE-7020")
        jira.create("RHAIRFE-7020", "Edited RFE", "Description.")
        jira.create("RHAISTRAT-7020", "[DRAFT] Rejected", "Old.", issue_type="Feature",
                    labels=[marker], status="Closed", resolution="Obsolete")
        jira.create("RHAISTRAT-7021", "[DRAFT] Replacement", "New.", issue_type="Feature",
                    labels=[marker], status="New")

        result = _run(jira, ["RHAIRFE-7020", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert result.stdout.strip() == "RHAISTRAT-7021"
        assert _strats(jira) == ["RHAISTRAT-7020", "RHAISTRAT-7021"]
        assert _cloners(jira, "RHAIRFE-7020") == ["RHAISTRAT-7021"]

    def test_unresolved_marked_clone_is_adopted_not_duplicated(self, jira):
        # Genuine crash recovery: created (status New, no resolution) but never linked.
        jira.create("RHAIRFE-7030", "RFE", "Description.")
        jira.create("RHAISTRAT-7030", "[DRAFT] RFE", "Half-finished clone.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7030")], status="New")

        result = _run(jira, ["RHAIRFE-7030", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert result.stdout.strip() == "RHAISTRAT-7030"
        assert _strats(jira) == ["RHAISTRAT-7030"]
        assert _cloners(jira, "RHAIRFE-7030") == ["RHAISTRAT-7030"]

    def test_unresolved_active_clone_is_not_treated_as_invalidated(self, jira):
        # An excluded (active) status without a resolution is work in progress, not a rejection.
        jira.create("RHAIRFE-7040", "RFE", "Description.")
        jira.create("RHAISTRAT-7040", "[DRAFT] RFE", "In progress.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7040")], status="In Progress")

        result = _run(jira, ["RHAIRFE-7040", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert result.stdout.strip() == "RHAISTRAT-7040"
        assert _strats(jira) == ["RHAISTRAT-7040"]

    def test_linked_closed_clone_and_replacement_agree_with_find_processed(self, jira):
        # A closed clone that is still linked (#136): batching keeps the RFE so a replacement
        # is created; clone recovery resolves to that same replacement.
        marker = _marker(jira, "RHAIRFE-7050")
        jira.create("RHAIRFE-7050", "RFE", "Description.")
        jira.create("RHAISTRAT-7050", "[DRAFT] Rejected", "Old.", issue_type="Feature",
                    labels=[marker], status="Closed", resolution="Obsolete")
        _link(jira, "RHAISTRAT-7050", "RHAIRFE-7050")
        assert "RHAIRFE-7050" not in _processed(jira)

        result = _run(jira, ["RHAIRFE-7050", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        new = result.stdout.strip()
        assert new != "RHAISTRAT-7050"
        assert _cloners(jira, "RHAIRFE-7050") == sorted(["RHAISTRAT-7050", new])
        assert "RHAIRFE-7050" not in _processed(jira)

        retry = _run(jira, ["RHAIRFE-7050", "--target-project", "RHAISTRAT"])
        assert retry.returncode == 0, f"stderr: {retry.stderr}"
        assert retry.stdout.strip() == new
        assert _strats(jira) == sorted(["RHAISTRAT-7050", new])

    def test_closed_without_delink_gets_a_replacement(self, jira):
        # #136: the PM closes the STRAT as Obsolete and leaves the Cloners link in place.
        jira.create("RHAIRFE-7055", "Edited RFE", "Re-approved after its STRAT was rejected.")
        first = _run(jira, ["RHAIRFE-7055", "--target-project", "RHAISTRAT"])
        assert first.returncode == 0, f"stderr: {first.stderr}"
        old = first.stdout.strip()
        assert "RHAIRFE-7055" not in _processed(jira)  # open, unlabeled: still to process
        _close_obsolete(jira, old)
        assert "RHAIRFE-7055" not in _processed(jira)  # no batching deadlock

        result = _run(jira, ["RHAIRFE-7055", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        new = result.stdout.strip()
        assert new != old
        assert _cloners(jira, "RHAIRFE-7055") == sorted([old, new])  # old kept, not relinked twice
        assert jira.get(old)["fields"]["resolution"]["name"] == "Obsolete"

        # Once the pipeline labels the replacement, the RFE is processed again.
        jira.request("PUT", f"/rest/api/3/issue/{new}",
                     {"update": {"labels": [{"add": "strat-creator-rubric-pass"}]}})
        assert "RHAIRFE-7055" in _processed(jira)

    def test_multiple_unresolved_candidates_still_require_reconciliation(self, jira):
        # Discarding resolved candidates must not hide genuine ambiguity.
        marker = _marker(jira, "RHAIRFE-7060")
        jira.create("RHAIRFE-7060", "RFE", "Description.")
        jira.create("RHAISTRAT-7060", "[DRAFT] Rejected", "Old.", issue_type="Feature",
                    labels=[marker], status="Closed", resolution="Obsolete")
        for key in ("RHAISTRAT-7061", "RHAISTRAT-7062"):
            jira.create(key, "[DRAFT] Open", "Open.", issue_type="Feature", labels=[marker], status="New")

        result = _run(jira, ["RHAIRFE-7060", "--target-project", "RHAISTRAT"])
        assert result.returncode != 0
        assert "multiple clone candidates" in result.stderr
        assert _strats(jira) == ["RHAISTRAT-7060", "RHAISTRAT-7061", "RHAISTRAT-7062"]
        assert _cloners(jira, "RHAIRFE-7060") == []

    def test_stale_search_snapshot_does_not_resurrect_a_closed_clone(self, jira, monkeypatch):
        # The search index can lag a close: it still reports the old clone as unresolved,
        # but the live GET shows Obsolete. Resolution must come from the GET, not the search.
        import jira_utils
        jira.create("RHAIRFE-7070", "RFE", "Description.")
        jira.create("RHAISTRAT-7070", "[DRAFT] Rejected", "Old.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7070")], status="Closed", resolution="Obsolete")
        real_search = jira_utils.search_issues
        monkeypatch.setattr(jira_utils, "search_issues",
                            lambda *args, **kwargs: [{"key": issue["key"], "fields": {"resolution": None}}
                                                     for issue in real_search(*args, **kwargs)])

        found = jira_utils.create_clone(
            jira.url, "admin", "admin", "RHAIRFE-7070", project="RHAISTRAT", issue_type="Feature",
            summary="[DRAFT] RFE", description_adf={"type": "doc", "version": 1, "content": []},
            priority="Major", labels=[])

        assert found != "RHAISTRAT-7070"
        assert _strats(jira) == sorted(["RHAISTRAT-7070", found])

    @pytest.mark.parametrize("status", ["Closed", "Resolved"])
    def test_closed_status_without_resolution_is_invalidated(self, jira, status):
        # Closed/Resolved with no resolution (a workflow that does not require one), delinked.
        marker = _marker(jira, "RHAIRFE-7080")
        jira.create("RHAIRFE-7080", "Edited RFE", "Description.")
        jira.create("RHAISTRAT-7080", "[DRAFT] Rejected", "Old.", issue_type="Feature",
                    labels=[marker], status=status)
        assert jira.get("RHAISTRAT-7080")["fields"]["resolution"] is None

        result = _run(jira, ["RHAIRFE-7080", "--target-project", "RHAISTRAT"])
        assert result.returncode == 0, f"stderr: {result.stderr}"
        new = result.stdout.strip()
        assert new != "RHAISTRAT-7080"
        assert _cloners(jira, "RHAIRFE-7080") == [new]  # the closed clone is not relinked
        assert _cloners(jira, "RHAISTRAT-7080") == []

    def test_reopened_clone_that_kept_its_resolution_stops_for_reconciliation(self, jira):
        # Resolution set on a non-terminal status contradicts itself: neither adopt nor drop it.
        jira.create("RHAIRFE-7090", "RFE", "Description.")
        jira.create("RHAISTRAT-7090", "[DRAFT] Reopened", "Reopened.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7090")], status="New", resolution="Obsolete")
        fields = jira.get("RHAISTRAT-7090")["fields"]
        assert (fields["status"]["name"], fields["resolution"]["name"]) == ("New", "Obsolete")

        result = _run(jira, ["RHAIRFE-7090", "--target-project", "RHAISTRAT"])
        assert result.returncode != 0
        assert "RHAISTRAT-7090" in result.stderr and "reconcile" in result.stderr
        assert _strats(jira) == ["RHAISTRAT-7090"]  # no replacement
        assert _cloners(jira, "RHAIRFE-7090") == []  # no relink

    def test_get_without_resolution_key_fails_closed(self, jira, monkeypatch):
        import jira_utils
        import strat_side_effects
        jira.create("RHAIRFE-7095", "RFE", "Description.")
        jira.create("RHAISTRAT-7095", "[DRAFT] RFE", "Half-finished clone.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7095")], status="New")
        real_get = jira_utils.get_issue

        def get_without_resolution(server, user, token, key, fields=None):
            data = real_get(server, user, token, key, fields=fields)
            if key == "RHAISTRAT-7095":
                data["fields"].pop("resolution", None)
            return data
        monkeypatch.setattr(jira_utils, "get_issue", get_without_resolution)

        with pytest.raises(strat_side_effects.UncertainWrite, match="lacks resolution"):
            jira_utils.create_clone(
                jira.url, "admin", "admin", "RHAIRFE-7095", project="RHAISTRAT", issue_type="Feature",
                summary="[DRAFT] RFE", description_adf={"type": "doc", "version": 1, "content": []},
                priority="Major", labels=[])
        assert _strats(jira) == ["RHAISTRAT-7095"]

    def test_search_only_candidate_deleted_since_indexing_is_not_a_candidate(self, jira, monkeypatch):
        import jira_utils
        jira.create("RHAIRFE-7096", "RFE", "Description.")
        real_search = jira_utils.search_issues
        monkeypatch.setattr(jira_utils, "search_issues",
                            lambda *args, **kwargs: [*real_search(*args, **kwargs), {"key": "RHAISTRAT-7999"}])

        found = jira_utils.create_clone(
            jira.url, "admin", "admin", "RHAIRFE-7096", project="RHAISTRAT", issue_type="Feature",
            summary="[DRAFT] RFE", description_adf={"type": "doc", "version": 1, "content": []},
            priority="Major", labels=[])

        assert found.startswith("RHAISTRAT-") and found != "RHAISTRAT-7999"
        assert _strats(jira) == [found]


def _create_clone_directly(jira, rfe_key):
    """Call the clone helper the way an agent bypassing strategy-create's skip would."""
    import jira_utils
    return jira_utils.create_clone(
        jira.url, "admin", "admin", rfe_key, project="RHAISTRAT", issue_type="Feature",
        summary="[DRAFT] RFE", description_adf={"type": "doc", "version": 1, "content": []},
        priority="Major", labels=[])


# Each restriction the host's expected create skip records for a closed clone (#142).
CLOSED_CLONE_RESTRICTIONS = [
    pytest.param(["strat-creator-human-sign-off"], True, "label: strat-creator-human-sign-off",
                 id="human-sign-off"),
    pytest.param(["strat-creator-needs-attention"], True, "label: strat-creator-needs-attention",
                 id="needs-attention"),
    pytest.param(["strat-creator-rubric-pass"], True, "label: strat-creator-rubric-pass", id="rubric-pass"),
    pytest.param(["strat-creator-processing"], True, "label: strat-creator-processing", id="processing"),
    pytest.param(["unrelated"], False, "closed without pipeline provenance", id="non-pipeline-provenance"),
]


class TestClosedCloneRestrictions:
    """#142: create_clone() itself refuses a replacement while a closed clone is not released."""

    @pytest.mark.parametrize("labels,marked,reason", CLOSED_CLONE_RESTRICTIONS)
    def test_restricted_closed_clone_blocks_a_direct_replacement(self, jira, labels, marked, reason):
        jira.create("RHAIRFE-7110", "RFE", "Description.")
        own = [_marker(jira, "RHAIRFE-7110")] if marked else []
        jira.create("RHAISTRAT-7110", "[DRAFT] Closed", "Old.", issue_type="Feature",
                    labels=own + labels, status="Closed", resolution="Obsolete")
        _link(jira, "RHAISTRAT-7110", "RHAIRFE-7110")

        with pytest.raises(RuntimeError, match="closed clone RHAISTRAT-7110 still blocks a replacement"
                                              rf" \({reason}\)"):
            _create_clone_directly(jira, "RHAIRFE-7110")
        assert _strats(jira) == ["RHAISTRAT-7110"]  # no replacement written
        assert _cloners(jira, "RHAIRFE-7110") == ["RHAISTRAT-7110"]

    @pytest.mark.parametrize("labels,marked,reason", CLOSED_CLONE_RESTRICTIONS)
    def test_unique_open_replacement_is_still_imported(self, jira, labels, marked, reason):
        marker = _marker(jira, "RHAIRFE-7120")
        jira.create("RHAIRFE-7120", "RFE", "Description.")
        jira.create("RHAISTRAT-7120", "[DRAFT] Closed", "Old.", issue_type="Feature",
                    labels=([marker] if marked else []) + labels, status="Closed", resolution="Obsolete")
        _link(jira, "RHAISTRAT-7120", "RHAIRFE-7120")
        jira.create("RHAISTRAT-7121", "[DRAFT] Replacement", "New.", issue_type="Feature",
                    labels=[marker], status="New")

        assert _create_clone_directly(jira, "RHAIRFE-7120") == "RHAISTRAT-7121"
        assert _strats(jira) == ["RHAISTRAT-7120", "RHAISTRAT-7121"]

    def test_released_closed_clone_with_provenance_label_gets_a_replacement(self, jira):
        # Pipeline provenance by label (no marker), no gate or lock label: released.
        jira.create("RHAIRFE-7130", "RFE", "Description.")
        jira.create("RHAISTRAT-7130", "[DRAFT] Closed", "Old.", issue_type="Feature",
                    labels=["strat-creator-auto-created"], status="Closed", resolution="Obsolete")
        _link(jira, "RHAISTRAT-7130", "RHAIRFE-7130")

        new = _create_clone_directly(jira, "RHAIRFE-7130")
        assert new != "RHAISTRAT-7130"
        assert _strats(jira) == sorted(["RHAISTRAT-7130", new])

    def test_closed_candidate_without_labels_field_fails_closed(self, jira, monkeypatch):
        import jira_utils
        jira.create("RHAIRFE-7140", "RFE", "Description.")
        jira.create("RHAISTRAT-7140", "[DRAFT] Closed", "Old.", issue_type="Feature",
                    labels=[_marker(jira, "RHAIRFE-7140")], status="Closed", resolution="Obsolete")
        real_get = jira_utils.get_issue

        def get_without_labels(server, user, token, key, fields=None):
            data = real_get(server, user, token, key, fields=fields)
            if key == "RHAISTRAT-7140":
                data["fields"].pop("labels", None)
            return data
        monkeypatch.setattr(jira_utils, "get_issue", get_without_labels)

        with pytest.raises(RuntimeError, match="lacks labels"):
            _create_clone_directly(jira, "RHAIRFE-7140")
        assert _strats(jira) == ["RHAISTRAT-7140"]
