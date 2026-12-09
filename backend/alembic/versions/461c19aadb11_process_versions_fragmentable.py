"""process_versions: per-run fan-out mode (fragmentable)

docs/plans/parallelization-fanout-mode.md §3 turns the per-run whole-vs-per-part
fan-out choice from a fake schema parameter (`per_part`) into a top-level version
field — a sibling of ``resource_requests``, excluded from the content-key document.
Add the nullable boolean column ``process_versions.fragmentable``: True = fan out per
part, False = one whole-dataset run, NULL = use the type's ``x-fragmentable-default``
(resolved by the coordinator at fan-out time).

Forward-only, metadata-only: no data moves; existing rows get NULL (defer to the type
default — today's behaviour). Batch mode for SQLite compatibility (the default dev DB),
mirroring the existing process_versions migrations.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '461c19aadb11'
down_revision: Union[str, Sequence[str], None] = 'cfe9c1053002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('process_versions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('fragmentable', sa.Boolean(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('process_versions', schema=None) as batch_op:
        batch_op.drop_column('fragmentable')
