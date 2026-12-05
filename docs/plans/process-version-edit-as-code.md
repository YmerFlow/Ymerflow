# Edit process version as code

**State:** decided 2026-12-05, ready to implement
**Labels:** enhancement, frontend

## Motivation

Workspaces have an "Edit as code" item that opens a dialog showing the live layout
as YAML, editable, with Apply pushing the parsed result back into the running
workspace (`WorkspaceCodeModal.jsx`). Process versions have no equivalent — the only
YAML view of a version is the read-only `ProcessInfo` widget. This plan adds the same
"edit as code" affordance to the Process editor: a button at the bottom, next to the
form's Submit button, that opens a dialog with the current version as YAML (parameters
**and** resource requests, deadline, cluster, environment, tags), editable, with Apply
writing the parsed values back into the editor's state.

## What exists

- **`frontend/src/WorkspaceCodeModal.jsx`** — the pattern to copy. A react-bootstrap
  `Modal` (`size="xl"`) + a plain monospace `<textarea>` + `js-yaml` (`^5.4.1`, already a
  dependency). On open it serialises with `yaml.dump(obj, { indent: 2, noRefs: true,
  lineWidth: -1 })`; Apply does `yaml.load(text)` in a try/catch, validates shape, calls
  a setter, and closes. Parse errors render inline and keep the modal open.
- **`frontend/src/widgets/ProcessEditor.jsx`** — the editor. The version being edited is
  held across several `useState` pieces: `localType`, `localEnvironment`, `formData`
  (parameters), `selectedTags`, `cpuCores`, `memoryGb`, `deadlineMinutes`, `clusterId`.
  - `buildVersionBody()` (lines 236–248) already assembles exactly these into one object:
    `{ type, environment_id, parameters, resource_requests: {cpu, memory,
    "ephemeral-storage"}, deadline_seconds, cluster_id, tag_names }`. This is the
    serialisation source — it is precisely "the version as it would be submitted".
  - The inverse parse already exists piecewise: the version-sync effect (lines 155–161)
    parses `resource_requests.cpu` (`"1000m"` → cores) / `.memory` (`"2Gi"` → GB) and
    `deadline_seconds / 60`; `handleApplyDefault` (lines 251–287) maps a stored body back
    into the same state setters and resolves `tag_names` against `projectTags`.
  - The Submit button is **not** in ProcessEditor — it is RJSF's `SubmitButton` template
    (`jsoneditor/CustomButtonTemplates.jsx`), rendered at the bottom of `<CustomForm>`
    (lines 510–518). The new button therefore lives in ProcessEditor just after
    `</CustomForm>`, so it sits directly below/beside the submit button.
  - There is already one `Modal` in the file (the resource editor), so `Modal` is imported
    and the modal-with-state idiom is established.

## Design

### 1. Dialog — editable, reflecting current editor state (decided)

New component **`frontend/src/widgets/ProcessCodeModal.jsx`**, a near-verbatim copy of
`WorkspaceCodeModal`, differing only in its data source/sink and validation:

- Props: `{ show, onHide, body, onApply }`.
- On open: `setText(yaml.dump(body, { indent: 2, noRefs: true, lineWidth: -1 }))` where
  `body = buildVersionBody()` (passed in from ProcessEditor so it captures unsaved slider
  and parameter edits).
- Apply: `yaml.load(text)` in try/catch → shape check (non-array object with a `type`
  field) → `onApply(parsed)` → close. Inline error on failure, modal stays open.
- Title "Edit process version as code". Footer note mirrors the workspace one:
  "Applies to the editor — press Submit to run."

### 2. Apply-back in ProcessEditor

A `handleApplyCode(body)` that reverses `buildVersionBody`, reusing the exact parsing
already in the file (so the round-trip is symmetric):

```
setLocalType(body.type);
setLocalEnvironment(body.environment_id);
setFormData(body.parameters || {});
if (body.resource_requests) {
  const cpuStr = body.resource_requests.cpu ?? "1000m";
  setCpuCores(cpuStr.endsWith('m') ? parseInt(cpuStr) / 1000 : parseFloat(cpuStr));
  setMemoryGb(parseFloat(body.resource_requests.memory ?? "2Gi"));
}
if (body.deadline_seconds != null) setDeadlineMinutes(body.deadline_seconds / 60);
setClusterId(body.cluster_id ?? null);
setSelectedTags((body.tag_names || [])
  .map(name => projectTags.find(t => t.name === name)).filter(Boolean));
```

No clamping to cluster maxima here — submit-time validation already enforces the real
per-cluster limits (see the note at `ProcessEditor.jsx:82–88`), so Apply writes what the
user typed and an over-limit value fails on Submit like any other.

### 3. Button placement

In ProcessEditor, add `const [showCodeModal, setShowCodeModal] = useState(false);` and
render, right after the `<CustomForm>` block:

```jsx
<Button variant="outline-secondary" size="sm" className="mt-2"
        onClick={() => setShowCodeModal(true)}>
  <i className="fa fa-code me-2" />Edit as code…
</Button>
<ProcessCodeModal
  show={showCodeModal}
  onHide={() => setShowCodeModal(false)}
  body={buildVersionBody()}
  onApply={handleApplyCode}
/>
```

Only shown when a type is selected (gate on `localType`, same condition as the form).

## Notes / known limits

- For an **existing** process version, tags are edited live by `TagSelector` (immediate
  server mutations) and are *not* read from `selectedTags` on submit. So editing
  `tag_names` in the YAML updates `selectedTags` but has no effect on an existing
  version's tags until it matters for a new version. Matches how `buildVersionBody`
  already treats tags; not worth special-casing.
- Process name is not part of the version body and stays out of the YAML (it is edited in
  its own field, new-process mode only).
