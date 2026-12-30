"""관리 화면의 이벤트: 등록, 고치기, 끄기와 켜기, 목록."""

import datetime as dt
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from alpha_desk import web
from alpha_desk.models import Event

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
NOW = dt.datetime(2026, 12, 24, 1, 0, tzinfo=dt.UTC)  # 한국시간 12월 24일 10시
TODAY = dt.date(2026, 12, 24)
FOMC = {
    "title": "FOMC 금리 결정",
    "region": "US",
    "category": "policy",
    "importance": "high",
    "note": "한국시간 새벽 4시",
    "related": ["US_FED_RATE", "US_BOND_10Y"],
}


def _fix_time(app: FastAPI, now: dt.datetime = NOW) -> None:
    app.dependency_overrides[web.current_time] = lambda: now


@pytest.fixture(autouse=True)
def fixed_time(app: FastAPI) -> None:
    """모든 테스트의 "오늘"을 고정한다. 목록의 기간과 돌아가는 주소가 오늘에 따라 달라진다."""
    _fix_time(app)


def _register(client: TestClient, dates: str, **changes: object) -> httpx.Response:
    return client.post("/admin/events", data={**FOMC, "dates": dates, **changes}, headers=ORIGIN)


def _notice(response: httpx.Response) -> str:
    """303으로 돌아가는 주소에 담긴 알림 문구."""
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert location.path == "/admin/events"
    return parse_qs(location.query)["notice"][0]


def _period(response: httpx.Response) -> str | None:
    """303으로 돌아가는 주소에 담긴 목록 기간. 기본 기간이면 없다."""
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return query.get("period", [None])[0]


def _events(app: FastAPI) -> list[Event]:
    with app.state.session_factory() as session:
        return list(session.scalars(select(Event).order_by(Event.date, Event.id)))


def _add_event(app: FastAPI, date: dt.date, title: str, **values: object) -> int:
    fields: dict[str, object] = {
        "source": "bls",
        "source_id": f"{title}:{date.isoformat()}",
        "region": "US",
        "category": "data",
        "importance": "normal",
        **values,
    }
    with app.state.session_factory() as session:
        row = Event(date=date, title=title, **fields)
        session.add(row)
        session.commit()
        return row.id


def _list_rows(page: str) -> list[str]:
    """목록 표의 줄마다 글자(태그를 떼고 공백을 줄인 것)."""
    section = page.split('id="event-list"')[1].split("</section>")[0]
    if "<tbody>" not in section:
        return []
    body = section.split("<tbody>")[1].split("</tbody>")[0]
    rows = re.findall(r"<tr.*?</tr>", body, re.DOTALL)
    return [" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows]


# --- 화면 ---


def test_events_page_shows_form_and_menu(client: TestClient) -> None:
    response = client.get("/admin/events")
    assert response.status_code == 200
    page = response.text
    assert '<a href="/admin/events" class="active">이벤트</a>' in page
    assert '<textarea name="dates"' in page and "이 기간에 이벤트가 없습니다" in page
    # 관련 지표는 초기 지표 10종에서 고른다. 실적 분류는 직접 등록하지 못한다
    assert page.count('name="related"') == 10 and 'value="US_CPI"' in page
    assert 'value="policy"' in page and 'value="earnings"' not in page
    # 다른 관리 화면에서도 갈 수 있다
    assert 'href="/admin/events"' in client.get("/admin/watchlist").text
    assert 'href="/admin/events"' in client.get("/admin/collect").text


# --- 등록 ---


def test_register_many_dates_at_once(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    dates = (
        "2027-01-27\n2027-03-17, 2027-04-28\r\n2027-06-16,\n\n2027-07-28\n2027-09-22\n"
        "2027-11-03\n2027-12-15\n"
    )
    # 90일 밖의 날짜가 있어 등록한 것이 다 보이도록 전체 기간으로 돌아간다
    response = _register(client, dates)
    assert _notice(response) == (
        "등록했습니다: FOMC 금리 결정 8건 · 고른 기간 밖의 날짜가 있어 전체 기간으로 보여 줍니다"
    )
    assert _period(response) == "all"
    assert len(_list_rows(client.get(response.headers["location"]).text)) == 8
    rows = _events(app)
    assert [row.date.isoformat() for row in rows] == [
        "2027-01-27",
        "2027-03-17",
        "2027-04-28",
        "2027-06-16",
        "2027-07-28",
        "2027-09-22",
        "2027-11-03",
        "2027-12-15",
    ]
    first = rows[0]
    assert (first.source, first.title, first.region, first.category, first.importance) == (
        "manual",
        "FOMC 금리 결정",
        "US",
        "policy",
        "high",
    )
    assert (first.note, first.related) == ("한국시간 새벽 4시", ["US_FED_RATE", "US_BOND_10Y"])
    assert (first.is_active, first.disabled_by_user) == (True, False)
    # `source_id`는 날짜 없는 무작위 값이며 이벤트마다 다르다
    assert re.fullmatch(r"[0-9a-f]{32}", first.source_id)
    assert len({row.source_id for row in rows}) == 8
    page = client.get("/admin/events").text
    assert _list_rows(page) == [
        "27/01/27 (수) 미국 통화정책 ★ FOMC 금리 결정 한국시간 새벽 4시 "
        "미국 기준금리 · 미국 국채 10년 직접 켜짐 고치기 끄기",
        "27/03/17 (수) 미국 통화정책 ★ FOMC 금리 결정 한국시간 새벽 4시 "
        "미국 기준금리 · 미국 국채 10년 직접 켜짐 고치기 끄기",
    ]  # 오늘부터 90일(3월 24일)까지만 보인다


def test_register_without_optional_fields_stores_null(app: FastAPI, client: TestClient) -> None:
    data = {
        "title": " 성탄절 휴장 ",
        "region": "ETC",
        "category": "market",
        "importance": "normal",
        "dates": "2026-12-25",
    }
    response = client.post("/admin/events", data=data, headers=ORIGIN)
    assert _notice(response) == "등록했습니다: 성탄절 휴장 1건"
    (row,) = _events(app)
    assert (row.title, row.note, row.related, row.region) == ("성탄절 휴장", None, None, "ETC")


def test_register_with_wrong_date_saves_nothing_and_keeps_input(
    app: FastAPI, client: TestClient
) -> None:
    dates = "2027-01-27\n2027-13-01\n27/03/17\n2027-02-30"
    response = _register(client, dates)
    assert response.status_code == 400
    assert _events(app) == []
    page = response.text
    # 어느 것이 왜 틀렸는지 알린다. 꼴은 맞지만 달력에 없는 날짜를 따로 적는다
    assert (
        "날짜: 없는 날짜입니다: 2번째 2027-13-01, 4번째 2027-02-30 · "
        "2027-01-27처럼 적어야 합니다: 3번째 27/03/17"
    ) in page
    # 입력을 그대로 둔다
    assert f">{dates}</textarea>" in page
    assert 'name="title" value="FOMC 금리 결정"' in page
    assert 'name="note" value="한국시간 새벽 4시"' in page
    assert '<option value="policy" selected>' in page and '<option value="high" selected>' in page
    assert '<option value="US" selected>' in page
    assert 'value="US_FED_RATE" checked' in page and 'value="US_BOND_10Y" checked' in page
    assert 'value="GOLD" checked' not in page


def test_register_rejects_wrong_fields(app: FastAPI, client: TestClient) -> None:
    cases = [
        ({"title": "  "}, "이름: 제목은 1~100자입니다"),
        ({"title": "가" * 101}, "이름: 제목은 1~100자입니다"),
        ({"region": "JP"}, "지역: 지역을 고르세요"),
        ({"category": "earnings"}, "분류: 분류를 고르세요"),  # 실적 발표는 수집만 넣는다
        ({"importance": "top"}, "중요도: 중요도를 고르세요"),
        ({"note": "가" * 201}, "메모: 메모는 200자까지입니다"),
        ({"related": ["US_CPI", "NO_SUCH"]}, "관련 지표: 없는 지표 코드입니다: NO_SUCH"),
    ]
    for changes, message in cases:
        response = _register(client, "2027-01-27", **changes)
        assert response.status_code == 400, changes
        assert message in response.text, changes
    empty = _register(client, " \n , ")
    assert empty.status_code == 400 and "날짜: 날짜를 하나 이상 넣으세요" in empty.text
    assert _events(app) == []


def test_register_skips_existing_dates_of_same_title(app: FastAPI, client: TestClient) -> None:
    assert _notice(_register(client, "2027-01-27, 2027-03-17")) == (
        "등록했습니다: FOMC 금리 결정 2건"
    )
    # 이미 있는 날짜 둘과 입력 안에서 겹친 하나를 건너뛰고, 둘을 구분해 알린다
    again = _register(client, "2027-01-27\n2027-03-17\n2027-04-28\n2027-04-28", period="all")
    assert _notice(again) == (
        "등록했습니다: FOMC 금리 결정 1건 · "
        "입력에 중복된 날짜 1건, 이미 있는 날짜 2건은 건너뛰었습니다"
    )
    assert [row.date.isoformat() for row in _events(app)] == [
        "2027-01-27",
        "2027-03-17",
        "2027-04-28",
    ]
    nothing = _register(client, "2027-01-27")
    assert _notice(nothing) == (
        "등록한 것이 없습니다: FOMC 금리 결정 · 이미 있는 날짜 1건은 건너뛰었습니다"
    )
    repeated = _register(client, "2027-02-01, 2027-02-01", title="금통위")
    assert _notice(repeated) == (
        "등록했습니다: 금통위 1건 · 입력에 중복된 날짜 1건은 건너뛰었습니다"
    )
    # 제목이 다르면 같은 날짜에도 넣는다
    assert _notice(_register(client, "2027-01-27", title="금통위")) == "등록했습니다: 금통위 1건"
    assert len(_events(app)) == 5


def test_register_over_a_turned_off_manual_event_says_so(app: FastAPI, client: TestClient) -> None:
    _notice(_register(client, "2027-01-27"))
    event_id = _events(app)[0].id
    client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)
    # 꺼 둔 것과 겹쳐 등록되지 않았다는 것을 알 수 있어야 한다
    assert _notice(_register(client, "2027-01-27, 2027-02-03")) == (
        "등록했습니다: FOMC 금리 결정 1건 · 이미 있는 날짜 1건은 건너뛰었습니다 · "
        "꺼져 있는 이벤트와 겹칩니다"
    )
    assert [(row.date.day, row.is_active) for row in _events(app)] == [(27, False), (3, True)]


def test_register_turns_off_overlapping_auto_event_at_once(
    app: FastAPI, client: TestClient
) -> None:
    day = dt.date(2027, 1, 13)
    same = _add_event(app, day, "미국 소비자물가")
    other_title = _add_event(app, day, "미국 고용 보고서")
    other_day = _add_event(app, dt.date(2027, 2, 10), "미국 소비자물가")
    by_user = _add_event(
        app, day, "미국 소비자물가", source="fred", is_active=False, disabled_by_user=True
    )
    response = _register(client, "2027-01-13", title="미국 소비자물가")
    assert _notice(response) == (
        "등록했습니다: 미국 소비자물가 1건 · 같은 날짜의 자동 이벤트 1건을 껐습니다"
    )
    states = {row.id: (row.is_active, row.disabled_by_user) for row in _events(app)}
    # 수집이 끈 것과 같은 상태다(직접 등록을 끄면 수집이 다시 켠다)
    assert states[same] == (False, False)
    assert states[other_title] == states[other_day] == (True, False)
    assert states[by_user] == (False, True)
    manual = [row for row in _events(app) if row.source == "manual"]
    assert [(row.date, row.is_active) for row in manual] == [(day, True)]


def test_register_escapes_title_in_list_and_form(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    title = '<script>alert("x")</script>'
    _notice(_register(client, "2026-12-25", title=title, note="<b>메모</b>"))
    page = client.get("/admin/events").text
    assert title not in page and "<b>메모</b>" not in page
    assert "&lt;script&gt;" in page and "&lt;b&gt;메모&lt;/b&gt;" in page
    failed = _register(client, "틀림", title=title)
    assert failed.status_code == 400 and title not in failed.text


# --- 고치기 ---


def test_edit_form_shows_current_values(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _notice(_register(client, "2027-01-27"))
    manual_id = _events(app)[0].id
    page = client.get(f"/admin/events?edit={manual_id}").text
    form = page.split('id="edit-event"')[1].split("</section>")[0]
    assert f'action="/admin/events/{manual_id}"' in form
    assert 'name="date" value="2027-01-27"' in form
    assert 'name="title" value="FOMC 금리 결정"' in form
    assert '<option value="high" selected>' in form and 'value="US_FED_RATE" checked' in form
    # 자동 이벤트에는 날짜 칸이 없다
    auto_id = _add_event(app, dt.date(2027, 1, 13), "미국 소비자물가", related=["US_CPI"])
    auto = client.get(f"/admin/events?edit={auto_id}").text
    auto_form = auto.split('id="edit-event"')[1].split("</section>")[0]
    assert 'name="date"' not in auto_form and "27/01/13 (수)" in auto_form
    assert "날짜가 달라졌으면 끄고 직접 등록합니다" in auto_form
    # 실적 발표일은 수집이 날짜를 고치므로 끄고 직접 등록하라고 안내하지 않는다
    earnings_id = _add_event(
        app, dt.date(2027, 1, 28), "Apple Inc. 실적 발표", source="finnhub", category="earnings"
    )
    earnings = client.get(f"/admin/events?edit={earnings_id}").text
    earnings_form = earnings.split('id="edit-event"')[1].split("</section>")[0]
    assert "실적 발표일이 달라지면 수집이 날짜를 고칩니다" in earnings_form
    assert "끄고 직접 등록합니다" not in earnings_form
    assert client.get("/admin/events?edit=9999").status_code == 404


def test_edit_manual_event_changes_fields_and_date(app: FastAPI, client: TestClient) -> None:
    _notice(_register(client, "2027-01-27"))
    event_id, source_id = _events(app)[0].id, _events(app)[0].source_id
    data = {
        "title": "FOMC",
        "importance": "normal",
        "note": "",
        "related": ["GOLD"],
        "date": "2027-01-28",
    }
    response = client.post(f"/admin/events/{event_id}", data=data, headers=ORIGIN)
    assert _notice(response) == "고쳤습니다: FOMC (27/01/28)"
    (row,) = _events(app)
    assert (row.title, row.importance, row.note, row.related) == ("FOMC", "normal", None, ["GOLD"])
    assert row.date == dt.date(2027, 1, 28)
    # 지역, 분류, 출처, `source_id`는 그대로다
    assert (row.region, row.category, row.source, row.source_id) == (
        "US",
        "policy",
        "manual",
        source_id,
    )


def test_edit_auto_event_keeps_date(app: FastAPI, client: TestClient) -> None:
    event_id = _add_event(app, dt.date(2027, 1, 13), "미국 소비자물가", related=["US_CPI"])
    data = {"title": "미국 CPI", "importance": "high", "note": "한국시간 22:30"}
    response = client.post(f"/admin/events/{event_id}", data=data, headers=ORIGIN)
    assert _notice(response) == "고쳤습니다: 미국 CPI (27/01/13)"
    (row,) = _events(app)
    assert (row.title, row.importance, row.note, row.related) == (
        "미국 CPI",
        "high",
        "한국시간 22:30",
        None,  # 체크를 모두 풀면 관련 지표가 없다
    )
    assert row.date == dt.date(2027, 1, 13)
    # 다른 날짜를 보내면 막는다
    moved = client.post(
        f"/admin/events/{event_id}", data={**data, "date": "2027-01-14"}, headers=ORIGIN
    )
    assert moved.status_code == 400
    assert "자동으로 받은 이벤트의 날짜는 고칠 수 없습니다" in moved.text
    assert _events(app)[0].date == dt.date(2027, 1, 13)


def test_edit_with_wrong_input_saves_nothing_and_keeps_input(
    app: FastAPI, client: TestClient
) -> None:
    _notice(_register(client, "2027-01-27, 2027-03-17"))
    first, second = _events(app)
    data = {"title": "", "importance": "high", "note": "새 메모", "date": "2027-1-28"}
    response = client.post(f"/admin/events/{first.id}", data=data, headers=ORIGIN)
    assert response.status_code == 400
    form = response.text.split('id="edit-event"')[1].split("</section>")[0]
    assert "이름: 제목은 1~100자입니다" in form and "날짜: 2027-01-27처럼" in form
    assert 'name="date" value="2027-1-28"' in form and 'name="note" value="새 메모"' in form
    # 같은 제목·같은 날짜의 다른 직접 등록과 겹치게 고칠 수 없다
    clash = {"title": first.title, "importance": "high", "date": second.date.isoformat()}
    response = client.post(f"/admin/events/{first.id}", data=clash, headers=ORIGIN)
    assert response.status_code == 400
    assert "같은 제목·같은 날짜의 직접 등록 이벤트가 이미 있습니다" in response.text
    unchanged = _events(app)[0]
    assert (unchanged.title, unchanged.date, unchanged.note) == (
        "FOMC 금리 결정",
        dt.date(2027, 1, 27),
        "한국시간 새벽 4시",
    )
    # 제목과 날짜를 그대로 두고 다른 칸만 고치는 것은 겹침이 아니다
    same = {"title": first.title, "importance": "normal", "date": "2027-01-27"}
    assert "고쳤습니다" in _notice(
        client.post(f"/admin/events/{first.id}", data=same, headers=ORIGIN)
    )
    missing = client.post("/admin/events/9999", data=same, headers=ORIGIN)
    assert missing.status_code == 404


# --- 끄기와 켜기 ---


def test_toggle_marks_and_clears_disabled_by_user(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    event_id = _add_event(app, dt.date(2026, 12, 30), "미국 GDP")
    off = client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)
    assert _notice(off) == "껐습니다: 미국 GDP (26/12/30)"
    row = _events(app)[0]
    assert (row.is_active, row.disabled_by_user) == (False, True)
    # 꺼진 것도 목록에 흐리게 보인다
    page = client.get("/admin/events").text
    assert f'<tr class="flat" data-event="{event_id}">' in page
    assert _list_rows(page) == ["26/12/30 (수) 미국 지표 발표 미국 GDP - - bls 꺼짐 고치기 켜기"]
    on = client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)
    assert _notice(on) == "켰습니다: 미국 GDP (26/12/30)"
    row = _events(app)[0]
    assert (row.is_active, row.disabled_by_user) == (True, False)
    assert client.post("/admin/events/9999/toggle", headers=ORIGIN).status_code == 404


def test_toggle_on_event_disabled_by_collector(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    event_id = _add_event(app, dt.date(2026, 12, 30), "연기된 발표", is_active=False)
    assert "꺼짐 (수집)" in client.get("/admin/events").text
    client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)
    row = _events(app)[0]
    assert (row.is_active, row.disabled_by_user) == (True, False)


def test_event_posts_keep_chosen_period(app: FastAPI, client: TestClient) -> None:
    event_id = _add_event(app, dt.date(2026, 12, 30), "미국 GDP")
    for period in ("past", "year", "all"):
        toggle = client.post(
            f"/admin/events/{event_id}/toggle", data={"period": period}, headers=ORIGIN
        )
        assert _period(toggle) == period
    assert _period(_register(client, "2027-01-27", period="past")) == "past"
    manual_id = _events(app)[-1].id
    data = {"title": "FOMC", "importance": "high", "date": "2027-01-28", "period": "year"}
    assert _period(client.post(f"/admin/events/{manual_id}", data=data, headers=ORIGIN)) == "year"
    # 기본 기간과 모르는 값은 주소에 싣지 않는다
    assert _period(client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)) is None
    unknown = client.post(
        f"/admin/events/{event_id}/toggle", data={"period": "nope"}, headers=ORIGIN
    )
    assert _period(unknown) is None
    # 틀린 입력으로 다시 그린 화면도 기간을 잇는다
    failed = _register(client, "틀림", period="year")
    assert failed.status_code == 400
    assert '<option value="year" selected>' in failed.text
    assert 'name="period" value="year"' in failed.text


def test_event_posts_outside_the_chosen_period_switch_to_all(
    app: FastAPI, client: TestClient
) -> None:
    # 90일 밖(2027-03-25 이후)에 등록하면 기본 목록에는 보이지 않는다. 전체 기간으로 돌아간다
    response = _register(client, "2027-06-16")
    assert _notice(response).endswith("고른 기간 밖의 날짜가 있어 전체 기간으로 보여 줍니다")
    assert _period(response) == "all"
    assert "27/06/16" in client.get(response.headers["location"]).text
    assert "27/06/16" not in client.get("/admin/events").text
    # 1년 안이면 "앞으로 1년"은 그대로다
    assert _period(_register(client, "2027-07-28", period="year")) == "year"
    assert _period(_register(client, "2028-01-26", period="year")) == "all"
    # 고치기로 날짜를 범위 밖으로 옮겼을 때와 범위 밖의 것을 끌 때도 같다
    event_id = _events(app)[0].id
    data = {"title": "FOMC", "importance": "high", "date": "2026-12-01"}
    moved = client.post(f"/admin/events/{event_id}", data=data, headers=ORIGIN)
    assert _period(moved) == "all" and "전체 기간으로" in _notice(moved)
    toggled = client.post(f"/admin/events/{event_id}/toggle", headers=ORIGIN)
    assert _period(toggled) == "all" and _notice(toggled).startswith("껐습니다: FOMC (26/12/01)")
    # 지난 것 포함(30일 전부터)에서는 범위 안이다
    again = client.post(f"/admin/events/{event_id}/toggle", data={"period": "past"}, headers=ORIGIN)
    assert _period(again) == "past" and _notice(again) == "켰습니다: FOMC (26/12/01)"


def test_event_posts_without_origin_are_403(app: FastAPI, client: TestClient) -> None:
    event_id = _add_event(app, dt.date(2026, 12, 30), "미국 GDP")
    data = {**FOMC, "dates": "2027-01-27"}
    other = {"Origin": "http://evil.example"}
    for headers in ({}, other):
        assert client.post("/admin/events", data=data, headers=headers).status_code == 403
        edit = client.post(f"/admin/events/{event_id}", data=data, headers=headers)
        assert edit.status_code == 403
        toggle = client.post(f"/admin/events/{event_id}/toggle", headers=headers)
        assert toggle.status_code == 403
    (row,) = _events(app)
    assert (row.title, row.is_active, row.disabled_by_user) == ("미국 GDP", True, False)


# --- 목록 ---


def test_event_list_period_filter_and_sources(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_event(app, TODAY - dt.timedelta(days=31), "너무 지난 것")
    _add_event(app, TODAY - dt.timedelta(days=30), "지난 첫 날", source="bea")
    _add_event(app, TODAY - dt.timedelta(days=1), "어제", source="fred")
    _add_event(app, TODAY, "오늘", source="rule", region="KR", category="market")
    _add_event(app, TODAY, "실적", source="finnhub", category="earnings", importance="high")
    _add_event(app, TODAY + dt.timedelta(days=90), "마지막 날", source="manual", region="ETC")
    _add_event(app, TODAY + dt.timedelta(days=91), "너무 먼 것")
    page = client.get("/admin/events").text
    assert _list_rows(page) == [
        "26/12/24 (목) 한국 시장 일정 오늘 - - 규칙 켜짐 고치기 끄기",
        "26/12/24 (목) 미국 실적 ★ 실적 - - finnhub 켜짐 고치기 끄기",
        "27/03/24 (수) 기타 지표 발표 마지막 날 - - 직접 켜짐 고치기 끄기",
    ]
    assert "3건" in page and "앞으로 90일" in page
    # 기간은 GET 폼으로 고른다. 기본 기간이면 숨은 칸을 두지 않는다
    form = page.split('id="event-period"')[1].split("</form>")[0]
    assert 'method="get"' in page.split('id="event-period"')[0].rsplit("<form", 1)[1]
    assert re.findall(r'<option value="(\w+)"( selected)?>', form) == [
        ("upcoming", " selected"),
        ("year", ""),
        ("past", ""),
        ("all", ""),
    ]
    assert 'name="period" value=' not in page
    with_past = client.get("/admin/events?period=past").text
    titles = [row.split(" 지표 발표 ")[-1].split(" - ")[0] for row in _list_rows(with_past)[:2]]
    assert titles == ["지난 첫 날", "어제"]
    assert len(_list_rows(with_past)) == 5 and "너무 지난 것" not in with_past
    assert "bea" in _list_rows(with_past)[0] and "fred" in _list_rows(with_past)[1]
    # 고치기 주소와 끄기 폼이 고른 기간을 이어 간다
    assert "&amp;period=past" in with_past and 'name="period" value="past"' in with_past
    assert '<option value="past" selected>' in with_past


def test_event_list_year_and_all_periods(app: FastAPI, client: TestClient) -> None:
    _add_event(app, dt.date(2020, 1, 2), "아주 옛날")
    _add_event(app, TODAY - dt.timedelta(days=1), "어제")
    _add_event(app, TODAY, "오늘")
    _add_event(app, TODAY + dt.timedelta(days=91), "석 달 뒤")
    _add_event(app, TODAY + dt.timedelta(days=365), "한 해 뒤")
    _add_event(app, TODAY + dt.timedelta(days=366), "한 해 넘어")

    def titles(period: str) -> list[str]:
        rows = _list_rows(client.get(f"/admin/events?period={period}").text)
        return [row.split(" 지표 발표 ")[-1].split(" - ")[0] for row in rows]

    assert titles("upcoming") == titles("nope") == ["오늘"]  # 모르는 값은 기본 기간이다
    assert titles("year") == ["오늘", "석 달 뒤", "한 해 뒤"]
    assert titles("all") == ["아주 옛날", "어제", "오늘", "석 달 뒤", "한 해 뒤", "한 해 넘어"]
    # 고치기 화면을 닫아도 기간이 남는다
    event_id = _events(app)[0].id
    edit = client.get(f"/admin/events?edit={event_id}&period=all").text
    assert 'href="/admin/events?period=all">닫기</a>' in edit


def test_event_list_today_is_korean_date(app: FastAPI, client: TestClient) -> None:
    # UTC로는 12월 23일이지만 한국은 24일 0시 30분이다
    _fix_time(app, dt.datetime(2026, 12, 23, 15, 30, tzinfo=dt.UTC))
    _add_event(app, dt.date(2026, 12, 23), "한국 어제")
    _add_event(app, TODAY, "한국 오늘")
    page = client.get("/admin/events").text
    assert "한국 오늘" in page and "한국 어제" not in page
