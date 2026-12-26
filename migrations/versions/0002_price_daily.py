"""M2 테이블: price_daily"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "price_daily",
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("open", sa.Double(), nullable=False),
        sa.Column("high", sa.Double(), nullable=False),
        sa.Column("low", sa.Double(), nullable=False),
        sa.Column("close", sa.Double(), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
        sa.Column("trade_value", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("symbol_id", "date"),
    )


def downgrade() -> None:
    op.drop_table("price_daily")
