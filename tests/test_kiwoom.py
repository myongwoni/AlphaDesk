import copy
import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk import routing
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.adapters.kiwoom import KiwoomAdapter
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    DailyBar,
    FormatChangedError,
    InvestorFlow,
    Market,
    NotSupportedError,
    SymbolKind,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "kiwoom"
APP_KEY = "APPKEY-FOR-TEST"
SECRET_KEY = "SECRETKEY-FOR-TEST"
NOW = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)  # 한국시간 12-26 12:00
EXPIRES_DT = "20261227120000"  # 한국시간. UTC로는 12-27 03:00
# 표본은 12-11부터 12-24까지 10거래일이다(최신순)
START = dt.date(2026, 12, 11)
END = dt.date(2026, 12, 26)
MILLION = 1_000_000

Respond = Callable[[httpx.Request, int], httpx.Response]


def _sample(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _response(
    sample: dict[str, Any], *, status: int | None = None, next_key: str | None = None
) -> httpx.Response:
    """표본을 응답으로 바꾼다. `next_key`를 주면 연속 조회가 남은 응답이 된다."""
    headers = {"cont-yn": "Y", "next-key": next_key} if next_key else {"cont-yn": "N"}
    return httpx.Response(
        status or sample["http_status"], headers=headers, json=sample["response_body"]
    )


def _always(sample: dict[str, Any], **options: Any) -> Respond:
    return lambda _request, _count: _response(sample, **options)


def _error(code: int, text: str = "오류") -> dict[str, Any]:
    """표본이 없는 오류 응답. 코드 자리만 어댑터 명세 6.1절을 따르고 설명은 지어낸 것이다."""
    return {
        "http_status": 200,
        "response_body": {"return_code": 2, "return_msg": f"[{code}:{text}]"},
    }


class FakeKiwoom:
    """가짜 키움 서버. 토큰 요청에는 새 토큰을, 조회 요청에는 `respond`의 응답을 준다."""

    def __init__(self, respond: Respond, token_body: dict[str, Any] | None = None) -> None:
        self.respond = respond
        self.token_body = token_body
        self.token_requests: list[httpx.Request] = []
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            self.token_requests.append(request)
            body = self.token_body or {
                "expires_dt": EXPIRES_DT,
                "token_type": "bearer",
                "token": f"TOKEN-{len(self.token_requests)}",
                "return_code": 0,
                "return_msg": "정상적으로 처리되었습니다",
            }
            return httpx.Response(200, json=body)
        self.requests.append(request)
        return self.respond(request, len(self.requests))

    def adapter(self, app_key: str | None = APP_KEY) -> KiwoomAdapter:
        config = Config(
            _env_file=None,
            db_path="unused.db",
            kiwoom_app_key=app_key,
            kiwoom_secret_key=SECRET_KEY,
        )
        return KiwoomAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
        )

    def bodies(self) -> list[dict[str, str]]:
        return [json.loads(request.content) for request in self.requests]


@dataclass(frozen=True)
class Target:
    """계약 테스트를 적용할 대상 하나."""

    sample: str
    rows_key: str
    item_type: type
    fetch: Callable[[KiwoomAdapter, dt.date, dt.date], list[Any]]
    required: str  # 빼면 `FormatChangedError`가 나야 하는 항목
    empty: dict[str, Any]  # 결과가 없을 때의 응답


def _bars(market: Market, kind: SymbolKind, code: str) -> Callable[..., list[Any]]:
    return lambda adapter, start, end: adapter.daily_bars(market, kind, code, start, end)


TARGETS = {
    "kr_stock": Target(
        "ka10081_005930",
        "stk_dt_pole_chart_qry",
        DailyBar,
        _bars(Market.KR, SymbolKind.STOCK, "005930"),
        "cur_prc",
        _sample("error_unknown_stock"),  # 값이 빈 행 하나
    ),
    "kr_index": Target(
        "ka20006_001",
        "inds_dt_pole_qry",
        DailyBar,
        _bars(Market.KR, SymbolKind.INDEX, "001"),
        "high_pric",
        {"http_status": 200, "response_body": {"inds_dt_pole_qry": [], "return_code": 0}},
    ),
    "us_stock": Target(
        "usa06012_AAPL",
        "result_list",
        DailyBar,
        _bars(Market.US, SymbolKind.STOCK, "ND:AAPL"),
        "acc_trde_qty",
        _error(1903, "종목 없음"),
    ),
    "flows": Target(
        "ka10059_005930",
        "stk_invsr_orgn",
        InvestorFlow,
        lambda adapter, start, end: adapter.investor_flows("005930", start, end),
        "frgnr_invsr",
        {"http_status": 200, "response_body": {"stk_invsr_orgn": [], "return_code": 0}},
    ),
}


@pytest.fixture(params=list(TARGETS))
def target(request: pytest.FixtureRequest) -> Target:
    return TARGETS[request.param]


def _call(server: FakeKiwoom, target: Target, start: dt.date = START) -> contract.Call:
    adapter = server.adapter()
    return lambda: target.fetch(adapter, start, END)


def _paged(
    sample: dict[str, Any], rows_key: str, size: int, last_has_more: bool = False
) -> Respond:
    """표본의 행을 `size`개씩 나눠 준다. `next-key`는 다음 쪽의 첫 행 번호다."""
    rows = sample["response_body"][rows_key]

    def respond(request: httpx.Request, _count: int) -> httpx.Response:
        begin = int(request.headers.get("next-key", "0"))
        page = copy.deepcopy(sample)
        page["response_body"][rows_key] = rows[begin : begin + size]
        has_more = begin + size < len(rows) or last_has_more
        return _response(page, next_key=str(begin + size) if has_more else None)

    return respond


# --- 계약 테스트: 일봉 세 종류와 수급 ---


def test_contract_normal(target: Target) -> None:
    server = FakeKiwoom(_always(_sample(target.sample)))
    contract.check_normal(_call(server, target), target.item_type, 10)
    assert len(server.requests) == 1 and len(server.token_requests) == 1
    assert server.requests[0].headers["authorization"] == "Bearer TOKEN-1"
    assert server.requests[0].headers["api-id"] == _sample(target.sample)["api_id"]
    assert server.requests[0].url.path == _sample(target.sample)["path"]


def test_contract_missing_field(target: Target) -> None:
    sample = _sample(target.sample)
    del sample["response_body"][target.rows_key][3][target.required]
    error = contract.check_missing_field(_call(FakeKiwoom(_always(sample)), target))
    assert target.required in error.cause and error.adapter == "kiwoom"


def test_contract_temporary(target: Target) -> None:
    server = FakeKiwoom(_always(_sample("error_rate_limit")))  # HTTP 429
    error = contract.check_temporary(_call(server, target), lambda: len(server.requests))
    # 호출 간격(0.5초)을 맞추느라 쉰 것은 빼고 재시도 사이에 쉰 시간만 본다
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)
    assert "1700" in (error.raw_response or "")


def test_contract_auth(target: Target) -> None:
    server = FakeKiwoom(_always(_sample("error_invalid_token")))
    error = contract.check_auth(_call(server, target))
    assert "8005" in error.cause
    # 토큰을 한 번 다시 받아 재시도한 뒤에 포기한다
    assert len(server.token_requests) == 2 and len(server.requests) == 2


def test_contract_empty(target: Target) -> None:
    contract.check_empty(_call(FakeKiwoom(_always(target.empty)), target))


def test_contract_paged(target: Target) -> None:
    server = FakeKiwoom(_paged(_sample(target.sample), target.rows_key, 4))
    contract.check_paged(
        _call(server, target, dt.date(2026, 1, 1)),
        target.item_type,
        10,
        lambda: len(server.requests),
    )
    headers = [(r.headers.get("cont-yn"), r.headers.get("next-key")) for r in server.requests]
    assert headers == [(None, None), ("Y", "4"), ("Y", "8")]
    assert len(server.token_requests) == 1


# --- 변환 ---


def test_daily_bars_kr_stock_converts_units() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_005930")))
    bars = TARGETS["kr_stock"].fetch(server.adapter(), START, END)
    assert bars[-1] == DailyBar(
        date=dt.date(2026, 12, 24),
        open=184100.0,
        high=185000.0,
        low=181600.0,
        close=183900.0,
        volume=12222643,
        trade_value=2242978 * MILLION,  # 백만원 → 원
    )
    assert bars[0].date == START
    assert server.bodies() == [{"stk_cd": "005930", "base_dt": "20261226", "upd_stkpc_tp": "1"}]


def test_daily_bars_kr_etf_uses_stock_api() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_069500")))
    bars = server.adapter().daily_bars(Market.KR, SymbolKind.ETF, "069500", START, END)
    assert bars[-1].close == 81495.0 and bars[-1].trade_value == 1572554 * MILLION
    assert server.requests[0].headers["api-id"] == "ka10081"


def test_daily_bars_removes_price_sign() -> None:
    sample = _sample("ka10081_005930")
    sample["response_body"]["stk_dt_pole_chart_qry"][0] |= {
        "cur_prc": "-183900",
        "open_pric": "+184100",
    }
    bars = TARGETS["kr_stock"].fetch(FakeKiwoom(_always(sample)).adapter(), START, END)
    assert (bars[-1].open, bars[-1].close) == (184100.0, 183900.0)


def test_daily_bars_kr_index_divides_by_100() -> None:
    server = FakeKiwoom(_always(_sample("ka20006_001")))
    bars = TARGETS["kr_index"].fetch(server.adapter(), START, END)
    assert bars[-1] == DailyBar(
        date=dt.date(2026, 12, 24),
        open=5293.32,
        high=5297.6,
        low=5230.48,
        close=5246.43,
        volume=166544 * 1000,  # 천주 → 주
        trade_value=10979438 * MILLION,
    )
    assert server.bodies() == [{"inds_cd": "001", "base_dt": "20261226"}]


def test_daily_bars_us_stock_splits_exchange_code() -> None:
    server = FakeKiwoom(_always(_sample("usa06012_SPY")))
    bars = server.adapter().daily_bars(Market.US, SymbolKind.ETF, "NY:SPY", START, END)
    assert bars[-1] == DailyBar(
        date=dt.date(2026, 12, 24),
        open=736.62,
        high=740.47,
        low=736.27,
        close=739.8415,
        volume=27997541,
        trade_value=None,
    )
    assert server.bodies() == [
        {
            "stex_tp": "NY",
            "stk_cd": "SPY",
            "strt_dt": "20261226",
            "upd_stkpc_tp": "1",
            "exrt_appl_tp": "0",
        }
    ]


@pytest.mark.parametrize(
    ("kind", "code"),
    [(SymbolKind.INDEX, "^GSPC"), (SymbolKind.STOCK, "AAPL"), (SymbolKind.STOCK, "XX:AAPL")],
)
def test_daily_bars_us_index_or_bad_code_is_not_supported(kind: SymbolKind, code: str) -> None:
    server = FakeKiwoom(_always(_sample("usa06012_AAPL")))
    with pytest.raises(NotSupportedError):
        server.adapter().daily_bars(Market.US, kind, code, START, END)
    assert server.requests == [] and server.token_requests == []


def test_investor_flows_converts_million_won() -> None:
    server = FakeKiwoom(_always(_sample("ka10059_005930")))
    flows = server.adapter().investor_flows("005930", START, END)
    assert flows[-1] == InvestorFlow(
        date=dt.date(2026, 12, 24),
        foreign_net=-89878 * MILLION,
        institution_net=551511 * MILLION,
        individual_net=-463111 * MILLION,
    )
    assert server.bodies() == [
        {"dt": "20261226", "stk_cd": "005930", "amt_qty_tp": "1", "trde_tp": "0", "unit_tp": "1000"}
    ]


def test_daily_bars_non_numeric_value_raises_format_changed() -> None:
    sample = _sample("ka10081_005930")
    sample["response_body"]["stk_dt_pole_chart_qry"][0]["trde_qty"] = "많음"
    with pytest.raises(FormatChangedError, match="trde_qty") as info:
        TARGETS["kr_stock"].fetch(FakeKiwoom(_always(sample)).adapter(), START, END)
    assert "20261224" in (info.value.raw_response or "")


@pytest.mark.parametrize(
    ("name", "field"),
    [("kr_stock", "trde_qty"), ("kr_index", "trde_qty"), ("us_stock", "acc_trde_qty")],
)
def test_daily_bars_negative_volume_raises_format_changed(name: str, field: str) -> None:
    target = TARGETS[name]
    sample = _sample(target.sample)
    sample["response_body"][target.rows_key][0][field] = "-100"
    with pytest.raises(FormatChangedError, match=field):
        target.fetch(FakeKiwoom(_always(sample)).adapter(), START, END)


def test_daily_bars_empty_object_row_raises_format_changed(target: Target) -> None:
    # 값이 빈 행(없는 종목)과 달리 키가 하나도 없는 행은 형식이 바뀐 것이다
    sample = _sample(target.sample)
    sample["response_body"][target.rows_key] = [{}]
    error = contract.check_missing_field(_call(FakeKiwoom(_always(sample)), target))
    assert error.raw_response == "{}"


def test_daily_bars_missing_row_list_raises_format_changed() -> None:
    sample = {"http_status": 200, "response_body": {"return_code": 0, "return_msg": "정상"}}
    with pytest.raises(FormatChangedError, match="stk_dt_pole_chart_qry"):
        TARGETS["kr_stock"].fetch(FakeKiwoom(_always(sample)).adapter(), START, END)


# --- 연속 조회와 범위 ---


def test_daily_bars_stops_at_start_and_drops_rows_out_of_range() -> None:
    # 마지막 쪽에도 `cont-yn`이 `Y`로 온다
    server = FakeKiwoom(_paged(_sample("ka10081_005930"), "stk_dt_pole_chart_qry", 4, True))
    bars = TARGETS["kr_stock"].fetch(server.adapter(), dt.date(2026, 12, 16), dt.date(2026, 12, 22))
    assert [bar.date.day for bar in bars] == [16, 17, 18, 21, 22]
    assert len(server.requests) == 2  # 시작일보다 앞선 행(12-15)이 나온 쪽에서 멈춘다


def test_daily_bars_stops_when_page_makes_no_progress() -> None:
    # 상장일이 시작일보다 늦은 종목: 같은 쪽이 `cont-yn` `Y`로 되풀이되어도 끝난다
    sample = _sample("ka10081_005930")
    server = FakeKiwoom(_always(sample, next_key="SAME"))
    bars = TARGETS["kr_stock"].fetch(server.adapter(), dt.date(2021, 12, 27), END)
    assert len(bars) == 10 and len(server.requests) == 2


def test_daily_bars_start_after_end_returns_empty_without_call() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_005930")))
    assert TARGETS["kr_stock"].fetch(server.adapter(), END, START) == []
    assert server.requests == []


# --- 오류 판정 ---


@pytest.mark.parametrize(
    "sample",
    [
        {"http_status": 500, "response_body": {}},
        _error(1700, "허용된 요청 개수를 초과하였습니다"),  # HTTP 200으로 온 한도 초과
    ],
)
def test_server_error_and_rate_limit_body_retry_then_temporary(sample: dict[str, Any]) -> None:
    server = FakeKiwoom(_always(sample))
    with pytest.raises(TemporaryError):
        TARGETS["kr_stock"].fetch(server.adapter(), START, END)
    assert len(server.requests) == 1 + len(RETRY_DELAYS)


@pytest.mark.parametrize("code", [1901, 1902, 1903])
def test_no_data_codes_return_empty(code: int) -> None:
    server = FakeKiwoom(_always(_error(code)))
    assert TARGETS["us_stock"].fetch(server.adapter(), START, END) == []
    assert len(server.requests) == 1


def test_unknown_error_code_raises_format_changed_without_secrets() -> None:
    server = FakeKiwoom(_always(_error(9999, f"알 수 없음 TOKEN-1 {APP_KEY}")))
    with pytest.raises(FormatChangedError) as info:
        TARGETS["flows"].fetch(server.adapter(), START, END)
    text = f"{info.value} {info.value.raw_response}"
    assert "9999" in text and MASK in text
    assert "TOKEN-1" not in text and APP_KEY not in text


def test_other_auth_code_raises_auth_error_without_reissue() -> None:
    server = FakeKiwoom(_always(_error(8001, "App Key와 Secret Key 검증에 실패했습니다")))
    with pytest.raises(AuthError):
        TARGETS["kr_index"].fetch(server.adapter(), START, END)
    assert len(server.token_requests) == 1 and len(server.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_http_auth_status_without_json_keeps_masked_body(status: int) -> None:
    body = f"<html>거부 {APP_KEY} TOKEN-1</html>"
    server = FakeKiwoom(lambda _request, _count: httpx.Response(status, text=body))
    with pytest.raises(AuthError, match=f"HTTP {status}") as info:
        TARGETS["kr_stock"].fetch(server.adapter(), START, END)
    raw = info.value.raw_response or ""
    assert "거부" in raw and MASK in raw
    assert APP_KEY not in raw and "TOKEN-1" not in raw


# --- 토큰 ---


def test_token_is_reused_until_five_minutes_before_expiry() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_005930")))
    adapter = server.adapter()
    fetch = TARGETS["kr_stock"].fetch
    fetch(adapter, START, END)
    server.now = dt.datetime(2026, 12, 27, 2, 54, tzinfo=dt.UTC)  # 만료 6분 전
    fetch(adapter, START, END)
    assert len(server.token_requests) == 1
    server.now = dt.datetime(2026, 12, 27, 2, 55, tzinfo=dt.UTC)  # 만료 5분 전
    fetch(adapter, START, END)
    assert len(server.token_requests) == 2
    assert server.requests[-1].headers["authorization"] == "Bearer TOKEN-2"
    assert json.loads(server.token_requests[0].content) == {
        "grant_type": "client_credentials",
        "appkey": APP_KEY,
        "secretkey": SECRET_KEY,
    }
    assert server.token_requests[0].headers["api-id"] == "au10001"


def test_token_is_reissued_once_on_8005() -> None:
    def respond(_request: httpx.Request, count: int) -> httpx.Response:
        return _response(_sample("error_invalid_token" if count == 1 else "ka10081_005930"))

    server = FakeKiwoom(respond)
    assert len(TARGETS["kr_stock"].fetch(server.adapter(), START, END)) == 10
    tokens = [request.headers["authorization"] for request in server.requests]
    assert tokens == ["Bearer TOKEN-1", "Bearer TOKEN-2"]


def test_token_failure_raises_auth_error() -> None:
    body = {"return_code": 3, "return_msg": "인증에 실패했습니다[8001:키 검증 실패]"}
    server = FakeKiwoom(_always(_sample("ka10081_005930")), token_body=body)
    with pytest.raises(AuthError) as info:
        TARGETS["kr_stock"].fetch(server.adapter(), START, END)
    assert info.value.operation == "token" and server.requests == []


def test_token_response_without_expiry_raises_format_changed() -> None:
    body = {"token": "TOKEN-X", "token_type": "bearer", "return_code": 0, "return_msg": "정상"}
    server = FakeKiwoom(_always(_sample("ka10081_005930")), token_body=body)
    with pytest.raises(FormatChangedError) as info:
        TARGETS["kr_stock"].fetch(server.adapter(), START, END)
    assert "TOKEN-X" not in f"{info.value} {info.value.raw_response}"


def test_missing_key_is_unavailable_and_raises_auth_error() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_005930")))
    adapter = server.adapter(app_key=None)
    assert not adapter.available()
    with pytest.raises(AuthError):
        TARGETS["kr_stock"].fetch(adapter, START, END)
    assert server.token_requests == [] and server.requests == []


# --- 공통 기능과 등록 ---


def test_check_calls_recent_daily_bar_once() -> None:
    server = FakeKiwoom(_always(_sample("ka10081_005930"), next_key="MORE"))
    adapter = server.adapter()
    assert adapter.name == "kiwoom" and adapter.available()
    server.now = dt.datetime(2026, 12, 26, 16, 0, tzinfo=dt.UTC)  # 한국시간으로는 12-27
    adapter.check()
    assert server.bodies() == [{"stk_cd": "005930", "base_dt": "20261227", "upd_stkpc_tp": "1"}]
    assert len(server.token_requests) == 1


def test_check_empty_bars_raises_format_changed() -> None:
    server = FakeKiwoom(_always(_sample("error_unknown_stock")))
    with pytest.raises(FormatChangedError):
        server.adapter().check()


def test_kiwoom_is_registered(config: Config) -> None:
    routing.register_adapters(config)
    assert isinstance(routing.get("kiwoom"), KiwoomAdapter)
