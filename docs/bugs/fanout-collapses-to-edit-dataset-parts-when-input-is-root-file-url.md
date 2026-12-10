# Bug: A manual-edit re-run fans out over only the edit dataset's parts, merging the whole survey into a single mislabelled part

## Severity

**High** — silent data corruption. A fan-out re-run of a processing block that has a
manual edit produces an output that is **structurally wrong and silently incorrect**: a
rootless dataset with a single part whose content is the *entire* survey, and (unless the
edited line happens to be first in root order) the edit is applied to the wrong soundings.
Nothing errors; the version completes `done`. The corrupted dataset then breaks the
manual-edit viewer ("Failed to fetch") and is unusable as a reuse base for further edits.

## Symptoms

Observed on the local deployment (`http://192.168.1.142:30080`), project
`f2c4eb15-70ba-4328-b638-98021cc3e0b9`, process
`4dd78b6f-5e0e-4190-aa99-2f9856a521c2` ("process block yf (fanout: avg + uncert cull,
pre-avg savepoint)"):

- **v1** (initial run) produced a correct output dataset `42b38b93…`: a normal **rooted**
  dataset with top-level `files` **and 30 line parts** (`301201`, `301301`, … `409301`).
- The user edited one flightline (`301201`) in the `pre_averaging` save point and hit
  **Save**, creating **v2**.
- **v2** produced output `b55d897e…` (`processed_data`) and `7f1145c6…`
  (`pre_averaging`) that are both **rootless** (`files: {}`) with exactly **one part,
  `301201`** — but that single part contains the **whole survey**: its stats report
  `Line.count = 5648` (the entire survey), whereas the real line-`301201` input part has
  only 253 soundings. The run report embedded in the output part confirms the fragment
  processed `"soundings": { "total": 5648 }` — i.e. it ran the whole survey as one job and
  wrote the result under the slug `301201`.
- Loading the result in the app shows: *The saved edit on "current.pre_averaging" could
  not be loaded (Failed to fetch), so it is not shown and edits on that plot cannot be
  saved. Reload the page to try again.* — a downstream consequence of the broken part map.

In short: **all parts merged together as if the result were the root part, but presented
as a single part named after the one edited line.**

## Root cause

The processing block has two dataset-valued parameters, committed in **two different URL
forms**, and the fan-out coordinator treats the two forms incompatibly.

### The two forms

`yf_process_tem` is `x-fragmentable: optional`, `x-fragmentable-default: parts` (type
schema). Both `input_data` and the save-point step's `diff` are `x-format: dataset`
fields. But:

- **`input_data` = a root-file URL**, `…/datasets/7c4b3fc7…/root.msgpack` — the dataset's
  **root data file**, the legacy whole-dataset form.
- **`diff` = an `info.json` manifest URL**, `…/datasets/1ed906ba…/info.json` — a
  per-line edit *dataset* (plan 09 form) with one part, `301201`.

`input_data` is **byte-identical in v1 and v2** — it was *not* changed by the edit. It was
set this way when **v1 was created via the MCP client**, which used the dataset's `url`
field as `input_data` — exactly as the `get_dataset` MCP tool instructs ("Use the 'url'
field as `input_data` when passing this dataset to `create_process`"). That `url` is the
root file (`root.msgpack`), not the `info.json` manifest.

### How fan-out treats them (backend/models/process.py)

The coordinator only recognises a dataset parameter as **fannable** if its URL ends in
`/info.json`:

```python
# backend/models/process.py:38-49  (_is_info_json_url)
return (isinstance(value, str)
        and "/datasets/" in value
        and value.rstrip("/").endswith("/info.json"))
```

`_fanout_fragments` builds the fan-out universe as the **union of part names across all
`info.json`-form parameters**, and narrows each fannable parameter per part; a non-
`info.json` value is passed through unchanged:

```python
# backend/models/process.py:1899-1922  (_fanout_fragments, abridged)
info_urls = _collect_info_json_urls(params)
if not info_urls:
    return None                      # ← no info.json input → whole-dataset single job
...
part_names = set()
for manifest in manifests.values():
    part_names |= set((manifest.get("parts") or {}).keys())
...
return [(f"parts/{slug}", _narrow_params(params, manifests, slug))
        for slug in sorted(part_names)]
```

```python
# backend/models/process.py:67-87  (_narrow_params, abridged)
if _is_info_json_url(obj):
    manifest = manifests[obj]
    part = (manifest.get("parts") or {}).get(slug)
    ...
return obj                           # ← non-info.json value passed through verbatim
```

### Why v1 was correct and v2 was corrupt

- **v1**: the only dataset parameter was `input_data` (root-file form). No `info.json`
  input → `_collect_info_json_urls` empty → `_fanout_fragments` returns `None` →
  **whole-dataset single job** (`process.py:1608-1615`). The SDK's `run()` processed the
  whole survey and wrote a normal **root + 30 parts** dataset. Correct. Fan-out never
  actually engaged — the `fragmentable: true` on v1 was moot given the root-file input.
- **v2**: hitting Save added the **only `info.json`-form parameter**, the `diff`. Now
  `_collect_info_json_urls` finds one manifest → fan-out **engages**; the universe = the
  union of `info.json` parts = the diff's `{301201}` → a **single fragment** at
  `part_path = parts/301201`. `input_data` (root-file form) is **not** narrowed — the
  fragment is handed the whole root (5648 soundings). The fragment runs the pipeline over
  the entire survey, the `diff` narrowed to `301201` is applied to it, and the whole-
  survey result is written under slug `301201` → a rootless dataset with one part
  `301201` containing everything.

So the edit's `info.json` dataset **became the sole fan-out driver**, collapsing the
universe to the single edited line, while the real survey input rode through un-narrowed.

### The `fragmentable` drop is a red herring here

The Save path also dropped `fragmentable` from `true` (v1) to `null` (v2):
`editedVersionRequest` (`frontend/src/datamodel/inUseDiffs.js:260-272`) omits the field
entirely, unlike the normal create path (`ProcessEditor.jsx:320/386`). But because the
type default is `"parts"`, `null` still resolves to fan-out-eligible, so this did **not**
change the outcome. It is a separate correctness/robustness bug (an edited version should
preserve the prior version's fan-out mode), not the cause of this corruption.

### Secondary: the edit may land on the wrong soundings

The diff is a **per-line** edit: its `apply_idx` runs 22–176, positional *within line
`301201`'s* 253-sounding part (plan 09, decision 1). Applied against the whole 5648-
sounding root, those indices only coincide with the intended soundings if line `301201`
happens to be the first block in root order; otherwise the edit silently lands on the
wrong soundings.

## Why this matters

- **Silent, not loud.** Both the collapsed fan-out and the un-narrowed input are accepted
  without error; the version terminalises `done`. The only visible fallout is the later
  "Failed to fetch" in the edit viewer, which looks like a transient network error.
- **The output is unusable and non-reuse-able.** The part map is wrong (one part = the
  whole survey, no root), so downstream consumers, the part/sounding navigation, and the
  manual-edit chaining (which keys reuse on per-part URLs) are all broken.
- **It is triggered by the normal edit workflow.** Any processing block whose dataset
  input is in the legacy root-file form — which is what the MCP `get_dataset` guidance
  produces, and what `ProcessEditor`'s drag-and-drop produces (below) — will corrupt on
  the first manual-edit re-run once the environment supports fan-out.

## The form inconsistency across entry points

The same `x-format: dataset` field is committed in different forms depending on how it was
set:

- **MCP `create_process`** — callers use the dataset's `url` (root file), per the
  `get_dataset` tool docstring ("Use the 'url' field as `input_data`"). → **root-file
  form**. (This is how v1 here was created.)
- **ProcessEditor drag-and-drop** — `applyCandidate` commits `dict.url`:
  ```js
  // frontend/src/widgets/ProcessEditor.jsx:274-277
  const value = field.format === 'dataset' ? dict.url : item.datasetPath;
  ```
  Its comment claims this is "exactly what a manual DatasetSelector pick stores" — which
  is **false**. → **root-file form**.
- **DatasetSelector (manual field pick)** — prefers the manifest:
  ```js
  // frontend/src/jsoneditor/DatasetSelector.jsx:34
  onChange(ds.info_url || ds.url);   // info.json preferred; root url only as fallback
  ```
  → **info.json form** (the fan-out-correct one, and the outlier).

So two of the three entry points produce the fan-out-breaking form, and the MCP docstring
actively recommends it.

The manual-edit Save path never reconciles this: `editedParameters`
(`frontend/src/datamodel/inUseDiffs.js:233-244`) carries `input_data` forward **verbatim**
via `{ ...editedVer.parameters }`, while the new `diff` is built as an `info.json` dataset
(`buildPerLineEditDataset` → `createDataset` → `created.info_url`,
`inUseDiffs.js:450-508`). Nothing detects that the two dataset params are now in
incompatible forms.

## Why a root-file (`.msgpack`) URL is accepted for a dataset field at all

This is deliberate **backwards compatibility**, and must stay. Before fan-out, a
`x-format: dataset` parameter simply *was* "the URL of the dataset's root data file," which
a whole-dataset `run()` opens directly with fsspec. Old environments and whole-only
process types still expect exactly that, and `extract_dependencies`
(`backend/models/process.py:257-304`) accepts any `/datasets/{id}/` file as a dependency so
wiring works for both forms. The `info.json` manifest form was layered on top as the
*fannable* reference.

The defect is not that the root-file form is accepted — it is that, in a **fan-out-capable
run**, the coordinator silently treats a root-file dataset param as a non-fannable whole-
dataset input and fans out over whatever other inputs happen to be in `info.json` form,
with **no guard** that all dataset inputs share the fannable form (and no attempt to lift a
root-file param to its sibling `info.json`, which exists — `imported_data.info_url` is
populated).

## Reproduction

1. Create a fragmentable processing block (`yf_process_tem`, env that supports fan-out)
   via the MCP client, passing a multi-part survey dataset's **`url`** (root file) as
   `input_data`. Run it → correct rooted output with one part per flightline.
2. In the app, open a save point in the output, edit one flightline, and hit **Save**.
3. Observe the new version's output: rootless, a single part named after the edited line,
   containing the whole survey (stats `Line.count` = full-survey count); run report shows
   `soundings.total` = the whole survey.
4. Observe the edit viewer fails with "… could not be loaded (Failed to fetch) …".

## Fix options (for discussion — not yet decided)

Per repo workflow the concrete fix belongs in a plan; recording the option space here.

1. **Normalise dataset params to `info.json` at the boundary.** Everywhere a dataset
   reference is committed into a parameter (MCP `create_process` input handling, the
   `get_dataset` tool guidance, `ProcessEditor` drag-and-drop, and the edited-version
   builder), use the manifest (`info_url`) rather than the root `url`. Make
   `DatasetSelector`'s `info_url || url` the single rule. Lowest-risk, addresses the common
   case, but relies on every caller behaving.

2. **Make the coordinator lift or reject root-file inputs in a fan-out run.** When a
   version is fan-out-eligible and *any* dataset param is fannable, resolve every root-file
   dataset param to its `/datasets/{id}/info.json` sibling before computing the universe
   (the manifest exists on disk), so all inputs fan out together. This fixes it regardless
   of how the param was committed.

3. **Fail loudly on mixed forms.** If a fan-out run finds a dataset param that is a
   root-file URL while others are `info.json`, raise rather than silently fanning out over a
   subset. Safest against silent corruption; should accompany 1 or 2, not replace them.

4. **Preserve `fragmentable` across edited versions.** Independently, have
   `editedVersionRequest` carry the prior version's `fragmentable` forward instead of
   dropping it to null.

The single deepest root cause is that `input_data` is stored in the legacy root-file form
rather than the `info.json` manifest. Had it been the manifest, both v1 and v2 fan out
correctly: v2's universe would be the 30 survey lines unioned with the diff's one line, the
diff narrowed per part (empty/passthrough for 29 lines, applied for `301201`), yielding a
correct 30-part output.

## Notes

- Fixing this does not require any on-disk format change or change to the diff math; it is
  about which URL form reaches the parameter and how the coordinator reacts to a root-file
  form during fan-out.
- Missed reuse is always safe (recomputation is correct); this bug is the opposite — a
  *wrong* result produced silently — which is why a loud failure on mixed forms (option 3)
  is worth having regardless of the chosen normalisation.
- Related: the CLAUDE.md "link, don't copy" review invariant and the plan-09 manual-edit
  design (`docs/plans/parallelization/09-manual-edits-as-parts.md`) assume the processing
  input is already in fannable form; this bug is what happens when that assumption is
  silently violated.
