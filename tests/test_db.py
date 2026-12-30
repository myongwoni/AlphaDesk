from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from alpha_desk.config import Config
from alpha_desk.db import create_db_engine, migrate


def test_engine_sets_pragmas(session: Session) -> None:
    assert session.execute(text("PRAGMA journal_mode")).scalar() == "wal"
    assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
    assert session.execute(text("PRAGMA busy_timeout")).scalar() == 5000


def test_engine_creates_missing_parent_dir(tmp_path: Path) -> None:
    config = Config(_env_file=None, db_path=tmp_path / "nested" / "dir" / "test.db")
    engine = create_db_engine(config)
    with engine.connect():
        pass
    engine.dispose()
    assert config.db_path.exists()


def test_migrate_twice_is_ok(config: Config) -> None:
    migrate(config)
    migrate(config)
    assert config.db_path.exists()


def test_revision_0004_downgrades_and_upgrades(config: Config, engine: Engine) -> None:
    alembic_config = AlembicConfig("alembic.ini")
    alembic_config.attributes["config"] = config

    def tables() -> set[str]:
        return set(inspect(engine).get_table_names())

    assert {"disclosure", "financial"} <= tables()
    command.downgrade(alembic_config, "0003")
    assert not {"disclosure", "financial"} & tables()
    assert "investor_flow_daily" in tables()
    command.upgrade(alembic_config, "head")
    assert {"disclosure", "financial"} <= tables()
    indexes = {
        index["name"]: index["column_names"] for index in inspect(engine).get_indexes("disclosure")
    }
    assert indexes["ix_disclosure_symbol_id_filed_at"] == ["symbol_id", "filed_at"]
    # 고유 키에 종목이 들어 있어 한 회사의 두 종목이 같은 공시를 따로 가진다
    uniques = [
        item["column_names"] for item in inspect(engine).get_unique_constraints("disclosure")
    ]
    assert uniques == [["symbol_id", "source", "source_id"]]


def test_revision_0005_downgrades_and_upgrades(config: Config, engine: Engine) -> None:
    alembic_config = AlembicConfig("alembic.ini")
    alembic_config.attributes["config"] = config
    m4_tables = {"macro_series", "macro_value", "event"}

    def tables() -> set[str]:
        return set(inspect(engine).get_table_names())

    assert m4_tables <= tables()
    command.downgrade(alembic_config, "0004")
    assert not m4_tables & tables()
    assert {"disclosure", "financial"} <= tables()
    command.upgrade(alembic_config, "head")
    assert m4_tables <= tables()
    inspector = inspect(engine)
    indexes = {index["name"]: index["column_names"] for index in inspector.get_indexes("event")}
    assert indexes["ix_event_date"] == ["date"]

    def uniques(table: str) -> list[list[str]]:
        return [item["column_names"] for item in inspector.get_unique_constraints(table)]

    assert uniques("event") == [["source", "source_id"]]
    assert uniques("macro_series") == [["code"]]
    assert inspector.get_pk_constraint("macro_value")["constrained_columns"] == [
        "series_id",
        "date",
    ]


def test_revision_0006_downgrades_and_upgrades(config: Config, engine: Engine) -> None:
    alembic_config = AlembicConfig("alembic.ini")
    alembic_config.attributes["config"] = config

    def tables() -> set[str]:
        return set(inspect(engine).get_table_names())

    assert "alert_log" in tables()
    command.downgrade(alembic_config, "0005")
    assert "alert_log" not in tables()
    assert {"macro_series", "macro_value", "event"} <= tables()
    command.upgrade(alembic_config, "head")
    inspector = inspect(engine)
    columns = [column["name"] for column in inspector.get_columns("alert_log")]
    assert columns == ["id", "kind", "dedup_key", "channel", "title", "sent_at"]
    assert inspector.get_pk_constraint("alert_log")["constrained_columns"] == ["id"]
    uniques = [item["column_names"] for item in inspector.get_unique_constraints("alert_log")]
    assert uniques == [["kind", "dedup_key", "channel"]]


def test_revision_0007_downgrades_and_upgrades(config: Config, engine: Engine) -> None:
    alembic_config = AlembicConfig("alembic.ini")
    alembic_config.attributes["config"] = config
    m6_tables = {"news", "news_summary"}

    def tables() -> set[str]:
        return set(inspect(engine).get_table_names())

    assert m6_tables <= tables()
    command.downgrade(alembic_config, "0006")
    assert not m6_tables & tables()
    assert "alert_log" in tables()
    command.upgrade(alembic_config, "head")
    inspector = inspect(engine)

    def columns(table: str) -> list[str]:
        return [column["name"] for column in inspector.get_columns(table)]

    assert columns("news") == [
        "id",
        "symbol_id",
        "url",
        "title",
        "publisher",
        "published_at",
        "snippet",
        "collected_at",
    ]
    assert columns("news_summary") == ["symbol_id", "date", "summary", "sentiment", "model"]
    assert inspector.get_pk_constraint("news")["constrained_columns"] == ["id"]
    # 고유 키에 종목이 들어 있어 두 종목에 걸친 같은 기사를 따로 가진다
    uniques = [item["column_names"] for item in inspector.get_unique_constraints("news")]
    assert uniques == [["symbol_id", "url"]]
    indexes = {index["name"]: index["column_names"] for index in inspector.get_indexes("news")}
    assert indexes["ix_news_symbol_id_published_at"] == ["symbol_id", "published_at"]
    assert inspector.get_pk_constraint("news_summary")["constrained_columns"] == [
        "symbol_id",
        "date",
    ]
