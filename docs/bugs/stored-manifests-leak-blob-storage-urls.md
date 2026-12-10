# Bug: Stored `info.json` manifests contain `s3://` blob-storage URLs, fetchable by any client

## Severity

**High (security / information disclosure)** — every dataset's `info.json` manifest is
written to storage with raw storage-scheme URLs (`s3://<bucket>/…`, `gs://…`, …) embedded
in its `parts`, and those manifest files are served verbatim through the **auth-free**
`/api/files/{path}` passthrough. Any client that can reach the app can therefore fetch a
file that reveals the storage provider, bucket naming (which embeds the project id), and
internal object layout. No bytes of the data are protected by this — the URLs alone are the
leak. The invariant this violates:

> **Nothing that is fetchable by a client may contain a blob-storage URL.** The frontend is
> allowed to fetch any file it likes; the guarantee must come from the files never
> containing storage-scheme URLs in the first place — not from hoping clients only read the
> "right" files.

## Symptoms

Observed on the local deployment (`http://192.168.1.142:30080`), project
`f2c4eb15-70ba-4328-b638-98021cc3e0b9`, process
`4dd78b6f-5e0e-4190-aa99-2f9856a521c2` v4, part `301201`:

The manual-edit viewer shows *"The saved edit on 'current.pre_averaging' could not be
loaded (Failed to fetch), so it is not shown and edits on that plot cannot be saved."* The
browser console pins it exactly:

```
Fetch API cannot load s3://ymerflow-project-f2c4eb15-…/uploads/45344255-…/inuse_diff_pre_averaging_301201.msgpack.
URL scheme "s3" is not supported.
```

The frontend had fetched the diff dataset's `info.json` directly and read a part URL out of
it — and that URL was `s3://…`. The "Failed to fetch" is a *downstream symptom*; the real
defect is that the manifest contained an `s3://` URL at all.

## Root cause

`info.json` manifests are stored on disk with **storage-form** (`s3://`, `gs://`, …) URLs.

For a user-constructed dataset (`create_dataset`, subplan 09), the manifest is written
straight from the storage-form `parts` map:

```python
# backend/routers/datasets.py:92-108  (abridged)
info_storage_url = f"{storage_base}/datasets/{dataset.id}/info.json"
info = {
    ...,
    "files": dataset.parts.get("files", {}),   # storage-form (s3://…)
    "parts": dataset.parts.get("parts", {}),    # storage-form (s3://…)
}
with fsspec.open(info_storage_url, "w", **storage_options) as f:
    json.dump(info, f, indent=2)
```

`dataset.parts` is storage-form because `Dataset.from_representation` translated the
incoming `/files/…` HTTP URLs back to storage URLs on the way in
(`backend/models/dataset.py:151`, `translate_urls_in_dict(..., to_storage=True)`), with the
explicit intent "so the stored manifest matches every other dataset on disk"
(`dataset.py:132-134`). Process outputs' manifests (written pod-side by the SDK runner) and
the content-addressed fragment manifests (`fragments/<hash>/info.json`) are stored the same
storage-form way.

That file is then served **verbatim** by the unified file endpoint, which is a pure byte
passthrough — it reverse-resolves the bucket, reads the object, and returns the bytes
unchanged (`backend/routers/datasets.py:458-537`). It never inspects or rewrites file
content, and correctly so: it is generic for `.msgpack` / `.xyz` / `.json` / anything.

The **only** place `s3://` → `/files/` translation happens is `Dataset.to_dict`
(`backend/models/dataset.py:56`, `translate_urls_in_dict(..., to_storage=False)`) — i.e. the
dataset **metadata endpoint** `GET /projects/{id}/dataset/{id}`. The DB column also holds
storage-form URLs, but the DB is never served raw — only through `to_dict`. The on-disk
manifest files are the one fetchable surface that leaks, and nothing translates them.

## Scope

This is **systemic**, not specific to manual edits:

- **every** `info.json` on disk (process outputs, fragment-store manifests, user-constructed
  edit datasets) stores storage-form URLs;
- the manual-edit case is simply the first place the **frontend** actually fetches a
  manifest file (via `loadPerLineEdit`), which is how it surfaced as a visible error.

## Why it is stored as `s3://` today (the tradeoff the fix must respect)

Storage URLs are host-agnostic and provider-correct for the in-pod coordinator that reads
`info.json` at fan-out (`docs/plans/parallelization/architecture/`). Storing them avoids
baking an environment-specific `backend_base_url` host into stored bytes. So the fix cannot
simply be "store the `/files/` HTTP form on disk" without reintroducing host-coupling.

## Fix options (for discussion — not yet decided)

The real fix is to change the **canonical on-disk form** so manifests leak nothing while
still resolving both in-pod and in-browser:

1. **Bucket-root–relative paths** (e.g. `datasets/<id>/parts/301201.msgpack`,
   `fragments/<hash>/…`) — host-agnostic *and* provider-agnostic; leaks nothing. In-pod
   resolves against `storage_base`, the browser against `/files/<bucket>/`. Cleanest, but the
   largest change: touches every manifest **writer** (pod SDK runner, fragment store,
   `create_dataset`) and **reader** (coordinator fan-out, `extract_dependencies`,
   `_derive_info_url`), and it changes fragment **content keys** (the manifest bytes feed the
   content hash), so it needs a migration story for existing on-disk manifests. **Recommended.**

2. **Store the `/files/` HTTP form on disk** — the same form `to_dict` already emits and the
   frontend already treats as safe; smallest change. Downside: re-introduces a
   `backend_base_url` host into stored bytes, exactly what storing `s3://` was avoiding.

Either way this is an architecture change across the parallelization/reuse machinery and
belongs in a `docs/plans/` plan before implementation (repo workflow rule 2).

## Interim mitigation (applied)

This bug does **not** fix the leak. Until the on-disk form is changed, the frontend was
stopped from *reading* storage URLs out of raw manifests — it now resolves part URLs through
the translated metadata endpoint (`GET /projects/{id}/dataset/{id}` → `to_dict`) instead of
`fetch`-ing the `info.json` file:

- `frontend/src/datamodel/inUseDiffs.js` — `loadPerLineEdit` (the load path that produced
  the "Failed to fetch") and `loadPrevEditParts` (the save path, same raw-manifest read).

That removes the user-visible breakage and, for `loadPrevEditParts`, also restores the
"link, don't copy" reuse check (previously its `s3://` read was swallowed by a `try/catch`,
so no prior line ever compared equal and every line was re-uploaded instead of linked —
CLAUDE.md rule 12). It is a *read-side workaround*: the manifests on disk still contain
`s3://` URLs and remain fetchable, so the security leak stands until option 1/2 lands.

## Notes

- The auth-free `/api/files/{path}` endpoint is intentional (the URL is the capability); the
  problem is purely the *content* of the files it serves, not the endpoint's auth model.
- Related: `fanout-collapses-to-edit-dataset-parts-when-input-is-root-file-url.md` (same
  process/version, same "Failed to fetch" family of symptoms, different root cause) and the
  subplan-09 manual-edit design (`docs/plans/parallelization/09-manual-edits-as-parts.md`).
