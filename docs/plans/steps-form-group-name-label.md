# Stop the steps form captioning every row with the entry-point group name

**State:** analysis complete 2026-11-30, ready to implement once committed
**Labels:** bug, regression, frontend, jsoneditor
**Related:** `deps/ymerflow-processing/docs/plans/schema-ergonomics.md` (issue 1, option S1)

## Motivation

In the generated pipeline **steps** form (Process TEM / QC TEM), every step row
is captioned with the raw entry-point group name —
**`ymerflow.processing.filters*:`** (the `*` is rjsf's required marker, `:` its
label separator) — repeated once per step. In the live form that is 13 such
captions. The step **picker** inside each box and the parameter fields are
correct; only the per-row heading is wrong.

This is a **regression**, not a long-standing schema wart. Confirmed by git
history: it appeared on 2026-11-20 in the "Widget config styling" frontend
cluster, not from any rjsf upgrade (see "What exists"). The companion analysis
(`schema-ergonomics.md`, S1) framed this as possibly needing a `steps_schema()`
override or a swaggerspect change; the history shows the real cause is a gap in
the frontend template layer, so the fix lives entirely in `frontend/` and leaves
the generated schema untouched.

## What exists

Read against Ymerflow master as of 2026-11-30.

### Where the caption comes from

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
array item is this anyOf node, so rjsf renders `items.title` as the row heading.

### The frontend render path (`frontend/src/jsoneditor/`)

- `CustomForm.jsx:13` `CustomAnyOfField` wraps `fields.AnyOfField` in
  `<TitleContext.Provider value={{ suppressTitle: true }}>` — intent: "the union
  dropdown already labels the selected variant; tell it to drop its own heading."
- `CustomObjectFieldTemplate.jsx:24,34` is the **only** consumer of
  `suppressTitle`: when set, it blanks the object's own title
  (`passedProps.title = ''`). It also sets `suppressTitle` for the single child
  of a pure wrapper, detected structurally.
- `CustomTitleFieldTemplate.jsx:8` renders the `<legend>` heading for object/array
  sections: `if (!title) return null; return <legend>{title}…</legend>`. It
  renders **any** truthy title unconditionally and does **not** consume
  `TitleContext`.

So the suppression and the title rendering don't meet: `suppressTitle` reaches
the ObjectFieldTemplate (which blanks the *selected branch's* heading, so that
one is correctly hidden), but the array-item anyOf's own title is emitted by
`CustomTitleFieldTemplate`, which `suppressTitle` was never wired to cover. That
title leaks onto every row.

### History — the regression

rjsf is not the cause: it entered the repo already at v6 (`9068b89`, 2026-01-22,
v6.2.5) and only took a minor bump to 6.6.2 (`223969b`, 2026-06-24). No v5→v6
upgrade ever happened. The cause is the 2026-11-20 "Widget config styling"
cluster, whose two halves don't meet:

- `bff450f` (00:25) introduced `CustomObjectFieldTemplate` + the
  `CustomAnyOfField` `suppressTitle` wrapper — suppression wired only into the
  ObjectFieldTemplate.
- `59292c9` (00:41) + `61ff055` registered/created `CustomTitleFieldTemplate`,
  which renders every truthy title — including the array-item anyOf title the
  suppression was never extended to cover.

Before this cluster `CustomForm` registered only `ButtonTemplates` and
`FieldTemplate`; titles used rjsf's defaults and `suppressTitle` did not exist,
so the group-name title was not surfaced this way.

## Design

Complete the mechanism the 2026-11-20 cluster started: make
`CustomTitleFieldTemplate` honor `suppressTitle`, so the title the
`CustomAnyOfField` provider already marks as redundant is actually dropped.

```jsx
// CustomTitleFieldTemplate.jsx
import { useContext } from 'react';
import { TitleContext } from './CustomObjectFieldTemplate';

export default function CustomTitleFieldTemplate(props) {
  const { suppressTitle } = useContext(TitleContext);
  const { id, title, required, schema, optionalDataControl } = props;
  if (suppressTitle || !title) return null;
  // …unchanged <legend> below…
}
```

`CustomAnyOfField` already renders `fields.AnyOfField` inside
`<TitleContext.Provider value={{ suppressTitle: true }}>`, so every title the
AnyOfField subtree emits — including the array-item union's own heading — is
marked redundant; this change is what finally reads that mark. The selected
branch's heading is independently blanked by `CustomObjectFieldTemplate`
(`title = ''` → `CustomTitleFieldTemplate` returns null anyway), so there is no
double effect.

This keeps the codebase's stated discipline: suppression is **structural**
(driven by the union/wrapper context), never by matching the string
`"ymerflow.processing.filters"` or comparing names. It also fixes the same leak
in every entry-point-group form (AEM inversion/forward, mag), not just the two
TEM process types, and touches no schema — the two routes S1 flagged
(`steps_schema()` override, swaggerspect change) are not needed.

### The one risk to verify (spike before/at implementation)

**Does the array-item union title actually render inside the `CustomAnyOfField`
provider's subtree?** If rjsf's parent `SchemaField` emits the item's
`TitleField` *before* delegating to `AnyOfField` (i.e. outside the provider), the
context fix won't catch it. Confirm by rendering the steps form in the running
app with a `console.log` of `{ title, suppressTitle }` in
`CustomTitleFieldTemplate`, or step the React tree. Expected: the leaked
`ymerflow.processing.filters` title arrives with `suppressTitle === true`.

If it arrives with `suppressTitle === false` (rendered outside the provider),
fall back to the structural variant: in `CustomTitleFieldTemplate`, also return
null when the node is a union selector heading — `schema?.anyOf || schema?.oneOf`
present — since the dropdown and the selected branch already name it. (Same
structural test the ObjectFieldTemplate uses for wrappers.)

**Must-not-break (issue 2 interaction):** the scalar-or-mapping parameters
(`float | dict`, `schema-ergonomics.md` issue 2) are also anyOf and also wrapped
by `CustomAnyOfField`. Their parameter label (e.g. `shallowest:`) comes from
`CustomFieldTemplate` (`control-label`), **not** from the `<legend>`
`CustomTitleFieldTemplate` renders, so suppressing legends inside unions must
leave those labels intact. The spike must check one such field still shows its
name. (Either variant above only touches `<legend>` headings, so this should
hold — verify, don't assume.)

## Order of work

1. Spike: instrument `CustomTitleFieldTemplate` in the running app, confirm the
   leaked title arrives with `suppressTitle === true` and that a scalar-or-mapping
   parameter keeps its `control-label`. Pick the context fix (expected) or the
   structural fallback accordingly.
2. Apply the one-file change to `CustomTitleFieldTemplate.jsx`.
3. Re-check the steps form and a representative widget-config form (which drove
   the 2026-11-20 styling work) to confirm no wanted heading disappeared.

## Testing

- In the running app, open a Process TEM / QC TEM steps form: step rows have no
  `ymerflow.processing.filters*:` caption; the per-box step picker and the
  selected step's parameter fields are unchanged.
- A scalar-or-mapping parameter row still shows its field label.
- Open a widget-config form (PlotView layer config, colorbar, etc. — the forms
  the 2026-11-20 cluster was styling): section headings that should show still do;
  nothing that had a real `<legend>` lost it.
- No unit test: these templates render only inside a live rjsf `Form`, which the
  repo's vitest setup does not mount; verification is in-app, as with
  `plotview-gladly-errors.md`.

## Out of scope

- Issues 2–6 in `schema-ergonomics.md` (scalar-or-mapping unions, form-unfillable
  branches, the `sink` leak, enum strings, the validation cascade). This plan is
  only the group-name caption.
- Any swaggerspect change, and any `steps_schema()` schema post-processing. The
  fix is frontend-only and leaves the generated schema as-is.
- Reworking the broader `suppressTitle` / `TitleContext` design; this completes
  the existing one, it does not replace it.
