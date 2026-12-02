import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from jira_utils import build_jql_from_config, target_version_field


class TestBuildJqlFromConfig:

    def _write_config(self, tmp_path, content):
        path = tmp_path / "pipeline-settings.yaml"
        path.write_text(content)
        return str(path)

    def test_full_config(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - strat-creator-3.5
  quality_labels:
    - rfe-creator-autofix-rubric-pass
    - tech-reviewed
  excluded_statuses:
    - Closed
    - Resolved
    - Draft
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert jql.startswith("project = RHAIRFE")
        assert 'labels = "strat-creator-3.5"' in jql
        assert 'labels = "rfe-creator-autofix-rubric-pass"' in jql
        assert 'labels = "tech-reviewed"' in jql
        assert " OR " in jql
        assert 'status NOT IN ("Closed", "Resolved", "Draft")' in jql
        assert jql.endswith("ORDER BY key ASC")

    def test_clause_ordering(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - label-a
  quality_labels:
    - label-b
  excluded_statuses:
    - Closed
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        proj_pos = jql.index("project = RHAIRFE")
        req_pos = jql.index('labels = "label-a"')
        qual_pos = jql.index('labels = "label-b"')
        status_pos = jql.index("status NOT IN")
        order_pos = jql.index("ORDER BY")
        assert proj_pos < req_pos < qual_pos < status_pos < order_pos

    def test_empty_quality_labels(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: MYPROJ
  required_labels:
    - required-one
  quality_labels: []
  excluded_statuses:
    - Closed
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert "project = MYPROJ" in jql
        assert 'labels = "required-one"' in jql
        assert 'status NOT IN ("Closed")' in jql

    def test_empty_excluded_statuses(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: TESTPROJ
  required_labels:
    - some-label
  quality_labels:
    - quality-one
  excluded_statuses: []
  order_by: created DESC
""")
        jql = build_jql_from_config(config)
        assert "project = TESTPROJ" in jql
        assert "status NOT IN" not in jql
        assert jql.endswith("ORDER BY created DESC")

    def test_missing_fields_use_defaults(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql: {}
""")
        jql = build_jql_from_config(config)
        assert "project = RHAIRFE" in jql
        assert "ORDER BY key ASC" in jql
        assert " OR " not in jql
        assert "status NOT IN" not in jql

    def test_missing_jql_key_uses_defaults(self, tmp_path):
        config = self._write_config(tmp_path, """\
batch_size: 5
""")
        jql = build_jql_from_config(config)
        assert "project = RHAIRFE" in jql
        assert "ORDER BY key ASC" in jql

    def test_multiple_required_labels_are_ored(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - label-alpha
    - label-beta
  quality_labels: []
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert 'labels = "label-alpha" OR labels = "label-beta"' in jql

    def test_quality_labels_grouped_with_or(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  quality_labels:
    - q1
    - q2
    - q3
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert '(labels = "q1" OR labels = "q2" OR labels = "q3")' in jql

    def test_single_quality_label(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  quality_labels:
    - single-q
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert '(labels = "single-q")' in jql

    def test_no_order_by(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  quality_labels: []
  excluded_statuses: []
  order_by: ""
""")
        jql = build_jql_from_config(config)
        assert "ORDER BY" not in jql

    def test_exact_format_without_target_versions(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - strat-creator-3.5
  quality_labels:
    - rfe-creator-autofix-rubric-pass
    - tech-reviewed
  excluded_statuses:
    - Closed
    - Resolved
    - Draft
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        expected = (
            'project = RHAIRFE'
            ' AND labels = "strat-creator-3.5"'
            ' AND (labels = "rfe-creator-autofix-rubric-pass"'
            ' OR labels = "tech-reviewed")'
            ' AND status NOT IN ("Closed", "Resolved", "Draft")'
            ' ORDER BY key ASC'
        )
        assert jql == expected

    def test_exact_format_with_target_versions(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - strat-creator-3.5
    - strat-creator-3.6
  target_versions:
    - rhoai-3.5
    - rhoai-3.6
  quality_labels:
    - rfe-creator-autofix-rubric-pass
    - tech-reviewed
  excluded_statuses:
    - Closed
    - Resolved
    - Draft
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        expected = (
            'project = RHAIRFE'
            ' AND (labels = "strat-creator-3.5" OR labels = "strat-creator-3.6"'
            ' OR cf[10855] in ("rhoai-3.5", "rhoai-3.6"))'
            ' AND (labels = "rfe-creator-autofix-rubric-pass"'
            ' OR labels = "tech-reviewed")'
            ' AND status NOT IN ("Closed", "Resolved", "Draft")'
            ' ORDER BY key ASC'
        )
        assert jql == expected

    def test_target_versions_only_no_required_labels(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  target_versions:
    - rhoai-3.5
  quality_labels:
    - tech-reviewed
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert 'cf[10855] in ("rhoai-3.5")' in jql
        assert "labels = " not in jql.split("AND")[1] or "tech-reviewed" in jql

    def test_excluded_labels(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  quality_labels: []
  excluded_labels:
    - strat-creator-processing
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert ('(labels NOT IN ("strat-creator-processing")'
                ' OR labels IS EMPTY)') in jql

    def test_multiple_excluded_labels(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels: []
  quality_labels: []
  excluded_labels:
    - lock-a
    - lock-b
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert ('(labels NOT IN ("lock-a", "lock-b")'
                ' OR labels IS EMPTY)') in jql

    def test_excluded_labels_omitted(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - some-label
  quality_labels: []
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert "labels NOT IN" not in jql

    def test_excluded_labels_clause_ordering(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - label-a
  quality_labels:
    - label-b
  excluded_labels:
    - strat-creator-processing
  excluded_statuses:
    - Closed
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        qual_pos = jql.index('labels = "label-b"')
        lock_pos = jql.index("labels NOT IN")
        status_pos = jql.index("status NOT IN")
        assert qual_pos < lock_pos < status_pos

    def test_target_versions_empty_list(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - strat-creator-3.5
  target_versions: []
  quality_labels:
    - tech-reviewed
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert 'labels = "strat-creator-3.5"' in jql
        assert "cf[10855]" not in jql

    def test_target_version_field_accepts_any_target_version(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - strat-creator-3.7
  target_version_field: 12345
  excluded_statuses: []
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert jql == ('project = RHAIRFE AND (labels = "strat-creator-3.7" OR cf[12345] is not EMPTY) '
                       'ORDER BY key ASC')

    def test_target_version_field_alone_is_the_release_scope(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  target_version_field: 10855
  order_by: key ASC
""")
        assert build_jql_from_config(config) == "project = RHAIRFE AND cf[10855] is not EMPTY ORDER BY key ASC"

    def test_no_field_key_means_no_version_clause(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - label-a
  order_by: key ASC
""")
        assert "cf[" not in build_jql_from_config(config)

    def test_static_target_versions_override_wins(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  required_labels:
    - label-a
  target_version_field: 12345
  target_versions:
    - "3.7 GA RHOAI RELEASE"
    - rhai-3.7
  order_by: key ASC
""")
        jql = build_jql_from_config(config)
        assert 'OR cf[12345] in ("3.7 GA RHOAI RELEASE", "rhai-3.7"))' in jql
        assert "is not EMPTY" not in jql

    def test_static_override_uses_the_default_field_without_a_key(self, tmp_path):
        config = self._write_config(tmp_path, """\
jql:
  project: RHAIRFE
  target_versions:
    - rhai-3.7
  order_by: key ASC
""")
        assert 'cf[10855] in ("rhai-3.7")' in build_jql_from_config(config)

    def test_building_the_jql_needs_no_jira(self, tmp_path, monkeypatch):
        for var in ("JIRA_SERVER", "JIRA_USER", "JIRA_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        config = self._write_config(tmp_path, "jql:\n  project: RHAIRFE\n  target_version_field: 10855\n")
        assert "cf[10855] is not EMPTY" in build_jql_from_config(config)


class TestTargetVersionField:

    def test_default(self):
        assert target_version_field({}) == "customfield_10855"

    def test_configured_number_or_full_id(self):
        assert target_version_field({"target_version_field": 12345}) == "customfield_12345"
        assert target_version_field({"target_version_field": "customfield_777"}) == "customfield_777"

    def test_rejects_a_non_numeric_field(self):
        with pytest.raises(ValueError, match="target_version_field"):
            target_version_field({"target_version_field": "Target Version"})

    def test_no_block_reads_the_default_types_settings(self, tmp_path, monkeypatch):
        # Point the default-settings lookup at a fixture naming a non-default id, so the test
        # cannot pass on the missing-file fallback (which also yields the default).
        import jira_utils
        import type_registry

        settings_path = os.path.join(jira_utils._TYPE.get("discovery.settings"))
        fixture = tmp_path / settings_path
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text("jql:\n  target_version_field: 22222\n")
        monkeypatch.setattr(type_registry, "PLUGIN_ROOT", tmp_path)
        monkeypatch.setattr(jira_utils, "_target_version_field_default", None)
        assert target_version_field() == "customfield_22222"
        # A missing settings file means the default.
        fixture.unlink()
        monkeypatch.setattr(jira_utils, "_target_version_field_default", None)
        assert target_version_field() == "customfield_10855"
