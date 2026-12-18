#!/usr/bin/env python3
"""Find RHAISTRAT clones for an RHAIRFE issue.

Deterministic lookup — fetches the RFE's issuelinks from Jira and
returns only Cloners links to RHAISTRAT issues, with their status
and labels.

Usage:
    python3 scripts/find_strat_for_rfe.py RHAIRFE-442
    python3 scripts/find_strat_for_rfe.py RHAIRFE-442 --json

Output (text mode):
    RHAISTRAT-1284 status=New labels=strat-creator-rubric-pass,...
    RHAISTRAT-1578 status=New labels=strat-creator-rubric-pass,...

Output (json mode):
    [{"key": "RHAISTRAT-1284", "status": "New", "labels": [...],
      "gate_label": "strat-creator-rubric-pass",
      "gate_labels_present": ["strat-creator-rubric-pass"],
      "pipeline_made": true, "contradiction": null}]

    gate_label/gate_labels_present come from strat_label_gate.py's exact
    match; gate_label is null when no pipeline gate label is present.
    pipeline_made is true when the pipeline created the clone (the
    strat-creator-auto-created label or a strat-creator-clone-* marker).
    contradiction is null, or the message of jira_utils.clone_invalidated()
    when the clone's resolution contradicts its status (a resolution on a
    non-terminal status, or the field missing); such a clone stops its RFE
    for reconciliation, as batch discovery quarantines it.

Exit codes:
    0 — found one or more STRAT clones
    1 — no STRAT clones found
    2 — error (missing env vars, API failure)
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import type_registry
from jira_utils import clone_invalidated, foreign_issue_types, get_issue, pipeline_made, require_env
from strat_label_gate import pipeline_label_gate
from strat_side_effects import UncertainWrite

# The default work type's relation: the link type and the derived (RHAISTRAT-) key prefix.
# For now: one type; resolve per call from rfe_key (type_registry.resolve(ids=[rfe_key])) once a
# second clones type ships. A self relation (initiative-strategy) has no clone to find.
_TYPE = type_registry.load().get(type_registry.LEGACY_DEFAULT_TYPE)
LINK_TYPE = _TYPE.get("inputs.0.relation.link_type")
STRAT_PREFIX = _TYPE.write_prefix
OTHER_ISSUE_TYPES = foreign_issue_types(_TYPE)  # an Initiative linked with Cloners is no RFE's clone


def find_strat_clones(server, user, token, rfe_key):
    """Find all RHAISTRAT issues linked via Cloners to an RHAIRFE."""
    data = get_issue(server, user, token, rfe_key, fields=["issuelinks"])
    links = data.get("fields", {}).get("issuelinks", [])

    strat_keys = []
    for link in links:
        if link.get("type", {}).get("name") != LINK_TYPE:
            continue
        for direction in ("outwardIssue", "inwardIssue"):
            issue = link.get(direction, {})
            key = issue.get("key", "")
            if key.startswith(STRAT_PREFIX):
                strat_keys.append(key)

    if not strat_keys:
        return []

    results = []
    for key in strat_keys:
        strat_data = get_issue(server, user, token, key,
                               fields=["status", "labels", "issuetype", "resolution"])
        fields = strat_data.get("fields")
        if not isinstance(fields, dict):
            raise ValueError(f"{key}: Jira response has no fields object")
        if (fields.get("issuetype") or {}).get("name") in OTHER_ISSUE_TYPES:
            continue
        status = fields.get("status", {}).get("name", "Unknown")
        # No default: a missing labels field must fail the gate, not pass it.
        labels = fields.get("labels")
        try:
            gate = pipeline_label_gate(labels)
        except ValueError as error:
            raise ValueError(f"{key}: {error}") from error
        # The same consistency check batch discovery and create_clone apply; absent resolution fails closed.
        try:
            clone_invalidated(key, fields)
            contradiction = None
        except UncertainWrite as error:
            contradiction = str(error)
        results.append({"key": key, "status": status, "labels": labels,
                        "gate_label": gate["gate_label"],
                        "gate_labels_present": gate["gate_labels_present"],
                        "pipeline_made": pipeline_made(labels),
                        "contradiction": contradiction})

    return results


def main():
    parser = argparse.ArgumentParser(
        description="Find RHAISTRAT clones for an RHAIRFE")
    parser.add_argument("rfe_key", help="RHAIRFE issue key")
    parser.add_argument("--json", action="store_true",
                        help="Output as JSON")
    args = parser.parse_args()

    server, user, token = require_env()
    if not all([server, user, token]):
        print("Error: JIRA_SERVER, JIRA_USER, JIRA_TOKEN required.",
              file=sys.stderr)
        return 2

    try:
        results = find_strat_clones(server, user, token, args.rfe_key)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    if not results:
        if args.json:
            print("[]")
        else:
            print("none")
        return 1

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            labels_str = ",".join(r["labels"]) if r["labels"] else "(none)"
            print(f'{r["key"]} status={r["status"]} labels={labels_str}')

    return 0


if __name__ == "__main__":
    sys.exit(main())
