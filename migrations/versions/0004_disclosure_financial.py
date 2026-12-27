"""M3 테이블: disclosure, financial"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "disclosure",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("form_type", sa.String(), nullable=True),
        sa.Column("filed_at", sa.DateTime(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol_id", "source", "source_id"),
    )
    op.create_index("ix_disclosure_symbol_id_filed_at", "disclosure", ["symbol_id", "filed_at"])
    op.create_table(
        "financial",
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("fiscal_year", sa.Integer(), nullable=False),
        sa.Column("fiscal_period", sa.String(), nullable=False),
        sa.Column("account", sa.String(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("symbol_id", "fiscal_year", "fiscal_period", "account"),
    )


def downgrade() -> None:
    op.drop_table("financial")
    op.drop_index("ix_disclosure_symbol_id_filed_at", table_name="disclosure")
    op.drop_table("disclosure")
