"""M2 테이블: investor_flow_daily"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "investor_flow_daily",
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("foreign_net", sa.Integer(), nullable=False),
        sa.Column("institution_net", sa.Integer(), nullable=False),
        sa.Column("individual_net", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("symbol_id", "date"),
    )


def downgrade() -> None:
    op.drop_table("investor_flow_daily")
