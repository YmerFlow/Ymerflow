# 05 — Fragment reuse (link-don't-copy)

## Status

Plan. Implements [reuse.md](./architecture/reuse.md) — the change-detection that
decides which fragments **run** vs **link**. **Not yet implemented.** Depends on
[03](./03-fanout-and-rootless-output.md) (fragments, partials, manifests, info.json
input reference). **Independent of [04](./04-parallelism-batching.md)** — works
whether runnable fragments go in one batch or many.

## Goal

On a re-run of a fragmentable process, **recompute only the fragments whose input
actually changed**; **link** the rest — the new version references the previous
version's output bytes in place (no copy, no compute). Editing two flightlines of a
200-line survey recomputes two fragments and links 198, billed only for the two pods.

## The signal — URL identity is content identity

Storage is write-once (fresh unique URL per produced file, never overwritten), so for
any two parts **same URL ⟺ same bytes** (reuse.md "URL identity is content
identity"). Change detection is therefore **metadata-only** — compare the `parts`
URL maps of the current inputs against what N−1 consumed; never read part bytes. No
content hashing anywhere.

This rests on an **invariant every multi-part producer must honour**: link unchanged
parts by **reusing their prior URL**, mint new URLs only for parts whose content
changed. A linked part keeps the **original producer's URL** (where the bytes were
first written) — not rewritten under the new prefix, not a "see previous version"
indirection; the new `info.json` simply lists the prior URL.

## Design

### 1. Per-fragment memo key (new columns on `VersionFragment`)
Each `VersionFragment` records its memoization key (reuse.md "the reuse rule"):
- `consumed_input_urls`: the **set of input part URLs** it consumed across all
  dataset parameters (JSON). `absent/empty part ≠ any URL`.
- the process's **non-fragment parameters** (scalars/config/whole-dataset params) —
  stored once per version (on `ProcessVersion`) since they're shared; compared
  wholesale.
- `state` (already present from 01) — only a `DONE` N−1 fragment is linkable.

New Alembic migration (real-entropy revision id, CLAUDE.md rule 9) adds the column(s).

### 2. The `rerun(F)` rule (in the coordinator, at fan-out)
Comparison is always against **N−1** (the immediately previous version of the same
process). For fragment `F` at version N:

> `rerun(F)` ⟺ **any non-fragment parameter changed** vs N−1 **OR** the set of
> input part-`F` URLs differs from what N−1's fragment `F` recorded consuming
> (present-vs-absent counts as a difference).

- Any non-fragment parameter change re-runs **every** fragment (deliberately coarse;
  no per-fragment parameter overrides).
- Else `F` re-runs iff some dataset parameter's part named `F` changed URL.
- Preconditions/edge cases (reuse.md): **first version** → all run; N−1's
  corresponding fragment must be `DONE` to link (a FAILED/missing N−1 fragment forces
  re-run); a part present at N but not N−1 → runs; a part removed at N is absent.
- **Missed reuse is always safe:** if identical content ever lands under different
  URLs, `F` merely re-runs unnecessarily — never a wrong result.

The runnable set from this rule feeds the batcher (04) / the single batch (03).

### 3. Linked fragments — no Job, synthesized partial
A fragment that does **not** re-run is **linked**: it is in **no batch** and runs no
Job. The coordinator records it directly as **DONE** and **synthesizes its partial**
by copying N−1's `info.json` entry for that part — whose URLs point into N−1's
storage (link, not copy; version-fragments.md "Linked fragments"). The recursive
merge (03) then includes it transparently, so the merged `info.json` lists the prior
URLs for untouched parts.

### 4. Link-don't-copy in the producer (the SDK + manual-edit tooling)
The **producer** side must actually reuse prior URLs:
- `DatasetWriter` (`aem-processes/.../dataset_utils.py`): the per-part write path
  (03's `write_part_fragment`) must, for a part whose content is unchanged from a
  prior dataset, **emit the prior URL** in its partial rather than re-serialising
  under the new prefix. Provide a **shared SDK helper** that takes "prior part
  URL(s)" and writes a partial pointing at them (no bytes written).
- The coordinator already handles linking at the *fragment scheduling* level (§3);
  the SDK helper is for producers that themselves decide a part is unchanged (e.g.
  the **manual-edit tooling**, `aem-processes/.../apply_manual_edits.py`, which must
  link the 198 untouched flightlines to their prior URLs and mint new URLs only for
  the 2 edited parts — reuse.md worked example).

### 5. CLAUDE.md invariant note (post-build task from the architecture)
Per [index.md "Implementation note to carry forward"](./architecture/index.md): once
the SDK link-don't-copy helper exists, **add a note to `CLAUDE.md`** recording the
invariant as a **review-time check** for anyone writing/modifying a fragmentable
process or multi-part producer (does it copy-forward prior URLs for untouched
parts?), pointing at the shared helper. It is easy to check by reading code, hard to
enforce at runtime, so it is a review check, not a build-time gate.

### 6. No retention/GC concern
Linking references earlier versions' byte locations, but the system has **no
per-version/per-dataset/per-process deletion** — the only delete is a whole project
(all its storage together). Links only exist within one project, so a linked
reference can never dangle; no link-aware GC (reuse.md "No retention problem").

## Design decisions to confirm

1. **Non-fragment parameter comparison granularity:** whole-dict equality of the
   non-fragment params vs N−1 (recommended — matches reuse.md's "any change re-runs
   every fragment"). Confirm what counts as a "non-fragment" parameter for a given
   process (anything not a dataset parameter with parts).
2. **Where the runnable decision lives:** entirely backend-side in `run_task`
   (recommended — metadata-only, the backend already reads the manifests for
   fan-out). The producer SDK helper is only for producers that independently know a
   part is unchanged (manual edits).
3. **Manual-edit tooling scope in this plan:** include `apply_manual_edits.py`
   link-don't-copy here (recommended — it's the headline fast-iteration case) vs.
   defer. If the manual-edit flow isn't fragmentable yet, confirm the vehicle.
4. **`consumed_input_urls` storage:** per-fragment JSON column vs a child table.
   Recommend a JSON column (sets are small; compared wholesale).

## Validation — reuse against live local deployment

Prereq: 03 (and ideally 04). Use a fragmentable processing step over a multi-line
survey with a manual-edit parameter (reuse.md worked example).

1. **v1 baseline:** process a 200-flightline survey, no edits → all 200 fragments
   run; each records its consumed input part URLs; output rootless, viewable (02).
2. **v2 two-line edit:** edit flightlines `L050` and `L137`; the edit tooling links
   the 198 unchanged edit-parts to their v1 URLs and mints new URLs only for the two.
   Re-run → **exactly two fragments re-run**; the other 198 are **linked** (no Job,
   recorded DONE, partial copied from v1); merged `info.json` lists v1 URLs for the
   198 and new URLs for the two. Confirm **byte-for-byte** identity of the 198 parts
   (same URLs) and that only two pods were billed.
3. **Non-fragment param change:** change a scalar parameter → **every** fragment
   re-runs (coarse rule).
4. **Failed-forces-rerun:** make one fragment fail in v_k (bad part); v_{k+1}
   re-runs that fragment (not linkable, FAILED ≠ DONE) and links the rest.
5. **New/removed part:** add a flightline (no N−1 part → runs); remove one (absent).
6. **Missed-reuse safety:** force a producer to re-mint a URL for an unchanged part →
   that fragment re-runs unnecessarily but the result is still correct (no wrong
   output).

Pass = a two-line edit recomputes two fragments and links the rest byte-for-byte,
billed for two pods; coarse/edge rules behave per reuse.md.

## Affected files

- `backend/models/process.py` — `VersionFragment` memo-key column(s); `rerun(F)` at
  fan-out; linked-fragment recording + synthesized partial (copy N−1 entry); feed the
  runnable set to the batcher.
- `backend/alembic/versions/<new>.py` — memo-key column migration.
- `deps/aem-processes/aem_processes/dataset_utils.py` — shared link-don't-copy helper
  in the per-part write path (emit prior URL, write no bytes).
- `deps/aem-processes/aem_processes/apply_manual_edits.py` (decision 3) — link
  untouched flightlines to prior URLs.
- `CLAUDE.md` — the review-time invariant note pointing at the SDK helper.

## Not doing

- No content hashing (URL equality is the whole signal).
- No link-aware GC (no per-version deletion exists).
- No change to `parallelism`/batching mechanics (04) — reuse only changes *which*
  fragments are runnable; batching distributes whatever that set is.
