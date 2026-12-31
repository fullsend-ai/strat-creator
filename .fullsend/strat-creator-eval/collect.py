#!/usr/bin/env -S python3 -I
"""Return the current skill's artifact to the case workspace between sandboxes."""

import filecmp
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory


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
        staged.replace(target)


if __name__ == "__main__":
    main()
