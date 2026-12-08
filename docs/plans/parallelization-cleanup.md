# Parallelization — cleanup / follow-up plan

## Status

Plan. Captures the **caveats, judgment-call deviations, behavioral changes, release
gaps, and validation gaps** left behind by the parallelization series (subplans
01–09, now implemented + committed on the `parallelization` branches of the
superproject and the three deps repos: `Ymerflow-process-sdk`, `aem-processes`,
`ymerflow-processing`).

Nothing here is a known *bug* in what shipped — the series is validated end-to-end
(including the full real-inversion SCI flow). These are **decisions to ratify**,
**behaviors to confirm with a domain expert**, **work to make it production-ready
(release/packaging)**, and **tests to backfill**. Each item has options and a
`Decision:` line to fill in as we walk through them.

## How to read this

Items are grouped by kind and tagged with the subplan(s) they come from. Each item:
**What / where**, **Why it's a caveat**, **Options**, **Recommendation**, **Decision**.

Priority tags: **[BLOCKER]** must be resolved before this is production-ready;
**[RATIFY]** a deviation to accept or schedule rework for; **[CONFIRM]** needs a
domain-expert yes/no; **[TEST]** validation to backfill; **[MINOR]** cosmetic / nice
to have.

---

## 1. Restore the fragment store to the architecture spec (the 05 implementation deviated)

**This whole section is NOT a design choice — it is undoing one deviation.** The 05
subagent did not implement `fragment-store.md` / `version-fragments.md` as written; it
kept the pre-05 version-prefix credential scope and papered over the rest. The cleanup is
to make the code match the documents EXACTLY. The exact spec (quoted):

- **On-disk layout** (`fragment-store.md`, "On-disk layout"):
  `fragments/{hash}/task.json` (the hashed input spec doc; the **coordinator** writes it at
  launch; `hash(task.json) == {hash}`) · `fragments/{hash}/{batch_id}/<part files>` (one dir
  per attempt — **the pod** writes its attempt's data files there) · `fragments/{hash}/info.json`
  (the commit marker — **written last and atomically by the winning attempt (the pod)**,
  listing the data-file URLs that embed `{batch_id}`; its presence ⟺ DONE; written once).
- **Dataset identity** (`version-fragments.md`, "Output layout and assembly"): the dataset-level
  scalars `id`/`mime_type`/`dataset_name` are **written by the process into each fragment's
  marker and taken from the first marker by the merge; the backend assigns and knows nothing
  process-specific** — no coordinator-supplied merge base, no backend-minted id.
- **Version manifest**: `processes/{process_id}/{version}/datasets/{dataset_id}/info.json`
  holds only the merged manifest whose `files`/`parts` maps **link** to the store URLs.
- **Status split** (`fragment-store.md`, "Status"): DB holds RUNNING/FAILED + the batch
  pointer + the CAS unique-key constraint; storage holds the durable DONE fact.
- **Credential scope** (operator clarification, consistent with the pod writing the marker):
  the batch job's credential grants `fragments/{hash}/` — the whole hash dir — for each
  fragment hash that batch runs; **not** `fragments/{hash}/{batch_id}/`-narrowed, **not** the
  version prefix, **not** bucket-wide.

### The deviations to undo (code, not design) — [BLOCKER/REWORK]
1. **Data location:** pod writes data to `processes/{proc}/{version}/datasets/.../parts/`
   → must write to `fragments/{hash}/{batch_id}/`.
2. **Marker writer:** backend (admin) writes `fragments/{hash}/info.json`
   → must be the **winning pod**, single PutObject, last.
3. **Dataset identity:** backend mints a per-version dataset id and merges slices by name
   → must take `id`/`mime_type`/`dataset_name` from the **first fragment marker** (identity
   from the fragments). Any DB-uniqueness concern is solved within this rule, not by a
   backend-assigned id. *(was listed separately as 1.3)*
4. **Credential scope:** per-job MinIO policy scoped to the version prefix
   → re-scope it (in the MinIO storage-protocol handler's per-job mint; the coordinator
   knows the batch's hashes at launch) to `fragments/{hash}/` per the batch's keys.
5. **Slice-marker URL:** runner derives it by extension-swap (overlay artifact)
   → the marker simply lists the URLs the writer actually wrote under `fragments/{hash}/{batch_id}/`;
   the derivation disappears. *(was listed separately as 1.4)*
6. **task.json** stays coordinator-written at launch (already correct).

**Re-validate after:** reuse / retry / attach / concurrency AND the least-privilege scope
(a batch cannot write outside its own keys' `fragments/{hash}/`). Fold into the cleanup
batch. **No open questions in this section.**

---

## 2. Behavioral changes — grounded in the docs

### 2.1 Inversion fan-out granularity — **DECISION: make it `either`, whole-survey default** — [08]
**Decision.** Plan-08 decision 5 makes inversion fragmentable; it shipped **parts-only**
(always fans out → changes existing whole-survey inversion to per-flightline). Instead,
give inversion the **`either`** capability (03 §1): expose whole-vs-per-part as a per-run
process parameter, with **whole-survey as the default** (an existing inversion stays a
single job unless the user opts into per-part fan-out). Gridded input still fans out per
cell. **Work:** add the `either` capability + the per-run mode param to the `Inversion`
class; default = whole.

### 2.2 Blend weight ramp — **DECISION: A (tiling cores); ratify the shipped ramp; fix the doc** — [08]
**Decision.** Geometry **A**: grid-split tiles cores (`core = [i·S,(i+1)·S]`, margin halo
`d`, so each margin overlaps the neighbour's **core**; the overlap band is width `2d`
across the shared boundary). `join.md`'s "1 at own core edge → 0 at adjacent core edge" is
degenerate for tiling cores (the edges coincide). The **shipped** blend — a linear ramp
across the `2d` overlap band, **0.5 at the boundary**, separable-bilinear (product of x/y
ramps) — is the correct seamless reading and **needs no code change**. **Work:** fix
`join.md`'s weight-ramp wording to describe the overlap-band ramp (not the edge-to-edge
phrasing). (`grid-split.md` is already correct.)

### 2.3 Blend finalizer — **DECISION: uniform signed-log-magnitude geometric mean (shipped rule is WRONG)** — [08] [REWORK]
**Problem.** The shipped blend uses plain `log` with a per-value "linear fallback" for `≤0` —
wrong. EM/synthetic data is **signed** (IP/late-time negatives), crosses zero, and the
per-cell forward responses of the *same* sounding genuinely differ, so `log(neg)=NaN`,
`log(0)=−∞` corrupt real data; a *linear* blend is also wrong because the earth/EM response
is **exponential** (orders of magnitude), like resistivity. So the ONE uniform blend
(`join.md`'s "no column-type metadata" principle **stands** — no model/data split) must be
**signed-log-magnitude**.

**The rule — per (sounding × column):**
> 1. Drop `NaN`/non-finite contributors (no-data).
> 2. **If any finite nonzero contributor remains** → blend those (drop the `0`s):
>    same sign → **`sign · exp( Σ w·ln|v| / Σ w )`** (signed geometric mean); mixed signs → **`NaN`**.
> 3. **Else** → any contributor was exactly `0` → **`0`**; otherwise (all `NaN`) → **`NaN`**.

Cases: `e+0 → e` · `e1+e2 → geomean` · `0+0 → 0` · `NaN+v → v` · `NaN+NaN → NaN` · `0+NaN → 0`.
Semantics: `NaN` = no-data (always dropped); `0` = a real value that neither collapses nor
NaN-poisons a geometric mean. Pure geometric mean → **exact reciprocal-invariance** (ρ↔σ) for
the positive model; no scale parameter; correct for both resistivity (all-positive → plain
log-linear) and signed EM/synthetic data (signed-log, exponential response).

*Provenance:* geophysics-literature pass confirmed **log for the model + reciprocal
invariance** (AarhusInv / SCI-LCI / GALEISBS / Aarhus lognormal-kriging gridding) and ruled
out **plain log** (undefined on IP negatives — 2025 GJI IP review; Fiandaca 2018) and
**linear** (wrong for an exponential response). The earlier "linear fallback", the
model-vs-data / dataset-mime split, and the `asinh`/floor variants were all considered and
**withdrawn**.

**Work:** reimplement the finalizer in `aem-processes/join_process.py`; unit tests per branch
(all-pos, all-neg, mixed→NaN, single-0-with-nonzero→drop, all-0→0, 0+NaN→0, all-NaN→NaN);
fix the earlier wrong blend-math notes. **Related:** producers should emit `NaN` (not `0`)
for no-data (§new); optionally carry an effective-contributor count on blended soundings (§new).

### 2.4 `join` drops the `apply_idx` column — [06/08] — **DECISION: benign, document**
`join`'s merge drops the internal `apply_idx` bookkeeping column (all real data columns +
layer_data + sounding count preserved). `apply_idx` is transient/positional — 09 rebuilds
per-line diffs against each part, and any later edit recomputes it — so a joined dataset
having none is harmless. **Decision: confirmed benign; add a one-line note that join does
not carry `apply_idx` through.** (Revisit only if a consumer of a *joined* dataset's
`apply_idx` ever appears.)

### 2.5 Producers should emit `NaN` (not `0`) for no-data — [07/08] [RECOMMEND] *(new, from 2.3)*
So the blend never has to guess whether a `0` is no-data or a real zero. grid-split /
inversion / processing should write `NaN` for masked / below-DOI / out-of-range cells, and
reserve `0` for a genuinely-measured zero. Producer-side cleanup; makes 2.3's rule unambiguous.
**Decision:**

### 2.6 Carry an effective-contributor count on blended soundings — [08] [OPTIONAL] *(new, from 2.3)*
Optionally record, per blended sounding, how many cells actually contributed (after NaN/0
exclusion), so weakly-constrained (few-cell) soundings are visible downstream. Cheap; nice
for QC. **Decision:**

---

## 3. Release & packaging (BLOCKERS for production)

### 3.1 + 3.2 Dep releases + config repin — **DECISION: operator-owned** — [03–09] [BLOCKER]
Deps are on `parallelization` branches; `config.env`'s `BASE_RUNNER_PARAMS_JSON` pins
`...@parallelization` locally (untracked); `aem-processes/setup.py` still pins
`ymerflow-processing @ ...@v0.4.3`. **Decision:** the **operator handles dep releases** —
review + merge each dep's `parallelization` → default branch, cut version tags, then
replace the branch pins with those tags in the committed config template and bump
`aem-processes/setup.py`'s `ymerflow-processing` pin. **The cleanup code reworks land on
the `parallelization` branches**; merging/tagging/repinning is the operator's release
step (not in this plan's implementation scope). This plan only needs to leave the branches
in a mergeable, reviewed state.
**Decision: operator-owned release; I do code reworks on the parallelization branches.**

### 3.3 Billing hold must be parallelism-aware — **DECISION: adapt the billing plugin** — [04] [BLOCKER]
`job_completed` fires per batch (cost = sum, correct); `job_pre_run` (pre-auth hold) fires
once per version. **Decision: the billing plugin (separate repo) needs adapting** so the
hold is sized `(cpu + ram) × parallelism × deadline` — the reserved envelope. The hook
already receives the version with `resource_requests.parallelism` + `deadline_seconds`.
**Work:** in the billing plugin's `job_pre_run`, multiply the hold by `parallelism`
(default 1 → unchanged); add a test. (Separate repo — flagged here; may be operator's to
land, but the required change is this one factor.)
**Decision: adapt billing plugin's job_pre_run to size the hold by parallelism×deadline.**

### 3.4 Alembic migration-head hygiene — **DECISION: no action (single main head by design)** — [01/05/09]
**Non-issue.** The **main repo has exactly one head**; the three new migrations form a single
linear chain (`…5fca582593bb → dd5408c80d04 → cfe9c1053002`) that extends it. Each **plugin**
carrying its own head is the intended design, and `yf-migrate` merges the dirs — verified to
apply cleanly during the series. **No merge revision, no action.** (A from-scratch
`yf-migrate` smoke test is covered by §4.5.)

---

## 4. Validation gaps (tests to backfill) — [TEST]

**DECISION: do all five, each landing WITH its rework (tests gate the reworks):** 4.4 (deadline
+ traceback regression) + 4.5 (fragment_store resolution / roll-up-with-linked / construction
endpoint / from-scratch yf-migrate) + 4.1 (CAS) ride with the §1 store rework; 4.5's
blend-branch unit tests ride with the 2.3 reimplement; 4.2 (per-line-edit reuse) with the 09
follow-up; 4.3 (mid-run marker fault-injection) as its own fault-injection test.

### 4.1 05 concurrent-attach + CAS — live race not exercised
Two simultaneous identical re-runs (one launches the shared key, the other **attaches**;
no double-run) and the mid-flight attach scenario were validated by the store's unit
test + the (sequential) reuse flow, **not** a live concurrent race. Add a test that fires
two re-runs within the same window and asserts one batch + one attach.
**Decision:**

### 4.2 09 full edit-UI reuse flow — not driven live
The construction endpoint (manifest-only, link-verbatim) and the per-line reuse
*mechanism* (= 05's, validated) are proven; the frontend `saveAllDiffs` reshaping is
vitest-tested. The **end-to-end UI** (edit L050 → re-run → 1 fragment; chained edit;
concurrent edit; revert) was not Playwright-driven (hard to synthesize real per-line
diff msgpacks + drive the edit canvas). Add an e2e or an API-level test that posts a
per-line edit dataset and asserts single-fragment recompute.
**Decision:**

### 4.3 03 marker-as-commit-marker under mid-run failure — not exercised
"Kill the pod after some markers are written → completed fragments DONE, rest FAILED, no
marker points at a truncated part" was reasoned (atomic single-PutObject) but not
live-tested. Add a fault-injection test.
**Decision:**

### 4.4 04 per-fragment deadline + the fixed `traceback` path — regression test
The per-fragment wall-clock budget kill was observed (the first SCI run), and a real bug
in its error handler (`UnboundLocalError: traceback`) was found and fixed. Add a
regression test for a fragment that exceeds its budget: it's logged with a full
traceback, skipped, derived FAILED; batch-mates still complete.
**Decision:**

### 4.5 New models / endpoint unit tests + any still-broken backend tests
Add coverage for `fragment_store` resolution (link/attach/launch/retry), the
derive-and-persist version-state roll-up with linked fragments, and the
`POST /projects/{id}/datasets` construction endpoint (validation, URL translation,
manifest-only). Re-check the three backend test files ported in 01 still pass on the
final tree.
**Decision:**

---

## 5. Minor / cosmetic — [MINOR]

### 5.1 Edit datasets don't appear in `search_datasets`
`search_datasets` inner-joins `ProcessVersion`, so a user-constructed edit dataset
(process fields null) won't list in the `DatasetSelector` dropdown. The real flow sets
the diff programmatically, so this is cosmetic — fix only if manual selection of edit
datasets is wanted (left-join + handle null process).
**Decision: DEFER** — cosmetic; fix only if manual edit-dataset selection is wanted.

### 5.2 Line-less (no-parts) surveys under the new edit schema — **DECISION: single whole-survey edit part**
`buildPerLineEditDataset` returns null when the input has no line parts (single-flightline /
line-less). **Decision:** fall back to **one edit "part" covering the whole survey** (the root
part) → the edit dataset has one part, fan-out yields one fragment. Keeps the new
dataset-diff path uniform (a line-less survey is just a one-part survey); no second edit code
path. **Work:** `buildPerLineEditDataset` emits a single root/whole part instead of null.

### 5.3 XYZ merge parity (JS vs Python) — **DECISION: do**
02 fixed a latent bug in the **JS** `_mergeXYZObjects` (non-typed `Line` column). `join` uses
the **Python** `libaarhusxyz.XYZ(*xyzs)` merge (pd.concat) — reported fine. **Add a parity
test** (same inputs → JS merge ≈ Python merge).

### 5.4 Stale comment in `job_orchestrator` — **DECISION: do (trivial)**
The pull-secret-name comment still says `process-{id}-v{version}`; it now derives from the
batch UUID. One-line comment fix.

---

## 6. Pre-existing defects, now in scope to track — [RATIFY]

### 6.1 Cancel leaves a Kueue Workload orphan — **DECISION: track as its own fix (not this cleanup)**
Pre-existing defect: cancel deletes the Job/pod but can leave a Kueue Workload holding quota
(manual `kubectl delete` needed). **Decision:** file as its own separate defect/fix; **not**
part of this cleanup pass. (The series' cancel already deletes all of a version's batch Jobs.)

### 6.2 `_create_outputs` swallows storage errors — **DECISION: fail the version on output error**
A `try/except` logs a warning and still marks the version **DONE** even when output-dataset
creation fails — this hid the stale-MinIO 403 for a long time (pre-existing rule-8 violation).
**Decision:** let the error **propagate / mark the version FAILED** when outputs genuinely
can't be created, so a storage/credential problem surfaces immediately instead of a silent
DONE-with-no-outputs. Preserve the *legitimate* "already exists (recovery)" path as a real
idempotency check (don't re-create existing rows) — but it must not be a blanket swallow of
all exceptions. **Work:** narrow the handler in `backend/models/process.py` `_handle_job_completion`/`_create_outputs`.

### 6.3 Emerald processes not updated for the new xyz-diff mime — **DECISION: follow-up if needed**
`deps/emerald-processing-em` still uses `application/x-geophysics-xyz-model` (valid for old
environments). **Decision:** update Emerald only if/when its processes need the new per-line
edit flow; **not** in this cleanup.

---

## Execution

All items have a recorded `Decision:`. Implement only after this plan is committed
(CLAUDE.md rule 2). Grouped into implementation passes (each its own session/subplan,
tests landing with the code they guard):

**Pass A — Store rework (the big one).** §1 in full: content-addressed
`fragments/{hash}/{batch_id}/` data; pod (winner) writes `fragments/{hash}/info.json`;
coordinator writes `task.json`; dataset identity from the first marker (drop backend-minted
id); re-scope the per-job MinIO credential to `fragments/{hash}/` per the batch's keys;
remove the version-local-data + backend-marker overlay. Lands with tests **4.1** (CAS),
**4.4** (deadline + traceback regression), **4.5** (fragment_store resolution / roll-up with
linked fragments / construction endpoint / from-scratch `yf-migrate`). Re-validate
reuse/retry/attach/concurrency **and** least-privilege (a batch can't write outside its keys).

**Pass B — Blend correctness.** **2.3** reimplement the finalizer as the uniform
signed-log-magnitude geometric mean (+ per-branch unit tests, part of 4.5); **2.2** fix
`join.md`'s weight-ramp wording (code already correct); **2.4** note `apply_idx` is dropped;
**2.5** producers emit `NaN` (not `0`) for no-data; **2.6** optional effective-contributor count.

**Pass C — Inversion capability.** **2.1** give inversion the `either` capability (per-run
whole-vs-per-part param, **default = whole**); gridded input still fans out per cell.

**Pass D — Error handling + minor.** **6.2** narrow `_create_outputs`' handler so a genuine
output-creation failure **fails the version** (keep the real already-exists idempotency
check); **5.2** line-less survey → single whole-survey edit part; **5.3** JS↔Python XYZ-merge
parity test; **5.4** stale `job_orchestrator` comment.

**Pass E — Remaining tests.** **4.2** 09 per-line-edit reuse (API-level); **4.3** 03 mid-run
marker fault-injection.

**Operator-owned / out of this plan's implementation scope:** §3.1/§3.2 dep merge→default +
version tags + config repin; §3.3 adapt the billing plugin's `job_pre_run` hold by
`×parallelism`; §6.1 Kueue-Workload orphan (separate defect fix); §6.3 Emerald mime
(follow-up if needed); §5.1 deferred; §3.4 no action. The implementation passes leave the
dep `parallelization` branches reviewed and mergeable for the operator's release step.

**Docs to update alongside the code:** `fragment-store.md` / `version-fragments.md` (only if
any store detail genuinely changed — the layout already matches Pass A); `join.md` (weight
ramp wording, 2.2; and the blend function, 2.3 — the "always plain log-linear, data and
models alike" line becomes the signed-log-magnitude rule, still uniform / no column-type
metadata).
