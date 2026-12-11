#!/usr/bin/env python3
"""Emit the 48-board derivation set for the 20k-node base board.

Run with:  python3 -m tests.make_derivation_set [output_dir]

Writes ``derivations/der-NN.json`` (one patch per derived board) plus a
``manifest.json`` describing the set.  Each patch:

  * adds a unique node under ``/buses`` with a unique phandle,
  * references phandle 1 (the root interrupt parent) to exercise reference
    validation,
  * prunes every ``status="disabled"`` subtree,
  * stamps the root with a per-board index property.
"""

from __future__ import annotations

import json
import os
import sys

COUNT = 48
FIRST_PHANDLE = 0xE00000


def build_patch(index: int) -> dict:
    return {
        "base_path": "/buses",
        "prune_disabled": True,
        "ref_properties": [],
        "ops": [
            {
                "op": "add_node",
                "path": "/buses/extra@%x" % index,
                "properties": {
                    "phandle": [FIRST_PHANDLE + index],
                    "interrupt-parent": [1],
                    "board-index": [index],
                },
            },
            {
                "op": "set",
                "path": "/",
                "property": "derived-index",
                "value": [index],
            },
        ],
    }


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "tests/corpus"
    ddir = os.path.join(out, "derivations")
    os.makedirs(ddir, exist_ok=True)
    names = []
    for i in range(COUNT):
        name = "der-%02d" % i
        with open(os.path.join(ddir, name + ".json"), "w") as fh:
            json.dump(build_patch(i), fh, separators=(",", ":"))
        names.append(name)
    manifest = {
        "count": COUNT,
        "base": "large/base-20k.dtb",
        "patches": [name + ".json" for name in names],
        "first_phandle": FIRST_PHANDLE,
        "last_phandle": FIRST_PHANDLE + COUNT - 1,
    }
    with open(os.path.join(ddir, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=2)
    print("wrote %d derivation patches to %s" % (COUNT, ddir))


if __name__ == "__main__":
    main()
