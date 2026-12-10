// Two dataset-URL ROLES — not an old/new temporal migration. Each has exactly one producer
// and one meaning, and they coexist permanently. Naming them here (one helper per role) keeps
// every call site from re-deriving the shape with an inline `includes('/datasets/')` branch:
// the choice is made once, by which helper a site imports, matching what it provably receives.

// A dataset REFERENCE URL — {base}/projects/{pid}/dataset/{id}. The form used ONLY in a process
// version's `outputs` map (backend ProcessVersion.build_outputs). Points at a dataset ROW,
// resolved by GET /projects/{pid}/dataset/{id}. The outputs map is ALWAYS a reference URL; it is
// never a file URL.
export function datasetIdFromRefUrl(url) {
  return url ? (url.split('/').pop() || null) : null;
}

// A dataset FILE URL — {base}/files/{bucket}/…/datasets/{id}/… . The form used in dataset parts,
// a dataset's url/info_url, and (current) param values. Points at a FILE via the /files/
// passthrough.
export function datasetIdFromFileUrl(url) {
  const m = url && url.match(/\/datasets\/([^/]+)\//);
  return m ? m[1] : null;
}
