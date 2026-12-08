#!/usr/bin/env python
"""Pass-D (error handling) tests — docs/plans/parallelization-cleanup.md §6.2.

Gate the narrowed output-creation handler: a GENUINE output-creation failure (a
storage/credential error such as a stale 403) must FAIL the version and propagate
rather than being swallowed into a silent DONE-with-no-outputs (CLAUDE.md rule 8);
the LEGITIMATE already-exists recovery path stays idempotent (no re-created rows,
version still DONE).

  * _create_outputs propagates a storage error (fs.ls 403) instead of swallowing it.
  * _create_outputs is idempotent for an already-recorded dataset row (explicit
    row-exists check — not an exception swallow).
  * _handle_job_completion("succeeded") marks the version FAILED when _create_outputs
    raises a genuine error, and stays DONE when it raises IntegrityError (the
    concurrent already-exists race — the ONLY narrow catch).

Run with:  python -m pytest backend/test_output_creation_passD.py -q
"""

import asyncio
import json
import logging
import os
import tempfile
import uuid
from unittest import mock

import fsspec
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

import backend.models  # noqa: F401 — registers every table on Base.metadata
from backend.database import Base
from backend.models.project import Project
from backend.models.environment import Environment
from backend.models.dataset import Dataset
from backend.models.process import Process, ProcessVersion, ProcessState, Batch, VersionFragment

logger = logging.getLogger("test_output_creation_passD")

STORAGE_SVC = "backend.services.storage_service"


async def _make_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _seed(Session, *, state=ProcessState.RUNNING, version=1):
    async with Session() as db:
        db.add(Project(id="p1", name="Proj"))
        db.add(Environment(id="env1", name="env", docker_image="img"))
        await db.flush()
        db.add(Process(id="proc-1", name="P", project_id="p1"))
        await db.flush()
        pv = ProcessVersion(process_id="proc-1", version=version, type="processing",
                            environment_id="env1", parameters={}, state=state)
        db.add(pv)
        await db.flush()
        batch = Batch(id=str(uuid.uuid4()), process_version_id=pv.id, batch_index=0,
                      k8s_job_name="job-1")
        db.add(batch)
        db.add(VersionFragment(process_version_id=pv.id, part_path="root",
                               state=state, batch_id=batch.id))
        await db.commit()
        return pv.id, batch.id


def _patch_storage(storage_base, storage_options):
    async def _base(db, project_id):
        return storage_base

    async def _opts(db, project_id):
        return storage_options

    return (mock.patch(f"{STORAGE_SVC}.get_storage_base_url", _base),
            mock.patch(f"{STORAGE_SVC}.get_fsspec_storage_options", _opts))


# --------------------------------------------------------------------------- _create_outputs

def test_create_outputs_propagates_storage_error():
    """A storage/credential failure on the dataset scan (e.g. a stale-MinIO 403 surfacing as a
    PermissionError from fs.ls) must PROPAGATE, not be swallowed into a silent completion."""
    async def _run():
        Session = await _make_db()
        pv_id, _ = await _seed(Session)

        class _BoomFS:
            def ls(self, *a, **k):
                raise PermissionError("403 Forbidden (stale credential)")

        p_base, p_opts = _patch_storage("s3://bucket", {})
        async with Session() as db:
            pv = (await db.execute(select(ProcessVersion).where(
                ProcessVersion.id == pv_id))).scalar_one()
            process = (await db.execute(select(Process).where(
                Process.id == "proc-1"))).scalar_one()
            with p_base, p_opts, mock.patch("fsspec.filesystem", return_value=_BoomFS()):
                with pytest.raises(PermissionError):
                    await pv._create_outputs(db, process, pv)
    asyncio.run(_run())


def test_create_outputs_idempotent_for_existing_row():
    """The already-exists recovery path is an explicit row-exists check, not an exception swallow:
    a dataset already recorded is skipped (not re-created, no error)."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            Session = await _make_db()
            pv_id, _ = await _seed(Session)
            dsid = "ds-existing"

            storage_base = f"file://{d}/bucket"
            info_dir = f"{d}/bucket/processes/proc-1/1/datasets/{dsid}"
            os.makedirs(info_dir, exist_ok=True)
            with open(f"{info_dir}/info.json", "w") as f:
                json.dump({"dataset_name": "out", "mime_type": "application/x-aarhusxyz-msgpack",
                           "files": {}, "parts": {}}, f)

            async with Session() as db:
                # Pre-seed the row a prior attempt already created.
                db.add(Dataset(id=dsid, mime_type="application/x-aarhusxyz-msgpack",
                               process_id="proc-1", dataset_name="out", project_id="p1",
                               parts={"files": {}, "parts": {}}))
                await db.commit()

            p_base, p_opts = _patch_storage(storage_base, {})
            async with Session() as db:
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == pv_id))).scalar_one()
                process = (await db.execute(select(Process).where(
                    Process.id == "proc-1"))).scalar_one()
                with p_base, p_opts:
                    await pv._create_outputs(db, process, pv)  # must not raise

            async with Session() as db:
                rows = (await db.execute(select(Dataset).where(Dataset.id == dsid))).scalars().all()
            assert len(rows) == 1, "already-recorded dataset must be skipped, not duplicated"
    asyncio.run(_run())


# --------------------------------------------------------------------------- _handle_job_completion

async def _complete_with(outputs_exc):
    """Drive _handle_job_completion("succeeded") on a non-fanout (single root fragment) version
    whose _create_outputs raises `outputs_exc`; return the version's final state."""
    Session = await _make_db()
    pv_id, batch_id = await _seed(Session)

    async def _co(self, db, process, process_version):
        raise outputs_exc

    kc = mock.Mock()
    kc.get_job_error_status = mock.AsyncMock(return_value=(False, ""))

    async with Session() as db:
        batch = (await db.execute(select(Batch).options(
            selectinload(Batch.fragments)).where(Batch.id == batch_id))).scalar_one()
        pv = (await db.execute(select(ProcessVersion).options(
            selectinload(ProcessVersion.datasets),
            selectinload(ProcessVersion.fragments)).where(
            ProcessVersion.id == pv_id))).scalar_one()
        process = (await db.execute(select(Process).where(Process.id == "proc-1"))).scalar_one()
        with mock.patch.object(ProcessVersion, "_create_outputs", _co):
            await ProcessVersion._handle_job_completion(
                batch, pv, process, "job-1", "succeeded", db, logger, kc)

    async with Session() as db:
        return (await db.execute(select(ProcessVersion).where(
            ProcessVersion.id == pv_id))).scalar_one().state


def test_completion_fails_version_on_genuine_output_error():
    state = asyncio.run(_complete_with(RuntimeError("storage write failed (403)")))
    assert state == ProcessState.FAILED, "a genuine output-creation failure must FAIL the version"


def test_completion_stays_done_on_already_exists_integrity_error():
    exc = IntegrityError("INSERT ...", {}, Exception("UNIQUE constraint failed: datasets.id"))
    state = asyncio.run(_complete_with(exc))
    assert state == ProcessState.DONE, "the already-exists race (IntegrityError) is benign → DONE"
