#!/usr/bin/env python3
"""Convert the portable JSON template bundle (template.json) to the .npz the
GANON loader expects.

template.json is a custom JSON serialization of the original template.npz:

  d["arrays"] = {"names": <ser>, "arrays": <ser>}
  <ser>       = {"container_dtype", "container_shape",
                 "value": {"__kind__": "ndarray_object", "shape", "items": [...]}}
  items nodes = {"__kind__": "list"|"ndarray_object", "items": [...]}  (recursive)
                | plain str / float

We deserialize the two arrays (template names + template spectrograms), rebuild the
``{name: np.ndarray}`` bank, and round-trip it through the package's own
``save_template_bank`` so the on-disk shape matches ``load_template_bank`` exactly.

  python json_to_npz.py template.json template.npz
"""
from __future__ import annotations

import json
import sys

import numpy as np

from template_bank_io import save_template_bank


def _deser(node):
    """Recursively decode a serialized node into plain python (lists / scalars)."""
    if isinstance(node, dict) and "__kind__" in node:
        return [_deser(x) for x in node.get("items", [])]
    if isinstance(node, list):
        return [_deser(x) for x in node]
    return node


def _top_array(ser: dict) -> list:
    """Decode a top-level serialized ndarray ({container_*, value}) to a python list
    of its elements."""
    value = ser["value"]
    return [_deser(x) for x in value.get("items", [])]


def convert(src: str, dst: str) -> int:
    d = json.load(open(src))
    arrays = d["arrays"]
    if not (isinstance(arrays, dict) and "names" in arrays and "arrays" in arrays):
        raise SystemExit(f"unexpected template.json layout: {d.get('keys')!r}")
    names = _top_array(arrays["names"])     # e.g. ['roi_template_08']
    tmpls = _top_array(arrays["arrays"])    # e.g. [ 16x160 nested list ]
    if len(names) != len(tmpls):
        raise SystemExit(f"names ({len(names)}) != arrays ({len(tmpls)})")
    bank = {str(n): np.asarray(a, dtype=np.float64) for n, a in zip(names, tmpls)}
    shapes = {n: v.shape for n, v in bank.items()}
    save_template_bank(dst, bank)
    print(f"wrote {dst}: {len(bank)} templates {shapes} (from {d.get('source_file')})")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: json_to_npz.py <template.json> <template.npz>")
    raise SystemExit(convert(sys.argv[1], sys.argv[2]))
