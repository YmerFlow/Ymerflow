#!/usr/bin/env python
"""Pass-C (inversion fan-out capability) tests — docs/plans/parallelization-cleanup.md §2.1.

The coordinator's fan-out decision lives in `backend.models.process._should_fan_out`
(called by `ProcessVersion._fanout_fragments` once the input manifests are read). It
maps the process type's `x-fragmentable` capability + the per-run params + the input
shape to a whole-vs-fan-out verdict. Pass C gives inversion the `either` capability with
whole-survey as the default, so these assert:

  * `either` with the `per_part` param defaulting to whole AND a non-gridded
    (flightline) input → whole run (no fan-out) — an existing inversion stays ONE job.
  * `either` with `per_part` set → fans out (per flightline).
  * a GRIDDED input (parts carrying `gridding.bbox`) → fans out regardless of the
    whole default (the SCI per-cell flow).
  * parts-only still always fans out; whole-only / absent never does.

Pure-function tests — no DB, no storage.

Run with:  python -m pytest backend/test_inversion_fanout.py -q
"""

from backend.models.process import _should_fan_out, _input_is_gridded


# ── input manifest fixtures ──────────────────────────────────────────────────────
# A line-partitioned (flightline) input: parts, but NO per-part gridding block.
_FLIGHTLINE_MANIFESTS = {
    "s3://b/datasets/d1/info.json": {
        "mime_type": "application/x-aarhusxyz-data-msgpack",
        "parts": {
            "L001": {"files": {"application/x-aarhusxyz-data-msgpack": "s3://b/.../L001.msgpack"}},
            "L002": {"files": {"application/x-aarhusxyz-data-msgpack": "s3://b/.../L002.msgpack"}},
        },
    }
}

# A gridded input (grid-split output): each cell part carries a gridding.bbox block.
_GRIDDED_MANIFESTS = {
    "s3://b/datasets/d2/info.json": {
        "mime_type": "application/x-aarhusxyz-data-msgpack",
        "parts": {
            "cell_0_0": {
                "files": {"application/x-aarhusxyz-data-msgpack": "s3://b/.../cell_0_0.msgpack"},
                "gridding": {"bbox": [0, 0, 100, 100], "margin": 10},
            },
            "cell_1_0": {
                "files": {"application/x-aarhusxyz-data-msgpack": "s3://b/.../cell_1_0.msgpack"},
                "gridding": {"bbox": [100, 0, 200, 100], "margin": 10},
            },
        },
    }
}

# A line-less / single-flightline (already-rooted) input: no parts at all.
_ROOTLESS_PARTLESS_MANIFESTS = {
    "s3://b/datasets/d3/info.json": {
        "mime_type": "application/x-aarhusxyz-data-msgpack",
        "files": {"application/x-aarhusxyz-data-msgpack": "s3://b/.../root.msgpack"},
    }
}


# ── _input_is_gridded ────────────────────────────────────────────────────────────
def test_gridding_block_marks_a_gridded_input():
    assert _input_is_gridded(_GRIDDED_MANIFESTS) is True


def test_flightline_input_is_not_gridded():
    assert _input_is_gridded(_FLIGHTLINE_MANIFESTS) is False
    assert _input_is_gridded(_ROOTLESS_PARTLESS_MANIFESTS) is False


# ── either (inversion's capability): whole-survey default ──────────────────────────
def test_either_defaults_to_whole_on_flightline_input():
    """Default (no per_part param) + flightline input → WHOLE run, NOT per-flightline."""
    assert _should_fan_out("either", {"input_data": "..."}, _FLIGHTLINE_MANIFESTS) is False
    # An explicit False is the same as absent.
    assert _should_fan_out("either", {"per_part": False}, _FLIGHTLINE_MANIFESTS) is False


def test_either_fans_out_when_per_part_opted_in():
    """User sets per_part → fan out per flightline."""
    assert _should_fan_out("either", {"per_part": True}, _FLIGHTLINE_MANIFESTS) is True


def test_either_gridded_input_always_fans_out_despite_whole_default():
    """Gridded input fans out per cell even with per_part defaulting to whole — the SCI
    per-cell flow is driven by the input shape, not the param."""
    assert _should_fan_out("either", {"input_data": "..."}, _GRIDDED_MANIFESTS) is True
    assert _should_fan_out("either", {"per_part": False}, _GRIDDED_MANIFESTS) is True


# ── other capabilities unaffected ─────────────────────────────────────────────────
def test_parts_only_always_fans_out():
    for cap in ("per_part", "parts-only"):
        assert _should_fan_out(cap, {}, _FLIGHTLINE_MANIFESTS) is True
        assert _should_fan_out(cap, {"per_part": False}, _FLIGHTLINE_MANIFESTS) is True


def test_whole_only_and_absent_never_fan_out():
    for cap in ("whole", None, ""):
        assert _should_fan_out(cap, {"per_part": True}, _GRIDDED_MANIFESTS) is False
