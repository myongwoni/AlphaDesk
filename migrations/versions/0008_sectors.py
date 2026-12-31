"""M7a 테이블: sector_group, sector_member, sector_daily, sector_return, leading_*_daily"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sector_group",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("market", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("source_code", sa.String(), nullable=True),
        sa.Column("etf_symbol_id", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["etf_symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("market", "kind", "name"),
    )
    op.create_table(
        "sector_member",
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("return_pct", sa.Double(), nullable=True),
        sa.Column("trade_value", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["sector_group.id"]),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("group_id", "symbol_id"),
    )
    op.create_table(
        "sector_daily",
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("change_pct", sa.Double(), nullable=False),
        sa.Column("trade_value", sa.BigInteger(), nullable=True),
        sa.Column("member_count", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["sector_group.id"]),
        sa.PrimaryKeyConstraint("group_id", "date"),
    )
    op.create_index("ix_sector_daily_date", "sector_daily", ["date"])
    op.create_table(
        "sector_return",
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("return_pct", sa.Double(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["sector_group.id"]),
        sa.PrimaryKeyConstraint("group_id", "date", "days"),
    )
    op.create_index("ix_sector_return_date", "sector_return", ["date"])
    op.create_table(
        "leading_sector_daily",
        sa.Column("market", sa.String(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=True),
        sa.Column("score", sa.Double(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("streak_days", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["sector_group.id"]),
        sa.PrimaryKeyConstraint("market", "date", "group_id"),
    )
    op.create_table(
        "leading_stock_daily",
        sa.Column("market", sa.String(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("return_pct", sa.Double(), nullable=False),
        sa.Column("trade_value", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["sector_group.id"]),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("market", "date", "group_id", "symbol_id"),
    )


def downgrade() -> None:
    op.drop_table("leading_stock_daily")
    op.drop_table("leading_sector_daily")
    op.drop_index("ix_sector_return_date", table_name="sector_return")
    op.drop_table("sector_return")
    op.drop_index("ix_sector_daily_date", table_name="sector_daily")
    op.drop_table("sector_daily")
    op.drop_table("sector_member")
    op.drop_table("sector_group")
