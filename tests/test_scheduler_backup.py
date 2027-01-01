"""DB 백업 작업: 사본 만들기, 보관 개수 정리, 실패했을 때 남는 것, 일정."""

import datetime as dt
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.cli import main
from alpha_desk.collectors import KST, JobContext, JobResult
from alpha_desk.config import Config, load_config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import ErrorKind, RunStatus
from alpha_desk.models import CollectRun
from alpha_desk.scheduler import (
    BACKUP_SKIP_NOTE,
    JOBS,
    Schedule,
    Scheduler,
    backup,
    backup_database,
)

DAY = dt.date(2026, 12, 24)
BACKUP_JOB = next(job for job in JOBS if job.name == "backup")


def _context(config: Config, engine: Engine, folder: Path | None) -> JobContext:
    return JobContext(
        config=config.model_copy(update={"backup_dir": folder}),
        session_factory=create_session_factory(engine),
    )


def _add_runs(session: Session, count: int) -> None:
    started = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.UTC)
    session.add_all(
        CollectRun(job="sample", started_at=started, status=RunStatus.SUCCESS) for _ in range(count)
    )
    session.commit()


@pytest.fixture
def today_name() -> str:
    """오늘(한국 날짜)의 백업 파일 이름. 백업하기 전에 한 번만 구해 자정에 흔들리지 않게 한다."""
    return f"alpha-{dt.datetime.now(KST).date():%Y%m%d}.db"


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def _query(path: Path, sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql).fetchall()


def _runs(session: Session) -> list[CollectRun]:
    session.expire_all()
    return list(session.scalars(select(CollectRun).order_by(CollectRun.id)))


def _corrupt_db(path: Path) -> None:
    """인덱스가 있는 DB를 만들고 값 하나의 글자를 바꿔 테이블과 인덱스가 어긋나게 한다.

    열리고 읽히지만 `integrity_check`가 `ok`를 내지 않는 파일이다.
    """
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("CREATE INDEX item_name ON item (name)")
        connection.executemany(
            "INSERT INTO item (name) VALUES (?)", [(f"item{number:05d}",) for number in range(2000)]
        )
        connection.commit()
    # 값은 테이블과 인덱스에 한 번씩 들어 있다. 뒤쪽 것 하나만 고친다
    position = path.read_bytes().rindex(b"item01000")
    with path.open("r+b") as file:
        file.seek(position)
        file.write(b"itemX")


# --- 건너뛰기 ---


def test_backup_without_backup_dir_skips_with_note(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    context = _context(config, engine, None)
    before = _names(tmp_path)
    assert backup(context) == JobResult(notes=(BACKUP_SKIP_NOTE,))
    assert _names(tmp_path) == before  # 파일을 만들지 않는다
    # 이력에는 성공으로 남고 건너뛴 이유가 적힌다
    assert Scheduler(context, [BACKUP_JOB]).run_job("backup") is True
    (run,) = _runs(session)
    assert (run.status, run.row_count) == (RunStatus.SUCCESS, 0)
    assert run.error_message == "백업 안 함: BACKUP_DIR 미설정"


# --- 정상 ---


def test_backup_copies_database_including_wal_only_commits(
    config: Config, engine: Engine, session: Session, tmp_path: Path, today_name: str
) -> None:
    folder = tmp_path / "backup" / "daily"  # 없는 폴더는 만든다
    _add_runs(session, 3)
    # 방금 쓴 것은 아직 체크포인트 전이라 WAL 파일에만 있다
    wal = config.db_path.with_name(config.db_path.name + "-wal")
    assert wal.stat().st_size > 0
    assert backup(_context(config, engine, folder)) == JobResult(row_count=1)
    assert _names(folder) == [today_name]  # `.part`, `-wal`, `-shm`이 없다
    copy = folder / today_name
    assert _query(copy, "SELECT count(*) FROM collect_run") == [(3,)]
    assert _query(copy, "PRAGMA integrity_check") == [("ok",)]
    assert _query(copy, "PRAGMA journal_mode") == [("delete",)]
    assert _names(folder) == [today_name]  # 사본을 열어도 옆에 파일이 생기지 않는다
    # 원본은 WAL 방식 그대로다
    assert _query(config.db_path, "PRAGMA journal_mode") == [("wal",)]


def test_backup_twice_on_same_day_replaces_file(
    config: Config, engine: Engine, session: Session, tmp_path: Path, today_name: str
) -> None:
    context = _context(config, engine, tmp_path / "backup")
    _add_runs(session, 1)
    backup(context)
    _add_runs(session, 2)
    backup(context)
    assert _names(tmp_path / "backup") == [today_name]
    assert _query(tmp_path / "backup" / today_name, "SELECT count(*) FROM collect_run") == [(3,)]


def test_backup_removes_leftover_part_files(
    config: Config, engine: Engine, tmp_path: Path, today_name: str
) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    leftovers = (
        "alpha-20261220.db.part",
        "alpha-20261220.db.part-journal",
        "alpha-20261220.db.part-wal",
        "alpha-20261220.db.part-shm",
        f"{today_name}.part",  # 오늘 쓰다 만 사본 위에 새로 쓰지 않는다
        f"{today_name}.part-wal",
        f"{today_name}.part-shm",
        "notes.part",
    )
    for name in leftovers:
        (folder / name).write_bytes(b"x")
    backup(_context(config, engine, folder))
    assert _names(folder) == [today_name, "notes.part"]
    assert _query(folder / today_name, "PRAGMA integrity_check") == [("ok",)]


def test_backup_database_opens_copy_only_once(
    config: Config, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 사본을 다시 열면 그 사이에 바뀐 파일을 확인하게 된다. 복사한 연결에서 확인까지 마친다
    opened: list[str] = []
    connect = sqlite3.connect

    def record(database: object, *args: object, **options: object) -> sqlite3.Connection:
        opened.append(str(database))
        return connect(database, *args, **options)

    monkeypatch.setattr(sqlite3, "connect", record)
    made = backup_database(config.db_path, tmp_path / "backup", DAY, keep=14)
    assert [name for name in opened if ".part" in name] == [f"{made}.part"]
    # 원본은 읽기 전용으로 연다
    assert [name for name in opened if name.startswith("file:")] == [
        f"{config.db_path.resolve().as_uri()}?mode=ro"
    ]


def test_backup_database_copies_from_path_with_special_characters(tmp_path: Path) -> None:
    source = tmp_path / "원본 폴더#1?x=%41" / "alpha desk.db"
    source.parent.mkdir()
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO item DEFAULT VALUES")
        connection.commit()
    made = backup_database(source, tmp_path / "backup", DAY, keep=14)
    assert _query(made, "SELECT count(*) FROM item") == [(1,)]
    assert _names(source.parent) == ["alpha desk.db"]


def test_run_backup_command_makes_backup(
    config: Config,
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today_name: str,
) -> None:
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "move"))
    assert main(["run", "backup"], env_file=None) == 0
    copy = tmp_path / "move" / today_name
    # 사본에는 이 백업 실행이 `running`으로 들어 있다
    assert _query(copy, "SELECT job, status FROM collect_run") == [("backup", "running")]
    with create_session_factory(engine)() as session:
        (run,) = _runs(session)
    assert (run.job, run.status, run.row_count) == ("backup", RunStatus.SUCCESS, 1)


# --- 보관 개수 ---


def _fill_old_backups(folder: Path, count: int) -> list[str]:
    """이름 규칙에 맞는 지난 백업 `count`개와 규칙에 맞지 않는 파일을 둔다. 맞는 이름을 돌려준다."""
    folder.mkdir()
    old = [f"alpha-{DAY + dt.timedelta(days=offset):%Y%m%d}.db" for offset in range(count)]
    for name in (*old, *OTHER_FILES):
        (folder / name).write_bytes(b"")
    return old


# 이름 규칙에 맞지 않아 지우지 않는 파일
OTHER_FILES = (
    "keep.db",
    "alpha-2026.db",
    "alpha-20261224.db.bak",
    "alpha-20261224.txt",
    "before-alpha-20261224.db",
)


def test_backup_database_keeps_recent_files_only(
    config: Config, engine: Engine, tmp_path: Path
) -> None:
    folder = tmp_path / "backup"
    old = _fill_old_backups(folder, 14)
    day = DAY + dt.timedelta(days=14)
    made = backup_database(config.db_path, folder, day, keep=14)
    assert made.name == "alpha-20270107.db"
    # 15개가 되었으므로 가장 오래된 하나만 지운다. 다른 이름의 파일은 그대로다
    assert _names(folder) == sorted([*old[1:], made.name, *OTHER_FILES])


def test_backup_reads_backup_count_setting(
    config: Config, engine: Engine, session: Session, tmp_path: Path, today_name: str
) -> None:
    folder = tmp_path / "backup"
    old = _fill_old_backups(folder, 3)  # 오늘보다 앞선 날짜다
    settings.put(session, "retention.backup_count", 2)
    session.commit()
    backup(_context(config, engine, folder))
    assert _names(folder) == sorted([old[-1], today_name, *OTHER_FILES])


def test_backup_database_never_deletes_the_backup_it_just_made(
    config: Config, engine: Engine, tmp_path: Path
) -> None:
    folder = tmp_path / "backup"
    later = _fill_old_backups(folder, 14)  # 모두 백업하는 날보다 뒤의 날짜다
    (folder / "alpha-99999999.db").write_bytes(b"")  # 날짜가 아닌 숫자도 이름 규칙에는 맞는다
    made = backup_database(config.db_path, folder, DAY - dt.timedelta(days=1), keep=14)
    assert made.name == "alpha-20261223.db"
    # 16개에서 2개를 지운다. 이름순으로 가장 앞이어도 방금 만든 것은 남기고 그다음 것을 지운다
    assert _names(folder) == sorted([made.name, *later[2:], "alpha-99999999.db", *OTHER_FILES])
    assert _query(made, "PRAGMA integrity_check") == [("ok",)]
    # 하나만 남길 때도 남는 것은 방금 만든 백업이다
    made = backup_database(config.db_path, folder, DAY - dt.timedelta(days=1), keep=1)
    assert _names(folder) == sorted([made.name, *OTHER_FILES])


@pytest.mark.parametrize("keep", [0, -1, "14", 14.0, True, False])
def test_backup_database_rejects_invalid_count_before_copying(
    config: Config, engine: Engine, tmp_path: Path, keep: object
) -> None:
    folder = tmp_path / "backup"
    with pytest.raises(ValueError, match=r"retention\.backup_count") as error:
        backup_database(config.db_path, folder, DAY, keep=keep)  # type: ignore[arg-type]
    assert repr(keep) in str(error.value)
    assert not folder.exists()  # 폴더도 사본도 만들지 않는다


def test_backup_invalid_count_setting_is_recorded_and_deletes_nothing(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    folder = tmp_path / "backup"
    old = _fill_old_backups(folder, 3)
    settings.put(session, "retention.backup_count", 0)
    session.commit()
    Scheduler(_context(config, engine, folder), [BACKUP_JOB]).run_job("backup")
    (run,) = _runs(session)
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.UNEXPECTED)
    assert run.error_message == "retention.backup_count는 1 이상의 정수이거나 null이어야 합니다: 0"
    assert _names(folder) == sorted([*old, *OTHER_FILES])


def test_backup_database_without_count_deletes_nothing(
    config: Config, engine: Engine, tmp_path: Path
) -> None:
    folder = tmp_path / "backup"
    old = _fill_old_backups(folder, 20)
    made = backup_database(config.db_path, folder, DAY + dt.timedelta(days=20), keep=None)
    assert _names(folder) == sorted([*old, made.name, *OTHER_FILES])


# --- 실패 ---


def test_backup_fails_when_folder_cannot_be_made(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"")  # 파일 아래에는 폴더를 만들 수 없다
    context = _context(config, engine, blocker / "backup")
    Scheduler(context, [BACKUP_JOB]).run_job("backup")
    (run,) = _runs(session)
    assert (run.status, run.error_kind, run.row_count) == (
        RunStatus.FAILED,
        ErrorKind.UNEXPECTED,
        0,
    )
    assert "blocker" in run.error_message  # 원인(경로)이 이력에 남는다
    assert blocker.read_bytes() == b""


def test_backup_database_integrity_failure_leaves_no_part_and_keeps_backups(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source" / "broken.db"
    source.parent.mkdir()
    _corrupt_db(source)
    folder = tmp_path / "backup"
    folder.mkdir()
    # 같은 날의 백업과 지난 백업이 있다. 보관 개수를 넘지만 실패한 날에는 지우지 않는다
    for name in ("alpha-20261222.db", "alpha-20261223.db", "alpha-20261224.db"):
        (folder / name).write_bytes(name.encode())
    with pytest.raises(RuntimeError, match="무결성 확인 실패"):
        backup_database(source, folder, DAY, keep=1)
    assert _names(folder) == ["alpha-20261222.db", "alpha-20261223.db", "alpha-20261224.db"]
    assert (folder / "alpha-20261224.db").read_bytes() == b"alpha-20261224.db"


def test_backup_integrity_failure_is_recorded_as_failed_run(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    source = tmp_path / "source" / "broken.db"
    source.parent.mkdir()
    _corrupt_db(source)
    folder = tmp_path / "backup"
    context = _context(config.model_copy(update={"db_path": source}), engine, folder)
    Scheduler(context, [BACKUP_JOB]).run_job("backup")
    (run,) = _runs(session)
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.UNEXPECTED)
    assert run.error_message.startswith("백업 사본의 무결성 확인 실패: ")
    assert _names(folder) == []


def test_backup_database_missing_source_fails_without_creating_it(tmp_path: Path) -> None:
    source = tmp_path / "source" / "alpha.db"
    source.parent.mkdir()
    folder = tmp_path / "backup"
    with pytest.raises(FileNotFoundError, match="백업할 DB 파일이 없습니다"):
        backup_database(source, folder, DAY, keep=14)
    assert _names(source.parent) == []  # 빈 DB를 만들지 않는다
    assert not folder.exists()


def test_backup_missing_source_is_recorded_as_failed_run(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    source = tmp_path / "source" / "alpha.db"
    source.parent.mkdir()
    context = _context(config.model_copy(update={"db_path": source}), engine, tmp_path / "backup")
    Scheduler(context, [BACKUP_JOB]).run_job("backup")
    (run,) = _runs(session)
    assert (run.status, run.row_count) == (RunStatus.FAILED, 0)
    assert run.error_message == f"백업할 DB 파일이 없습니다: {source}"
    assert not source.exists()


def test_backup_database_empty_source_fails_and_keeps_backups(tmp_path: Path) -> None:
    source = tmp_path / "source" / "alpha.db"
    source.parent.mkdir()
    source.write_bytes(b"")  # 테이블이 없는 DB. 사본의 무결성 확인은 통과한다
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / "alpha-20261224.db").write_bytes(b"before")
    with pytest.raises(RuntimeError, match="테이블이 없습니다"):
        backup_database(source, folder, DAY, keep=1)
    assert _names(folder) == ["alpha-20261224.db"]
    assert (folder / "alpha-20261224.db").read_bytes() == b"before"


def test_backup_database_cleanup_error_does_not_hide_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "source" / "broken.db"
    source.parent.mkdir()
    _corrupt_db(source)
    calls: list[Path] = []

    def fail_after_copy(folder: Path) -> None:
        calls.append(folder)
        if len(calls) > 1:  # 복사 전의 정리는 되고, 실패한 뒤의 정리가 안 된다
            raise PermissionError("지울 수 없음")

    monkeypatch.setattr("alpha_desk.scheduler._remove_backup_parts", fail_after_copy)
    with pytest.raises(RuntimeError, match="무결성 확인 실패"):
        backup_database(source, tmp_path / "backup", DAY, keep=14)
    assert len(calls) == 2
    assert "쓰다 만 백업 사본을 지우지 못했습니다" in caplog.text


def test_backup_rejects_backup_dir_equal_to_db_folder(
    config: Config, engine: Engine, session: Session, tmp_path: Path
) -> None:
    # 적는 방식이 달라도 같은 폴더면 거절한다
    for folder in (config.db_path.parent, config.db_path.parent / "sub" / ".."):
        with pytest.raises(ValueError, match="BACKUP_DIR"):
            backup(_context(config, engine, folder))
    # DB 폴더에는 백업도 새 폴더도 생기지 않는다
    assert [name for name in _names(tmp_path) if not name.startswith("test.db")] == []
    Scheduler(_context(config, engine, config.db_path.parent), [BACKUP_JOB]).run_job("backup")
    (run,) = _runs(session)
    assert run.status == RunStatus.FAILED and "BACKUP_DIR" in run.error_message


# --- 일정 ---


def test_backup_job_is_daily_at_0430_after_cleanup() -> None:
    assert (BACKUP_JOB.label, BACKUP_JOB.schedule) == ("DB 백업", Schedule(dt.time(4, 30)))
    assert BACKUP_JOB.schedule is not None and BACKUP_JOB.schedule.label() == "매일 04:30"
    names = [job.name for job in JOBS]
    assert names.index("backup") == names.index("cleanup") + 1


def test_missed_jobs_lists_backup_until_it_succeeds(
    config: Config, engine: Engine, session: Session
) -> None:
    scheduler = Scheduler(_context(config, engine, None), [BACKUP_JOB])
    # 성공한 적이 없으면 서버를 시작할 때 한 번 돈다
    assert scheduler.missed_jobs(dt.datetime(2026, 12, 24, 12, 0, tzinfo=KST)) == ["backup"]
    session.add(
        CollectRun(
            job="backup",
            started_at=dt.datetime(2026, 12, 24, 4, 30, 5, tzinfo=KST),
            status=RunStatus.SUCCESS,
        )
    )
    session.commit()
    assert scheduler.missed_jobs(dt.datetime(2026, 12, 25, 4, 29, tzinfo=KST)) == []
    assert scheduler.missed_jobs(dt.datetime(2026, 12, 25, 4, 30, tzinfo=KST)) == ["backup"]


# --- 설정 ---


def test_backup_count_setting_defaults_to_14_and_is_not_editable(session: Session) -> None:
    assert settings.get(session, "retention.backup_count") == 14
    assert "retention.backup_count" not in settings.EDITABLE
    settings.put(session, "retention.backup_count", None)
    session.commit()
    assert settings.get(session, "retention.backup_count") is None


def test_load_config_empty_backup_dir_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    assert load_config(env_file=None).backup_dir is None
    monkeypatch.setenv("BACKUP_DIR", "")  # `.env.example`을 그대로 복사한 경우
    assert load_config(env_file=None).backup_dir is None
    monkeypatch.setenv("BACKUP_DIR", " data/backup ")
    assert load_config(env_file=None).backup_dir == Path("data/backup")
