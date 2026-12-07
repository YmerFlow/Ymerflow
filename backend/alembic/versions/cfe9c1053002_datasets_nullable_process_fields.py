"""datasets: nullable process fields for user-constructed datasets

Subplan 09 (docs/plans/parallelization/09-manual-edits-as-parts.md) adds a
general-purpose dataset-construction endpoint (``POST /projects/{id}/datasets``)
that registers a dataset from its client representation — the write-side inverse
of ``Dataset.to_dict``. Such a dataset is **user-constructed, not a process
output**, so its ``process_id`` / ``process_name`` / ``process_version_id`` are
NULL (decision 3). They were ``NOT NULL`` because every prior dataset came from a
process; relax them so a manifest-only edit dataset can be inserted.

Forward-only, metadata-only: no data moves, existing rows are unaffected (they
keep their process references). Batch mode for SQLite compatibility (the default
dev DB), mirroring the existing datasets-table migrations.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'cfe9c1053002'
down_revision: Union[str, Sequence[str], None] = 'dd5408c80d04'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('datasets', schema=None) as batch_op:
        batch_op.alter_column('process_id', existing_type=sa.String(length=255), nullable=True)
        batch_op.alter_column('process_name', existing_type=sa.String(length=255), nullable=True)
        batch_op.alter_column('process_version_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # Only reversible if no user-constructed (process-less) datasets exist; those rows would
    # violate the restored NOT NULL. Forward-only in practice.
    with op.batch_alter_table('datasets', schema=None) as batch_op:
        batch_op.alter_column('process_version_id', existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column('process_name', existing_type=sa.String(length=255), nullable=False)
        batch_op.alter_column('process_id', existing_type=sa.String(length=255), nullable=False)
