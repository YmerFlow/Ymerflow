# Stop the steps form captioning every row with the entry-point group name

**State:** implemented 2026-11-30 (root cause corrected during implementation — see below)
**Labels:** bug, regression, frontend, jsoneditor
**Related:** `deps/ymerflow-processing/docs/plans/schema-ergonomics.md` (issue 1, option S1)

## Motivation

In the generated pipeline **steps** form (Process TEM / QC TEM), every step row
is captioned with the raw entry-point group name —
**`ymerflow.processing.filters*:`** (the `*` is rjsf's required marker, `:` its
label separator) — repeated once per step. In the live form that is 13 such
captions. The step **picker** inside each box and the parameter fields are
correct; only the per-row heading is wrong.

This is a **regression**, not a long-standing schema wart. It appeared on
2026-11-20 in the "Widget config styling" frontend cluster. The fix lives
entirely in `frontend/` and leaves the generated schema untouched.

## Where the caption comes from (schema)

The steps field is an array. Each element's schema is the generated step union:

```jsonc
{
  "type": "array",
  "title": "Steps",
  "items": {
    "anyOf": [ /* 33 branches, one per step */ ],
    "title": "ymerflow.processing.filters",   // ← the leaked caption, = group name
    "description": "ymerflow.processing.filters"
  }
}
```

`items.title` is the raw group string. swaggerspect sets it
(`swaggerspect/__init__.py:45`, `docs["title"] = group`, propagated onto the
array/items node at `:133`/`:147`); `steps_schema()`
(`deps/aem-processes/aem_processes/yf_processing_process.py:45`) re-titles the
*outer* array to `"Steps"` but leaves `items.title` as the group name. Each
array item is this anyOf node, and rjsf uses that title as the item field's
label.

## Root cause (corrected during implementation)

**The original analysis in this plan was wrong, and the mandated spike caught
it.** The plan had claimed the caption was a `<legend>` emitted by
`CustomTitleFieldTemplate`, fixable by wiring `TitleContext`'s `suppressTitle`
into that template. Implementation disproved this:

- Applying the proposed `suppressTitle` change to `CustomTitleFieldTemplate.jsx`
  produced a **byte-identical DOM** — a confirmed no-op. In the live steps form
  the only `<legend>`s were `Steps*` and `sink`; the group name was never a
  legend. (The selected branch's own heading is independently blanked by
  `CustomObjectFieldTemplate` setting `title = ''`, so the legend path was
  already fully handled.)
- Instrumenting `CustomFieldTemplate.jsx` and reading the live props showed the
  caption is a **`.control-label`**, not a legend. Each steps array item is a
  field with:
  - `id = root_steps_0 … root_steps_12` (array-item ids end in `_<index>`),
  - `label = "ymerflow.processing.filters"` (= `items.title`),
  - `schema.anyOf` present, no `type`/`properties`/`items`.

  Because the anyOf node has no `type`/`properties`/`items`,
  `CustomFieldTemplate`'s `isObjectOrArray` test is false, so it is treated as a
  leaf and renders its `label` as a `control-label` — once per row.

So the leaked caption and the legend-suppression machinery never met because the
caption was never a legend. It is the array-item field's own label.

### Why the plan's `suppressTitle` approach could not have worked here

The must-not-break scalar-or-mapping parameters (`float | dict`,
`schema-ergonomics.md` issue 2) are **also** anyOf unions and their label (e.g.
`shallowest:`) comes from the **same** `CustomFieldTemplate` `control-label`.
Live props:

- leaked field: `id = root_steps_0`, `label = ymerflow.processing.filters`, `anyOf`.
- param to keep: `id = root_steps_4_cull_by_slope_shallowest`, `label = shallowest`, `anyOf`.

Both are anyOf unions, so `suppressTitle` (a union-vs-not signal) cannot
distinguish them. Worse, `CustomAnyOfField`'s provider covers the whole subtree,
so wiring `suppressTitle` into `CustomTitleFieldTemplate` would also have
suppressed legitimate nested legends inside union branches (e.g. `sink`) — a new
regression.

The real distinction is **array-item-ness**: a union that is an *array item* has
its selected variant named by the union's own picker/dropdown, so its field
label (the group name) is redundant; a union that is an *object property* keeps
its label because the property name is the only thing naming the field.

## Solution (implemented)

One structural change in `frontend/src/jsoneditor/CustomFieldTemplate.jsx`:
suppress the `control-label` only when a field is **both** a union
(`anyOf`/`oneOf`) **and** an array item (id ends in `_<index>`).

```jsx
const isUnion = !!schema?.anyOf || !!schema?.oneOf;
const isArrayItem = /_\d+$/.test(id || '');          // rjsf array-item id convention
const showLabel = displayLabel && label && !isObjectOrArray && !(isUnion && isArrayItem);
```

- Structural, never by matching the string `"ymerflow.processing.filters"`.
- Touches no schema — the two routes S1 flagged (`steps_schema()` override,
  swaggerspect change) are not needed.
- Fixes the same leak in every entry-point-group form (AEM inversion/forward,
  mag, layer configs), not just the two TEM process types.
- `CustomTitleFieldTemplate.jsx` is left **unchanged**, so no `<legend>` section
  heading and no object-property label can be lost — the widget-config-form
  regression test is satisfied by construction, not just empirically.

## Verification (Playwright, live app)

Validated against the running app on the Process TEM steps form (`.../v/5/s/0`):

- `ymerflow.processing` occurrences in the form DOM: **13 → 0**; total
  `control-label` count **106 → 93** (exactly the 13 leaked captions removed).
- Scalar-or-mapping param labels preserved: `shallowest:`, `steepest:` still
  render, as do all other param labels (`roll_column`, `pitch_column`,
  `max_correction`, `noise_exponent`, `scope`, …).
- `<legend>`s intact (`Steps*`, `sink`); no page errors.
- Screenshot: each step row opens directly on its step picker with no group-name
  caption.

No unit test: these templates render only inside a live rjsf `Form`, which the
repo's vitest setup does not mount; verification is in-app, as with
`plotview-gladly-errors.md`.

## Out of scope

- Issues 2–6 in `schema-ergonomics.md` (scalar-or-mapping unions, form-unfillable
  branches, the `sink` leak, enum strings, the validation cascade). This plan is
  only the group-name caption.
- Any swaggerspect change, and any `steps_schema()` schema post-processing. The
  fix is frontend-only and leaves the generated schema as-is.
