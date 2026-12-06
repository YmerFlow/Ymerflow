"""content-addressed fragment store (reuse / retry / concurrency)

Second half of the forward-only fragment-store migration begun in
``5fca582593bb`` (version fragments + batches). See
docs/plans/parallelization/05-fragment-reuse.md and
docs/plans/parallelization/architecture/fragment-store.md.

Adds:

- ``fragment_store`` — one row per **content key** (the canonical hash of a
  fragment's narrowed process-spec document). The key is the PRIMARY KEY, which
  is the UNIQUE constraint the resolve step uses as its compare-and-swap: a
  same-instant double-launch of one key collapses to a single row (the second
  inserter attaches). Carries the live/mutable ``status`` (RUNNING/DONE/FAILED —
  the store-entry roll-up used ONLY to resolve a future version), the owning
  ``batch_id``, and the key-derived ``output_location`` (``fragments/{hash}``).
  The durable DONE fact itself lives in storage (``fragments/{hash}/info.json``
  present ⟺ DONE), never in this ``status`` column (a dead pod cannot write its
  own failure) — see fragment-store.md "Status".
- ``version_fragments.content_key`` — the key a fragment resolved to (NULL for a
  legacy / degenerate-root fragment, which therefore has no store entry and is
  never a link target).
- ``version_fragments.output_location`` — WHERE this fragment's commit marker /
  output lives, recorded in place so legacy fragments (at
  ``processes/{id}/{version}/datasets``) and store fragments (at
  ``fragments/{hash}``) coexist under one read path: output discovery asks "is
  this fragment's marker present at its recorded location", heterogeneous path
  notwithstanding (fragment-store.md "Migration").

Backfill (forward-only; run quiesced — see fragment-store.md "Migrate with no
jobs running"): every existing fragment is a legacy root fragment from the 01
migration. Give each **no** content key and set ``output_location`` to its
existing per-version dataset path in place — NOT re-homed to ``fragments/{hash}``
and never a link target. Historical output bytes and keys are NOT computed:
missed reuse is always safe (the first re-run after migration simply recomputes),
so the store is populated only by runs that happen after this migration.

Revision ID: dd5408c80d04
Revises: 5fca582593bb
Create Date: 2026-12-06
"""
from alembic import op
import sqlalchemy as sa


revision = 'dd5408c80d04'
down_revision = '5fca582593bb'
branch_labels = None
depends_on = None


# Reuse the existing processstate enum (RUNNING/DONE/FAILED are the only values a store entry ever
# takes). create_type=False: no-op on SQLite, reuse the already-created type on Postgres.
_process_state = sa.Enum(
    'QUEUED', 'STARTING', 'RUNNING', 'DONE', 'FAILED',
    name='processstate', create_type=False,
)


def upgrade() -> None:
    # --- 1. The content-addressed store table (content_key PK == the CAS unique constraint) ---
    op.create_table(
        "fragment_store",
        sa.Column("content_key", sa.String(length=64), primary_key=True),
        sa.Column("status", _process_state, nullable=False),
        sa.Column("batch_id", sa.String(length=36),
                  sa.ForeignKey("batches.id", ondelete="SET NULL"), nullable=True),
        sa.Column("output_location", sa.String(length=1024), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_fragment_store_batch_id", "fragment_store", ["batch_id"])

    # --- 2. Key + output-location columns on version_fragments ---
    with op.batch_alter_table("version_fragments") as batch_op:
        batch_op.add_column(sa.Column("content_key", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("output_location", sa.String(length=1024), nullable=True))
    op.create_index("ix_version_fragments_content_key", "version_fragments", ["content_key"])

    # --- 3. Backfill legacy fragments: NO content key, output location recorded in place ---
    # Every existing fragment is a legacy root fragment (01 migration). Its output already sits at
    # processes/{process_id}/{version}/datasets — recorded verbatim so it is read where it sits and
    # is never a link target (content_key stays NULL).
    op.execute(sa.text(
        "UPDATE version_fragments SET output_location = ("
        "  SELECT 'processes/' || pv.process_id || '/' || pv.version || '/datasets' "
        "  FROM process_versions pv WHERE pv.id = version_fragments.process_version_id"
        ") WHERE content_key IS NULL"
    ))


def downgrade() -> None:
    op.drop_index("ix_version_fragments_content_key", table_name="version_fragments")
    with op.batch_alter_table("version_fragments") as batch_op:
        batch_op.drop_column("output_location")
        batch_op.drop_column("content_key")
    op.drop_index("ix_fragment_store_batch_id", table_name="fragment_store")
    op.drop_table("fragment_store")
