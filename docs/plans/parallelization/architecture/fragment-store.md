# Content-addressed fragment store

Part of the survey-parallelization architecture. This document specifies the
**fragment store**: how a version fragment is identified by the content it
computes rather than by the version that requested it, how a re-run resolves
against the store (**link / attach / launch**), the retryable-failure lifecycle,
the on-disk layout, and where mutable status lives.

It is the foundation the execution and reuse docs now build on, and it
**supersedes** two things in earlier drafts of those docs: the
`(process_id, version, part_path)` fragment identity and compare-to-**N−1** reuse
rule in [`version-fragments.md`](./version-fragments.md) and
[`reuse.md`](./reuse.md), and the "failure recovery is a new version, not an
in-place retry" rule. Both are restated here in content-addressed terms, and
those docs reference this one.

## Why content-addressing

A fragment's output is a pure function of what determines it: the process **code**,
its **non-fragment parameters**, and the **input bytes** for its part. Storage is
write-once — `same URL ⟺ same bytes` ([`reuse.md`](./reuse.md)) — so "the input
bytes for a part" is captured exactly by the *set of input part URLs*. Therefore
two fragments that would compute the same output can be recognised **before**
running either, by a hash of their determinants, and share a single execution and
a single stored result.

This generalises reuse from "compare the previous version" to "look the result up
in a store," and it is what lets concurrent re-runs cooperate: a second re-run
that needs a fragment another re-run is already computing **attaches** to that
in-flight work instead of duplicating it.

## The fragment key

A version fragment is identified by its **content key**, which is simply the
**canonical hash of the per-fragment process-spec document** — the env +
process-type + params YAML/JSON that already defines a process version. Nothing new
to assemble: everything that determines the output is already in that document, and
because its params reference files by **content-addressed URL** (`same URL ⟺ same
bytes`, [`reuse.md`](./reuse.md)), hashing the document captures input-content
identity for free.

The determinants it therefore folds in:

- **the code** — `process_type` and the **environment** reference. The environment
  must pin **immutable code** (a new build ⇒ a new environment the spec points at), so
  that a bug-fix re-run with unchanged inputs flips the hash rather than serving a
  stale result.
- **the non-fragment parameters** — scalars, config, a whole-dataset parameter with
  no parts. They are shared across a version's fragments, so any change re-keys
  *every* fragment — the coarse "non-fragment parameter changed ⇒ rerun all" rule.
- **the input part URLs** — the dataset params. An absent/empty part contributes no
  URL, so present-vs-absent changes the key.

Deliberately **not in the document**, hence excluded: the resource requests (`cpu`,
`memory`, `parallelism`, and the whole-run `deadline`). None affect output — and
excluding them is exactly what makes "re-run with more memory" (or a longer deadline)
resolve to the **same** key, retrying the failed fragment rather than forking a new
one (see Retry).

**Per-fragment narrowing** is the one subtlety. The version-level spec references
each dataset by its `info.json` URL (the manifest); at fan-out the coordinator
narrows each dataset param to *that part's* file URL(s). The key is the hash of **that
narrowed doc**, so the env/type/non-fragment params form a common prefix across a
version's fragments (change one ⇒ all re-key) while only the narrowed part URLs differ
(change one part's URL ⇒ only that fragment re-keys). The doc must be serialized
**canonically** (stable key order/whitespace) so logically-equal specs hash equal.

The key replaces the `(process_id, version, part_path)` identity in
[`version-fragments.md`](./version-fragments.md): a fragment belongs to the
**store**, not to a version. `part_path` remains the fan-out *address* within a
version (which part of which input a fragment covers); the stored *identity* is
the key. A **batch** (one Kubernetes Job/pod) keeps its own identity and still
owns the per-run k8s / billing / log fields.

## ProcessVersion is a manifest

A `ProcessVersion` no longer *owns* fragments; it **references** them. A version
is an ordered set of fragment keys — the union of parts across its dataset inputs,
each mapped to its key — plus the version's parameters, type, environment and
`parallelism`. Its state is **derived** from the referenced fragments (below).
Two versions that present the same inputs and code reference the same keys, and
therefore the same stored results, whether created a minute or a month apart.

## Resolving a version: link / attach / launch

To realise a version, the coordinator computes each fragment's key and resolves
it against the store, inside a transaction that makes check-and-act atomic (see
Status):

- **DONE** — a successful result exists. **Link** it: the version references the
  stored output URLs; nothing runs.
- **RUNNING** — another batch is already computing this exact key. **Attach**: the
  version references the same in-flight entry and waits on it; **no second batch
  is launched**.
- **FAILED or absent** — no usable result. **Launch**: the coordinator packs this
  fragment, with the other launchable ones, into a batch under the `parallelism`
  ceiling and runs it.

Only the launchable fragments are batched; linked and attached fragments run no
pod. This is the mechanism behind the concurrency goal: a re-run of line B started
**while line A's re-run is still in flight** attaches A (unchanged key, RUNNING)
and launches only B — A is never recomputed, and neither clobbers the other.

## Retry: FAILED is not a tombstone

There is **one entry per key**. A successful result is frozen — its output bytes
are write-once and never recomputed. But **FAILED is a retryable status, not a
permanent occupant**:

- a result *given success* is deterministic in the key; a *failure* is not — OOM,
  deadline, eviction, spot reclaim and image-pull flakes are functions of
  infrastructure and luck, not of the key. Memoising a failure would memoise a
  non-deterministic outcome;
- so a key whose only entry is FAILED resolves to **Launch**. Re-running the
  process — or bumping memory and re-running, which is the **same** key because
  resource requests are out of the key — retries that fragment in place. The
  entry's status advances FAILED → RUNNING → DONE; its identity never changes and
  its eventual successful output is still write-once.

This overturns "failure recovery is a new version, not an in-place retry" in
[`version-fragments.md`](./version-fragments.md): there is no distinction any
more — "new version" and "re-run in place" both reduce to the same store
operation (resolve key → FAILED → relaunch the entry).

## On-disk layout

A fragment's input and outputs live under a path derived from its key:

    fragments/{hash}/
        task.json             the hashed input (spec doc) — hash(task.json) == {hash}
        {batch_id}/           one dir per attempt — that attempt's data files
            <part files…>
        info.json             the commit marker: written once, by the winner

- **`task.json` is the hashed input** — the canonical per-fragment spec doc from which
  `{hash}` was computed (so `hash(task.json) == {hash}`, a cheap integrity check and
  the answer to "why did this key match?"). The coordinator writes it at launch; it is
  immutable and content-addressed, so a concurrent second attempt writes byte-identical
  bytes (overwrite is a no-op — no CAS needed). The URLs it contains are the auth-free
  `/files/...` URLs, so it holds no secrets. Together with `info.json` this makes the
  store **self-describing on disk**: input *and* output at a key-derived path.
- **Attempts are keyed by batch id** — the UUID the coordinator already mints per
  Kubernetes Job — **not a sequential counter**. A fresh attempt gets a fresh
  `{batch_id}/`: no counter to read-modify-write, no enumeration. Failed attempts
  leave unreferenced data under the same `fragments/{hash}/`, harmless litter
  (there is no per-version deletion; whole-project deletion sweeps everything
  together — [`reuse.md`](./reuse.md)).
- **`info.json` is the stable commit marker.** It lives at the key-derived path
  `fragments/{hash}/info.json`, so the finished output is found by a **single GET
  of a known path — never by enumerating attempts**. It is written **last and
  atomically**, by the **winning attempt only**, after that attempt's data files
  are durably written, and it lists those files' URLs (which embed the winning
  `{batch_id}`). Its **presence ⟺ the fragment is DONE**; a crash can only ever
  drop it, never leave a premature one. Because a DONE fragment never re-runs, it
  is written exactly once and never overwritten.

Both files are named `info.json`; they are distinguished by **path and role**, not
name. The per-**dataset** `info.json` at the version's `datasets/{dataset_id}/` is
a `{ id, mime_type, dataset_name, files, parts }` manifest, produced by the backend
by the recursive merge of the fragments' markers (see
[`version-fragments.md`](./version-fragments.md), "Output layout and assembly"),
listing the links into the fragment store. The per-**fragment** `info.json` at
`fragments/{hash}/info.json` is the fragment's commit marker, **written by the
winning pod itself** (last, a single atomic `PutObject`). Because one fragment
commonly produces several output datasets but has exactly one content key, its
marker wraps per-output **one-part slices** of that same manifest schema in an
`outputs` map keyed by output name — `{ "outputs": { "<dataset_name>": { id,
mime_type, dataset_name, files|parts }, … } }`. The merge is a trivial per-output
JSON union precisely because each slice is a one-part instance of the dataset
manifest schema. (The backend writes and promotes no marker — it only reads the
pod's.)

### Why not move-at-commit, and why not symlinks

Both were considered and rejected, because the storage framework is **fsspec over
S3/MinIO** — an object store with neither an atomic rename nor a link primitive:

- **Move-at-commit** (write to a temp dir, move into a canonical dir on success)
  would, on an object store, be a server-side `CopyObject` — an
  **O(output-bytes) duplication**, paid on *every* commit including the common
  first-try success — to buy only cosmetic canonical paths. The tiny `info.json`
  marker already provides the atomic commit; the heavy bytes never need to move.
  (On a POSIX filesystem, where rename is atomic and free, move-at-commit would be
  the obvious choice — but that is not our backend.)
- **Symlinks** do not exist in S3/MinIO (the one near-thing, website-redirect
  metadata, only fires through the website endpoint, not the S3 API we use). The
  equivalent already lives one layer up: the marker/manifest **references** the
  bytes by URL ([`reuse.md`](./reuse.md), "URL identity is content identity").
  That manifest pointer is our link — free, inspectable, already spanning versions
  and projects.

## Status: what lives where

The store splits **durable fact** from **live status**:

- **In storage** — the immutable facts: the **input** (`task.json`, written at
  launch) and, on success, the **output** (`info.json` present ⟺ *this fragment is
  DONE and here are its output URLs*). Together they make the store self-describing
  from blob storage alone.
- **In the backend database** — everything mutable or live: whether a key is
  RUNNING or FAILED, which batch is computing it, and the batch's `k8s_job_name` /
  `started_at` / `completed_at` / deadline / log tracking / billing clock.

Status must live in the database, not in a mutable blob, for three reasons:

1. **The resolve decision needs compare-and-swap.** "Is this key RUNNING? if so
   attach, else launch" is a check-then-act that must be atomic, or two concurrent
   re-runs both launch the same key and double-run it. A DB row keyed by hash
   (unique constraint / `SELECT … FOR UPDATE`) arbitrates this; an object store,
   which has no CAS, cannot.
2. **A dead pod cannot report its own failure.** Terminal state is derived from
   the artifact (marker present ⇒ DONE) and the batch (Job terminal, marker absent
   ⇒ FAILED) — never from the pod writing "failed", which an OOM/eviction
   prevents. A `status: running` field in a blob would get stuck at running
   forever when the pod vanishes.
3. **"Running" is not a durable fact.** You cannot crash-safely record "in
   progress" in a write-once store. The only thing storage should assert is
   completion.

## Two state notions: live store status vs. frozen fragment state

There are **two** distinct states, and conflating them is a bug (a later re-run would
retroactively make an earlier failed version look successful, and orphan its failure
logs):

- **Store-entry status** (per content key): the **live/final** roll-up over the
  entry's attempts, *evolving* — used **only to resolve a future version** (DONE →
  link, RUNNING → attach, FAILED/absent → launch) and to back the CAS unique row. Once
  any attempt succeeds it is DONE forever.
- **`VersionFragment` state** (per version × part): the outcome of the **specific
  attempt that version's fragment bound to**, **frozen** at that attempt's
  terminalization — *this* is what you read when you look at an existing
  `ProcessVersion`. It is never retroactively changed by a later version's attempts.

A `VersionFragment` resolves to one of: **LAUNCH** (it creates an attempt — a run of
this fragment inside a **Batch**/pod — and freezes its state from that attempt's
outcome), **ATTACH** (it binds to an in-flight attempt another fragment launched and
shares *that* attempt's outcome), or **LINK** (it binds to a prior DONE entry; state =
DONE, no attempt). **Logs live on the Batch** (the pod); a `VersionFragment` reaches
its logs via its bound attempt (`VersionFragment → attempt → Batch`).

Worked attribution: ProcessVersion 1's fragment LAUNCHes Batch 1, which **fails** → PV1's
fragment is **FAILED**, owning Batch 1's logs, **frozen**. ProcessVersion 2 (same key —
resource requests aren't in it — but a bigger memory request) resolves the key (still
FAILED at that moment) → LAUNCHes Batch 2 → **succeeds** → PV2's fragment DONE and the
store entry now DONE. **PV1 is untouched**: its fragment stays FAILED with Batch 1's
logs, because its state was frozen to the attempt *it* ran, not to the entry's live
status. The entry being DONE only matters to a *future* version's reuse resolution.

## Relationship to the other docs

- **Reuse** ([`reuse.md`](./reuse.md)) — the URL-identity foundation is unchanged;
  what changes is that the memoization key is this content key and comparison is
  against the store, not against N−1. The reuse rule is restated there in these
  terms.
- **Execution** ([`version-fragments.md`](./version-fragments.md)) — batching, the
  `parallelism` ceiling, Kueue admission, per-batch billing, the recursive
  `info.json` merge and derived version state are all unchanged; they now operate
  on fragments **resolved from the store** rather than freshly minted per version.
- **No retention problem** — links across versions are URL references within one
  project, and the only deletion is whole-project, so a link can never dangle
  ([`reuse.md`](./reuse.md)).

## Migration of existing processes and versions

### Nothing heavy moves, and nothing recomputes at migration time

Migration does **not** re-home existing output bytes into `fragments/{hash}/`, and
does **not** compute keys for historical versions. Both would be pointless and
expensive: re-homing is an O(all historical data) object-store copy, and
historical results are already correct where they sit. The fragment store is
**forward-only** — populated by runs that happen *after* the migration.

This is safe by the reuse principle that **missed reuse is never wrong, only
slower** ([`reuse.md`](./reuse.md)): a historical result that is not in the store
simply cannot be linked to, so the first re-run after migration **recomputes**
instead of linking. Nothing is corrupted; the store then contains that process's
fragments and every subsequent re-run links normally. The migration therefore
triggers **no mass recompute** — a process pays one full recompute only if and
when the user actually re-runs it.

### The one metadata migration: legacy versions become single-fragment versions

Today every version is effectively non-fragmented: one Kubernetes Job, one output
dataset rooted at `processes/{process_id}/{version}/datasets/{id}/`. That is
exactly the degenerate case of the new model — a version with a single fragment at
`part_path = root` in a single batch ([`version-fragments.md`](./version-fragments.md),
"Full unification, no fast path"). So the migration recasts each existing
`ProcessVersion` into that shape, as a **metadata-only Alembic migration** (no
bytes touched):

- create one **batch** row per version, moving the version's per-run fields down
  onto it — `k8s_job_name`, `started_at`/`completed_at`, resource requests,
  deadline, log tracking, billing clock — since those now live on the batch;
- create one **fragment** row (part = root) whose recorded **output location is
  the version's existing dataset path, in place** — it is *not* moved to
  `fragments/{hash}/`, and it is given **no content key**, so it is never a link
  target;
- leave `ProcessVersion` holding only parameters / type / environment /
  `parallelism`, with state **derived** from its single fragment.

Recording the output *location* on the fragment (rather than assuming a scheme) is
what lets legacy fragments at `processes/.../datasets/` and new fragments at
`fragments/{hash}/` coexist under **one read path**: state derivation and output
discovery ask "is this fragment's marker present at its recorded location,"
heterogeneous path notwithstanding. The marker filename is the **same**
(`info.json`) for legacy and new fragments alike — only the *location* differs,
which is exactly why recording the location rather than assuming a scheme
suffices.

Giving legacy fragments **no content key** is deliberate. Even if a key were
computed, a *fragmentable* re-run fans out per flightline, so its per-line keys
(input = one line's URL) could never match a legacy *whole-survey* fragment's key
(input = the root URL) — the granularities differ. The only case a legacy key
could ever be linked is an unchanged, still-non-fragmented re-run — a marginal win
not worth computing historical image digests and input sets for. Forward-only is
simpler and loses effectively nothing.

Why migrate the rows at all, rather than branch the read path on "version has no
fragments"? Because the architecture's **"full unification, no fast path"** rule
([`version-fragments.md`](./version-fragments.md)) applies to history too: after
the migration there is exactly one model — every version, old or new, is
fragments-in-batches — and no legacy branch to carry. The migration is cheap
precisely because it is metadata-only. (A read-time adapter that synthesises the
single root fragment on the fly is functionally equivalent for correctness, but
trades the one-time migration for a permanent compatibility branch against the
no-fast-path rule; the stored backfill is recommended.)

### Migrate with no jobs running

The migration is applied in a **maintenance window with no running jobs** (drain
first). Every backfilled version is then terminal, so there is no live-Job handoff to
get right across the schema change. Migrating with jobs in flight is **not supported**
— operators must quiesce the cluster before applying it.

### Migration hygiene

The Alembic revision id must come from **real entropy**, and any seeded row ids
must be **real UUIDs from a generator** — never hand-invented — per the
repository's migration rules (CLAUDE.md, rules 9–10).
