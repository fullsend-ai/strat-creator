#!/usr/bin/env python3
"""Require a Claude Code runtime at or above the minimum qualified for the S1 hook/transcript adapter."""
import json
import os
import re
import subprocess
import sys

# Oldest runtime the S1 hook/transcript adapters were qualified against (PR #85
# native controls, 2026-10-16). Newer 2.x runtimes are accepted; a future major
# is refused until requalified.
MINIMUM_QUALIFIED_VERSION = (2, 1, 296)
MAXIMUM_QUALIFIED_MAJOR = 3


def _format(version):
    return ".".join(str(part) for part in version)


def check(version):
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:\s|$)", version.strip())
    if not match:
        raise ValueError(f"S1 requires Claude Code >= {_format(MINIMUM_QUALIFIED_VERSION)} (major < {MAXIMUM_QUALIFIED_MAJOR}); got {version.strip()!r}")
    parsed = (int(match[1]), int(match[2]), int(match[3]))
    if parsed < MINIMUM_QUALIFIED_VERSION or parsed[0] >= MAXIMUM_QUALIFIED_MAJOR:
        raise ValueError(f"S1 requires Claude Code >= {_format(MINIMUM_QUALIFIED_VERSION)} (major < {MAXIMUM_QUALIFIED_MAJOR}); got {version.strip()!r}")
    return _format(parsed)


def runtime_version():
    version = subprocess.run([os.environ.get("CLAUDE_BIN", "claude"), "--version"],
                             capture_output=True, text=True, check=True, timeout=5)
    return check(version.stdout)


def main():
    try:
        print(json.dumps({"claude_version": runtime_version(),
                          "minimum_qualified_version": _format(MINIMUM_QUALIFIED_VERSION)}))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
