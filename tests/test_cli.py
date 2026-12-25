import pytest
from sqlalchemy import select

from alpha_desk.cli import main
from alpha_desk.config import Config
from alpha_desk.db import create_db_engine
from alpha_desk.domain import RunStatus
from alpha_desk.models import CollectRun


def test_run_job_records_history(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    assert main(["run", "cleanup"], env_file=None) == 0
    engine = create_db_engine(config)
    with engine.connect() as connection:
        rows = connection.execute(select(CollectRun.job, CollectRun.status)).all()
    engine.dispose()
    assert rows == [("cleanup", RunStatus.SUCCESS)]


def test_missing_db_path_exits_with_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DB_PATH", raising=False)
    assert main(["run", "cleanup"], env_file=None) == 1
    assert "DB_PATH" in capsys.readouterr().err


def test_unknown_job_is_rejected(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    with pytest.raises(SystemExit):
        main(["run", "nope"], env_file=None)
