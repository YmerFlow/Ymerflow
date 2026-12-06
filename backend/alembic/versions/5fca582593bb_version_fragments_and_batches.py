"""version fragments and batches (execution-model refactor, 1:1:1)

Introduces the two execution units of the parallelization architecture:

- ``batches`` — one row per Kubernetes Job/pod. The per-run execution/billing/log fields that used
  to live on ``process_versions`` (k8s_job_name, k8s_namespace, started_at, completed_at,
  refresh_token_hash, last_monitored_at and the log_* tracking) move here, because a batch is one
  pod and logs are per-pod. The batch's UUID is used verbatim as the k8s Job name.
- ``version_fragments`` — one row per (version, part). In this plan ``part_path`` is always the
  sentinel ``root`` — one root fragment per version. A fragment carries its addressing, its derived
  state, and a link to the batch it bound to. Content-key / store-location columns are NOT added
  here (they land in subplan 05).

This is the first half of the forward-only, metadata-only migration in
docs/plans/parallelization/architecture/fragment-store.md ("Migration"): every existing version is
recast as a single root fragment in a single batch — the degenerate 1:1:1 case. NO bytes are moved
and NO content keys are computed. ``k8s_cluster_id``, ``resource_requests`` and ``deadline_seconds``
stay on ``process_versions`` (they describe the requested run; the cluster is chosen before any
batch exists).

Backfill (run with no jobs in flight — see the plan's "Migrate with no jobs running"): for each
process_version, create one batch (batch_index=0) copying the moved columns, and one root fragment
whose state mirrors the version's state and which binds to that batch. Then drop the moved columns.

Revision ID: 5fca582593bb
Revises: ab62620adb17
Create Date: 2026-12-06
"""
import uuid

from alembic import op
import sqlalchemy as sa


revision = '5fca582593bb'
down_revision = 'ab62620adb17'
branch_labels = None
depends_on = None


# Reuse the existing processstate enum type (created by the process_versions migration) rather than
# emitting CREATE TYPE again — create_type=False is a no-op on SQLite and reuses the type on Postgres.
_process_state = sa.Enum(
    'QUEUED', 'STARTING', 'RUNNING', 'DONE', 'FAILED',
    name='processstate', create_type=False,
)

# The per-run execution/log columns moved from process_versions onto batches.
_MOVED_COLUMNS = [
    ("k8s_job_name", sa.String(length=255)),
    ("k8s_namespace", sa.String(length=255)),
    ("started_at", sa.DateTime()),
    ("completed_at", sa.DateTime()),
    ("refresh_token_hash", sa.String(length=255)),
    ("last_monitored_at", sa.DateTime()),
    ("log_retrieval_state", sa.String(length=50)),
    ("log_last_timestamp", sa.DateTime()),
    ("log_stream_position", sa.String(length=255)),
    ("log_checkpoint", sa.JSON()),
]


def upgrade() -> None:
    # --- 1. Create the two tables ---
    op.create_table(
        "batches",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("process_version_id", sa.Integer(),
                  sa.ForeignKey("process_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("batch_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("k8s_job_name", sa.String(length=255), nullable=True),
        sa.Column("k8s_namespace", sa.String(length=255), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("refresh_token_hash", sa.String(length=255), nullable=True),
        sa.Column("last_monitored_at", sa.DateTime(), nullable=True),
        sa.Column("log_retrieval_state", sa.String(length=50), nullable=True),
        sa.Column("log_last_timestamp", sa.DateTime(), nullable=True),
        sa.Column("log_stream_position", sa.String(length=255), nullable=True),
        sa.Column("log_checkpoint", sa.JSON(), nullable=True),
        sa.UniqueConstraint("process_version_id", "batch_index", name="uq_batch_version_index"),
    )
    op.create_index("ix_batches_process_version_id", "batches", ["process_version_id"])

    op.create_table(
        "version_fragments",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("process_version_id", sa.Integer(),
                  sa.ForeignKey("process_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("part_path", sa.String(length=255), nullable=False, server_default="root"),
        sa.Column("state", _process_state, nullable=False),
        sa.Column("batch_id", sa.String(length=36),
                  sa.ForeignKey("batches.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_version_fragments_process_version_id", "version_fragments", ["process_version_id"])
    op.create_index("ix_version_fragments_batch_id", "version_fragments", ["batch_id"])

    # --- 2. Backfill one batch + one root fragment per existing process_version ---
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, state, k8s_job_name, k8s_namespace, started_at, completed_at, "
        "refresh_token_hash, last_monitored_at, log_retrieval_state, log_last_timestamp, "
        "log_stream_position, log_checkpoint FROM process_versions"
    )).mappings().all()

    insert_batch = sa.text(
        "INSERT INTO batches (id, process_version_id, batch_index, k8s_job_name, k8s_namespace, "
        "started_at, completed_at, refresh_token_hash, last_monitored_at, log_retrieval_state, "
        "log_last_timestamp, log_stream_position, log_checkpoint) "
        "VALUES (:id, :pvid, 0, :k8s_job_name, :k8s_namespace, :started_at, :completed_at, "
        ":refresh_token_hash, :last_monitored_at, :log_retrieval_state, :log_last_timestamp, "
        ":log_stream_position, :log_checkpoint)"
    )
    insert_fragment = sa.text(
        "INSERT INTO version_fragments (id, process_version_id, part_path, state, batch_id) "
        "VALUES (:id, :pvid, 'root', :state, :batch_id)"
    )

    for r in rows:
        batch_id = str(uuid.uuid4())
        conn.execute(insert_batch, {
            "id": batch_id,
            "pvid": r["id"],
            "k8s_job_name": r["k8s_job_name"],
            "k8s_namespace": r["k8s_namespace"],
            "started_at": r["started_at"],
            "completed_at": r["completed_at"],
            "refresh_token_hash": r["refresh_token_hash"],
            "last_monitored_at": r["last_monitored_at"],
            "log_retrieval_state": r["log_retrieval_state"],
            "log_last_timestamp": r["log_last_timestamp"],
            "log_stream_position": r["log_stream_position"],
            "log_checkpoint": r["log_checkpoint"],
        })
        conn.execute(insert_fragment, {
            "id": str(uuid.uuid4()),
            "pvid": r["id"],
            # Historical versions are terminal (migration runs quiesced); the fragment mirrors the
            # version's stored state (e.g. 'DONE'/'FAILED') so reads are uniform.
            "state": r["state"],
            "batch_id": batch_id,
        })

    # --- 3. Drop the moved columns from process_versions (AFTER backfill) ---
    with op.batch_alter_table("process_versions") as batch_op:
        for name, _type in _MOVED_COLUMNS:
            batch_op.drop_column(name)


def downgrade() -> None:
    # Re-add the moved columns on process_versions (nullable), copy data back from each version's
    # batch_index=0 batch, then drop the two new tables.
    with op.batch_alter_table("process_versions") as batch_op:
        for name, type_ in _MOVED_COLUMNS:
            batch_op.add_column(sa.Column(name, type_, nullable=True))

    conn = op.get_bind()
    conn.execute(sa.text(
        "UPDATE process_versions SET "
        "k8s_job_name = (SELECT b.k8s_job_name FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "k8s_namespace = (SELECT b.k8s_namespace FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "started_at = (SELECT b.started_at FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "completed_at = (SELECT b.completed_at FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "refresh_token_hash = (SELECT b.refresh_token_hash FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "last_monitored_at = (SELECT b.last_monitored_at FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "log_retrieval_state = (SELECT b.log_retrieval_state FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "log_last_timestamp = (SELECT b.log_last_timestamp FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "log_stream_position = (SELECT b.log_stream_position FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0), "
        "log_checkpoint = (SELECT b.log_checkpoint FROM batches b WHERE b.process_version_id = process_versions.id AND b.batch_index = 0)"
    ))

    op.drop_index("ix_version_fragments_batch_id", table_name="version_fragments")
    op.drop_index("ix_version_fragments_process_version_id", table_name="version_fragments")
    op.drop_table("version_fragments")
    op.drop_index("ix_batches_process_version_id", table_name="batches")
    op.drop_table("batches")
