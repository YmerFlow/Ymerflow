#!/usr/bin/env python
"""Fan-out decision tests — docs/plans/parallelization-fanout-mode.md.

The coordinator's fan-out decision lives in `backend.models.process._should_fan_out`
(called by `ProcessVersion._fanout_fragments` after the per-run `fragmentable` flag is
resolved against the type's `x-fragmentable-default`). It is now a pure function of the
process type's normalized `x-fragmentable` capability (`always` / `optional` / `never`)
and the resolved per-run boolean — NO input-manifest / shape inspection (the domain-blind
invariant, §4a). These assert:

  * `optional` + flag False → whole run (no fan-out); `optional` + flag True → fans out.
    So an inversion (default whole) stays ONE job unless the user opts in.
  * `always` always fans out; `never` / absent / stale pre-rename values never do.
  * A gridded input no longer *forces* fan-out — the flag alone decides (the old
    `_input_is_gridded` force is gone).

Pure-function tests — no DB, no storage, no manifests.

Run with:  python -m pytest backend/test_inversion_fanout.py -q
"""

from backend.models.process import _should_fan_out


# ── optional (inversion / processing capability): the per-run flag decides ──────────
def test_optional_whole_when_flag_false():
    """`optional` with the flag off → WHOLE run (no fan-out) — an existing inversion stays
    one job. This holds regardless of input shape (the flag is all that matters now)."""
    assert _should_fan_out("optional", False) is False


def test_optional_fans_out_when_flag_true():
    """`optional` with the flag on → fan out (one run per part)."""
    assert _should_fan_out("optional", True) is True


# ── gridded input no longer forces fan-out (the old special-case is deleted) ────────
def test_gridded_no_longer_forces_fan_out():
    """There is no input-shape override: with the flag off, `optional` does NOT fan out
    even for what used to be detected as a gridded input. The decision is domain-blind —
    `_should_fan_out` takes only (capability, flag), so there is nothing to force it."""
    assert _should_fan_out("optional", False) is False


# ── always / never / absent ─────────────────────────────────────────────────────────
def test_always_always_fans_out():
    assert _should_fan_out("always", False) is True
    assert _should_fan_out("always", True) is True


def test_never_and_absent_never_fan_out():
    for cap in ("never", None, ""):
        assert _should_fan_out(cap, True) is False
        assert _should_fan_out(cap, False) is False


def test_stale_pre_rename_values_read_as_never():
    """Old baked environments may carry pre-rename values; they are unrecognized and read
    as `never` (no fan-out) until re-baked (deploy note)."""
    for cap in ("whole", "either", "per_part", "parts-only"):
        assert _should_fan_out(cap, True) is False
