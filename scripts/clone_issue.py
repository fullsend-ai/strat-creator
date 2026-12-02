#!/usr/bin/env python3
"""Clone a Jira issue into a target project via REST API.

Replicates Jira's UI clone: creates a new issue with the same summary,
description, and priority, then links the two with a Cloners link.

Usage:
    python3 scripts/clone_issue.py RHAIRFE-1397 --target-project RHAISTRAT --issue-type Feature

Output (stdout):
    The new issue key (e.g. RHAISTRAT-1500)

Environment variables:
    JIRA_SERVER  Jira server URL
    JIRA_USER    Jira username/email
    JIRA_TOKEN   Jira API token
"""

import argparse
import sys

import type_registry
from jira_utils import (
    create_clone,
    create_issue_link,
    get_issue,
    get_project_versions,
    issue_type_name,
    require_env,
    target_version_field,
)
from strat_side_effects import OWNER_PREFIX

# The default work type, rfe-strategy: the issue type a clone gets, the fields it copies, the
# parent gate, the [DRAFT] prefix, the lock label it drops and the link it creates.
# For now: one type; resolve per call from source_key (type_registry.resolve(ids=[source_key]))
# once a second clones type ships. A self relation (initiative-strategy) must never clone: main()
# refuses a source key whose type has one.
_TYPES = type_registry.load()
_TYPE = _TYPES.get(type_registry.LEGACY_DEFAULT_TYPE)
_PARENT = _TYPE.get("inputs.0.parent_gate")
ISSUE_TYPE = _TYPE.get("identity.jira.issue_type")
TARGET_VERSION_FIELD = target_version_field()
# type.yaml names Target Versions by their default id; the configured field replaces it.
COPY_FIELDS = [TARGET_VERSION_FIELD if f == "customfield_10855" else f
               for f in _TYPE.get("inputs.0.copy_fields")]
DRAFT_PREFIX = _TYPE.get("conventions.summary_prefix.value")
LOCK_LABEL = _TYPE.get("pipeline.lock.label")
LINK_TYPE = _TYPE.get("inputs.0.relation.link_type")

# RFE-lifecycle labels describe the source RFE and mean nothing on a STRAT.
RFE_LABEL_PREFIX = "rfe-creator-"


def clone_labels(labels):
    """Source labels to copy onto the clone.

    Drops pipeline lock/ownership labels and rfe-creator-* labels, which
    agents could otherwise confuse with strat-creator-* gate labels.
    """
    return [label for label in labels
            if label != LOCK_LABEL
            and not label.startswith(OWNER_PREFIX)
            and not label.startswith(RFE_LABEL_PREFIX)]


def _resolve_parent_outcome(server, user, token, source_fields):
    """Return the source RFE's parent key if it's a valid, non-Closed Outcome."""
    parent = source_fields.get("parent")
    if not parent or not isinstance(parent, dict):
        print("No parent Outcome found on source RFE.", file=sys.stderr)
        return None

    parent_key = parent.get("key")
    if not isinstance(parent_key, str):
        print("Source parent key is missing or invalid, skipping.",
              file=sys.stderr)
        return None
    if not parent_key.startswith(tuple(_PARENT["key_prefixes"])):
        print(f"Source parent {parent_key} is not a RHAISTRAT Outcome, skipping.",
              file=sys.stderr)
        return None

    try:
        parent_issue = get_issue(server, user, token, parent_key,
                                 fields=["status", "issuetype"])
    except Exception as exc:
        print(f"Could not fetch parent Outcome {parent_key}: {exc}. Skipping.",
              file=sys.stderr)
        return None

    parent_fields = parent_issue.get("fields", {})
    issue_type = parent_fields.get("issuetype", {}).get("name", "")
    if issue_type != _PARENT["issue_type"]:
        print(f"Source parent {parent_key} is type '{issue_type}', not Outcome. Skipping.",
              file=sys.stderr)
        return None

    status = parent_fields.get("status", {}).get("name", "")
    if status in _PARENT["statuses_not"]:
        print(f"Source parent {parent_key} is Closed, skipping.",
              file=sys.stderr)
        return None

    print(f"Setting parent Outcome: {parent_key}", file=sys.stderr)
    return parent_key


def main():
    parser = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source_key", help="Source issue key (e.g. RHAIRFE-1397)")
    parser.add_argument("--target-project", required=True,
                        help="Target project key (e.g. RHAISTRAT)")
    parser.add_argument("--issue-type", default=ISSUE_TYPE,
                        help="Issue type in target project (default: Feature)")
    args = parser.parse_args()

    owner = _TYPES.detect(args.source_key, issue_type=lambda: issue_type_name(args.source_key, get_issue))
    if owner and owner.get("inputs.0.relation.kind", None) == "self":
        print(f"Error: {args.source_key} is a {owner.name} item, which runs on its own ticket; "
              "refusing to clone it.", file=sys.stderr)
        sys.exit(1)

    server, user, token = require_env()
    if not all([server, user, token]):
        print("Error: JIRA_SERVER, JIRA_USER, and JIRA_TOKEN required.",
              file=sys.stderr)
        sys.exit(2)

    source = get_issue(server, user, token, args.source_key,
                       fields=COPY_FIELDS)
    fields = source.get("fields", {})

    summary = fields.get("summary", "")
    if not summary.startswith(DRAFT_PREFIX):
        summary = f"{DRAFT_PREFIX}{summary}"
    description_adf = fields.get("description")
    priority_obj = fields.get("priority")
    priority = priority_obj.get("name", "Major") if isinstance(
        priority_obj, dict) else "Major"
    labels = clone_labels(fields.get("labels", []))
    components = [c["name"] for c in fields.get("components", [])
                  if isinstance(c, dict) and "name" in c]
    affects_versions = [v["name"] for v in fields.get("versions", [])
                        if isinstance(v, dict) and "name" in v]
    source_tv = [v for v in (fields.get(TARGET_VERSION_FIELD) or [])
                 if isinstance(v, dict) and "name" in v]
    target_versions = []
    if source_tv:
        tp_versions = get_project_versions(server, user, token,
                                           args.target_project)
        tv_by_name = {v["name"]: v["id"] for v in tp_versions}
        for v in source_tv:
            tid = tv_by_name.get(v["name"])
            if tid:
                target_versions.append({"id": tid})
            else:
                print(f"Target Version '{v['name']}' not found in "
                      f"{args.target_project}, omitting.", file=sys.stderr)

    parent_key = _resolve_parent_outcome(server, user, token, fields)

    new_key = create_clone(
        server, user, token,
        source_key=args.source_key,
        project=args.target_project,
        issue_type=args.issue_type,
        summary=summary,
        description_adf=description_adf,
        priority=priority,
        labels=labels,
        components=components,
        affects_versions=affects_versions,
        target_versions=target_versions,
        parent_key=parent_key,
    )

    # Cloners link: new issue "is cloned by" source (STRAT is the clone of the RFE)
    create_issue_link(server, user, token,
                      type_name=LINK_TYPE,
                      inward_key=new_key,
                      outward_key=args.source_key)

    print(new_key)


if __name__ == "__main__":
    main()
