"""관리 화면의 알림: 채널 상태, 시험 발송, 발송 기록."""

import datetime as dt
import re
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from alpha_desk import alerts, web
from alpha_desk.config import Config
from alpha_desk.domain import AlertKind, ErrorKind
from alpha_desk.models import AlertLog
from alpha_desk.web.app import create_app

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
NOW = dt.datetime(2026, 12, 24, 9, 4, tzinfo=dt.UTC)  # 한국시간 18:04
# 꾸며 낸 값이다. 화면 어디에도 나오면 안 된다
TOKEN = "123456:TEST-bot-token"
CHAT_ID = "-1001234567890"
WEBHOOK = "https://discord.com/api/webhooks/1234567890/TEST-webhook-token"
SECRETS = (TOKEN, CHAT_ID, WEBHOOK, "TEST-webhook-token", "1234567890")


@pytest.fixture(autouse=True)
def trial_calls(monkeypatch: pytest.MonkeyPatch) -> list[dt.datetime]:
    """시험 발송을 가짜로 바꿔 실제 발송을 막는다. 부른 시각을 모으고, 기본 결과는 채널 없음이다."""
    calls: list[dt.datetime] = []

    def fake(session: Session, now: dt.datetime) -> list[alerts.TrialResult]:
        calls.append(now)
        return []

    monkeypatch.setattr(alerts, "send_trial", fake)
    return calls


def _set_results(monkeypatch: pytest.MonkeyPatch, results: list[alerts.TrialResult]) -> None:
    monkeypatch.setattr(alerts, "send_trial", lambda session, now: results)


@contextmanager
def _client(config: Config, **channels: str | None) -> Iterator[TestClient]:
    """알림 채널의 환경변수를 정한 앱. 주지 않은 값은 없는 것으로 둔다."""
    values = {"telegram_bot_token": None, "telegram_chat_id": None, "discord_webhook_url": None}
    app = create_app(config.model_copy(update={**values, **channels}), run_scheduler=False)
    app.dependency_overrides[web.current_time] = lambda: NOW
    with TestClient(app, follow_redirects=False) as client:
        yield client


def _notice(response: httpx.Response) -> str:
    """303으로 돌아가는 주소에 담긴 알림 문구."""
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert location.path == "/admin/alerts"
    return parse_qs(location.query)["notice"][0]


def _rows(page: str, section_id: str) -> list[str]:
    """그 구역 표의 줄마다 글자(태그를 떼고 공백을 줄인 것)."""
    section = page.split(f'id="{section_id}"')[1].split("</section>")[0]
    if "<tbody>" not in section:
        return []
    body = section.split("<tbody>")[1].split("</tbody>")[0]
    rows = re.findall(r"<tr.*?</tr>", body, re.DOTALL)
    return [" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows]


def _add_log(app: FastAPI, kind: str, title: str, channel: str, sent_at: dt.datetime) -> None:
    with app.state.session_factory() as session:
        session.add(
            AlertLog(kind=kind, dedup_key=title, channel=channel, title=title, sent_at=sent_at)
        )
        session.commit()


# --- 화면과 탭 ---


def test_alerts_tab_is_on_every_admin_page(client: TestClient) -> None:
    page = client.get("/admin/alerts")
    assert page.status_code == 200
    assert '<a href="/admin/alerts" class="active">알림</a>' in page.text
    for path in ("/admin/watchlist", "/admin/events", "/admin/collect"):
        assert '<a href="/admin/alerts">알림</a>' in client.get(path).text, path


# --- 채널 상태 ---


def test_channels_all_set_hide_values(config: Config) -> None:
    channels = {
        "telegram_bot_token": TOKEN,
        "telegram_chat_id": CHAT_ID,
        "discord_webhook_url": WEBHOOK,
    }
    with _client(config, **channels) as client:
        page = client.get("/admin/alerts").text
    assert _rows(page, "alert-channels") == [
        "텔레그램 (telegram) 설정됨 TELEGRAM_BOT_TOKEN 있음 · TELEGRAM_CHAT_ID 있음",
        "디스코드 (discord) 설정됨 DISCORD_WEBHOOK_URL 있음",
    ]
    assert '<button class="btn primary" type="submit">시험 발송</button>' in page
    # 값은 이름과 있음·없음으로만 보인다
    for secret in SECRETS:
        assert secret not in page


def test_channels_partly_set_name_missing_variable(config: Config) -> None:
    with _client(config, telegram_bot_token=TOKEN) as client:
        page = client.get("/admin/alerts").text
    assert _rows(page, "alert-channels") == [
        "텔레그램 (telegram) 미설정: TELEGRAM_CHAT_ID 없음 "
        "TELEGRAM_BOT_TOKEN 있음 · TELEGRAM_CHAT_ID 없음",
        "디스코드 (discord) 미설정: DISCORD_WEBHOOK_URL 없음 DISCORD_WEBHOOK_URL 없음",
    ]
    assert TOKEN not in page
    with _client(config, telegram_chat_id=CHAT_ID) as client:
        other = client.get("/admin/alerts").text
    assert "미설정: TELEGRAM_BOT_TOKEN 없음" in " ".join(_rows(other, "alert-channels"))
    assert CHAT_ID not in other


def test_channels_none_set_disable_trial_button(config: Config) -> None:
    with _client(config) as client:
        page = client.get("/admin/alerts").text
    assert _rows(page, "alert-channels") == [
        "텔레그램 (telegram) 미설정: TELEGRAM_BOT_TOKEN 없음, TELEGRAM_CHAT_ID 없음 "
        "TELEGRAM_BOT_TOKEN 없음 · TELEGRAM_CHAT_ID 없음",
        "디스코드 (discord) 미설정: DISCORD_WEBHOOK_URL 없음 DISCORD_WEBHOOK_URL 없음",
    ]
    assert '<button class="btn primary" type="submit" disabled>시험 발송</button>' in page
    assert "설정된 채널이 없습니다" in page


def test_discord_url_of_wrong_shape_is_unset(config: Config) -> None:
    wrong = "https://example.com/hook/SECRET-in-wrong-url"
    with _client(config, discord_webhook_url=wrong) as client:
        page = client.get("/admin/alerts").text
    assert _rows(page, "alert-channels")[1] == (
        "디스코드 (discord) 미설정: DISCORD_WEBHOOK_URL이 웹훅 주소 모양이 아님 "
        "DISCORD_WEBHOOK_URL 있음"
    )
    assert wrong not in page and "SECRET-in-wrong-url" not in page
    assert '<button class="btn primary" type="submit" disabled>' in page


# --- 시험 발송 ---


def test_trial_success_and_failure_in_one_line(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = [
        alerts.TrialResult("telegram"),
        alerts.TrialResult("discord", ErrorKind.AUTH, "응답 코드 401"),
    ]
    _set_results(monkeypatch, results)
    with _client(config, telegram_bot_token=TOKEN, telegram_chat_id=CHAT_ID) as client:
        response = client.post("/admin/alerts/trial", headers=ORIGIN)
        notice = _notice(response)
        assert notice == "시험 발송: telegram 성공 · discord 실패(auth: 응답 코드 401)"
        page = client.get(response.headers["location"]).text
    assert f'<span class="asof">{notice}</span>' in page
    _set_results(monkeypatch, [alerts.TrialResult("telegram")])
    with _client(config) as client:
        assert _notice(client.post("/admin/alerts/trial", headers=ORIGIN)) == (
            "시험 발송: telegram 성공"
        )


def test_trial_uses_current_time_and_leaves_no_log(
    client: TestClient, app: FastAPI, trial_calls: list[dt.datetime]
) -> None:
    app.dependency_overrides[web.current_time] = lambda: NOW
    # 설정된 채널이 없으면 보내지 않고 그렇게 알린다
    response = client.post("/admin/alerts/trial", headers=ORIGIN)
    assert _notice(response) == "설정된 채널이 없어 시험 발송을 보내지 않았습니다"
    assert trial_calls == [NOW]
    page = client.get("/admin/alerts").text
    assert _rows(page, "alert-log") == [] and "발송 기록이 없습니다" in page


def test_trial_cause_is_cut_and_escaped(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    cause = '<script>alert("x")</script>\n' + "가" * 200
    _set_results(monkeypatch, [alerts.TrialResult("discord", ErrorKind.UNEXPECTED, cause)])
    with _client(config) as client:
        response = client.post("/admin/alerts/trial", headers=ORIGIN)
        notice = _notice(response)
        page = client.get(response.headers["location"]).text
    # 원인은 100자에서 자르고 줄바꿈을 없앤다
    shown = ('<script>alert("x")</script> ' + "가" * 200)[:100]
    assert notice == f"시험 발송: discord 실패(unexpected: {shown}…)"
    assert "<script>alert" not in page and "&lt;script&gt;alert" in page
    # 원인이 없는 실패도 한 줄로 알린다
    _set_results(monkeypatch, [alerts.TrialResult("telegram", ErrorKind.TEMPORARY, None)])
    with _client(config) as client:
        assert _notice(client.post("/admin/alerts/trial", headers=ORIGIN)) == (
            "시험 발송: telegram 실패(temporary: 원인 없음)"
        )


def test_trial_without_origin_is_403(client: TestClient, trial_calls: list[dt.datetime]) -> None:
    for headers in ({}, {"Origin": "http://evil.example"}):
        assert client.post("/admin/alerts/trial", headers=headers).status_code == 403
    assert trial_calls == []
    # 값을 바꾸는 요청은 POST만 받는다
    assert client.get("/admin/alerts/trial").status_code == 405


# --- 발송 기록 ---


def test_log_lists_recent_first_with_korean_kinds(app: FastAPI, client: TestClient) -> None:
    _add_log(app, AlertKind.DISCLOSURE, "삼성전자 주요사항보고서", "telegram", NOW)
    _add_log(app, AlertKind.MOVE, "국장 급등락 2종목", "discord", NOW + dt.timedelta(minutes=1))
    _add_log(
        app,
        AlertKind.FORMAT_CHANGED,
        "kiwoom 응답 형식 변경",
        "telegram",
        NOW + dt.timedelta(minutes=2),
    )
    _add_log(app, AlertKind.BRIEFING, "증시 브리핑", "discord", NOW + dt.timedelta(minutes=3))
    _add_log(app, "unknown_kind", "모르는 종류", "telegram", NOW + dt.timedelta(minutes=4))
    assert _rows(client.get("/admin/alerts").text, "alert-log") == [
        "26/12/24 18:08 unknown_kind 모르는 종류 telegram",
        "26/12/24 18:07 브리핑 증시 브리핑 discord",
        "26/12/24 18:06 형식 변경 kiwoom 응답 형식 변경 telegram",
        "26/12/24 18:05 급등락 국장 급등락 2종목 discord",
        "26/12/24 18:04 공시 삼성전자 주요사항보고서 telegram",
    ]


def test_log_shows_50_rows_and_escapes_title(app: FastAPI, client: TestClient) -> None:
    for number in range(51):
        sent_at = NOW + dt.timedelta(minutes=number)
        _add_log(app, AlertKind.DISCLOSURE, f"공시 {number:02d}", "telegram", sent_at)
    _add_log(app, AlertKind.DISCLOSURE, "<b>굵은 제목</b>", "discord", NOW + dt.timedelta(hours=2))
    page = client.get("/admin/alerts").text
    rows = _rows(page, "alert-log")
    assert len(rows) == 50 and "최근 50건" in page
    # 가장 오래된 둘(00, 01)은 빠진다
    assert rows[-1].endswith("공시 02 telegram")
    assert "<b>굵은 제목</b>" not in page and "&lt;b&gt;굵은 제목&lt;/b&gt;" in page
