"""관리의 기준 화면: 기준 저장과 주도 섹터 재계산 요청."""

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from alpha_desk import leading, models, routing, settings, web
from alpha_desk.collectors import JobContext
from alpha_desk.domain import Market, RunStatus

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
NOW = dt.datetime(2026, 12, 31, 3, 0, tzinfo=dt.UTC)  # 한국시간 12월 31일 12:00
START = dt.date(2026, 12, 21)
BUSY = "수집이 도는 중입니다. 끝난 뒤 다시 하세요"
# 초기값 그대로 보낸 폼. 체크박스는 켜져 있다
DEFAULT_FORM = {
    "leading.top_n": "5",
    "leading.keep_rank": "8",
    "leading.candidate_count": "20",
    "leading.min_members": "3",
    "leading.overlap_pct": "50",
    "leading.stock_pool": "5",
    "leading.stocks_per_sector": "3",
    "strong.top_n": "5",
    "briefing.news_per_symbol": "5",
    "event.briefing_days": "7",
    "briefing.macro.KR": "USD_KRW, KR_BOND_3Y, GOLD, WTI",
    "briefing.macro.US": "US_BOND_10Y, DXY, VIX, WTI, GOLD",
    "event.upcoming_days": "60",
    "event.past_days": "30",
    "alert.move_pct": "5",
    "alert.disclosure_max_age_hours": "72",
    "alert.table_emoji": "1",
}
# 범위의 양 끝을 넣을 때 묶음 조건(`top_n ≤ keep_rank ≤ candidate_count` 등)에 맞게 함께 바꾸는 칸
COMPANIONS = {
    ("leading.top_n", 20): {"leading.keep_rank": "20"},
    ("leading.keep_rank", 1): {"leading.top_n": "1"},
    ("leading.keep_rank", 30): {"leading.candidate_count": "30"},
    ("leading.candidate_count", 5): {"leading.keep_rank": "5"},
    ("leading.stock_pool", 1): {"leading.stocks_per_sector": "1"},
    ("leading.stocks_per_sector", 10): {"leading.stock_pool": "10"},
}
NUMBER_RULES = {key: rule for key, rule in settings.EDITABLE.items() if rule.kind in (int, float)}


@pytest.fixture(autouse=True)
def no_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 어댑터를 등록하지 않는다. 앱을 만들기 전에 바꿔야 하므로 항상 먼저 실행한다."""
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [])


@pytest.fixture(autouse=True)
def fixed_now(no_adapters: None, app: FastAPI) -> None:
    app.dependency_overrides[web.current_time] = lambda: NOW


def _post(client: TestClient, data: dict[str, str]) -> object:
    """초기값 폼에서 `data`만 바꿔 보낸다."""
    return client.post("/admin/settings", data={**DEFAULT_FORM, **data}, headers=ORIGIN)


def _notice(response: object) -> str:
    assert response.status_code == 303
    parts = urlsplit(response.headers["location"])
    assert parts.path == "/admin/settings"
    return parse_qs(parts.query)["notice"][0]


def _value(app: FastAPI, key: str) -> object:
    with app.state.session_factory() as session:
        return settings.get(session, key)


def _updated(app: FastAPI) -> dict[str, dt.datetime]:
    """설정 키별로 마지막에 저장한 시각."""
    with app.state.session_factory() as session:
        return dict(session.execute(select(models.Setting.key, models.Setting.updated_at)).all())


@contextmanager
def _running(app: FastAPI, job: str) -> Iterator[None]:
    """그 작업이 다른 곳에서 실행 중인 상태를 만든다."""
    lock = app.state.scheduler._locks[job]
    assert lock.acquire(blocking=False)
    try:
        yield
    finally:
        lock.release()


# --- 기준 ---


def test_settings_page_shows_current_values(client: TestClient) -> None:
    page = client.get("/admin/settings")
    assert page.status_code == 200
    for name, value in DEFAULT_FORM.items():
        if name != "alert.table_emoji":
            assert f'name="{name}" value="{value}"' in page.text
    assert 'name="alert.table_emoji" value="1" checked' in page.text
    assert "신규 진입 순위 (1~20)" in page.text and "급등락 기준 (%) (0.5~30)" in page.text
    assert "쓸 수 있는 거시지표 코드: KR_BASE_RATE (한국 기준금리)" in page.text
    assert "주도 섹터 다시 계산" in page.text and 'max="2026-12-31"' in page.text
    assert "|safe" not in page.text


def test_settings_page_shows_periods_as_text_only(app: FastAPI, client: TestClient) -> None:
    page = client.get("/admin/settings").text
    assert "<b>20, 60</b>" in page and "leading.periods" not in page
    # 칸이 아니므로 보내도 저장하지 않는다
    assert _notice(_post(client, {"leading.periods": "5, 10"})) == "바뀐 것이 없습니다"
    assert _value(app, "leading.periods") == [20, 60]


def test_save_settings_stores_changed_keys_only(app: FastAPI, client: TestClient) -> None:
    before = _updated(app)
    response = _post(
        client,
        {
            "leading.top_n": " 4 ",
            "alert.move_pct": "5.5",
            "briefing.macro.US": "vix, gold",
            "leading.keep_rank": "8",  # 그대로다
        },
    )
    assert _notice(response) == "저장했습니다: 3개 항목 · 판정 기준은 다음 판정부터 쓰입니다"
    assert _value(app, "leading.top_n") == 4 and _value(app, "alert.move_pct") == 5.5
    assert _value(app, "briefing.macro") == {
        "KR": ["USD_KRW", "KR_BOND_3Y", "GOLD", "WTI"],
        "US": ["VIX", "GOLD"],
    }
    after = _updated(app)
    changed = {key for key in after if after[key] != before[key]}
    assert changed == {"leading.top_n", "alert.move_pct", "briefing.macro"}
    page = client.get(response.headers["location"]).text
    assert "저장했습니다: 3개 항목" in page and 'name="alert.move_pct" value="5.5"' in page


def test_save_settings_without_change_stores_nothing(app: FastAPI, client: TestClient) -> None:
    before = _updated(app)
    assert _notice(_post(client, {"alert.move_pct": "5.0"})) == "바뀐 것이 없습니다"
    assert _updated(app) == before


@pytest.mark.parametrize(
    ("key", "value"),
    [(key, bound) for key, rule in NUMBER_RULES.items() for bound in (rule.low, rule.high)],
)
def test_save_settings_accepts_both_ends_of_range(
    app: FastAPI, client: TestClient, key: str, value: float
) -> None:
    response = _post(client, {key: f"{value:g}", **COMPANIONS.get((key, value), {})})
    assert response.status_code == 303
    assert _value(app, key) == value
    assert type(_value(app, key)) is NUMBER_RULES[key].kind


@pytest.mark.parametrize(
    ("key", "text"),
    [
        (key, f"{bound:g}")
        for key, rule in NUMBER_RULES.items()
        for bound in (
            rule.low - (1 if rule.kind is int else 0.01),
            rule.high + (1 if rule.kind is int else 0.01),
        )
    ],
)
def test_save_settings_outside_range_is_400(
    app: FastAPI, client: TestClient, key: str, text: str
) -> None:
    before = _updated(app)
    rule = NUMBER_RULES[key]
    response = _post(client, {"event.past_days": "31", key: text})
    assert response.status_code == 400
    kind = "정수" if rule.kind is int else "숫자"
    assert f"{rule.low:g}~{rule.high:g}의 {kind}입니다" in response.text
    assert _updated(app) == before  # 맞게 바꾼 칸(`event.past_days`)도 저장하지 않는다


@pytest.mark.parametrize("text", ["5.5", "5.0", "", "abc", "+5", "1e1", "５", "true", "0x5"])
def test_save_settings_integer_field_rejects_other_text(
    app: FastAPI, client: TestClient, text: str
) -> None:
    response = _post(client, {"leading.min_members": text})
    assert response.status_code == 400 and "1~50의 정수입니다" in response.text
    assert _value(app, "leading.min_members") == 3


@pytest.mark.parametrize("text", ["", "abc", "5.555", "-5", "nan", "inf", "5,5"])
def test_save_settings_decimal_field_rejects_other_text(
    app: FastAPI, client: TestClient, text: str
) -> None:
    response = _post(client, {"alert.move_pct": text})
    assert response.status_code == 400 and "0.5~30의 숫자입니다" in response.text
    assert _value(app, "alert.move_pct") == 5


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"leading.top_n": "9"}, "유지 순위: 신규 진입 순위(9)보다 작을 수 없습니다"),
        ({"leading.keep_rank": "21"}, "겹침 제거 후보 수: 유지 순위(21)보다 작을 수 없습니다"),
        (
            {"leading.stocks_per_sector": "6"},
            "주도주 후보 수 (수익률 상위): 섹터마다 주도주 수(6)보다 작을 수 없습니다",
        ),
    ],
)
def test_save_settings_broken_order_is_400(
    app: FastAPI, client: TestClient, changes: dict[str, str], expected: str
) -> None:
    before = _updated(app)
    response = _post(client, changes)
    assert response.status_code == 400 and expected in response.text
    assert _updated(app) == before


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GOLD, NOPE, WTI, <b>", "없는 지표 코드입니다: NOPE, &lt;B&gt;"),
        ("GOLD, WTI, gold", "중복된 코드가 있습니다: GOLD"),
        (
            "KR_BASE_RATE, KR_BOND_3Y, US_FED_RATE, US_BOND_10Y, USD_KRW, DXY, GOLD, WTI, US_CPI,"
            " VIX, GOLD",
            "10개까지입니다",
        ),
        ("G" * 201, "200자까지입니다"),
    ],
)
def test_save_settings_bad_macro_codes_is_400(
    app: FastAPI, client: TestClient, text: str, expected: str
) -> None:
    before = _updated(app)
    response = _post(client, {"briefing.macro.KR": text})
    assert response.status_code == 400
    assert f"국장 거시지표 코드: {expected}" in response.text
    assert _updated(app) == before


def test_save_settings_macro_accepts_empty_and_ten_codes(app: FastAPI, client: TestClient) -> None:
    ten = "KR_BASE_RATE,KR_BOND_3Y,US_FED_RATE,US_BOND_10Y,USD_KRW,DXY,GOLD,WTI,US_CPI,VIX"
    assert _post(client, {"briefing.macro.KR": " ", "briefing.macro.US": ten}).status_code == 303
    assert _value(app, "briefing.macro") == {"KR": [], "US": ten.split(",")}
    assert 'name="briefing.macro.KR" value=""' in client.get("/admin/settings").text


def test_save_settings_missing_macro_field_keeps_stored_codes(
    app: FastAPI, client: TestClient
) -> None:
    """요청에 아예 없는 거시지표 칸은 바뀌지 않은 것이다. 빈 값으로 온 칸만 빈 목록으로 저장한다."""
    before = _value(app, "briefing.macro")
    data = {name: value for name, value in DEFAULT_FORM.items() if "macro" not in name}
    response = client.post("/admin/settings", data=data, headers=ORIGIN)
    assert _notice(response) == "바뀐 것이 없습니다"
    assert _value(app, "briefing.macro") == before

    # 한 칸만 빈 값으로 오면 그 시장만 비운다
    response = client.post(
        "/admin/settings", data={**data, "briefing.macro.KR": ""}, headers=ORIGIN
    )
    assert _notice(response).startswith("저장했습니다: 1개 항목")
    assert _value(app, "briefing.macro") == {"KR": [], "US": before["US"]}

    # 다른 칸이 틀려 되돌아온 화면에도 없던 칸은 저장된 값으로 채운다
    response = client.post(
        "/admin/settings", data={**data, "leading.top_n": "많이"}, headers=ORIGIN
    )
    assert response.status_code == 400
    assert f'name="briefing.macro.US" value="{", ".join(before["US"])}"' in response.text


def test_save_settings_invalid_keeps_entered_values(app: FastAPI, client: TestClient) -> None:
    before = _updated(app)
    response = _post(client, {"leading.top_n": "4", "leading.min_members": "많이"})
    assert response.status_code == 400
    assert "테마 최소 구성 종목 수: 1~50의 정수입니다" in response.text
    assert 'name="leading.top_n" value="4"' in response.text
    assert 'name="leading.min_members" value="많이"' in response.text
    assert _updated(app) == before


def test_save_settings_checkbox_off_and_on(app: FastAPI, client: TestClient) -> None:
    data = {name: value for name, value in DEFAULT_FORM.items() if name != "alert.table_emoji"}
    response = client.post("/admin/settings", data=data, headers=ORIGIN)
    assert _notice(response).startswith("저장했습니다: 1개 항목")
    assert _value(app, "alert.table_emoji") is False
    assert 'name="alert.table_emoji" value="1" style' in client.get("/admin/settings").text
    assert _notice(_post(client, {})).startswith("저장했습니다: 1개 항목")
    assert _value(app, "alert.table_emoji") is True


def test_save_settings_missing_field_is_400(app: FastAPI, client: TestClient) -> None:
    data = {name: value for name, value in DEFAULT_FORM.items() if name != "leading.top_n"}
    response = client.post("/admin/settings", data=data, headers=ORIGIN)
    assert response.status_code == 400 and "신규 진입 순위: 1~20의 정수입니다" in response.text


def test_save_settings_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    before = _updated(app)
    data = {**DEFAULT_FORM, "leading.top_n": "4"}
    assert client.post("/admin/settings", data=data).status_code == 403
    headers = {"Origin": "http://evil.example"}
    assert client.post("/admin/settings", data=data, headers=headers).status_code == 403
    assert _updated(app) == before


# --- 재계산 ---


def _rejudge(client: TestClient, market: str, start: str) -> object:
    data = {"market": market, "start": start}
    return client.post("/admin/settings/rejudge", data=data, headers=ORIGIN)


@pytest.fixture
def requested(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """`run_now`를 실행하지 않고 받은 (작업 이름, 인자)를 적어 둔다."""
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app.state.scheduler, "run_now", lambda job, **options: calls.append((job, options))
    )
    return calls


def test_rejudge_passes_start_date(
    client: TestClient, requested: list[tuple[str, dict[str, object]]]
) -> None:
    response = _rejudge(client, "US", " 2026-10-01 ")
    assert _notice(response) == (
        "다시 계산을 요청했습니다: 미장 26/10/01부터 · 결과는 수집 상태에서 봅니다"
    )
    assert requested == [("rejudge_us", {"start": dt.date(2026, 10, 1)})]
    assert _rejudge(client, "KR", "2026-12-31").status_code == 303  # 오늘은 받는다
    assert requested[-1] == ("rejudge_kr", {"start": dt.date(2026, 12, 31)})


def test_rejudge_without_start_runs_from_the_beginning(
    client: TestClient, requested: list[tuple[str, dict[str, object]]]
) -> None:
    assert _notice(_rejudge(client, "KR", "")).startswith("다시 계산을 요청했습니다: 국장 처음부터")
    assert requested == [("rejudge_kr", {"start": None})]


@pytest.mark.parametrize(
    ("market", "start", "expected"),
    [
        ("US", "2026-13-01", "시작일: 없는 날짜입니다: 2026-13-01"),
        ("US", "26/10/01", "시작일: 2027-01-27처럼 적어야 합니다"),
        ("US", "<script>", "시작일: 2027-01-27처럼 적어야 합니다: &lt;script&gt;"),
        ("US", "2027-01-01", "시작일: 오늘보다 뒤의 날짜입니다: 27/01/01"),
        ("JP", "2026-10-01", "시장: 시장을 고르세요"),
        ("", "", "시장: 시장을 고르세요"),
    ],
)
def test_rejudge_invalid_request_is_400(
    client: TestClient,
    requested: list[tuple[str, dict[str, object]]],
    market: str,
    start: str,
    expected: str,
) -> None:
    response = _rejudge(client, market, start)
    assert response.status_code == 400 and expected in response.text
    assert requested == []


@pytest.mark.parametrize("job", ["collect_us", "rejudge_us"])
def test_rejudge_while_market_job_runs_is_400(
    app: FastAPI, client: TestClient, requested: list[tuple[str, dict[str, object]]], job: str
) -> None:
    with _running(app, job):
        response = _rejudge(client, "US", "2026-10-01")
        assert response.status_code == 400 and BUSY in response.text
        assert 'value="2026-10-01"' in response.text  # 넣은 값이 남아 있다
        assert requested == []
        assert _rejudge(client, "KR", "").status_code == 303  # 다른 시장은 받는다
        # 기준 저장은 수집 중에도 받는다
        assert _post(client, {"leading.top_n": "4"}).status_code == 303
    assert requested == [("rejudge_kr", {"start": None})]


def test_rejudge_while_same_market_request_is_pending_is_400(
    app: FastAPI, client: TestClient, requested: list[tuple[str, dict[str, object]]]
) -> None:
    """받아 두고 아직 시작하지 않은 재계산이 있으면, 시작일이 다른 요청과 합쳐지지 않게 막는다."""
    app.state.scheduler._requests["rejudge_us"] = {"start": dt.date(2026, 10, 1)}
    response = _rejudge(client, "US", "2026-11-01")
    assert response.status_code == 400 and BUSY in response.text
    assert _rejudge(client, "KR", "").status_code == 303  # 다른 시장은 받는다
    assert requested == [("rejudge_kr", {"start": None})]
    assert app.state.scheduler._requests == {"rejudge_us": {"start": dt.date(2026, 10, 1)}}


def test_rejudge_without_origin_is_403(
    client: TestClient, requested: list[tuple[str, dict[str, object]]]
) -> None:
    data = {"market": "US", "start": ""}
    assert client.post("/admin/settings/rejudge", data=data).status_code == 403
    assert requested == []


def _last_run(app: FastAPI) -> models.CollectRun:
    with app.state.session_factory() as session:
        return session.scalars(
            select(models.CollectRun).order_by(models.CollectRun.id.desc()).limit(1)
        ).one()


def test_rejudge_without_bars_is_recorded_with_skip_note(app: FastAPI, client: TestClient) -> None:
    assert _rejudge(client, "KR", "").status_code == 303
    run = _last_run(app)
    assert (run.job, run.status, run.row_count) == ("rejudge_kr", RunStatus.SUCCESS, 0)
    assert "판정 안 함: KR (지수 일봉 없음)" in run.error_message
    page = client.get("/admin/collect").text
    assert "국장 주도 섹터 재계산" in page and "판정 안 함: KR" in page


def test_rejudge_kr_keeps_theme_leading_stocks_of_earlier_days(
    app: FastAPI, client: TestClient
) -> None:
    """국장 재계산은 테마의 지난 주도주를 남긴다(테마의 종목별 값은 마지막 수집 값뿐이다)."""
    days = [START + dt.timedelta(days=offset) for offset in range(4)]
    with app.state.session_factory() as session:
        settings.put(session, "leading.periods", [1, 2])
        index_id = session.scalar(select(models.Symbol.id).where(models.Symbol.code == "KOSPI"))
        for day in days:
            session.add(
                models.PriceDaily(
                    symbol_id=index_id, date=day, open=100, high=100, low=100, close=100, volume=1
                )
            )
        group = models.SectorGroup(market=Market.KR, kind="theme", name="조선")
        symbol = models.Symbol(
            market=Market.KR, code="000010", name="예시조선", kind="stock", currency="KRW"
        )
        session.add_all([group, symbol])
        session.flush()
        # 종목별 값은 마지막 수집(days[3])의 것이다
        session.add(
            models.SectorMember(
                group_id=group.id, symbol_id=symbol.id, return_pct=30.0, trade_value=500
            )
        )
        for day in days[2:]:
            session.add(
                models.SectorDaily(group_id=group.id, date=day, change_pct=1.0, member_count=5)
            )
            for period in (1, 2):
                session.add(
                    models.SectorReturn(group_id=group.id, date=day, days=period, return_pct=5.0)
                )
        # 앞 날짜의 주도주는 그날 수집한 값으로 골라 둔 것이다
        session.add(
            models.LeadingStockDaily(
                market=Market.KR,
                date=days[2],
                group_id=group.id,
                symbol_id=symbol.id,
                rank=1,
                return_pct=12.0,
                trade_value=100,
            )
        )
        session.commit()

    assert _rejudge(client, "KR", "").status_code == 303

    run = _last_run(app)
    assert (run.job, run.status, run.row_count) == ("rejudge_kr", RunStatus.SUCCESS, 2)
    with app.state.session_factory() as session:
        stocks = session.execute(
            select(
                models.LeadingStockDaily.date,
                models.LeadingStockDaily.return_pct,
                models.LeadingStockDaily.trade_value,
            ).order_by(models.LeadingStockDaily.date)
        ).all()
    # 앞 날짜의 행은 그대로이고, 마지막 수집 날짜만 지금 값으로 다시 고른다
    assert [tuple(row) for row in stocks] == [(days[2], 12.0, 100), (days[3], 30.0, 500)]


def _leading_rows(app: FastAPI) -> list[tuple[object, ...]]:
    """미장 판정 결과. `(날짜, 그룹 이름, 순위, 상태, 연속 일수)`이고 날짜·이름순이다."""
    with app.state.session_factory() as session:
        rows = session.execute(
            select(
                models.LeadingSectorDaily.date,
                models.SectorGroup.name,
                models.LeadingSectorDaily.rank,
                models.LeadingSectorDaily.status,
                models.LeadingSectorDaily.streak_days,
            )
            .join(models.SectorGroup, models.SectorGroup.id == models.LeadingSectorDaily.group_id)
            .where(models.LeadingSectorDaily.market == Market.US)
            .order_by(models.LeadingSectorDaily.date, models.SectorGroup.name)
        )
        return [tuple(row) for row in rows]


def test_rejudge_from_start_date_keeps_earlier_days_and_is_recorded(
    app: FastAPI, client: TestClient
) -> None:
    """시작일 앞의 판정은 그대로 두고, 시작일부터는 바뀐 기준으로 다시 쓴다."""
    days = [START + dt.timedelta(days=offset) for offset in range(6)]
    with app.state.session_factory() as session:
        settings.put(session, "leading.periods", [1, 2])
        names = {"기술": 5.0, "금융": 3.0}  # 그룹의 기간 수익률. 지수(0%)보다 높다
        session.execute(
            update(models.SectorGroup)
            .where(models.SectorGroup.name.notin_(list(names)))
            .values(is_active=False)
        )
        index_id = session.scalar(select(models.Symbol.id).where(models.Symbol.code == "SPX"))
        for day in days:
            session.add(
                models.PriceDaily(
                    symbol_id=index_id, date=day, open=100, high=100, low=100, close=100, volume=1
                )
            )
        groups = session.execute(
            select(models.SectorGroup.id, models.SectorGroup.name).where(
                models.SectorGroup.name.in_(list(names))
            )
        ).all()
        for group_id, name in groups:
            for day in days[2:]:
                session.add(models.SectorDaily(group_id=group_id, date=day, change_pct=1.0))
                for period in (1, 2):
                    session.add(
                        models.SectorReturn(
                            group_id=group_id, date=day, days=period, return_pct=names[name]
                        )
                    )
        session.commit()
    context = JobContext(config=app.state.config, session_factory=app.state.session_factory)
    leading.judge(context, Market.US)
    before = _leading_rows(app)
    assert [row[1:] for row in before[:2]] == [("금융", 2, "new", 1), ("기술", 1, "new", 1)]
    assert len(before) == 8  # 나흘, 두 그룹

    # 주도 섹터를 하나만 뽑게 바꾼다. 저장만으로는 지난 판정이 바뀌지 않는다
    data = {"leading.top_n": "1", "leading.keep_rank": "1"}
    assert _post(client, data).status_code == 303
    assert _leading_rows(app) == before

    response = _rejudge(client, "US", days[4].isoformat())
    assert "미장 26/12/25부터" in _notice(response)
    after = _leading_rows(app)
    assert after[:4] == before[:4]  # 시작일 앞의 이틀
    assert [row[1:] for row in after[4:]] == [
        ("금융", None, "exit", 2),
        ("기술", 1, "keep", 3),
        ("기술", 1, "keep", 4),
    ]
    run = _last_run(app)
    assert (run.job, run.status, run.row_count) == ("rejudge_us", RunStatus.SUCCESS, 3)
    assert run.error_message is None

    # 처음부터 다시 계산하면 앞의 날짜도 바뀐 기준을 따른다
    assert _rejudge(client, "US", "").status_code == 303
    assert [row[1:] for row in _leading_rows(app)] == [
        ("기술", 1, "new", 1),
        ("기술", 1, "keep", 2),
        ("기술", 1, "keep", 3),
        ("기술", 1, "keep", 4),
    ]
