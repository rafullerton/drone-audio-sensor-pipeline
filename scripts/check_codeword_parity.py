#!/usr/bin/env python3
"""Drift guard: the site->codeword map is duplicated in two separate services
(ingest and admin have no shared import — different Docker build contexts), so
this asserts the two ``SITE_CODEWORDS`` dicts are identical. Run in CI
(python-check.yml) and locally. Exits non-zero on any mismatch.

This is the interim guard; the real fix (a single shared module both services
COPY at build) is deferred to the repo reorg that touches build contexts. Until
then: to add/rename a site, edit BOTH files and this guard keeps them honest.
"""
from __future__ import annotations

import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCES = {
    "ingest": ROOT / "ingest" / "src" / "ingest" / "codewords.py",
    "admin": ROOT / "admin" / "src" / "admin" / "site.py",
}


def extract_map(path: pathlib.Path) -> dict[str, str]:
    """Pull the SITE_CODEWORDS dict literal out of a source file via AST, without
    importing the module (avoids executing each service's dependency graph)."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SITE_CODEWORDS" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise SystemExit(f"SITE_CODEWORDS not found in {path}")


def main() -> int:
    maps = {name: extract_map(p) for name, p in SOURCES.items()}
    a, b = maps["ingest"], maps["admin"]
    if a == b:
        print(f"OK: SITE_CODEWORDS in sync across {len(SOURCES)} services ({len(a)} sites)")
        return 0
    only_ingest = {k: v for k, v in a.items() if a.get(k) != b.get(k)}
    only_admin = {k: v for k, v in b.items() if b.get(k) != a.get(k)}
    print("DRIFT: ingest/codewords.py and admin/site.py SITE_CODEWORDS disagree", file=sys.stderr)
    if only_ingest:
        print(f"  ingest has (differs/extra): {only_ingest}", file=sys.stderr)
    if only_admin:
        print(f"  admin has (differs/extra):  {only_admin}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
