#!/usr/bin/env python
"""XYZ-merge parity (Python side) — docs/plans/parallelization-cleanup.md §5.3.

`join` merges parts with the Python libaarhusxyz.XYZ(*xyzs) (pd.concat); the frontend
assembles a whole-survey view with the JS merge (_mergeXYZObjects). Both are pinned to ONE
golden fixture so they can never silently diverge on real data. This asserts the PYTHON
merge equals the golden; the JS side asserts the same fixture
(frontend/src/datamodel/xyzMergeParity.test.js). The fixture was generated from this very
Python merge, so this test also guards it against a libaarhusxyz regression.

Scope: the measured DATA columns (flightlines data + layer_data), where the contract is
identical — ordered concatenation with NaN-filled column/layer unions. `null` in the
fixture encodes NaN.

Run with:  python -m pytest backend/test_xyz_merge_parity.py -q
"""

import json
import math
import os

import numpy as np
import pandas as pd
from libaarhusxyz import XYZ

FIXTURE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "frontend", "src", "datamodel", "__fixtures__", "xyzMergeParity.json")


def _to_xyz(spec):
    fl = pd.DataFrame({k: np.array(v, dtype=float) for k, v in spec["flightlines"].items()})
    ld = {name: pd.DataFrame({int(k): np.array(v, dtype=float) for k, v in cols.items()})
          for name, cols in spec["layer_data"].items()}
    return XYZ({"flightlines": fl, "layer_data": ld, "model_info": dict(spec["model_info"])})


def _col_eq(actual, expected):
    actual = list(actual)
    assert len(actual) == len(expected)
    for a, e in zip(actual, expected):
        if e is None:
            assert isinstance(a, float) and math.isnan(a), f"expected NaN, got {a!r}"
        else:
            assert abs(a - e) < 1e-12, f"{a!r} != {e!r}"


def test_python_merge_matches_golden():
    fixture = json.load(open(FIXTURE))
    merged = XYZ(*[_to_xyz(s) for s in fixture["inputs"]])
    exp = fixture["expected"]

    for col, expected in exp["flightlines"].items():
        _col_eq(merged.flightlines[col].tolist(), expected)

    for name, cols in exp["layer_data"].items():
        df = merged.layer_data[name]
        for idx, expected in cols.items():
            _col_eq(df[int(idx)].tolist(), expected)
