#!/usr/bin/env python
"""Pass-E (remaining validation) tests — docs/plans/parallelization-cleanup.md §4.2 + §4.3.

TEST-ONLY. These backfill the two validation gaps the store rework (Pass A) left:

  * 4.2 — the 09 full per-line-edit reuse flow, driven at the API/backend level (not
    Playwright). A per-line edit dataset is POSTed through the construction endpoint
    (`POST /projects/{id}/datasets` — manifest-only, link-verbatim), then a version that
    consumes it is RESOLVED against the fragment store. Asserts SINGLE-FRAGMENT recompute:
    only the edited line's fragment resolves to LAUNCH (fresh content key) while every
    unchanged line LINKS to its prior DONE store entry — and that the edit dataset links the
    untouched lines' part URLs VERBATIM (the reuse invariant, CLAUDE.md rule 12: re-minting a
    URL for an untouched part would silently flip its key and recompute it). Covers the
    single edit, a chained edit (the first edit persists / links while the second recomputes),
    and a revert (omit the line → it re-keys to the pre-edit input and LINKS the original).

  * 4.3 — the 03 marker-as-commit-marker discipline under a mid-run pod death
    (fault-injection). A batch runs several fragments; the pod writes the commit marker
    `fragments/{hash}/info.json` for SOME of them and then dies (OOM/eviction/deadline)
    before the rest. Asserts the derivation is sound: marker present ⟹ DONE, marker absent ⟹
    FAILED, and the version rolls up FAILED (any fragment FAILED ⟹ version FAILED). The
    marker is written last + atomically (single PutObject), so a mid-write crash leaves it
    ABSENT, never premature/partial — a present marker is always a complete, parseable slice.

Reuses the Pass-A harness (`_make_db`, `_seed`, `_pv`, `_no_task_json`) and the real model
methods (`_fanout_fragments`, `_resolve_against_store`, `_terminalize_batch`, `update_state`)
and the real router (`create_dataset`). Storage is a `file://` temp bucket; the storage-service
resolvers are patched to point at it so no StorageBackend row / MinIO is needed.

Run with:  python -m pytest backend/test_fragment_store_passE.py -q
"""

import asyncio
import contextlib
import json
import os
import tempfile
import uuid
from unittest import mock

import fsspec
import pytest
from sqlalchemy import select

import backend.models  # noqa: F401 — registers every table on Base.metadata
from backend.models.project import Project
from backend.models.dataset import Dataset
from backend.models.process import (
    Process, ProcessVersion, ProcessState, Batch, VersionFragment, FragmentStore,
    _content_key,
)
from backend.routers.datasets import create_dataset
from backend.test_fragment_store_passA import _make_db, _seed, _no_task_json

PROC_TYPE = "processing"
ENV_PIN = "img@sha256:deadbeef"
SURVEY_MIME = "application/x-aarhusxyz-msgpack"
DIFF_MIME = "application/x-aarhusxyz-diff-msgpack"


@contextlib.contextmanager
def _patch_storage(storage_base):
    """Point every storage-service resolver (both the router's already-bound names and the
    source module `_fanout_fragments` imports lazily) at the `file://` temp bucket."""
    async def _base(db, project_id):
        return storage_base

    async def _opts(db, project_id):
        return {"auto_mkdir": True}

    with mock.patch("backend.services.storage_service.get_storage_base_url", _base), \
         mock.patch("backend.services.storage_service.get_fsspec_storage_options", _opts), \
         mock.patch("backend.routers.datasets.get_storage_base_url", _base), \
         mock.patch("backend.routers.datasets.get_fsspec_storage_options", _opts):
        yield


def _write_manifest(fs, url, manifest):
    with fs.open(url.split("://", 1)[1], "w") as fh:
        json.dump(manifest, fh)


# --------------------------------------------------------------------------- 4.2 edit reuse


def test_per_line_edit_single_fragment_recompute():
    """09 per-line-edit reuse, API-level. A 3-line survey (L001/L002/L003); the process fans out
    over the union of the survey parts and the edit-dataset diff parts. Editing one line through
    the construction endpoint re-keys ONLY that line's fragment (LAUNCH); the rest LINK."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)
            Session = await _make_db(f"sqlite+aiosqlite:///{d}/edit.db")
            await _seed(Session)

            # The (unchanging) survey dataset: one msgpack part per flightline. Only its info.json
            # manifest is written — fan-out reads the manifest, never the part bytes.
            survey_info = f"{storage_base}/processes/sp/1/datasets/SURVEY/info.json"
            lines = ["L001", "L002", "L003"]
            S = {ln: f"{storage_base}/processes/sp/1/datasets/SURVEY/parts/{ln}.msgpack"
                 for ln in lines}
            _write_manifest(fs, survey_info, {
                "id": "SURVEY", "mime_type": SURVEY_MIME, "dataset_name": "survey",
                "files": {},
                "parts": {ln: {"files": {SURVEY_MIME: S[ln]}} for ln in lines}})

            # Per-line diff file URLs (as if uploaded) — each clearly OUTSIDE any edit dataset dir.
            D3a = f"{storage_base}/uploads/u-l003-a/L003.diff.msgpack"
            D2a = f"{storage_base}/uploads/u-l002-a/L002.diff.msgpack"

            def key(ln, diff):
                """The content key of line `ln`'s fragment given its diff URL (or None = no edit).
                Must match exactly what `_narrow_params` yields: {input_data: <survey part>,
                diff: <diff part or None>}."""
                return _content_key(PROC_TYPE, ENV_PIN, {"input_data": S[ln], "diff": diff})

            environment = backend.models.Environment(
                id="env1", name="env", docker_image=ENV_PIN,
                process_types={PROC_TYPE: {"schema": {"x-fragmentable": "always"}}})

            async def post_edit_dataset(db, project, edit_parts):
                """POST a per-line edit dataset through the real construction endpoint.
                `edit_parts` maps line -> diff URL. Returns (dataset_id, info_storage_url)."""
                representation = {
                    "dataset_name": "edits", "mime_type": DIFF_MIME,
                    "parts": {"files": {},
                              "parts": {ln: {"files": {DIFF_MIME: url}}
                                        for ln, url in edit_parts.items()}}}
                resp = await create_dataset(representation=representation, project=project, db=db)
                return resp["id"], f"{storage_base}/datasets/{resp['id']}/info.json"

            async def resolve(db, process, edit_info, done_keys):
                """Seed the store with `done_keys` DONE (clearing any prior rows first), build a
                version consuming the survey + the edit dataset, fan out and resolve. Returns
                {line: decision}."""
                for row in (await db.execute(select(FragmentStore))).scalars().all():
                    await db.delete(row)
                await db.commit()
                for k in done_keys:
                    db.add(FragmentStore(content_key=k, status=ProcessState.DONE,
                                         output_location=f"fragments/{k}"))
                await db.commit()

                pv = ProcessVersion(process_id="proc-1", version=1, type=PROC_TYPE,
                                    environment_id="env1",
                                    parameters={"input_data": survey_info, "diff": edit_info},
                                    state=ProcessState.QUEUED)
                fanout = await pv._fanout_fragments(db, process, environment)
                assert fanout is not None, "an always-fan-out process over a parted input must fan out"
                async with _no_task_json():
                    res = await pv._resolve_against_store(db, process, PROC_TYPE, ENV_PIN, fanout)
                # part_path is "parts/<line>" → map back to the line slug.
                return {r["part_path"].split("/", 1)[1]: r["decision"] for r in res}

            with _patch_storage(storage_base):
                async with Session() as db:
                    project = (await db.execute(
                        select(Project).where(Project.id == "p1"))).scalar_one()
                    process = (await db.execute(
                        select(Process).where(Process.id == "proc-1"))).scalar_one()

                    # ---- (1) Single edit: edit L003. Edit dataset = {L003: D3a}. -------------
                    ds1_id, ds1_info = await post_edit_dataset(db, project, {"L003": D3a})

                    # Endpoint invariants: user-constructed (no process fields), fresh uuid,
                    # MANIFEST-ONLY (only info.json on disk), part URL carried through VERBATIM.
                    ds1 = (await db.execute(
                        select(Dataset).where(Dataset.id == ds1_id))).scalar_one()
                    assert ds1.process_id is None and ds1.process_version_id is None
                    assert uuid.UUID(ds1.id)
                    ds1_dir = f"{d}/bucket/datasets/{ds1_id}"
                    assert os.listdir(ds1_dir) == ["info.json"], "manifest-only: no part bytes copied"
                    with open(f"{ds1_dir}/info.json") as fh:
                        stored1 = json.load(fh)
                    assert stored1["parts"]["L003"]["files"][DIFF_MIME] == D3a, "link-verbatim"

                    # Prior run (no edits) left every line DONE at diff=None. Resolve the edited
                    # version: only L003 (now diff=D3a, a fresh key) must LAUNCH; L001/L002 LINK.
                    done_original = {key(ln, None) for ln in lines}
                    dec1 = await resolve(db, process, ds1_info, done_original)
                    assert dec1 == {"L001": "link", "L002": "link", "L003": "launch"}, dec1
                    assert sum(v == "launch" for v in dec1.values()) == 1, "single-fragment recompute"

                    # ---- (2) Chained edit: now edit L002 too, keeping L003's edit. ----------
                    # The frontend carries L003's prior URL VERBATIM and mints L002's new one.
                    ds2_id, ds2_info = await post_edit_dataset(
                        db, project, {"L003": D3a, "L002": D2a})
                    with open(f"{d}/bucket/datasets/{ds2_id}/info.json") as fh:
                        stored2 = json.load(fh)
                    assert stored2["parts"]["L003"]["files"][DIFF_MIME] == D3a, \
                        "chained edit must link L003's prior URL verbatim (reuse invariant)"
                    assert stored2["parts"]["L002"]["files"][DIFF_MIME] == D2a

                    # After edit (1) ran, L003@D3a is DONE in the store. Resolve the chained
                    # version: L002 (fresh) LAUNCHes; L003's edit PERSISTS (links); L001 links.
                    done_after1 = done_original | {key("L003", D3a)}
                    dec2 = await resolve(db, process, ds2_info, done_after1)
                    assert dec2 == {"L001": "link", "L002": "launch", "L003": "link"}, dec2
                    assert sum(v == "launch" for v in dec2.values()) == 1, "single-fragment recompute"

                    # ---- (3) Revert L003: omit its part (keep L002's edit). -----------------
                    # Omitting the line drops its diff → it narrows to None → re-keys to the
                    # pre-edit input, which is DONE from the original run → LINK (no recompute).
                    ds3_id, ds3_info = await post_edit_dataset(db, project, {"L002": D2a})
                    with open(f"{d}/bucket/datasets/{ds3_id}/info.json") as fh:
                        stored3 = json.load(fh)
                    assert "L003" not in stored3["parts"], "revert omits the reverted line's part"

                    done_after2 = done_after1 | {key("L002", D2a)}
                    dec3 = await resolve(db, process, ds3_info, done_after2)
                    assert dec3 == {"L001": "link", "L002": "link", "L003": "link"}, dec3
                    assert sum(v == "launch" for v in dec3.values()) == 0, \
                        "revert links the pre-edit fragment back — zero recompute"
    asyncio.run(_run())


# --------------------------------------------------------------------------- 4.3 fault injection


def test_mid_run_marker_fault_injection():
    """03 marker-as-commit-marker under a mid-run pod death. One batch runs three fragments; the
    pod writes the commit marker for two of them and dies before the third. Derivation:
    marker present ⟹ DONE, absent ⟹ FAILED; the version rolls up FAILED."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)
            Session = await _make_db()

            # Three distinct content keys, one per fragment of a single batch.
            k_done1 = "a" * 64   # marker written  → DONE
            k_done2 = "b" * 64   # marker written  → DONE
            k_dead = "c" * 64    # pod died first  → marker ABSENT → FAILED

            def write_marker(key, slug):
                """A complete, single-PutObject commit marker (one-part slice). A real crash can
                only ever leave this ABSENT — never a half-written/partial object — so a present
                marker is always a fully-parseable slice."""
                url = f"{storage_base}/fragments/{key}/thebatch/DSID/parts/{slug}.msgpack"
                _write_manifest(fs, f"{storage_base}/fragments/{key}/info.json", {
                    "outputs": {"processed": {
                        "id": "DSID", "mime_type": SURVEY_MIME, "dataset_name": "processed",
                        "parts": {slug: {"files": {SURVEY_MIME: url}}}}}})

            write_marker(k_done1, "L001")
            write_marker(k_done2, "L002")
            # k_dead: deliberately NO marker written — the pod was OOM-killed mid-run.

            async with Session() as db:
                db.add(Project(id="p1", name="Proj"))
                db.add(backend.models.Environment(id="env1", name="env", docker_image="img"))
                await db.flush()
                db.add(Process(id="proc-1", name="P", project_id="p1"))
                await db.flush()
                pv = ProcessVersion(process_id="proc-1", version=1, type=PROC_TYPE,
                                    environment_id="env1", parameters={}, state=ProcessState.RUNNING)
                db.add(pv)
                await db.flush()
                batch = Batch(id=str(uuid.uuid4()), process_version_id=pv.id, batch_index=0,
                              k8s_job_name="j")
                db.add(batch)
                for key in (k_done1, k_done2, k_dead):
                    db.add(FragmentStore(content_key=key, status=ProcessState.RUNNING,
                                         batch_id=batch.id, output_location=f"fragments/{key}"))
                frags = {}
                for ln, key in [("L001", k_done1), ("L002", k_done2), ("L003", k_dead)]:
                    db.add(VersionFragment(process_version_id=pv.id, part_path=f"parts/{ln}",
                                           state=ProcessState.QUEUED, batch_id=batch.id,
                                           content_key=key, output_location=f"fragments/{key}"))
                await db.commit()
                pv_id, batch_id = pv.id, batch.id

            async with Session() as db:
                batch = (await db.execute(select(Batch).where(Batch.id == batch_id))).scalar_one()
                pv = (await db.execute(
                    select(ProcessVersion).where(ProcessVersion.id == pv_id))).scalar_one()
                process = (await db.execute(
                    select(Process).where(Process.id == "proc-1"))).scalar_one()

                affected = await ProcessVersion._terminalize_batch(
                    db, batch, fs, storage_base, process, pv)
                assert pv_id in affected
                await pv.update_state(db, "p1")

            async with Session() as db:
                # Store entries: present-marker keys DONE, the dead key FAILED (retryable).
                entries = {e.content_key: e.status for e in (await db.execute(
                    select(FragmentStore))).scalars().all()}
                assert entries[k_done1] == ProcessState.DONE
                assert entries[k_done2] == ProcessState.DONE
                assert entries[k_dead] == ProcessState.FAILED, "marker absent ⟹ FAILED (not DONE)"

                # Per-fragment frozen state mirrors the marker presence exactly.
                fstate = {f.part_path: f.state for f in (await db.execute(
                    select(VersionFragment).where(
                        VersionFragment.process_version_id == pv_id))).scalars().all()}
                assert fstate["parts/L001"] == ProcessState.DONE
                assert fstate["parts/L002"] == ProcessState.DONE
                assert fstate["parts/L003"] == ProcessState.FAILED

                # Every present marker is a complete, parseable one-part slice (single-PutObject
                # atomicity — no truncated/partial marker is ever derived DONE). The absent one is
                # simply not on disk.
                for key, slug in [(k_done1, "L001"), (k_done2, "L002")]:
                    with fs.open(f"{d}/bucket/fragments/{key}/info.json") as fh:
                        marker = json.load(fh)
                    assert slug in marker["outputs"]["processed"]["parts"]
                assert not fs.exists(f"{d}/bucket/fragments/{k_dead}/info.json")

                # Any fragment FAILED ⟹ version FAILED.
                pv = (await db.execute(
                    select(ProcessVersion).where(ProcessVersion.id == pv_id))).scalar_one()
                assert pv.state == ProcessState.FAILED
    asyncio.run(_run())


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
