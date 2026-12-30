"""M6 테이블: news, news_summary"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("publisher", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=False),
        sa.Column("snippet", sa.String(), nullable=False),
        sa.Column("collected_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol_id", "url"),
    )
    op.create_index("ix_news_symbol_id_published_at", "news", ["symbol_id", "published_at"])
    op.create_table(
        "news_summary",
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("sentiment", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["symbol_id"], ["symbol.id"]),
        sa.PrimaryKeyConstraint("symbol_id", "date"),
    )


def downgrade() -> None:
    op.drop_table("news_summary")
    op.drop_index("ix_news_symbol_id_published_at", table_name="news")
    op.drop_table("news")
