#!/usr/bin/env python3
"""Select a numbered RHOAI release using numeric directory-name ordering."""

import argparse
import json
import re
import sys
from pathlib import Path

RELEASE = re.compile(r"rhoai-([0-9]+(?:\.[0-9]+)*)(?:-([A-Za-z0-9._-]+))?")


def latest_release(names):
    candidates = [name for name in names if isinstance(name, str) and RELEASE.fullmatch(name)]
    if not candidates:
        raise ValueError("no numbered RHOAI release directories found")

    def key(name):
        # Newest version wins, shipped or not. Version components compare as
        # numbers. At the same version, a bare GA name (rhoai-3.7) outranks its
        # suffixed early-access siblings (rhoai-3.7-ea.N), whose suffixes
        # compare with numbers as numbers. The name breaks any remaining tie so
        # the result never depends on input order.
        version, suffix = RELEASE.fullmatch(name).groups()
        numbers = tuple(int(part) for part in version.split("."))
        if suffix is None:
            stage = (1,)
        else:
            stage = (0, tuple((1, int(part)) if part.isdigit() else (0, part)
                              for part in re.split(r"([0-9]+)", suffix) if part))
        return numbers, stage, name

    return max(candidates, key=key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path)
    source.add_argument("--github-json", action="store_true")
    args = parser.parse_args()
    if args.directory:
        names = [path.name for path in args.directory.iterdir() if path.is_dir() and not path.is_symlink()]
    else:
        entries = json.load(sys.stdin)
        if not isinstance(entries, list):
            raise ValueError("expected a GitHub directory listing")
        names = [entry.get("name") for entry in entries if isinstance(entry, dict) and entry.get("type") == "dir"]
    print(latest_release(names))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(f"Architecture release selection failed: {error}")
