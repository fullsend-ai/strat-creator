"""Integration tests for jira_utils search/filter functions against jira-emulator."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import pytest
from jira_utils import (
    _extract_rfe_keys_from_issues,
    find_processed_rfe_ids,
    search_issues,
)


class TestSearchIssues:

    def test_returns_all_matching_issues(self, jira):
        jira.create("RHAIRFE-500", "Feature A", "Description A")
        jira.create("RHAIRFE-501", "Feature B", "Description B")
        jira.create("RHAIRFE-502", "Feature C", "Description C")

        issues = search_issues(
            jira.url, "admin", "admin",
            'project = RHAIRFE',
        )
        keys = {i["key"] for i in issues}
        assert "RHAIRFE-500" in keys
        assert "RHAIRFE-501" in keys
        assert "RHAIRFE-502" in keys

    def test_returns_requested_fields(self, jira):
        jira.create("RHAIRFE-510", "Searchable feature",
                     "Some description", labels=["alpha", "beta"])

        issues = search_issues(
            jira.url, "admin", "admin",
            'project = RHAIRFE AND key = RHAIRFE-510',
            fields=["summary", "labels"],
        )
        assert len(issues) == 1
        fields = issues[0]["fields"]
        assert fields["summary"] == "Searchable feature"
        assert "alpha" in fields["labels"]
        assert "beta" in fields["labels"]

    def test_jql_label_filter(self, jira):
        jira.create("RHAIRFE-520", "Labeled", "Desc",
                     labels=["target-label"])
        jira.create("RHAIRFE-521", "Unlabeled", "Desc")

        issues = search_issues(
            jira.url, "admin", "admin",
            'project = RHAIRFE AND labels = "target-label"',
            fields=["key", "labels"],
        )
        keys = {i["key"] for i in issues}
        assert "RHAIRFE-520" in keys
        assert "RHAIRFE-521" not in keys

    def test_empty_result_set(self, jira):
        issues = search_issues(
            jira.url, "admin", "admin",
            'project = NONEXISTENT',
        )
        assert issues == []

    def test_pagination_collects_all_results(self, jira):
        for i in range(530, 536):
            jira.create(f"RHAIRFE-{i}", f"Feature {i}", f"Desc {i}")

        issues = search_issues(
            jira.url, "admin", "admin",
            'project = RHAIRFE AND key >= RHAIRFE-530 AND key <= RHAIRFE-535',
            max_results=2,
        )
        keys = {i["key"] for i in issues}
        assert len(keys) == 6
        for i in range(530, 536):
            assert f"RHAIRFE-{i}" in keys

    def test_returns_issuelinks_field(self, jira):
        jira.create("RHAIRFE-540", "Source", "Src desc")
        jira.create("RHAISTRAT-540", "Clone", "Clone desc")
        jira.request("POST", "/rest/api/3/issueLink", {
            "type": {"name": "Cloners"},
            "inwardIssue": {"key": "RHAISTRAT-540"},
            "outwardIssue": {"key": "RHAIRFE-540"},
        })

        issues = search_issues(
            jira.url, "admin", "admin",
            'key = RHAISTRAT-540',
            fields=["issuelinks"],
        )
        assert len(issues) == 1
        links = issues[0]["fields"]["issuelinks"]
        assert len(links) >= 1
        link_type_names = {lk["type"]["name"] for lk in links}
        assert "Cloners" in link_type_names


class TestExtractRfeKeysFromIssues:

    def test_extracts_outward_rhairfe_keys(self):
        issues = [
            {
                "key": "RHAISTRAT-100",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "RHAIRFE-10"},
                        },
                    ],
                },
            },
            {
                "key": "RHAISTRAT-200",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "RHAIRFE-20"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == {"RHAIRFE-10", "RHAIRFE-20"}

    def test_extracts_inward_rhairfe_keys(self):
        issues = [
            {
                "key": "RHAISTRAT-300",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "inwardIssue": {"key": "RHAIRFE-30"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == {"RHAIRFE-30"}

    def test_ignores_non_cloners_link_type(self):
        issues = [
            {
                "key": "RHAISTRAT-400",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Related"},
                            "outwardIssue": {"key": "RHAIRFE-40"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == set()

    def test_ignores_non_rhairfe_keys(self):
        issues = [
            {
                "key": "RHAISTRAT-500",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "OTHER-50"},
                        },
                        {
                            "type": {"name": "Cloners"},
                            "inwardIssue": {"key": "FOOBAR-60"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == set()

    def test_mixed_links(self):
        issues = [
            {
                "key": "RHAISTRAT-600",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "RHAIRFE-60"},
                        },
                        {
                            "type": {"name": "Related"},
                            "outwardIssue": {"key": "RHAIRFE-99"},
                        },
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "OTHER-70"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == {"RHAIRFE-60"}

    def test_empty_issues_list(self):
        result = _extract_rfe_keys_from_issues([])
        assert result == set()

    def test_issue_with_no_links(self):
        issues = [
            {
                "key": "RHAISTRAT-700",
                "fields": {
                    "issuelinks": [],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == set()

    def test_missing_issuelinks_field(self):
        issues = [
            {
                "key": "RHAISTRAT-800",
                "fields": {},
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == set()

    def test_deduplicates_keys(self):
        issues = [
            {
                "key": "RHAISTRAT-901",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "RHAIRFE-90"},
                        },
                    ],
                },
            },
            {
                "key": "RHAISTRAT-902",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {"name": "Cloners"},
                            "outwardIssue": {"key": "RHAIRFE-90"},
                        },
                    ],
                },
            },
        ]
        result = _extract_rfe_keys_from_issues(issues)
        assert result == {"RHAIRFE-90"}


class TestFindProcessedRfeIds:

    def _setup_linked_pair(self, jira, rfe_key, strat_key, labels=None,
                           status=None, resolution=None):
        """Create an RFE and RHAISTRAT issue, link them with Cloners, add labels."""
        jira.create(rfe_key, f"RFE {rfe_key}", f"Description for {rfe_key}")
        jira.create(strat_key, f"Strategy for {rfe_key}",
                     f"Strategy description for {strat_key}",
                     status=status, resolution=resolution)
        jira.request("POST", "/rest/api/3/issueLink", {
            "type": {"name": "Cloners"},
            "inwardIssue": {"key": strat_key},
            "outwardIssue": {"key": rfe_key},
        })
        if labels:
            for label in labels:
                jira.request("PUT", f"/rest/api/3/issue/{strat_key}", {
                    "update": {"labels": [{"add": label}]}
                })

    def test_returns_rfe_ids_with_skip_labels(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-100", "RHAISTRAT-500",
                                labels=["strat-creator-rubric-pass"])
        self._setup_linked_pair(jira, "RHAIRFE-200", "RHAISTRAT-600",
                                labels=["strat-creator-needs-attention"])
        self._setup_linked_pair(jira, "RHAIRFE-300", "RHAISTRAT-700")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=["strat-creator-rubric-pass",
                         "strat-creator-needs-attention"],
        )

        assert "RHAIRFE-100" in processed
        assert "RHAIRFE-200" in processed
        assert "RHAIRFE-300" not in processed

    def test_returns_empty_when_no_skip_labels_match(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-400", "RHAISTRAT-800")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=["nonexistent-label"],
        )
        assert processed == set()

    def test_empty_skip_labels(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-450", "RHAISTRAT-850",
                                labels=["some-label"])

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=[],
        )
        assert processed == set()

    def test_single_skip_label(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-460", "RHAISTRAT-860",
                                labels=["strat-creator-rubric-pass"])
        self._setup_linked_pair(jira, "RHAIRFE-470", "RHAISTRAT-870",
                                labels=["strat-creator-needs-attention"])

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=["strat-creator-rubric-pass"],
        )
        assert "RHAIRFE-460" in processed
        assert "RHAIRFE-470" not in processed

    def test_strat_with_multiple_labels_matched_once(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-480", "RHAISTRAT-880",
                                labels=["strat-creator-rubric-pass",
                                        "strat-creator-needs-attention"])

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=["strat-creator-rubric-pass",
                         "strat-creator-needs-attention"],
        )
        assert "RHAIRFE-480" in processed

    # --- Multi-clone override tests ---

    SKIP_LABELS = ["strat-creator-rubric-pass",
                   "strat-creator-needs-attention",
                   "strat-creator-processing"]
    EXCLUDED_STATUSES = ["In Progress", "Review", "Release Pending",
                         "Closed", "Resolved"]

    def test_override_single_open_clone_without_labels(self, jira):
        """Old clone closed with rubric-pass, new clone in New with no
        labels -- RFE should NOT be excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1000", "RHAISTRAT-2000",
                                labels=["strat-creator-rubric-pass"],
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1000", "RHAISTRAT-2001",
                                status="New")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1000" not in processed

    def test_no_override_multiple_open_clones(self, jira):
        """Old clone closed, two new open clones -- self-split, stay
        excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1100", "RHAISTRAT-2100",
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1100", "RHAISTRAT-2101",
                                status="New")
        self._setup_linked_pair(jira, "RHAIRFE-1100", "RHAISTRAT-2102",
                                status="New")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1100" in processed

    def test_no_override_all_closed_with_labels(self, jira):
        """Single clone closed with rubric-pass, zero open clones --
        work is done, stay excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1200", "RHAISTRAT-2200",
                                labels=["strat-creator-rubric-pass"],
                                status="Closed")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1200" in processed

    def test_no_override_all_closed_with_processing_label(self, jira):
        """A closed clone left with the lock label, no open clone --
        stay excluded (expected_create_skip blocks replacement the same way)."""
        self._setup_linked_pair(jira, "RHAIRFE-1250", "RHAISTRAT-2250",
                                labels=["strat-creator-processing"],
                                status="Closed")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1250" in processed

    def test_no_override_all_closed_with_human_sign_off(self, jira):
        """A closed clone whose only gate label is human-sign-off, no open
        clone -- stay excluded (human-sign-off is not a skip label, but
        expected_create_skip and Path A block replacement)."""
        self._setup_linked_pair(jira, "RHAIRFE-1260", "RHAISTRAT-2260",
                                labels=["strat-creator-human-sign-off"],
                                status="Closed")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1260" in processed

    def test_override_human_signed_off_closed_with_one_open_replacement(self, jira):
        """Closed human-signed-off clone beside exactly one open unlabeled
        clone -- the open clone is the replacement, RFE is not excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1270", "RHAISTRAT-2270",
                                labels=["strat-creator-human-sign-off"],
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1270", "RHAISTRAT-2271",
                                status="New")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1270" not in processed

    def test_no_override_open_clone_has_skip_label(self, jira):
        """Old clone closed, new clone has a skip label -- already
        processed, stay excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1300", "RHAISTRAT-2300",
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1300", "RHAISTRAT-2301",
                                labels=["strat-creator-processing"],
                                status="In Progress")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1300" in processed

    def test_no_override_open_clone_in_excluded_status(self, jira):
        """Old clone closed, new clone in In Progress without labels --
        active work, stay excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1400", "RHAISTRAT-2400",
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1400", "RHAISTRAT-2401",
                                status="In Progress")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1400" in processed

    def test_no_override_unlabeled_plus_labeled_open_clones(self, jira):
        """One unlabeled open clone and one skip-labeled open clone --
        two open clones total, no override despite only one being
        unlabeled."""
        self._setup_linked_pair(jira, "RHAIRFE-1500", "RHAISTRAT-2500",
                                status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1500", "RHAISTRAT-2501",
                                status="New")
        self._setup_linked_pair(jira, "RHAIRFE-1500", "RHAISTRAT-2502",
                                labels=["strat-creator-rubric-pass"],
                                status="New")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1500" in processed

    def test_no_override_single_open_clone_with_skip_label_plus_others(self, jira):
        """AISDLC-149: Single open clone in New with a skip label AND other
        unrelated labels — must stay excluded. Reproduces the RHAIRFE-1535
        bug where JQL 'labels NOT IN (skip_labels)' matched per-value,
        incorrectly un-excluding the RFE."""
        self._setup_linked_pair(jira, "RHAIRFE-1600", "RHAISTRAT-2600",
                                labels=["strat-creator-rubric-pass",
                                        "rhai-factory-nvidia",
                                        "rfe-creator-autofix-rubric-pass"],
                                status="New")

        processed = find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )
        assert "RHAIRFE-1600" in processed

    # --- #136: a closed clone that is still linked is an invalidation ---

    PIPELINE = ["strat-creator-auto-created"]  # provenance: the pipeline made the clone

    def _processed(self, jira):
        return find_processed_rfe_ids(
            jira.url, "admin", "admin",
            skip_labels=self.SKIP_LABELS,
            excluded_strat_statuses=self.EXCLUDED_STATUSES,
        )

    @pytest.mark.parametrize("status,resolution", [
        ("Closed", "Obsolete"), ("Resolved", "Won't Do"), ("Closed", None), ("Resolved", None)])
    def test_closed_linked_clone_alone_does_not_exclude(self, jira, status, resolution):
        """A PM closes the STRAT without delinking it: the RFE stays batchable
        so the next create builds a replacement."""
        self._setup_linked_pair(jira, "RHAIRFE-1700", "RHAISTRAT-2700",
                                status=status, resolution=resolution, labels=self.PIPELINE)
        assert "RHAIRFE-1700" not in self._processed(jira)

    def test_several_closed_linked_clones_do_not_exclude(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-1710", "RHAISTRAT-2710",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1710", "RHAISTRAT-2711",
                                status="Resolved", resolution="Won't Do",
                                labels=["strat-creator-clone-0123456789abcdef"])
        assert "RHAIRFE-1710" not in self._processed(jira)

    def test_closed_clone_is_not_counted_as_the_open_replacement(self, jira):
        """Two closed clones and one open unlabeled replacement: the
        replacement is the only open clone, so the override still applies;
        one closed clone beside two open ones does not hide the ambiguity."""
        self._setup_linked_pair(jira, "RHAIRFE-1720", "RHAISTRAT-2720",
                                status="Closed", resolution="Obsolete")
        self._setup_linked_pair(jira, "RHAIRFE-1720", "RHAISTRAT-2721",
                                status="Closed", resolution="Obsolete")
        self._setup_linked_pair(jira, "RHAIRFE-1720", "RHAISTRAT-2722",
                                status="New")
        self._setup_linked_pair(jira, "RHAIRFE-1730", "RHAISTRAT-2730",
                                status="Closed", resolution="Obsolete",
                                labels=["strat-creator-needs-attention"])
        self._setup_linked_pair(jira, "RHAIRFE-1730", "RHAISTRAT-2731",
                                status="Closed", resolution="Obsolete")
        processed = self._processed(jira)
        assert "RHAIRFE-1720" not in processed
        assert "RHAIRFE-1730" in processed  # the skip label still excludes

    @pytest.mark.parametrize("status", ["In Progress", "Review", "Release Pending"])
    def test_unresolved_active_clone_still_excludes(self, jira, status):
        self._setup_linked_pair(jira, "RHAIRFE-1740", "RHAISTRAT-2740",
                                status=status)
        self._setup_linked_pair(jira, "RHAIRFE-1750", "RHAISTRAT-2750",
                                status="Closed", resolution="Obsolete")
        self._setup_linked_pair(jira, "RHAIRFE-1750", "RHAISTRAT-2751",
                                status=status)
        processed = self._processed(jira)
        assert "RHAIRFE-1740" in processed
        assert "RHAIRFE-1750" in processed  # live work beside a closed clone

    @pytest.mark.parametrize("label", ["strat-creator-rubric-pass",
                                       "strat-creator-needs-attention",
                                       "strat-creator-processing"])
    def test_skip_labeled_clones_keep_excluding(self, jira, label):
        self._setup_linked_pair(jira, "RHAIRFE-1760", "RHAISTRAT-2760",
                                status="Closed", resolution="Obsolete",
                                labels=[label])
        self._setup_linked_pair(jira, "RHAIRFE-1770", "RHAISTRAT-2770",
                                status="New", labels=[label])
        processed = self._processed(jira)
        assert "RHAIRFE-1760" in processed
        assert "RHAIRFE-1770" in processed

    def test_closed_clone_without_provenance_stays_excluded(self, jira):
        """A legacy or manually created closed STRAT (no auto-created or
        clone-marker label) keeps excluding its RFE; with provenance it releases.
        One unmarked closed clone among pipeline ones also keeps the RFE excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1790", "RHAISTRAT-2790",
                                status="Closed", resolution="Obsolete")
        self._setup_linked_pair(jira, "RHAIRFE-1791", "RHAISTRAT-2791",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1792", "RHAISTRAT-2792",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1792", "RHAISTRAT-2793",
                                status="Closed", resolution="Obsolete")
        processed = self._processed(jira)
        assert "RHAIRFE-1790" in processed
        assert "RHAIRFE-1791" not in processed
        assert "RHAIRFE-1792" in processed

    @pytest.mark.parametrize("status,resolution", [("Release Pending", "Done"), ("In Progress", "Done")])
    def test_contradictory_clone_does_not_halt_discovery(self, jira, status, resolution, capsys):
        """Shipped strategies (Release Pending + Done) are the normal production
        state: discovery completes, the RFE stays excluded and a warning names the clone."""
        self._setup_linked_pair(jira, "RHAIRFE-1780", "RHAISTRAT-2780",
                                status=status, resolution=resolution, labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1781", "RHAISTRAT-2781",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        processed = self._processed(jira)
        assert "RHAIRFE-1780" in processed
        assert "RHAIRFE-1781" not in processed  # an unrelated closed clone still releases
        err = capsys.readouterr().err
        assert "RHAISTRAT-2780" in err and "RHAIRFE-1780" in err

    def test_contradictory_closed_clone_beside_released_one_keeps_rfe_excluded(self, jira):
        self._setup_linked_pair(jira, "RHAIRFE-1782", "RHAISTRAT-2782",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1782", "RHAISTRAT-2783",
                                status="Release Pending", resolution="Done", labels=self.PIPELINE)
        assert "RHAIRFE-1782" in self._processed(jira)

    @pytest.mark.parametrize("status", ["In Progress", "New"])
    def test_resolution_on_non_terminal_clone_quarantines_its_rfe(self, jira, status, capsys):
        """A resolution on a non-terminal status contradicts itself: neither live
        work, an invalidation nor a replacement. Discovery does not raise; the RFE stays excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1784", "RHAISTRAT-2784",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1784", "RHAISTRAT-2785",
                                status=status, resolution="Obsolete")
        assert "RHAIRFE-1784" in self._processed(jira)
        assert "RHAISTRAT-2785" in capsys.readouterr().err

    def test_contradictory_excluded_status_clone_beside_open_replacement_stays_excluded(self, jira, capsys):
        """Release Pending + Done is contradictory: its RFE stays excluded even when exactly
        one unlabeled open clone would otherwise be the ADR-0002 replacement."""
        self._setup_linked_pair(jira, "RHAIRFE-1786", "RHAISTRAT-2786",
                                status="Release Pending", resolution="Done", labels=self.PIPELINE)
        self._setup_linked_pair(jira, "RHAIRFE-1786", "RHAISTRAT-2787", status="New")
        assert "RHAIRFE-1786" in self._processed(jira)
        assert "RHAISTRAT-2786" in capsys.readouterr().err

    def test_lone_contradictory_open_clone_quarantines_its_rfe(self, jira, capsys):
        """An RFE whose only clone is open with a resolution is not yet in processed; it is
        still held for reconciliation instead of staying batchable."""
        self._setup_linked_pair(jira, "RHAIRFE-1788", "RHAISTRAT-2788",
                                status="New", resolution="Obsolete")
        assert "RHAIRFE-1788" in self._processed(jira)
        assert "RHAISTRAT-2788" in capsys.readouterr().err

    # --- #141: the search index only nominates clones; their live state decides ---

    def _stale_search(self, monkeypatch, stale=None, phantoms=()):
        """The status searches still return ``stale`` (key -> fields) for clones a person has since
        changed, filed by that indexed status, plus ``phantoms`` the GET no longer finds."""
        import jira_utils
        real_search = jira_utils.search_issues

        def search(server, user, token, jql, fields=None, **kwargs):
            if "status" not in jql:
                return real_search(server, user, token, jql, fields=fields, **kwargs)
            project = jql.split(" AND ")[0]
            issues = [{**issue, "fields": {**issue["fields"], **(stale or {}).get(issue["key"], {})}}
                      for issue in real_search(server, user, token, project, fields=fields, **kwargs)]
            want_open = "NOT IN" in jql
            return [issue for issue in [*issues, *phantoms]
                    if (issue["fields"]["status"]["name"] not in self.EXCLUDED_STATUSES) == want_open]
        monkeypatch.setattr(jira_utils, "search_issues", search)

    ACTIVE = {"status": {"name": "In Progress"}, "resolution": None, "labels": []}

    @pytest.mark.parametrize("labels,excluded", [
        (PIPELINE, False),
        ([*PIPELINE, "strat-creator-human-sign-off"], True),
        ([], True)])
    def test_stale_active_index_entry_reads_the_live_closed_clone(self, jira, monkeypatch, labels, excluded):
        """The index still says In Progress (and no labels) for a clone a person closed: the live
        GET decides, so a pipeline-made clone releases its RFE; a human-signed-off or unprovenanced one
        still keeps it excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1800", "RHAISTRAT-2800",
                                status="Closed", resolution="Obsolete", labels=labels)
        self._stale_search(monkeypatch, {"RHAISTRAT-2800": self.ACTIVE})
        assert ("RHAIRFE-1800" in self._processed(jira)) is excluded

    def test_stale_open_index_entry_is_not_counted_as_open(self, jira, monkeypatch):
        """Two clones the index files as open (a self-split) beside a closed one; a person has since
        closed one of them: the single live open clone is the replacement."""
        self._setup_linked_pair(jira, "RHAIRFE-1810", "RHAISTRAT-2810", status="Closed")
        self._setup_linked_pair(jira, "RHAIRFE-1810", "RHAISTRAT-2811", status="New")
        self._setup_linked_pair(jira, "RHAIRFE-1810", "RHAISTRAT-2812",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        assert "RHAIRFE-1810" not in self._processed(jira)
        self._stale_search(monkeypatch, {"RHAISTRAT-2812": {**self.ACTIVE, "status": {"name": "New"}}})
        assert "RHAIRFE-1810" not in self._processed(jira)

    def test_live_resolution_on_active_clone_quarantines_its_rfe(self, jira, monkeypatch, capsys):
        """The index has no resolution yet; the live GET shows one on a non-terminal status."""
        self._setup_linked_pair(jira, "RHAIRFE-1820", "RHAISTRAT-2820",
                                status="In Progress", resolution="Obsolete", labels=self.PIPELINE)
        self._stale_search(monkeypatch, {"RHAISTRAT-2820": self.ACTIVE})
        assert "RHAIRFE-1820" in self._processed(jira)
        assert "RHAISTRAT-2820" in capsys.readouterr().err

    def test_stale_index_key_the_live_get_does_not_find_is_ignored(self, jira, monkeypatch):
        """A deleted active clone still in the index does not keep its RFE excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1830", "RHAISTRAT-2830",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        phantom = {"key": "RHAISTRAT-9830", "fields": {
            **self.ACTIVE, "issuetype": {"name": "Feature"},
            "issuelinks": [{"type": {"name": "Cloners"}, "outwardIssue": {"key": "RHAIRFE-1830"}}]}}
        self._stale_search(monkeypatch, phantoms=[phantom])
        assert "RHAIRFE-1830" not in self._processed(jira)

    def test_refreshed_clone_gaining_a_link_revisits_skipped_candidates(self, jira, monkeypatch):
        """Excluded clone S1 is indexed as linking only A but live links A and B; S2 is indexed as
        B's open replacement but has since closed. Reading S1 live brings B in scope, so S2 is read
        live too: it is closed, not B's replacement, and S1 keeps B excluded."""
        self._setup_linked_pair(jira, "RHAIRFE-1840", "RHAISTRAT-2840", status="In Progress")
        jira.create("RHAIRFE-1841", "RFE RHAIRFE-1841", "Description for RHAIRFE-1841")
        jira.request("POST", "/rest/api/3/issueLink", {
            "type": {"name": "Cloners"},
            "inwardIssue": {"key": "RHAISTRAT-2840"},
            "outwardIssue": {"key": "RHAIRFE-1841"},
        })
        self._setup_linked_pair(jira, "RHAIRFE-1841", "RHAISTRAT-2841",
                                status="Closed", resolution="Obsolete", labels=self.PIPELINE)
        only_a = [{"type": {"name": "Cloners"}, "outwardIssue": {"key": "RHAIRFE-1840"}}]
        self._stale_search(monkeypatch, {
            "RHAISTRAT-2840": {**self.ACTIVE, "issuelinks": only_a},
            "RHAISTRAT-2841": {**self.ACTIVE, "status": {"name": "New"}}})
        assert {"RHAIRFE-1840", "RHAIRFE-1841"} <= self._processed(jira)
