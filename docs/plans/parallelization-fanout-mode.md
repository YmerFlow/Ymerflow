# Parallelization — fan-out mode as platform metadata (not a fake parameter)

## Status

Plan. Supersedes `parallelization-cleanup.md` §2.1. **Not yet implemented.** Touches the
superproject (`backend/`, `frontend/`) and the `aem-processes` dep. Adds one top-level
`fragmentable` column to `ProcessVersion` → one Alembic migration (revision id from real
entropy per CLAUDE.md rule 9 — do **not** invent one).

## Problem

The per-run fan-out choice ("run whole-survey vs one run per flightline") was implemented
as a **boolean schema property** `per_part`, hand-authored into each capable process's
`properties` map (today only `Inversion`). That is wrong on four counts, all confirmed in
code:

1. **It is an orchestration mode masquerading as a domain parameter.** `per_part` sits in
   `Inversion.schema()["properties"]` next to real inputs (`system`, `save_iterations`),
   so the generic RJSF form renders it as a checkbox *in the middle of the inversion's
   parameters*, with inversion-specific prose ("Invert each flightline separately").
2. **The name is hardcoded on both ends with nothing linking them.** The process spells
   the property `per_part`; the backend coordinator reads `params.get("per_part")`
   (`backend/models/process.py:122`). Rename either side and fan-out silently stops
   working. There is no shared constant and no annotation marking "this property is the
   mode." The process `run()` never even reads it — fan-out is decided by the coordinator
   *before* any pod starts; the pod only receives a narrowed `input_data` and its
   `part_path` via `storage_context`.
3. **The vocabulary is overloaded and redundant.** The capability tag `x-fragmentable`
   has four values — `whole`, `per_part`, `parts-only`, `either` — where `per_part` and
   `parts-only` are synonyms, and the literal `"per_part"` *also* names the per-run
   parameter. `_should_fan_out("per_part", {"per_part": True}, …)` has the same string
   playing capability-value and param-key at once.
4. **The gridded special-case should never have existed.** For `either` + a gridded
   (grid-split) input, `_should_fan_out` *ignores* the toggle and forces per-cell fan-out
   (`_input_is_gridded`). So the checkbox silently does nothing for gridded input, and the
   platform magically overrides the user's explicit choice.

Processing (`YFProcessTEM`) went the other way — `fragmentable = "per_part"` (always fans
out, no toggle) — so you *can't* choose for processing at all, an asymmetry with inversion.

## Design

### 1. Capability stays `x-fragmentable`, normalized to three clean values

**Keep the tag name `x-fragmentable`** — only its values change, to **`never` / `always`
/ `optional`** (replacing `whole` / `per_part` = `parts-only` / `either`). It stays a
top-level `x-` extension key on the schema object — the same mechanism already used for
`x-format`, `x-target-mediatypes` — i.e. **metadata about the type, never a property**.

| value | meaning | maps from |
|---|---|---|
| `never` (or absent) | always one whole-dataset run; no control shown | `whole` / absent |
| `always` | always fans out one run per part; no control shown | `per_part` / `parts-only` |
| `optional` | user picks whole vs per-part; frontend shows one generic control | `either` |

Absent continues to mean `never`, so untagged process types (imports, forward, gridding,
compare, QC, …) are unaffected and need no edit. The per-run choice (§3) is named
`fragmentable` to mirror the capability tag: the type declares `x-fragmentable`, the run
sets `fragmentable`.

### 2. Per-type default for `optional`, declared in the schema

When `optional`, the initial state of the control is a **per-type** default declared in
the type's schema (not a global frontend constant), via a companion key
**`x-fragmentable-default`** ∈ `"whole"` | `"parts"` (consulted only for `optional`;
absent ⇒ `"whole"`). This lets inversion default to whole while processing defaults to
per-part, so **neither type changes its current default behaviour**.

### 3. The choice is a top-level version field `fragmentable`, not a parameter

The chosen boolean **stops being a schema property entirely** — no `per_part` in any
`properties` map. It is a **top-level field on the version, a sibling of
`resource_requests`** (next to it, **not inside it**), named **`fragmentable`** (nullable
boolean: `true` = per-part, `false` = whole, `null` = use the type default). This is a new
`ProcessVersion.fragmentable` column.

- **Not in `parameters`**, so it is **excluded from the content-key document** (`{process_
  type, environment, parameters}` — `process.py:144-150`), exactly like `resource_
  requests`.
- **Reuse still re-keys correctly through the inputs, not the flag:** a whole run's one
  fragment keys on `hash(whole input, params)`; a per-part run's fragments key on
  `hash(part_i, params)`. Those differ because the *narrowed inputs* differ, so toggling
  the mode re-keys every fragment without the flag being in the key. (This is why the flag
  need not — and should not — live in `parameters`.)
- **The backend owns the field name end-to-end** — frontend writes the top-level
  `fragmentable`, coordinator reads `self.fragmentable`. One owner, no cross-repo string
  agreement, no hardcoded name on the process side.
- **Never reaches `run()`** — unchanged; the pod gets narrowed `input_data` + `part_path`.

Backend resolution (for API/MCP callers that omit it, i.e. `fragmentable is None`): fall
back to the type's `x-fragmentable-default == "parts"`.

### 4. Delete the gridded special-case

Remove `_input_is_gridded` and its branch in `_should_fan_out`. Fan-out is decided solely
by capability + the toggle:

```python
def _should_fan_out(cap, fragmentable: bool) -> bool:
    if cap == "always": return True
    if cap == "optional": return bool(fragmentable)
    return False  # "never" / absent
```

where `fragmentable` is the resolved value (`self.fragmentable` if not None, else the
type's `x-fragmentable-default == "parts"`).

**Consequence (accepted):** SCI becomes explicit — to invert a gridded dataset per cell,
the user checks the fan-out box (processing/inversion default-on where appropriate). A
whole-mode run over a gridded (rootless) input is still well-defined (the rootless reader
reads all parts, as grid-split itself already does — `grid_split_process.py:13-14`); it is
geophysically meaningless (double-counts overlap margins) but does not crash. No more
magic override of the user's choice.

### 4a. Invariant: the backend and generic runner are domain-blind (restore master)

`_input_is_gridded` is the **only** place the parallelization work taught the backend a
domain concept (SCI / grid-split's `gridding.bbox`); it is **not on master**. Deleting it
restores the property master had: **the backend and the generic runner know nothing about
what any process computes or what parameters it takes.** This is an invariant the plan
upholds, not just a side effect:

- The coordinator decides fan-out from the generic capability (`x-fragmentable`) + the
  generic `fragmentable` bool, and narrows inputs generically (`_narrow_params` substitutes
  any dataset-valued param with a part URL — it never inspects param *meaning*).
- **All** gridding/SCI/inversion knowledge lives in the process classes (`aem-processes`),
  which is the correct home for domain code. The per-cell `gridding` carry-through stays in
  `inversion_process.run()` — the process reads its own part's manifest; the backend/runner
  never touch it. This is what lets SCI work (user opts into per-part fan-out; each cell
  fragment carries its own gridding; join blends) without the backend knowing cells exist.
- **Audit (done):** grepping `backend/` and `deps/Ymerflow-process-sdk/` for
  `gridding|bbox|sci|resistivity|sounding|flightline|inversion` finds, beyond
  `_input_is_gridded`, only (a) pre-existing XYZ *dataset-structure* utilities for
  plotting/nav/preview and (b) `create_mock_xyz`'s `process_type == "inversion"` sample-file
  pick (mock scaffolding, not the run path) — neither is inversion-*parameter* handling and
  neither was added by this work. Both are left as-is (out of scope); the mock branch is
  noted as a minor pre-existing smell for a separate cleanup.

### 5. Frontend: one generic control, up top

In `ProcessEditor.jsx`, when `x-fragmentable == "optional"`, render a single generic
fan-out control (checkbox + generic help, no process-specific wording) in the execution
area next to Parallelism — not in the RJSF param form. Initial value from
`x-fragmentable-default`. Write it as the **top-level** `fragmentable` field in
`buildVersionBody` and the other version-body assemblers (a sibling of `resource_
requests`, not inside it). Update `canFanOut` to read the normalized values
(`["always","optional"].includes(rawSchema?.["x-fragmentable"])`) — it already gates the
Parallelism knob and will now also gate the fan-out control.

## Affected files

**Superproject (`parallelization` branch):**
- `backend/models/process.py` — add the `fragmentable` column to the `ProcessVersion`
  model + its `to_dict()`/serialization; `_should_fan_out` (drop gridded + take the
  resolved `fragmentable` bool, not `params.get("per_part")`); **delete**
  `_input_is_gridded`; `_fanout_fragments` reads `x-fragmentable` (new values) + resolves
  `self.fragmentable` against the per-type default; update docstrings/comments describing
  the old four-value scheme and the gridded force.
- `backend/alembic/versions/` — one migration adding `process_versions.fragmentable`
  (nullable boolean). Generate the revision id from real entropy (CLAUDE.md rule 9) and
  `grep -rn "revision = '<id>'"` to confirm uniqueness before committing.
- `backend/routers/processes.py` — accept a top-level `fragmentable` field (nullable bool)
  on the create/clone bodies; persist it to the version; resolve the per-type default from
  the environment's baked schema when omitted.
- `backend/test_inversion_fanout.py` — rewrite for the three-value capability + the
  top-level `fragmentable` field; **remove** the `_input_is_gridded` tests; add "gridded
  no longer forces fan-out".
- `frontend/src/widgets/ProcessEditor.jsx` — generic fan-out control in the execution
  area; `canFanOut` reads `x-fragmentable`; plumb the top-level `fragmentable` field
  through the version-body assemblers and the load/edit paths; initial value from
  `x-fragmentable-default`.

**`aem-processes` (`parallelization` branch):**
- `inversion_process.py` — class attr `fragmentable = "either"` → `"optional"`, emit
  `x-fragmentable: "optional"` + `x-fragmentable-default: "whole"`; **remove the `per_part`
  property** from `schema()["properties"]`; keep the gridding carry-through in `run()`.
  (Note: the class attr `fragmentable` and the per-run field `fragmentable` are different
  things that happen to share the name — the class attr is the capability, baked into
  `x-fragmentable`.)
- `yf_processing_process.py` — `_PipelineProcess` base `whole` → `never`; `YFProcessTEM`
  `per_part` → `optional` + `x-fragmentable-default: "parts"` (preserves today's per-line
  default while allowing opt-out).
- `join_process.py`, `grid_split_process.py` — `x-fragmentable: "whole"` → `"never"`
  (cleanliness; absent would read as `never` too).

**Deploy note:** the tag *key* is unchanged (`x-fragmentable`) but its *values* change, so
existing baked environments carry old values (`whole`/`either`/`per_part`/`parts-only`)
that the new `_should_fan_out` does not recognize → they read as `never` (no fan-out) until
environments are re-baked (`update_bootstrap_environment.py`). No old/new value-alias shim
(branch not yet released) — if any live environment must keep fanning out across the
rollout, add a small value-alias map in `_fanout_fragments` instead.

## Validation (live local deployment)

1. **Inversion `optional`, default whole:** create inversion on a multi-line survey, leave
   the box unchecked → one whole-survey job (today's behaviour). Check it → one job per
   flightline. The control appears in the execution area, not in the param form.
2. **Processing `optional`, default parts:** create Process TEM on a multi-line survey →
   box pre-checked, fans out per line (today's behaviour) unless the user unchecks it.
3. **Gridded, no magic:** feed inversion a grid-split output with the box checked → SCI
   per cell (end-to-end through join/blend). Unchecked → one whole run over all cells
   (defined, not a crash). No forced fan-out.
4. **Reuse across toggles:** per-part run, then re-run per-part with one line edited →
   only the edited line's fragment re-runs (content-key reuse unaffected by moving the
   flag out of `parameters`).
5. **API/MCP default:** submit an inversion omitting the top-level `fragmentable` field →
   backend resolves whole (inversion's default); submit processing omitting it → resolves
   parts.
6. **No hardcoded `per_part`/`fan_out` anywhere:** `grep -rn "per_part\|fan_out"` across
   backend, frontend, and aem-processes returns only historical references in docs, none
   in live code.
7. **Domain-blindness invariant (§4a):** `grep -rni "gridding\|bbox" backend/
   deps/Ymerflow-process-sdk/ --include=*.py` returns nothing in live code (only the
   pre-existing dataset-structure/mock items noted in §4a; `_input_is_gridded` is gone).
   The backend decides fan-out with no reference to any domain concept.

## Not doing

- The broader "fan-out plumbing leaking into every `run()`" cleanup (deriving `part` from
  `part_path`, store-path assembly, `fragment_outputs` collection) — flagged as a separate
  thread, out of scope here.
- Dep release / config repin (operator-owned, per `parallelization-cleanup.md` §3.1).
