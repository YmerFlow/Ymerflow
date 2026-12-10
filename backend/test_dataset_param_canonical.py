#!/usr/bin/env python
"""Plan 10 — dataset parameters have one canonical form (info.json), resolved to a `.msgpack`
at launch. docs/plans/parallelization/10-dataset-param-canonical-form.md.

Gate the form-agnostic resolution that closes the fan-out-collapse bug
(docs/bugs/fanout-collapses-to-edit-dataset-parts-when-input-is-root-file-url.md):

  * `_resolve_root_params` (pure): an info.json value → its root data file; a legacy
    data-file value (root.msgpack / part) passes through verbatim (zero reads); a rootless
    dataset into a whole run raises loudly; non-dataset values are untouched.
  * `_fanout_fragments` with a LEGACY `root.msgpack` input (the bug's committed form) now
    narrows per part via the sibling manifest, instead of riding through un-narrowed.
  * `_resolve_launch_params` (non-fan-out): info.json → root.msgpack; legacy data-file
    passthrough; rootless → raise.

Reuses the Pass-A/E harness (`_make_db`, `_seed`, `_patch_storage`, `_write_manifest`).
Storage is a `file://` temp bucket; the storage-service resolvers are patched to point at it.

Run with:  python -m pytest backend/test_dataset_param_canonical.py -q
"""

import asyncio
import tempfile

import fsspec
import pytest
from sqlalchemy import select

import backend.models  # noqa: F401 — registers every table on Base.metadata
from backend.models.environment import Environment
from backend.models.process import (
    Process, ProcessVersion, _resolve_root_params,
)
from backend.test_fragment_store_passA import _make_db, _seed
from backend.test_fragment_store_passE import _patch_storage, _write_manifest

PROC_TYPE = "processing"
ENV_PIN = "img@sha256:deadbeef"
MIME = "application/x-aarhusxyz-msgpack"


# --------------------------------------------------------------------------- pure function

def test_resolve_root_params_pure():
    info = "s3://b/datasets/X/info.json"
    root = "s3://b/datasets/X/root.msgpack"
    part = "s3://b/datasets/X/parts/L1/d.msgpack"
    manifests = {info: {"mime_type": MIME, "files": {MIME: root}, "parts": {}}}

    # info.json → root data file
    assert _resolve_root_params({"input_data": info}, manifests) == {"input_data": root}
    # legacy data-file values pass through verbatim (no manifest consulted → pass {} )
    assert _resolve_root_params({"input_data": root}, {}) == {"input_data": root}
    assert _resolve_root_params({"input_data": part}, {}) == {"input_data": part}
    # non-dataset values untouched; nesting/lists traversed
    assert _resolve_root_params({"a": "hello", "b": 5, "c": [info]}, manifests) == {
        "a": "hello", "b": 5, "c": [root]}
    # rootless dataset (empty files) into a whole run → loud failure
    rootless = {info: {"mime_type": MIME, "files": {}, "parts": {"L1": {}}}}
    with pytest.raises(ValueError):
        _resolve_root_params({"input_data": info}, rootless)


# --------------------------------------------------------------------------- fan-out legacy narrowing

def test_fanout_narrows_legacy_root_file_param():
    """Bug core: a legacy root.msgpack input_data (NOT info.json) fans out over the manifest's
    parts via the sibling info.json, instead of riding through whole (silent collapse)."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)
            Session = await _make_db(f"sqlite+aiosqlite:///{d}/t.db")
            proc_id, pv_id = await _seed(Session)

            root = f"{storage_base}/datasets/SURVEY/root.msgpack"
            lines = ["L001", "L002", "L003"]
            part_files = {ln: f"{storage_base}/datasets/SURVEY/parts/{ln}/d.msgpack" for ln in lines}
            _write_manifest(fs, f"{storage_base}/datasets/SURVEY/info.json", {
                "id": "SURVEY", "mime_type": MIME, "files": {MIME: root},
                "parts": {ln: {"files": {MIME: part_files[ln]}} for ln in lines}})

            env = Environment(id="env1", name="env", docker_image=ENV_PIN,
                              process_types={PROC_TYPE: {"schema": {"x-fragmentable": "always"}}})
            with _patch_storage(storage_base):
                async with Session() as db:
                    process = (await db.execute(select(Process).where(Process.id == proc_id))).scalar_one()
                    pv = (await db.execute(select(ProcessVersion).where(ProcessVersion.id == pv_id))).scalar_one()
                    pv.parameters = {"input_data": root}  # LEGACY committed form
                    await db.commit()
                    fanout = await pv._fanout_fragments(db, process, env)

            assert fanout is not None
            got = dict(fanout)
            assert set(got) == {f"parts/{ln}" for ln in lines}
            for ln in lines:
                assert got[f"parts/{ln}"] == {"input_data": part_files[ln]}
    asyncio.run(_run())


# --------------------------------------------------------------------------- non-fan-out launch

def test_launch_params_resolution():
    """Non-fan-out launch: info.json resolves to root.msgpack; a legacy data-file param passes
    through verbatim; a rootless dataset into a whole run raises."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)
            Session = await _make_db(f"sqlite+aiosqlite:///{d}/t.db")
            proc_id, pv_id = await _seed(Session)

            root = f"{storage_base}/datasets/SURVEY/root.msgpack"
            info = f"{storage_base}/datasets/SURVEY/info.json"
            _write_manifest(fs, info, {
                "id": "SURVEY", "mime_type": MIME, "files": {MIME: root}, "parts": {}})
            rootless_info = f"{storage_base}/datasets/ROOTLESS/info.json"
            _write_manifest(fs, rootless_info, {
                "id": "ROOTLESS", "mime_type": MIME, "files": {},
                "parts": {"L1": {"files": {MIME: f"{storage_base}/datasets/ROOTLESS/parts/L1/d.msgpack"}}}})

            with _patch_storage(storage_base):
                async with Session() as db:
                    process = (await db.execute(select(Process).where(Process.id == proc_id))).scalar_one()
                    pv = (await db.execute(select(ProcessVersion).where(ProcessVersion.id == pv_id))).scalar_one()

                    pv.parameters = {"input_data": info}
                    await db.commit()
                    assert await pv._resolve_launch_params(db, process) == {"input_data": root}

                    # Legacy data-file param: passes through verbatim (no storage read needed).
                    pv.parameters = {"input_data": root}
                    await db.commit()
                    assert await pv._resolve_launch_params(db, process) == {"input_data": root}

                    # Rootless dataset handed whole to a non-fan-out run → loud failure.
                    pv.parameters = {"input_data": rootless_info}
                    await db.commit()
                    with pytest.raises(ValueError):
                        await pv._resolve_launch_params(db, process)
    asyncio.run(_run())
