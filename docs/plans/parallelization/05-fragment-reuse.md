# 05 — Content-addressed fragment store (reuse, retry, concurrency)

## Status

Plan. Implements the [content-addressed fragment store](./architecture/fragment-store.md)
and the change-detection in [reuse.md](./architecture/reuse.md) — the mechanism that
decides, on a re-run, which fragments **run**, **link**, or **attach**. **Not yet
implemented.** Depends on [03](./03-fanout-and-rootless-output.md) (fragments,
markers, manifests, info.json input reference). **Independent of
[04](./04-parallelism-batching.md)** — works whether launchable fragments go in one
batch or many.

## Goal

Make a fragment's result a **pure function of its inputs**, stored once and shared.
On a re-run of a fragmentable process:

- **recompute only the fragments whose input actually changed** (editing two
  flightlines of a 200-line survey recomputes two and links 198, billed for two
  pods);
- **attach** a fragment another in-flight run is already computing instead of
  recomputing it — so a re-run started *while a previous re-run is still running*
  reuses its in-flight work (edit line B and re-run before line A's re-run finishes,
  without redoing A or clobbering it);
- **retry a failed fragment in place** on a plain re-run (incl. "re-run with more
  memory" after an OOM) — no faked input change needed.

This turns 03's "every fragment runs every version" into a store lookup, and turns a
`ProcessVersion` into a **manifest** of fragment keys over that store.

## The signal — URL identity is content identity

Storage is write-once (fresh unique URL per produced file, never overwritten), so for
any two parts **same URL ⟺ same bytes** (reuse.md "URL identity is content
identity"). Change detection is therefore **metadata-only** — a fragment's key is
derived from the `parts` URL maps of its current inputs; never read part bytes. No
content hashing of outputs anywhere.

This rests on an **invariant every multi-part producer must honour**: link unchanged
parts by **reusing their prior URL**, mint new URLs only for parts whose content
changed. A linked part keeps the **original producer's URL** (where the bytes were
first written) — not rewritten under a new prefix, not a "see previous version"
indirection; the new manifest simply lists the prior URL.

## Design

### 1. The content key = hash of the per-fragment process-spec document

A fragment is identified by its **content key** (fragment-store.md "The fragment
key"), which is simply the **canonical hash of the per-fragment process-spec
document** — the existing env + process-type + params YAML/JSON that already defines a
process version. Everything that determines the output is already in that document,
and because its params reference files by **content-addressed URL** (write-once ≡ same
bytes), hashing it captures input-content identity for free. No separate tuple to
assemble or keep in sync.

The one subtlety is **per-fragment narrowing**: the version-level spec references
datasets by their `info.json` URL; at fan-out the coordinator narrows each dataset
param to *that part's* file URL(s) (03's "narrow inputs" step). The key is the hash of
**that narrowed doc**. Consequences fall straight out:
- the env/type/non-fragment params form a **common prefix** across a version's
  fragments, so any change there re-keys **every** fragment (the coarse rule);
- only the narrowed part URLs differ per fragment, so a single part's URL change
  re-keys **only that one** (`absent/empty part` contributes no URL → present-vs-absent
  is a change);
- **resource requests (`cpu`/`memory`/`parallelism`) are not part of the spec doc**,
  so they're excluded — which is what makes "re-run with more memory" resolve to the
  *same* key (→ retry, §4).

Two mechanical requirements: the doc is serialized **canonically** (stable key
order/whitespace) so logically-equal specs hash equal; and the env reference must pin
**immutable code** (a new build ⇒ a new environment the spec points at), so a code
change flips the hash.

New `fragment_store` representation (DB): one row per key, carrying `status`
(DONE/RUNNING/FAILED), the owning `batch_id`, and — for a DONE entry — its output
location. A `VersionFragment` (from 01) now **references** a store entry by key
instead of owning its output. The non-fragment params are stored once per version
(on `ProcessVersion`, shared) and hashed into every key.

New Alembic migration (real-entropy revision id, CLAUDE.md rule 9):
- add the `fragment_store` table and the key/location columns;
- **backfill legacy fragments (from 01) with NO content key and their output
  location set in place** to their existing `processes/{id}/{version}/datasets/…`
  path — so they are never link targets and are read where they already sit
  (fragment-store.md "Migration"). This completes the forward-only recast 01 began.

### 2. On-disk store layout (fragment output relocates here)

A fragment's output moves out of the per-version dataset dir into the
content-addressed store (fragment-store.md "On-disk layout"):

    fragments/{hash}/
        {batch_id}/            one dir per attempt — that attempt's data files
            <part files…>
        index.json             commit marker: written once, last+atomically, by the winner

- **Attempts keyed by batch id** (the UUID 01 already mints per Job) — no counter, no
  enumeration; a retry gets a fresh `{batch_id}/`. Failed attempts leave harmless
  unreferenced litter (no per-version deletion; whole-project delete sweeps it).
- **`index.json` is the stable marker** at the key-derived path, so a finished
  fragment is found by a **single GET of a known path**. Its presence ⟺ DONE. This
  is the per-fragment marker 03 introduced (03 wrote it beside the data in the
  version dir); **05 relocates it, and the fragment's data files, into
  `fragments/{hash}/`**, and the per-version `datasets/{id}/info.json` manifest (03's
  recursive merge) now **links into the store** rather than listing version-local
  files.

### 3. Resolution — link / attach / launch (the coordinator, at fan-out)

Replacing 03's "every fragment runs", the coordinator computes each fragment's key
and resolves it against the store **inside a transaction** (the check-and-act must be
atomic — see §5):

> - store entry **DONE** → **link**: reference its output URLs; run nothing.
> - store entry **RUNNING** → **attach**: reference the in-flight entry, wait on it;
>   launch no second batch.
> - **FAILED or absent** → **launch**: this key joins the launchable set.

The launchable set feeds the batcher (04) / the single batch (03). Linked and
attached fragments are in **no batch** of this version.

Edge cases (reuse.md "Preconditions and edge cases"): nothing in the store (first run,
or first run after migration) → all launch; a part present now with no prior DONE
entry → launches; a part no longer produced → absent from the manifest. **Missed
reuse is always safe:** if identical content ever lands under different URLs, that key
merely launches unnecessarily — never a wrong result (this is also why migration is
forward-only).

### 4. Retry — FAILED is not a tombstone

There is **one entry per key**; a DONE entry's output is frozen (write-once), but a
**FAILED entry is retryable** (fragment-store.md "Retry"). A key whose only entry is
FAILED resolves to **launch**, advancing that entry FAILED → RUNNING → DONE in place.
Because resource requests are out of the key, bumping memory and re-running retries
the *same* key after an OOM. This **supersedes** 01/earlier framing of "failure
recovery is a new version, not an in-place retry": new-version and retry are the same
store operation, so there is still no separate single-fragment retry mechanism.

### 5. Status split — storage vs DB

- **Storage** holds the one durable fact: `fragments/{hash}/index.json` present ⟺
  DONE, and it lists the output URLs. The successful set of the store is thus
  self-describing from blob storage alone.
- **The DB** holds all live/mutable status: whether a key is RUNNING or FAILED, which
  batch owns it, and the batch's k8s/billing fields (already on `Batch` from 01).

Status **must** be in the DB, not a mutable blob: the resolve decision in §3 is a
check-then-act needing **compare-and-swap** (a hash-keyed unique constraint /
`SELECT … FOR UPDATE`), or two concurrent re-runs both launch the same key and
double-run it; and a dead pod cannot write its own "failed" (terminal state is derived
from marker presence, not pod self-report). See fragment-store.md "Status".

### 6. Linked / attached fragments — no Job, store-sourced contribution

A linked or attached fragment is in **no batch** of this version. The coordinator
takes its manifest contribution directly from the store entry it resolved to — whose
`index.json` already points at that entry's store URLs (link, not copy). For an
**attached** fragment the version's recursive merge (03) simply **waits** until that
in-flight entry reaches DONE. The merged `info.json` then lists store URLs for linked
and attached parts transparently.

### 7. Who links — and why no shared SDK link helper is needed

Reuse needs *unchanged parts to keep their URL*. Linking is always just **referencing
an existing URL in a manifest** — never byte I/O — so wherever it's wanted it's a
trivial string copy, and **no shared SDK helper is warranted**:
- **Fragmentable process outputs** — reuse is **coordinator-driven** (§3). An unchanged
  fragment is not re-run; the coordinator references its content-addressed store URL
  directly. A fragmentable `run()` only ever writes its one part; it never decides
  "this part is unchanged, link it". So no "emit prior URL" helper.
- **Whole-dataset processes that pass parts through** (e.g. `join`'s concat path, 06):
  the process's own `run()` writes an `index.json` whose `parts` map **copies the
  input's part URLs verbatim** — a plain string copy in that process, no helper,
  no coordinator.
- **Hand-constructed multi-part datasets** — the **manual edit**, which
  [09](./09-manual-edits-as-parts.md) builds **frontend-side via a dataset-construction
  endpoint** taking a parts map of URLs: the frontend passes prior URLs for untouched
  lines (link) and a new upload for the edited line, chaining each edit dataset off the
  previous so edits accumulate. The "linking" is choosing URLs.

So the earlier-planned shared SDK `write_part_fragment` link helper and standalone
`apply_manual_edits.py` rework **drop out** of this plan.

### 8. CLAUDE.md invariant note (post-build task from the architecture)

Per [index.md "Implementation note to carry forward"](./architecture/index.md), **add
a note to `CLAUDE.md`** recording the link-don't-copy invariant as a **review-time
check** — pointing at the **dataset-construction endpoint and its frontend callers**
([09](./09-manual-edits-as-parts.md)), the one place a human chooses which URLs to
reuse, rather than at an SDK helper. Easy to check by reading code, hard to enforce at
runtime → a review check, not a build-time gate.

### 9. No retention/GC concern

Linking/attaching references other entries' byte locations, but the system has **no
per-version/per-dataset/per-process deletion** — the only delete is a whole project
(all its storage together). Links only exist within one project, so a reference can
never dangle; no link-aware GC (reuse.md "No retention problem").

## Design decisions to confirm

1. **Store layout — CONFIRMED: physical `fragments/{hash}/`** (not DB-tracked
   location): location known at launch, finished output found by one GET of
   `index.json`, no DB round-trip to locate bytes.
2. **Content key — CONFIRMED: canonical hash of the per-fragment process-spec
   document** (§1), not a separately-assembled tuple. Rests on content-addressed file
   URLs + an env reference that pins immutable code; canonical serialization required.
3. **Retryable FAILED — CONFIRMED** (as the attempt-dir layout encodes: new
   `{batch_id}/` per attempt until one writes `index.json`). Not a tombstone; a
   transient infra failure must not poison a key.
4. **Attach-vs-launch — CONFIRMED: no CAS/locking.** A **unique constraint** on the
   key gives a cheap RUNNING row for attach and collapses a same-instant double-launch
   (second inserter attaches); **storage last-writer-wins on `index.json` is the
   correctness backstop** (concurrent attempts write distinct `{batch_id}/` dirs; the
   loser's dir is harmless litter). No `SELECT … FOR UPDATE` / advisory locks.
5. **Manual-edit reshaping — CONFIRMED: its own plan,
   [09](./09-manual-edits-as-parts.md)** (depends on 03+05). 05 only needs the store;
   09 turns the edit input into per-line parts so reuse actually triggers on a line
   edit. The SDK link helper is dropped (§7).
6. **Hashed input persistence — CONFIRMED: store it as
   `fragments/{hash}/task.json`** (storage, not a DB column). It is the canonical
   narrowed spec doc that was hashed (`hash(task.json) == {hash}`), written by the
   coordinator at launch, immutable/idempotent (a concurrent attempt writes identical
   bytes), and holds no secrets (auth-free `/files/...` URLs). The DB store row carries
   only key + status + batch pointer + output location; "why did this key match?" is
   answered by reading `task.json`.

## Validation — store behaviour against live local deployment

Prereq: 03 (and ideally 04). Use a fragmentable processing step over a multi-line
survey. The reuse signal is "a dataset input part changed URL" — exercise it
generically here (re-register an input dataset with two parts swapped for new URLs, or
change the parameter feeding two parts); the full manual-edit→parts flow is validated
in [09](./09-manual-edits-as-parts.md), which doesn't need to land first.

1. **v1 baseline:** process a 200-flightline survey → all 200 keys absent → all
   launch; each writes `fragments/{hash}/…` + `index.json`; output rootless, viewable
   (02).
2. **v2 two-part change:** produce a new input where exactly two parts (`L050`,
   `L137`) have new URLs and the other 198 keep their v1 URLs. Re-run → **exactly two
   keys launch**; the other 198 **link** to their DONE store entries (no Job); merged
   `info.json` lists the store URLs. Confirm **byte-for-byte** identity of the 198
   parts (same URLs) and that only two pods were billed.
3. **Concurrent re-run (attach):** while v2's two fragments are still RUNNING, change a
   third part `L200` and re-run → v3's `L200` key launches; v3's `L050`/`L137` keys
   are unchanged and **RUNNING** → v3 **attaches** (no relaunch); the other 197 link.
   Confirm v3 launches exactly one pod, both v2 and v3 terminalize when the shared
   fragments finish, and v2's work is neither duplicated nor clobbered.
4. **Retry in place:** make one fragment FAIL (bad part / force OOM). Re-run with the
   **same inputs** (and, separately, with **more memory**) → the failed key resolves
   to FAILED → **launches again under the same key**; the rest link. Confirms FAILED
   is retryable without an input change.
5. **Non-fragment param change:** change a scalar → every key changes → **all
   re-run**.
6. **New/removed part:** add a flightline (no prior entry → launches); remove one
   (absent from manifest).
7. **Missed-reuse safety:** force a producer to re-mint a URL for an unchanged part →
   that key launches unnecessarily but the result is still correct.
8. **CAS:** fire two identical re-runs simultaneously → exactly one launches the
   shared key, the other attaches; no double-run.

Pass = a two-line edit recomputes two fragments and links the rest byte-for-byte; a
concurrent re-run attaches in-flight fragments; a failed fragment retries in place;
coarse/edge/CAS rules behave per fragment-store.md + reuse.md.

## Affected files

- `backend/models/process.py` — content key = canonical hash of the per-fragment
  spec doc; write that doc to `fragments/{hash}/task.json` at launch; `fragment_store`
  resolution (link/attach/launch) in `run_task` (unique constraint on the key, no
  locking); retryable FAILED; linked/attached recording + store-sourced manifest
  contribution; attach-wait in the recursive merge; feed the launchable set to the
  batcher.
- `backend/models/dataset.py` — manifest links point into `fragments/{hash}/`.
- `backend/alembic/versions/<new>.py` — `fragment_store` table (key unique constraint)
  + key/location columns; backfill legacy fragments with no key and in-place location.
- `deps/Ymerflow-process-sdk/ymerflow_runner/runner.py` — write fragment output to
  `fragments/{hash}/{batch_id}/` + atomic `index.json` at the key-derived path.
- `CLAUDE.md` — the link-don't-copy review-invariant note pointing at
  [09](./09-manual-edits-as-parts.md)'s dataset-construction endpoint + frontend
  callers (not an SDK helper).
- Manual-edit reshaping (the edit→parts-dataset flow, the construction endpoint, the
  frontend edit UX) is **not here** — it's [09](./09-manual-edits-as-parts.md).

## Not doing

- No content hashing of **output** bytes (URL equality is the signal; the key hashes
  inputs/params/code, not produced bytes).
- No move-at-commit / storage symlinks — the `index.json` marker indirection is the
  link (fragment-store.md "Why not move-at-commit, and why not symlinks").
- No link-aware GC (no per-version deletion exists).
- No change to `parallelism`/batching mechanics (04) — the store only changes *which*
  fragments launch; batching distributes whatever that set is.
