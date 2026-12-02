#!/usr/bin/env python3
"""Append settings present in .env.example but missing from .env.

Existing lines are never changed or reordered. Only names are printed, never values.
"""
import argparse
import os
import re
import sys
from pathlib import Path

_NAME = re.compile(r"^([A-Z][A-Z0-9_]*)=")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--example", required=True, type=Path)
    ap.add_argument("--env", required=True, type=Path)
    args = ap.parse_args(argv)

    env_text = args.env.read_text(encoding="utf-8")
    present = {m.group(1) for ln in env_text.splitlines() if (m := _NAME.match(ln.lstrip()))}
    added, lines = [], []
    for ln in args.example.read_text(encoding="utf-8").splitlines():
        m = _NAME.match(ln)
        if m and m.group(1) not in present:
            added.append(m.group(1))
            present.add(m.group(1))
            lines.append(ln)
    if added:
        mode = args.env.stat().st_mode & 0o777
        sep = "" if not env_text or env_text.endswith("\n") else "\n"
        with args.env.open("a", encoding="utf-8") as fh:
            fh.write(sep + "\n# added from .env.example\n" + "\n".join(lines) + "\n")
        os.chmod(args.env, mode)
        print("\n".join(added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
