"""telemetry_bundle.py: the agentic-telemetry/v1 folder every pipeline publishes.

Shared by strat-creator, epic-decomposer and rfe-autofixer; only
SCRIPT differs between the copies."""

import base64
import gzip
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".fullsend/shared/publish/telemetry_bundle.py"


def load():
    spec = importlib.util.spec_from_file_location("telemetry_bundle", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def attr(key, value):
    kind = "doubleValue" if isinstance(value, float) else "stringValue"
    return {"key": key, "value": {kind: value if kind == "doubleValue" else str(value)}}


def log_record(name, seq, **attrs):
    attrs = {
        "event.name": name,
        "event.sequence": seq,
        "session.id": "s1",
        "event.timestamp": f"2026-11-13T10:00:{seq:02d}.000Z",
        **attrs,
    }
    return {"attributes": [attr(k, v) for k, v in attrs.items()]}


def otel_line(*records):
    payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}
    return json.dumps({"ts": "2026-11-13T10:00:00Z", "path": "/v1/logs", "payload": payload})


REQ_A = log_record(
    "api_request",
    1,
    model="claude-opus-5-5",
    cost_usd=0.5,
    input_tokens=10,
    output_tokens=20,
    cache_read_tokens=100,
    cache_creation_tokens=5,
    request_id="r1",
)
REQ_B = log_record(
    "api_request",
    3,
    model="claude-haiku-5-5",
    cost_usd=0.25,
    input_tokens=1,
    output_tokens=2,
    cache_read_tokens=3,
    cache_creation_tokens=4,
    request_id="r2",
)
OTEL_LOG = (
    "\n".join(
        [
            otel_line(log_record("user_prompt", 0), REQ_A, log_record("tool_result", 2)),
            json.dumps({"ts": "2026-11-13T10:00:00Z", "path": "/v1/metrics", "payload": {"resourceMetrics": []}}),
            otel_line(REQ_B, log_record("tool_result", 4)),
            # exporter retry: the whole first batch again (prompt, request, tool result)
            otel_line(log_record("user_prompt", 0), REQ_A, log_record("tool_result", 2)),
            "not json",
        ]
    )
    + "\n"
)
FULLSEND_METRICS = {
    "num_turns": 4,
    "total_cost_usd": 7.7202538,
    "tool_calls": 6,
    "token_usage": {
        "input": 246,
        "output": 122385,
        "reasoning": 54968,
        "cache_creation": 788344,
        "cache_read": 6649249,
    },
    "per_model_usage": {
        "claude-opus-5-5": {
            "requests": 0,
            "input_tokens": 246,
            "output_tokens": 122385,
            "cache_creation_input_tokens": 788344,
            "cache_read_input_tokens": 6649249,
            "cost_usd": 7.7202538,
        }
    },
}
TOTAL_KEYS = [
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "api_requests",
    "tool_calls",
    "turns",
    "user_prompts",
]
USAGE_KEYS = [
    "schema",
    "pipeline",
    "org",
    "run_id",
    "ci",
    "source",
    "totals",
    "by_model",
    "started_at",
    "finished_at",
    "raw",
]
CI_VARS = (
    "CI_PROJECT_PATH",
    "CI_PIPELINE_ID",
    "CI_JOB_ID",
    "CI_JOB_NAME",
    "CI_JOB_URL",
    "RESULTS_PUSH_TOKEN",
    "JIRA_TOKEN",
    "JIRA_USER",
)


class TelemetryBundleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bundle = load()
        self.otel = self.tmp / "claude-otel.jsonl"
        self.otel.write_text(OTEL_LOG)
        self.run_dir = self.tmp / "fullsend-run"
        self.run_dir.mkdir()
        (self.run_dir / "metrics.json").write_text(json.dumps(FULLSEND_METRICS))
        (self.run_dir / "run-telemetry.jsonl").write_text('{"resourceSpans": []}\n')
        env = {k: v for k, v in os.environ.items() if k not in CI_VARS}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def usage(self, out):
        return json.loads((out / "usage.json").read_text())

    def test_claude_otel_totals_come_from_api_request_events(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", run_id="20261113-100000", otel_log=str(self.otel))
        usage = self.usage(out)
        self.assertEqual(list(usage), USAGE_KEYS)
        self.assertEqual(usage["schema"], "agentic-telemetry/v1")
        self.assertEqual((usage["pipeline"], usage["run_id"], usage["ci"]), ("p", "20261113-100000", None))
        self.assertEqual(usage["source"], "claude-otel")
        self.assertEqual(list(usage["totals"]), TOTAL_KEYS)
        self.assertEqual(
            usage["totals"],
            {
                "cost_usd": 0.75,
                "input_tokens": 11,
                "output_tokens": 22,
                "cache_read_tokens": 103,
                "cache_creation_tokens": 9,
                "reasoning_tokens": None,
                "api_requests": 2,
                "tool_calls": 2,
                "turns": None,
                "user_prompts": 1,
            },
        )
        self.assertEqual(sorted(usage["by_model"]), ["claude-haiku-5-5", "claude-opus-5-5"])
        self.assertEqual(usage["by_model"]["claude-opus-5-5"]["cost_usd"], 0.5)
        self.assertEqual(usage["started_at"], "2026-11-13T10:00:00.000Z")
        self.assertEqual(usage["finished_at"], "2026-11-13T10:00:04.000Z")
        with gzip.open(out / "raw" / "claude-otel.jsonl.gz", "rb") as handle:
            stored = handle.read()
        self.assertEqual(len(stored.splitlines()), 4)  # the non-JSON line is not stored
        entry = usage["raw"]["raw/claude-otel.jsonl.gz"]
        self.assertEqual(entry["uncompressed_bytes"], len(stored))
        self.assertEqual(entry["removed_attributes"], 1)  # the non-JSON line
        self.assertEqual(entry["bytes"], (out / "raw" / "claude-otel.jsonl.gz").stat().st_size)

    def test_fullsend_run_uses_metrics_and_keeps_both_raw_files(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", run_id="gitlab-job-1", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual(usage["source"], "fullsend-metrics")
        self.assertEqual(list(usage["totals"]), TOTAL_KEYS)
        self.assertEqual(usage["totals"]["cost_usd"], 7.720254)
        self.assertEqual(usage["totals"]["reasoning_tokens"], 54968)
        self.assertEqual(usage["totals"]["turns"], 4)
        self.assertIsNone(usage["totals"]["user_prompts"])
        self.assertIsNone(usage["totals"]["api_requests"])
        # Fullsend reports requests: 0 next to real usage: the count is unknown
        self.assertIsNone(usage["by_model"]["claude-opus-5-5"]["api_requests"])
        self.assertEqual(
            sorted(usage["raw"]),
            ["raw/fullsend-metrics.json.gz", "raw/fullsend-telemetry.jsonl.gz"],
        )
        self.assertEqual(
            sorted(p.name for p in (out / "raw").iterdir()),
            ["fullsend-metrics.json.gz", "fullsend-telemetry.jsonl.gz"],
        )

    def test_a_model_with_no_usage_records_zero_requests(self):
        metrics = dict(FULLSEND_METRICS, per_model_usage={
            **FULLSEND_METRICS["per_model_usage"],
            "claude-haiku-5-5": {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
        })
        (self.run_dir / "metrics.json").write_text(json.dumps(metrics))
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        self.assertEqual(self.usage(out)["by_model"]["claude-haiku-5-5"]["api_requests"], 0)

    def test_fullsend_run_dates_come_from_the_span_log(self):
        def span(start, end, parent="d6fc0935c0c1e18e"):
            return {"name": "execute_tool Bash", "parentSpanId": parent,
                    "startTimeUnixNano": start, "endTimeUnixNano": end}

        lines = [
            {"resourceSpans": [{"scopeSpans": [{"spans": [span("1795666509386862219", "1795666509598926372")]}]}]},
            # the root span: written after the post-script, so never counted
            {"resourceSpans": [{"scopeSpans": [{"spans": [
                span("1795666000000000000", "1795668000000000000", parent="")]}]}]},
            # the collector wrapper, an earlier start, a later end, and values to ignore
            {"ts": "2026-11-26T04:15:00Z", "path": "/v1/traces", "payload": {"resourceSpans": [
                {"scopeSpans": [{"spans": [span("1795666471081572751", "1795666488526293396"),
                                           span("not a number", "0"), "not a span"]}]}]}},
            {"resourceSpans": [{"scopeSpans": [{"spans": [span(1795667000000000000, 1795667100123456789)]}]}]},
        ]
        (self.run_dir / "run-telemetry.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual(usage["source"], "fullsend-metrics")
        self.assertEqual((usage["started_at"], usage["finished_at"]),
                         ("2026-11-26T04:14:31.081Z", "2026-11-26T04:25:00.123Z"))

    def test_malformed_span_lines_lose_only_the_dates(self):
        lines = [{"resourceSpans": 5}, {"resourceSpans": [{"scopeSpans": 7}]},
                 {"resourceSpans": [{"scopeSpans": [{"spans": True}]}]}, [1, 2], "text"]
        (self.run_dir / "run-telemetry.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n" + "[" * 10**6 + "]" * 10**6 + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual((usage["source"], usage["totals"]["cost_usd"]), ("fullsend-metrics", 7.720254))
        self.assertEqual((usage["started_at"], usage["finished_at"]), (None, None))
        self.assertEqual(sorted(usage["raw"]), ["raw/fullsend-metrics.json.gz", "raw/fullsend-telemetry.jsonl.gz"])

    def write_spans(self, *spans):
        (self.run_dir / "run-telemetry.jsonl").write_text("".join(
            json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}) + "\n" for span in spans))

    def test_root_spans_alone_leave_the_dates_unknown(self):
        # both parentless forms: no parentSpanId at all, and an empty one
        self.write_spans({"name": "run", "startTimeUnixNano": "1795666000000000000",
                          "endTimeUnixNano": "1795668000000000000"},
                         {"name": "run", "parentSpanId": "", "startTimeUnixNano": "1795666000000000000",
                          "endTimeUnixNano": "1795668000000000000"})
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        self.assertEqual((self.usage(out)["started_at"], self.usage(out)["finished_at"]), (None, None))

    def test_a_start_after_the_end_leaves_the_dates_unknown(self):
        # malformed spans: the only valid start comes after the only valid end
        self.write_spans({"parentSpanId": "ab", "startTimeUnixNano": "1795667000000000000",
                          "endTimeUnixNano": "bad"},
                         {"parentSpanId": "ab", "startTimeUnixNano": "bad",
                          "endTimeUnixNano": "1795666000000000000"})
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        self.assertEqual((self.usage(out)["started_at"], self.usage(out)["finished_at"]), (None, None))

    def test_span_dates_without_metrics_have_no_source(self):
        (self.run_dir / "metrics.json").unlink()
        self.write_spans({"parentSpanId": "ab", "startTimeUnixNano": "1795666509386862219",
                          "endTimeUnixNano": "1795666509598926372"})
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual((usage["source"], usage["totals"]), (None, None))
        self.assertEqual((usage["started_at"], usage["finished_at"]),
                         ("2026-11-26T04:15:09.386Z", "2026-11-26T04:15:09.598Z"))

    def test_fullsend_output_with_span_dates_is_deterministic(self):
        self.write_spans({"parentSpanId": "ab", "startTimeUnixNano": "1795666509386862219",
                          "endTimeUnixNano": "1795666509598926372"})
        first, second = self.tmp / "a", self.tmp / "b"
        for out in (first, second):
            self.bundle.write_bundle(str(out), "p", run_id="r", fullsend_run_dir=str(self.run_dir))
        self.assertIsNotNone(self.usage(first)["started_at"])
        for name in ("usage.json", "raw/fullsend-metrics.json.gz", "raw/fullsend-telemetry.jsonl.gz"):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_an_over_deep_credential_file_does_not_stop_the_bundle(self):
        credentials = self.tmp / "credentials.json"
        credentials.write_text("[" * 10**6 + "]" * 10**6)  # balanced and deep: RecursionError
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(credentials)
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        self.assertEqual(self.usage(out)["source"], "fullsend-metrics")

    def test_claude_otel_dates_are_never_taken_from_spans(self):
        request = log_record("api_request", 1, model="claude-opus-5-5", cost_usd=0.5, request_id="r1")
        request["attributes"] = [a for a in request["attributes"] if a["key"] != "event.timestamp"]
        self.otel.write_text(otel_line(request) + "\n")
        span = {"name": "agent", "parentSpanId": "ab", "startTimeUnixNano": "1795666509386862219",
                "endTimeUnixNano": "1795666509598926372"}
        (self.run_dir / "run-telemetry.jsonl").write_text(
            json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual(usage["source"], "claude-otel")
        self.assertEqual((usage["started_at"], usage["finished_at"]), (None, None))

    def test_a_span_log_without_times_leaves_the_dates_unknown(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual((usage["started_at"], usage["finished_at"]), (None, None))

    def test_claude_otel_wins_when_both_sources_exist(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertEqual(usage["source"], "claude-otel")
        self.assertEqual(len(usage["raw"]), 3)

    def test_no_source_still_writes_usage_json(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.tmp / "absent.jsonl"))
        usage = self.usage(out)
        self.assertEqual(list(usage), USAGE_KEYS)
        self.assertIsNone(usage["source"])
        self.assertIsNone(usage["totals"])
        self.assertEqual(usage["raw"], {})
        self.assertEqual([p.name for p in out.iterdir()], ["usage.json"])

    def test_output_is_deterministic_and_replaces_the_folder(self):
        first, second = self.tmp / "a", self.tmp / "b"
        self.bundle.write_bundle(str(first), "p", run_id="r", otel_log=str(self.otel))
        (second / "stale").mkdir(parents=True)
        self.bundle.write_bundle(str(second), "p", run_id="r", otel_log=str(self.otel))
        self.assertFalse((second / "stale").exists())
        for name in ("usage.json", "raw/claude-otel.jsonl.gz"):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_ci_fields_come_from_gitlab_variables(self):
        os.environ.update(
            CI_PROJECT_PATH="g/p",
            CI_PIPELINE_ID="7",
            CI_JOB_ID="9",
            CI_JOB_NAME="job",
            CI_JOB_URL="https://gitlab.com/g/p/-/jobs/9",
        )
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        self.assertEqual(
            self.usage(out)["ci"],
            {
                "project": "g/p",
                "pipeline_id": "7",
                "job_id": "9",
                "job_name": "job",
                "job_url": "https://gitlab.com/g/p/-/jobs/9",
            },
        )

    def test_unparseable_metrics_store_no_raw_copy(self):
        (self.run_dir / "metrics.json").write_text("{broken")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        usage = self.usage(out)
        self.assertIsNone(usage["source"])
        self.assertNotIn("raw/fullsend-metrics.json.gz", usage["raw"])
        self.assertFalse((out / "raw" / "fullsend-metrics.json.gz").exists())
        self.assertIn("raw/fullsend-telemetry.jsonl.gz", usage["raw"])

    def test_cli(self):
        out = self.tmp / "telemetry"
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--out",
                str(out),
                "--pipeline",
                "p",
                "--run-id",
                "r",
                "--otel-log",
                str(self.otel),
            ],
            check=False,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items()},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.usage(out)["run_id"], "r")
        self.assertIsNone(self.usage(out)["org"])

    def test_org_is_recorded_right_after_the_pipeline(self):
        out = self.tmp / "telemetry"
        usage = self.bundle.write_bundle(str(out), "p", run_id="r", otel_log=str(self.otel), org="rhai")
        self.assertEqual(usage["org"], "rhai")
        written = self.usage(out)
        self.assertEqual(written["org"], "rhai")
        self.assertEqual(list(written), USAGE_KEYS)
        keys = list(written)
        self.assertEqual(keys.index("org"), keys.index("pipeline") + 1)

    def test_absent_or_empty_org_is_null(self):
        for kwargs in ({}, {"org": None}, {"org": ""}):
            with self.subTest(**kwargs):
                out = self.tmp / "telemetry"
                with mock.patch("sys.stderr") as stderr:
                    self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), **kwargs)
                self.assertIsNone(self.usage(out)["org"])
                self.assertNotIn("--org", "".join(str(c) for c in stderr.write.call_args_list))

    def test_a_malformed_org_is_null_with_a_warning_that_does_not_echo_it(self):
        for bad in ("Bad Org", "rhai;rm", "RHAI", "-rhai", "a" * 65, "rhai\n", 2024):
            with self.subTest(org=bad):
                out = self.tmp / "telemetry"
                with mock.patch("sys.stderr") as stderr:
                    self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), org=bad)
                warned = "".join(c.args[0] for c in stderr.write.call_args_list)
                self.assertIn("--org is not a plain lowercase identifier; not recorded", warned)
                self.assertNotIn(str(bad).strip(), warned)
                usage = self.usage(out)
                self.assertIsNone(usage["org"])
                if isinstance(bad, str) and bad.strip() != "rhai":
                    self.assertNotIn(bad, (out / "usage.json").read_text())

    def test_cli_records_org(self):
        out = self.tmp / "telemetry"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--out", str(out), "--pipeline", "p", "--org", "rhai",
             "--otel-log", str(self.otel)],
            check=False,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items()},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.usage(out)["org"], "rhai")

    def test_cli_drops_a_malformed_org(self):
        out = self.tmp / "telemetry"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--out", str(out), "--pipeline", "p", "--org", "Bad Org"],
            check=False,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items()},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.usage(out)["org"])
        self.assertIn("--org is not a plain lowercase identifier", result.stderr)
        self.assertNotIn("Bad Org", result.stderr + result.stdout)

    def test_stored_logs_keep_numbers_and_ids_but_not_content(self):
        secret = "do-not-store-this-text"
        content = [
            attr("event.name", "tool_result"),
            attr("tool_name", "Bash"),
            attr("session.id", "s1"),
            attr("duration_ms", "92"),
            attr("tool_input", '{"command": "echo ' + secret + '"}'),
            attr("tool_parameters", secret),
            attr("prompt", secret),
            {"key": "success", "value": {"boolValue": True}},
            {"key": "anything_new", "value": {"stringValue": secret}},
        ]
        record = {"attributes": content, "body": {"stringValue": secret}}
        span = {
            "name": "tool",
            "attributes": [attr("full_command", secret), attr("gen_ai.tool.name", "Bash")],
            "events": [{"name": "tool.output", "attributes": [attr("output", secret)]}],
            "status": {"code": 2, "message": secret},
        }
        line = {
            "ts": "2026-11-13T10:00:00Z",
            "path": "/v1/logs",
            "payload": {
                "resourceLogs": [{"scopeLogs": [{"logRecords": [record]}]}],
                "resourceSpans": [{"scopeSpans": [{"spans": [span]}]}],
            },
        }
        self.otel.write_text(json.dumps(line) + "\n" + otel_line(REQ_A) + "\n")
        (self.run_dir / "run-telemetry.jsonl").write_text(
            json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}) + "\n"
        )
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), fullsend_run_dir=str(self.run_dir))
        for name in ("claude-otel.jsonl.gz", "fullsend-telemetry.jsonl.gz"):
            with gzip.open(out / "raw" / name, "rt") as handle:
                stored = handle.read()
            self.assertNotIn(secret, stored, name)
        with gzip.open(out / "raw" / "claude-otel.jsonl.gz", "rt") as handle:
            first = json.loads(handle.readline())
        kept = first["payload"]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(
            [a["key"] for a in kept["attributes"]],
            ["event.name", "tool_name", "session.id", "duration_ms", "success"],
        )
        usage = self.usage(out)
        # 4 attributes + the body (log record); the span's free-text name, 2 attributes
        # and its status message.
        self.assertEqual(usage["raw"]["raw/claude-otel.jsonl.gz"]["removed_attributes"], 9)
        self.assertEqual(usage["totals"]["cost_usd"], 0.5)  # totals use the original log

    def test_log_without_api_requests_has_no_usage_rather_than_zero(self):
        self.otel.write_text(json.dumps({"ts": "t", "path": "/v1/logs", "payload": {}}) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        usage = self.usage(out)
        self.assertIsNone(usage["source"])
        self.assertIsNone(usage["totals"])
        self.assertIn("raw/claude-otel.jsonl.gz", usage["raw"])

    def test_empty_otel_log_falls_back_to_fullsend_metrics(self):
        self.otel.write_text("")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel), fullsend_run_dir=str(self.run_dir))
        self.assertEqual(self.usage(out)["source"], "fullsend-metrics")

    def test_a_failed_write_keeps_the_previous_folder(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", run_id="r", otel_log=str(self.otel))
        before = (out / "usage.json").read_bytes()
        failing = mock.patch.object(self.bundle, "_ci", side_effect=OSError("disk full"))
        with failing, self.assertRaises(OSError):
            self.bundle.write_bundle(str(out), "p", run_id="other", otel_log=str(self.otel))
        self.assertEqual((out / "usage.json").read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.name.startswith(".")), [])

    def test_numbers_in_strings(self):
        self.assertEqual(self.bundle._number("42"), 42)
        self.assertEqual(self.bundle._number("1e-07"), 1e-07)
        self.assertEqual(self.bundle._number("0.5"), 0.5)
        self.assertIsNone(self.bundle._number("n/a"))
        self.assertIsNone(self.bundle._number(True))

    def stored_lines(self, out, name="claude-otel.jsonl.gz"):
        with gzip.open(out / "raw" / name, "rt") as handle:
            return [json.loads(line) for line in handle]

    def test_numeric_strings_are_kept_only_for_measurement_keys(self):
        record = {
            "attributes": [
                attr("event.name", "user_prompt"),
                attr("prompt", "4242"),  # a prompt that is only a number is still content
                attr("tool_input", "17"),
                attr("prompt_length", "4"),
                attr("duration_ms", "92"),
                attr("cache_read_tokens", "100"),
                attr("num_hooks", "3"),
                {"key": "anything", "value": {"intValue": 5}},  # not a known key
            ]
        }
        self.otel.write_text(otel_line(record) + "\n" + otel_line(REQ_A) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        first = self.stored_lines(out)[0]
        kept = first["payload"]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(
            [a["key"] for a in kept["attributes"]],
            [
                "event.name",
                "prompt_length",
                "duration_ms",
                "cache_read_tokens",
                "num_hooks",
            ],
        )

    def test_stored_records_keep_only_otlp_fields_and_known_names(self):
        secret = "free text that must not be stored"
        span = {
            "name": "claude_code.tool",
            "traceId": "a" * 32,
            "spanId": "b" * 16,
            "traceState": secret,
            "notAnOtlpField": secret,
            "events": [{"name": secret, "attributes": []}, {"name": "tool.output"}],
            "status": {"code": 1, "message": secret},
        }
        spans = [span, {"name": "execute_tool Bash"}, {"name": "execute_tool ls -la /etc"}]
        line = {
            "resourceSpans": [
                {
                    "resource": {"attributes": [attr("service.name", "claude-code")]},
                    "scopeSpans": [
                        {
                            "scope": {
                                "name": "com.anthropic.claude_code.tracing",
                                "version": "2.1.186",
                            },
                            "spans": spans,
                        },
                        {"scope": {"name": secret, "version": secret}, "spans": []},
                    ],
                }
            ],
            "unknownTopLevel": {"text": secret},
        }
        (self.run_dir / "run-telemetry.jsonl").write_text(json.dumps(line) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        stored = self.stored_lines(out, "fullsend-telemetry.jsonl.gz")[0]
        self.assertNotIn(secret, json.dumps(stored))
        self.assertEqual(list(stored), ["resourceSpans"])
        scopes = stored["resourceSpans"][0]["scopeSpans"]
        self.assertEqual(scopes[0]["scope"], {"name": "com.anthropic.claude_code.tracing", "version": "2.1.186"})
        self.assertEqual(scopes[1]["scope"], {"name": "redacted"})
        kept = scopes[0]["spans"]
        self.assertEqual([s["name"] for s in kept], ["claude_code.tool", "execute_tool Bash", "redacted"])
        self.assertEqual(
            kept[0],
            {
                "name": "claude_code.tool",
                "traceId": "a" * 32,
                "spanId": "b" * 16,
                "events": [{"name": "redacted", "attributes": []}, {"name": "tool.output"}],
                "status": {"code": 1},
            },
        )

    def test_retried_batch_is_counted_once(self):
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        totals = self.usage(out)["totals"]
        self.assertEqual((totals["api_requests"], totals["tool_calls"], totals["user_prompts"]), (2, 2, 1))

    def test_metrics_json_is_stored_as_usage_fields_only(self):
        metrics = dict(FULLSEND_METRICS)
        metrics.update(
            runtime_source="/builds/group/project/.fullsend-state/1/config.yaml",
            override_source="--model flag",
            unexpected={"text": "free text"},
            model="claude-opus-5-5",
        )
        (self.run_dir / "metrics.json").write_text(json.dumps(metrics))
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        stored = self.stored_lines(out, "fullsend-metrics.json.gz")[0]
        self.assertEqual(
            sorted(stored),
            [
                "model",
                "num_turns",
                "per_model_usage",
                "token_usage",
                "tool_calls",
                "total_cost_usd",
            ],
        )
        self.assertEqual(stored["model"], "claude-opus-5-5")
        self.assertEqual(stored["token_usage"]["reasoning"], 54968)

    def test_names_and_numbers_in_metrics_are_validated(self):
        credential = "user:" + "tok3n@gitlab.example.com"
        metrics = dict(FULLSEND_METRICS)
        metrics.update(
            model=credential,
            requested_model="https://gitlab.example.com/x",
            runtime="claude",
            requested_runtime="claude-opus-4-5@20251101",
            num_turns="free-text",  # identifier-shaped text in a number field
            iterations="3",
            per_model_usage={
                **FULLSEND_METRICS["per_model_usage"],
                credential: {"requests": 1, "cost_usd": 0.1},
                "us.anthropic.claude-sonnet-4-5-v1:0": {"requests": 1, "cost_usd": 0.1},
            },
        )
        (self.run_dir / "metrics.json").write_text(json.dumps(metrics))
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        stored = self.stored_lines(out, "fullsend-metrics.json.gz")[0]
        self.assertNotIn("tok3n", json.dumps(stored))
        self.assertNotIn("tok3n", (out / "usage.json").read_text())
        self.assertIsNone(stored["model"])
        self.assertIsNone(stored["requested_model"])
        self.assertEqual(stored["runtime"], "claude")
        self.assertEqual(stored["requested_runtime"], "claude-opus-4-5@20251101")
        self.assertIsNone(stored["num_turns"])
        self.assertEqual(stored["iterations"], 3)
        expected_models = ["claude-opus-5-5", "us.anthropic.claude-sonnet-4-5-v1:0"]
        self.assertEqual(sorted(stored["per_model_usage"]), expected_models)
        self.assertEqual(sorted(self.usage(out)["by_model"]), expected_models)

    def test_ci_values_that_are_not_gitlab_formats_are_dropped(self):
        os.environ.update(
            CI_PROJECT_PATH="g/p",
            CI_PIPELINE_ID="7; echo hi",
            CI_JOB_ID="9",
            CI_JOB_URL="javascript:alert(1)",
        )
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        self.assertEqual(
            self.usage(out)["ci"],
            {
                "project": "g/p",
                "pipeline_id": None,
                "job_id": "9",
                "job_name": None,
                "job_url": None,
            },
        )

    def test_attributes_and_bodies_are_rebuilt_from_validated_values(self):
        secret = "confidential customer text"
        record = {
            "attributes": [
                {"key": "success", "value": {"boolValue": secret}},  # wrong type
                {"key": "has_mcp", "value": {"boolValue": True}, "extra": secret},  # sibling field
                {"key": "cost_usd", "value": {"doubleValue": secret}},
                {"key": "exit_code", "value": {"intValue": secret}},
                {"key": "attempt", "value": {"intValue": "3"}},
                {"key": "request_id", "value": {"stringValue": "https://u:" + "p@host/x"}},
                {"key": "cicd.pipeline.run.url.full", "value": {"stringValue": "https://gitlab.com/g/p/-/pipelines/1"}},
                {
                    "key": "cicd.pipeline.run.url.full",
                    "value": {"stringValue": "https://tok@gitlab.com/g/p?x=" + secret},
                },
                {"key": "model", "value": {"stringValue": "has spaces " + secret}},
            ],
            "body": {"stringValue": "claude_code.api_request", "extra": secret},
            "timeUnixNano": secret,
            "kind": secret,
            "flags": 1,
        }
        self.otel.write_text(otel_line(record) + "\n" + otel_line(REQ_A) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        first = self.stored_lines(out)[0]
        self.assertNotIn(secret, json.dumps(first))
        self.assertNotIn("p@host", json.dumps(first))
        kept = first["payload"]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(
            kept["attributes"],
            [
                {"key": "has_mcp", "value": {"boolValue": True}},
                {"key": "attempt", "value": {"intValue": "3"}},
                {"key": "cicd.pipeline.run.url.full", "value": {"stringValue": "https://gitlab.com/g/p/-/pipelines/1"}},
            ],
        )
        self.assertEqual(kept["body"], {"stringValue": "claude_code.api_request"})
        self.assertEqual(sorted(kept), ["attributes", "body", "flags"])

    def test_unknown_attribute_keys_are_dropped_whatever_the_value(self):
        secret = "confidential merger plan"
        record = {
            "attributes": [
                attr("event.name", "tool_result"),
                {"key": secret, "value": {"boolValue": True}},
                {"key": secret, "value": {"intValue": 1}},
                {"key": secret, "value": {"doubleValue": 1.5}},
                {"key": secret, "value": {"stringValue": "12"}},
                # measurement-looking keys are not enough: only the listed names
                {"key": secret.replace(" ", "_") + "_tokens", "value": {"stringValue": "12"}},
                {"key": "num_" + secret.replace(" ", "_"), "value": {"intValue": 3}},
                {"key": "has_hooks", "value": {"boolValue": False}},
                {"key": "duration_ms", "value": {"doubleValue": 1.5}},
            ]
        }
        self.otel.write_text(otel_line(record) + "\n" + otel_line(REQ_A) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        first = self.stored_lines(out)[0]
        self.assertNotIn("merger", json.dumps(first))
        kept = first["payload"]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual([a["key"] for a in kept["attributes"]], ["event.name", "has_hooks", "duration_ms"])

    def test_usage_json_takes_only_valid_model_names_and_timestamps(self):
        secret = "confidential merger plan"
        bad = log_record("api_request", 5, model=secret, cost_usd=0.1, request_id="r5")
        for item in bad["attributes"]:
            if item["key"] == "event.timestamp":
                item["value"] = {"stringValue": secret}
        self.otel.write_text(otel_line(REQ_A, bad) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        usage = self.usage(out)
        self.assertNotIn("merger", (out / "usage.json").read_text())
        self.assertEqual(sorted(usage["by_model"]), ["claude-opus-5-5", "unknown"])
        self.assertEqual(usage["totals"]["api_requests"], 2)  # still counted
        self.assertEqual((usage["started_at"], usage["finished_at"]), ("2026-11-13T10:00:01.000Z",) * 2)

        metrics = dict(FULLSEND_METRICS, per_model_usage={
            **FULLSEND_METRICS["per_model_usage"], secret: {"requests": 1, "cost_usd": 0.1}})
        (self.run_dir / "metrics.json").write_text(json.dumps(metrics))
        out = self.tmp / "telemetry-fs"
        self.bundle.write_bundle(str(out), "p", fullsend_run_dir=str(self.run_dir))
        self.assertNotIn("merger", (out / "usage.json").read_text())
        self.assertEqual(sorted(self.usage(out)["by_model"]), ["claude-opus-5-5"])

    def test_a_ci_secret_in_an_allowed_field_drops_that_raw_file(self):
        token = "glpat-AbCdEf0123456789"
        os.environ["RESULTS_PUSH_TOKEN"] = token
        leak = log_record("api_request", 9, model="claude-opus-5-5", cost_usd=0.1, request_id=token)
        self.otel.write_text(otel_line(leak) + "\n")
        out = self.tmp / "telemetry"
        self.bundle.write_bundle(str(out), "p", otel_log=str(self.otel))
        usage = self.usage(out)
        self.assertNotIn("raw/claude-otel.jsonl.gz", usage["raw"])
        self.assertFalse((out / "raw").exists())
        self.assertEqual(usage["source"], "claude-otel")  # totals still come from the log
        self.assertNotIn(token, (out / "usage.json").read_text())

    def test_secret_values_follow_the_redaction_rule(self):
        env = {
            "JIRA_TOKEN": "jira-token-123",
            "JIRA_USER": "bot",
            "SHORT_TOKEN": "abc",
            "PLAIN_VALUE": "visible-value-1",
            "RESULTS_PUSH_TOKEN": "push-token-123",
        }
        values = {v.decode() for v in self.bundle._secret_values(env)}
        self.assertIn("jira-token-123", values)
        self.assertIn("push-token-123", values)
        self.assertNotIn("abc", values)
        self.assertNotIn("visible-value-1", values)
        self.assertIn(base64.b64encode(b"bot:jira-token-123").decode(), values)
        self.assertIn(base64.b64encode(b"oauth2:push-token-123").decode(), values)


if __name__ == "__main__":
    unittest.main()
