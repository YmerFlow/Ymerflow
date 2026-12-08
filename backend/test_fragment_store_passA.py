#!/usr/bin/env python
"""Pass-A (store-rework) tests — docs/plans/parallelization-cleanup.md §1 + §4.

Gate the content-addressed fragment-store rework that makes the code match
fragment-store.md / version-fragments.md EXACTLY:

  * 4.1 CAS / concurrent-attach — two simultaneous identical re-runs: exactly one
    LAUNCHes the shared content key, the other ATTACHes (no double-run). Exercises
    the DB unique-key compare-and-swap on fragment_store.
  * 4.4 per-fragment deadline + the fixed `traceback` path — a fan-out fragment that
    overruns its per-fragment budget is logged with a FULL traceback, skipped (writes
    NO commit marker → backend derives FAILED), and its batch-mate still completes
    (writes its fragments/{hash}/info.json). Regression guard for the old
    `UnboundLocalError: traceback`.
  * 4.5 models / endpoint units — fragment_store resolution (link / attach / launch /
    retry), the derive-and-persist version-state roll-up WITH a linked fragment (and
    dataset identity taken from the first fragment marker, link-not-copy part URLs),
    the POST /datasets construction shape (Dataset.from_representation — manifest-only,
    link-verbatim, fresh id, null process fields), and a from-scratch `yf-migrate`
    smoke test (all migration dirs merged apply cleanly on a fresh DB).

Runs against in-memory / temp-file async SQLite, directly on the model methods, and
loads the SDK runner the same way test_monitor_resilience does.

Run with:  python -m pytest backend/test_fragment_store_passA.py -q
"""

import asyncio
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import time
import types
import uuid
from unittest import mock

import fsspec
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

import backend.models  # noqa: F401 — registers every table on Base.metadata
from backend.database import Base
from backend.models.project import Project
from backend.models.environment import Environment
from backend.models.dataset import Dataset
from backend.models.process import (
    Process, ProcessVersion, ProcessState, Batch, VersionFragment, FragmentStore,
    _content_key,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --------------------------------------------------------------------------- harness

async def _make_db(url="sqlite+aiosqlite:///:memory:"):
    engine = create_async_engine(url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _seed(Session, *, version=1):
    """Seed project/env/process/version. Returns (process, pv) re-read in a fresh session later."""
    async with Session() as db:
        db.add(Project(id="p1", name="Proj"))
        db.add(Environment(id="env1", name="env", docker_image="img@sha256:deadbeef"))
        await db.flush()
        db.add(Process(id="proc-1", name="P", project_id="p1"))
        await db.flush()
        pv = ProcessVersion(process_id="proc-1", version=version, type="processing",
                            environment_id="env1", parameters={}, state=ProcessState.QUEUED)
        db.add(pv)
        await db.flush()
        pv_id = pv.id
        await db.commit()
    return "proc-1", pv_id


def _pv():
    """A bare ProcessVersion good enough to call _resolve_against_store on (it only uses the
    static _store_output_location and the monkeypatched _write_task_jsons)."""
    return ProcessVersion(process_id="proc-1", version=1, type="processing",
                          environment_id="env1", parameters={}, state=ProcessState.QUEUED)


@contextlib.asynccontextmanager
async def _no_task_json():
    """Monkeypatch _write_task_jsons to a no-op so resolution tests need no storage."""
    async def _noop(self, db, process, process_type, env_pin, launched_keys):
        return None
    with mock.patch.object(ProcessVersion, "_write_task_jsons", _noop):
        yield


# --------------------------------------------------------------------------- 4.5a resolution

def test_resolution_launch_link_attach_retry():
    async def _run():
        Session = await _make_db()
        proc_id, _ = await _seed(Session)
        pt, env_pin = "processing", "img@sha256:deadbeef"
        async with _no_task_json():
            async with Session() as db:
                process = (await db.execute(select(Process).where(Process.id == proc_id))).scalar_one()

                # absent → LAUNCH (inserts a fresh RUNNING row)
                res = await _pv()._resolve_against_store(
                    db, process, pt, env_pin, [("parts/L001", {"a": 1})])
                assert [r["decision"] for r in res] == ["launch"]
                key = res[0]["key"]
                row = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == key))).scalar_one()
                assert row.status == ProcessState.RUNNING

                # same key still RUNNING → ATTACH (no second launch)
                res = await _pv()._resolve_against_store(
                    db, process, pt, env_pin, [("parts/L001", {"a": 1})])
                assert [r["decision"] for r in res] == ["attach"]

                # flip to DONE → LINK
                row.status = ProcessState.DONE
                await db.commit()
                res = await _pv()._resolve_against_store(
                    db, process, pt, env_pin, [("parts/L001", {"a": 1})])
                assert [r["decision"] for r in res] == ["link"]
                assert res[0]["store_output_location"] == f"fragments/{key}"

                # a DIFFERENT key that is FAILED → LAUNCH (retry in place: FAILED→RUNNING CAS)
                res2 = await _pv()._resolve_against_store(
                    db, process, pt, env_pin, [("parts/L999", {"a": 2})])
                k2 = res2[0]["key"]
                r2 = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == k2))).scalar_one()
                r2.status = ProcessState.FAILED
                await db.commit()
                res2 = await _pv()._resolve_against_store(
                    db, process, pt, env_pin, [("parts/L999", {"a": 2})])
                assert [r["decision"] for r in res2] == ["launch"]
                r2 = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == k2))).scalar_one()
                assert r2.status == ProcessState.RUNNING  # retried in place, same row
    asyncio.run(_run())


def test_content_key_excludes_resource_requests_and_tracks_inputs():
    """The key folds in code+env+narrowed params and NOTHING else (resource requests are out, so
    re-run-with-more-memory keeps the key); changing an input part URL re-keys."""
    k = _content_key("processing", "img@sha256:aa", {"input": "s3://b/fragments/X/0/d/parts/L1.msgpack"})
    k_same = _content_key("processing", "img@sha256:aa", {"input": "s3://b/fragments/X/0/d/parts/L1.msgpack"})
    k_diff_url = _content_key("processing", "img@sha256:aa", {"input": "s3://b/fragments/Y/0/d/parts/L1.msgpack"})
    k_diff_env = _content_key("processing", "img@sha256:bb", {"input": "s3://b/fragments/X/0/d/parts/L1.msgpack"})
    assert k == k_same
    assert k != k_diff_url
    assert k != k_diff_env


# --------------------------------------------------------------------------- 4.1 CAS

def test_cas_concurrent_attach_one_launch():
    """Two simultaneous identical re-runs of one key: exactly ONE launches, the other attaches —
    and exactly ONE fragment_store row exists. Uses a shared file-backed SQLite so the PK unique
    constraint arbitrates across two concurrent sessions (the compare-and-swap)."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            url = f"sqlite+aiosqlite:///{d}/cas.db"
            Session = await _make_db(url)
            proc_id, _ = await _seed(Session)
            fanout = [("parts/L050", {"input": "s3://b/x/parts/L050.msgpack"})]

            async def _coordinator():
                async with Session() as db:
                    process = (await db.execute(select(Process).where(
                        Process.id == proc_id))).scalar_one()
                    res = await _pv()._resolve_against_store(
                        db, process, "processing", "img@sha256:deadbeef", fanout)
                    return res[0]["decision"]

            async with _no_task_json():
                d1, d2 = await asyncio.gather(_coordinator(), _coordinator())

            async with Session() as db:
                rows = (await db.execute(select(FragmentStore))).scalars().all()
            assert len(rows) == 1, "a key must collapse to exactly one store row"
            assert sorted([d1, d2]) == ["attach", "launch"], (
                f"exactly one launch + one attach, got {d1!r},{d2!r}")
    asyncio.run(_run())


# --------------------------------------------------------------------------- 4.5b roll-up + identity

def test_rollup_with_linked_fragment_and_identity_from_marker():
    """A version with a LINKED (prior-run DONE) fragment + a LAUNCHED fragment: after the batch
    terminalizes, the store entry rolls up, the version derives DONE, and the assembled dataset
    takes mime_type/dataset_name from the FIRST fragment marker (id is a fresh per-version uuid)
    and LINKS each part's URL verbatim (link-not-copy)."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            Session = await _make_db()
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)

            key_link = "a" * 64   # sorts first (part L001)
            key_run = "b" * 64    # part L002
            link_url = f"{storage_base}/fragments/{key_link}/bidPRIOR/DSID/parts/L001.msgpack"
            run_url = f"{storage_base}/fragments/{key_run}/bidNOW/DSID/parts/L002.msgpack"

            def _write_marker(key, slug, url):
                p = f"{storage_base}/fragments/{key}/info.json".split("://", 1)[1]
                import json
                marker = {"outputs": {"processed": {
                    "id": "DSID", "mime_type": "application/x-aarhusxyz-model-msgpack",
                    "dataset_name": "processed",
                    "parts": {slug: {"files": {"application/x-aarhusxyz-model-msgpack": url}}}}}}
                with fs.open(p, "w") as fh:
                    json.dump(marker, fh)

            _write_marker(key_link, "L001", link_url)
            _write_marker(key_run, "L002", run_url)

            async with Session() as db:
                db.add(Project(id="p1", name="Proj"))
                db.add(Environment(id="env1", name="env", docker_image="img"))
                await db.flush()
                db.add(Process(id="proc-1", name="P", project_id="p1"))
                await db.flush()
                pv = ProcessVersion(process_id="proc-1", version=2, type="processing",
                                    environment_id="env1", parameters={}, state=ProcessState.RUNNING)
                db.add(pv)
                await db.flush()
                batch = Batch(id=str(uuid.uuid4()), process_version_id=pv.id, batch_index=0,
                              k8s_job_name="j")
                db.add(batch)
                # linked store entry (already DONE from a prior run), + launched entry RUNNING.
                db.add(FragmentStore(content_key=key_link, status=ProcessState.DONE,
                                     output_location=f"fragments/{key_link}"))
                db.add(FragmentStore(content_key=key_run, status=ProcessState.RUNNING,
                                     batch_id=batch.id, output_location=f"fragments/{key_run}"))
                db.add(VersionFragment(process_version_id=pv.id, part_path="parts/L001",
                                       state=ProcessState.DONE, batch_id=None,
                                       content_key=key_link, output_location=f"fragments/{key_link}"))
                db.add(VersionFragment(process_version_id=pv.id, part_path="parts/L002",
                                       state=ProcessState.QUEUED, batch_id=batch.id,
                                       content_key=key_run, output_location=f"fragments/{key_run}"))
                await db.commit()
                pv_id, batch_id = pv.id, batch.id

            async with Session() as db:
                batch = (await db.execute(select(Batch).where(Batch.id == batch_id))).scalar_one()
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == pv_id))).scalar_one()
                process = (await db.execute(select(Process).where(Process.id == "proc-1"))).scalar_one()

                affected = await ProcessVersion._terminalize_batch(
                    db, batch, fs, storage_base, process, pv)
                assert pv_id in affected
                # store entry for the launched key is now DONE (marker present), never un-DONE link
                entry = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == key_run))).scalar_one()
                assert entry.status == ProcessState.DONE

                await pv._assemble_version_from_store(db, process, fs, storage_base)
                await pv.update_state(db, "p1")

            async with Session() as db:
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == pv_id))).scalar_one()
                assert pv.state == ProcessState.DONE
                ds = (await db.execute(select(Dataset).where(
                    Dataset.process_version_id == pv_id))).scalars().all()
                assert len(ds) == 1
                d0 = ds[0]
                # The id is a fresh per-version uuid (NOT the marker's "DSID") — it is only a
                # per-version PK/path, never a reuse key; metadata still comes from the marker.
                assert d0.id != "DSID"
                assert uuid.UUID(d0.id)
                assert d0.dataset_name == "processed"
                assert d0.mime_type == "application/x-aarhusxyz-model-msgpack"
                parts = d0.parts["parts"]
                assert set(parts) == {"L001", "L002"}
                # link-not-copy: the linked part keeps its ORIGINAL producer URL verbatim.
                assert parts["L001"]["files"]["application/x-aarhusxyz-model-msgpack"] == link_url
                assert parts["L002"]["files"]["application/x-aarhusxyz-model-msgpack"] == run_url
    asyncio.run(_run())


def test_terminalize_marks_failed_when_marker_absent():
    """A launched key whose pod wrote NO fragments/{hash}/info.json → store entry FAILED (retryable),
    fragment FAILED, version FAILED (marker-absent ⟹ FAILED)."""
    async def _run():
        with tempfile.TemporaryDirectory() as d:
            Session = await _make_db()
            storage_base = f"file://{d}/bucket"
            fs = fsspec.filesystem("file", auto_mkdir=True)
            key = "c" * 64
            async with Session() as db:
                db.add(Project(id="p1", name="Proj"))
                db.add(Environment(id="env1", name="env", docker_image="img"))
                await db.flush()
                db.add(Process(id="proc-1", name="P", project_id="p1"))
                await db.flush()
                pv = ProcessVersion(process_id="proc-1", version=1, type="processing",
                                    environment_id="env1", parameters={}, state=ProcessState.RUNNING)
                db.add(pv)
                await db.flush()
                batch = Batch(id=str(uuid.uuid4()), process_version_id=pv.id, batch_index=0)
                db.add(batch)
                db.add(FragmentStore(content_key=key, status=ProcessState.RUNNING,
                                     batch_id=batch.id, output_location=f"fragments/{key}"))
                db.add(VersionFragment(process_version_id=pv.id, part_path="parts/L001",
                                       state=ProcessState.QUEUED, batch_id=batch.id,
                                       content_key=key, output_location=f"fragments/{key}"))
                await db.commit()
                pv_id, batch_id = pv.id, batch.id

            async with Session() as db:
                batch = (await db.execute(select(Batch).where(Batch.id == batch_id))).scalar_one()
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == pv_id))).scalar_one()
                process = (await db.execute(select(Process).where(Process.id == "proc-1"))).scalar_one()
                await ProcessVersion._terminalize_batch(db, batch, fs, storage_base, process, pv)
                await pv.update_state(db, "p1")
                entry = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == key))).scalar_one()
                assert entry.status == ProcessState.FAILED
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == pv_id))).scalar_one()
                assert pv.state == ProcessState.FAILED
    asyncio.run(_run())


# --------------------------------------------------------------------------- 4.5c construction

def test_construction_from_representation_links_verbatim():
    """The dataset-construction model (POST /datasets' write-side inverse): manifest-only, a FRESH
    id, NULL process fields, and every incoming part URL carried through VERBATIM (link-not-copy,
    CLAUDE.md rule 12). Uses storage-scheme URLs so no HTTP translation is needed."""
    prior = "s3://proj-p1/fragments/deadbeef/bid0/DS/parts/L050.msgpack"
    rep = {
        "dataset_name": "edits",
        "mime_type": "application/x-aarhusxyz-diff-msgpack",
        "parts": {"files": {}, "parts": {
            "L050": {"files": {"application/x-aarhusxyz-diff-msgpack": prior}}}},
    }
    ds = Dataset.from_representation(rep, project_id="p1", scheme="s3")
    assert ds.process_id is None and ds.process_version_id is None and ds.process_name is None
    assert ds.dataset_name == "edits"
    assert uuid.UUID(ds.id)  # a fresh real uuid
    assert ds.parts["parts"]["L050"]["files"]["application/x-aarhusxyz-diff-msgpack"] == prior


# --------------------------------------------------------------------------- 4.5d yf-migrate smoke

def test_yf_migrate_from_scratch():
    """All migration dirs (main + plugins), merged by yf-migrate, apply cleanly to a fresh DB."""
    with tempfile.TemporaryDirectory() as d:
        db_path = os.path.join(d, "fresh.db")
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path}")
        r = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "backend", "bin", "yf-migrate")],
                           cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, f"yf-migrate failed:\nSTDOUT{r.stdout}\nSTDERR{r.stderr}"
        import sqlite3
        con = sqlite3.connect(db_path)
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
        assert {"fragment_store", "version_fragments", "batches"} <= tables, tables


# --------------------------------------------------------------------------- 4.4 runner deadline

def _load_runner():
    path = os.path.join(REPO_ROOT, "deps", "Ymerflow-process-sdk", "ymerflow_runner", "runner.py")
    spec = importlib.util.spec_from_file_location("sdk_runner_passA", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _CaptureFsspec:
    def __init__(self):
        self.opened = []

    def open(self, url, mode="r", **kwargs):
        self.opened.append(url)

        @contextlib.contextmanager
        def _cm():
            yield io.StringIO()
        return _cm()


def test_runner_fragment_deadline_skips_and_batchmate_completes():
    mod = _load_runner()
    cap = _CaptureFsspec()

    def _run(storage_context=None, **kw):
        pp = storage_context["part_path"]
        if pp.endswith("SLOW"):
            time.sleep(5)  # overruns its per-fragment budget → SIGALRM → FragmentTimeout
        slug = pp.split("/", 1)[1]
        storage_context["fragment_outputs"]["processed"] = {
            "id": "d", "mime_type": "m", "dataset_name": "processed",
            "parts": {slug: {"files": {"m": f"s3://bucket/fragments/x/bid/d/parts/{slug}.msgpack"}}}}
        return {"status": "success", "outputs": {}}

    class _FakeEP:
        name = "mytype"

        def load(self):
            return types.SimpleNamespace(run=staticmethod(_run))

    fragments = [
        {"part_path": "parts/SLOW", "parameters": {}, "fragment_hash": "H" * 10 + "slow"},
        {"part_path": "parts/FAST", "parameters": {}, "fragment_hash": "H" * 10 + "fast"},
    ]
    env = {
        "PROCESS_TYPE": "mytype", "PROCESS_ID": "proc-9", "VERSION": "3", "PROJECT_ID": "p1",
        "PARAMETERS_JSON": __import__("json").dumps(fragments), "BACKEND_URL": "http://b",
        "STORAGE_BASE": "s3://bucket", "STORAGE_KWARGS_JSON": "{}", "BATCH_ID": "batch-42",
        "DEADLINE_SECONDS": "2",  # 2 fragments → 1s per-fragment budget; SLOW sleeps 5s
    }
    err = io.StringIO()
    with mock.patch.dict(os.environ, env, clear=False), \
         mock.patch.object(mod, "fsspec", cap), \
         mock.patch.object(mod, "get_entry_points", lambda group: [_FakeEP()]), \
         contextlib.redirect_stderr(err):
        try:
            mod.main()
            code = 0
        except SystemExit as e:
            code = e.code

    assert code == 0, "a fan-out pod survives a single fragment's failure"
    assert "s3://bucket/fragments/Hfast/info.json".replace("Hfast", "H" * 10 + "fast") in cap.opened, \
        f"batch-mate must write its commit marker: {cap.opened}"
    assert ("s3://bucket/fragments/" + "H" * 10 + "slow/info.json") not in cap.opened, \
        "the timed-out fragment must write NO commit marker (→ FAILED)"
    stderr = err.getvalue()
    assert "Traceback" in stderr, "the overrun must be logged with a full traceback"
    assert "UnboundLocalError" not in stderr, "regression: the traceback handler must not blow up"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
