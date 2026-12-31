#!/usr/bin/env -S python3 -I
"""Return the current skill's artifact to the case workspace between sandboxes."""

import filecmp
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory


def check_composition(source, staged, artifact, key):
    # apply_scores.py creates the review before the specialists finish. Only
    # the composer emits provenance. Treat it as data, never as paths to open.
    path = source.with_name(f"{key}-review-provenance.json")
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"Missing or unsafe review provenance for {key}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise SystemExit(f"Invalid review provenance for {key}") from error
    expected = {"path": artifact.as_posix(), "sha256": hashlib.sha256(staged.read_bytes()).hexdigest()}
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or manifest.get("policy") != "numeric-only-v1" or manifest.get("key") != key
            or manifest.get("review") != expected or not isinstance(manifest.get("reports"), dict)
            or set(manifest["reports"]) != {"feasibility", "testability", "scope", "architecture"}):
        raise SystemExit(f"Incomplete or mismatched review provenance for {key}")


def main():
    # Fullsend may call the post-script after a failed run with a result file.
    if os.environ.get("FULLSEND_AGENT_EXIT_CODE", "0") != "0":
        raise SystemExit("Skipping artifacts from a failed eval step")
    task = os.environ["FULLSEND_TASK"].split()
    if len(task) < 3 or "--dry-run" not in task[2:] or not re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", task[1]):
        raise SystemExit("Expected a dry-run strategy skill and a strategy ID")
    skill, key = task[:2]
    if skill == "/strategy-refine":
        artifact = Path("artifacts/strat-tasks") / f"{key}.md"
    elif skill == "/strategy-review":
        artifact = Path("artifacts/strat-reviews") / f"{key}-review.md"
    else:
        raise SystemExit("Unsupported eval skill")

    # REPO_DIR is the extracted sandbox tree. Never run code from it or
    # follow its links. Only the requested Markdown file crosses back.
    source = Path(os.environ["REPO_DIR"]) / artifact
    target = Path(os.environ["TARGET_REPO_DIR"]) / artifact
    for path in (source, target):
        if not path.is_absolute() or any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
            raise SystemExit(f"Unsafe eval artifact path for {artifact}")
    if not source.is_file() or not source.stat().st_size:
        raise SystemExit(f"Missing or empty eval artifact: {artifact}")
    if skill == "/strategy-refine" and filecmp.cmp(source, target, shallow=False):
        raise SystemExit("Refine left the staged stub unchanged")

    # The next step must see either the original stub or the complete result.
    with TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        shutil.copyfile(source, staged)
        if skill == "/strategy-review":
            check_composition(source, staged, artifact, key)
        staged.replace(target)


if __name__ == "__main__":
    main()
