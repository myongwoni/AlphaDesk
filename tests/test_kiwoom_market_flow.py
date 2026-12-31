"""키움 어댑터의 시장 수급(`ka10051`) 계약 테스트. 가짜 서버는 `test_kiwoom`의 것을 쓴다."""

import datetime as dt

import pytest

from alpha_desk.adapters.http import MASK
from alpha_desk.domain import AuthError, FormatChangedError, InvestorFlow, NotSupportedError
from tests import adapter_contract as contract
from tests.test_kiwoom import APP_KEY, FakeKiwoom, _always, _error, _sample

DAY = dt.date(2026, 12, 30)
HUNDRED_MILLION = 100_000_000
ROWS = "inds_netprps"


def _flow(foreign: int, institution: int, individual: int) -> InvestorFlow:
    """억 원으로 적은 기대값."""
    return InvestorFlow(
        date=DAY,
        foreign_net=foreign * HUNDRED_MILLION,
        institution_net=institution * HUNDRED_MILLION,
        individual_net=individual * HUNDRED_MILLION,
    )


@pytest.mark.parametrize(
    ("index_code", "sample", "market_type", "expected"),
    [
        ("001", "ka10051_001", "0", _flow(-4837, -11242, 16021)),
        ("101", "ka10051_101", "1", _flow(840, 2318, -2581)),
    ],
)
def test_market_flow_reads_the_market_total_row_in_won(
    index_code: str, sample: str, market_type: str, expected: InvestorFlow
) -> None:
    server = FakeKiwoom(_always(_sample(sample)))

    assert server.adapter().market_flow(index_code, DAY) == expected  # 날짜는 요청한 날짜다

    (request,) = server.requests  # 연속 조회 없이 한 번이다
    assert request.headers["api-id"] == "ka10051" and request.url.path == "/api/dostk/sect"
    assert request.headers["authorization"] == "Bearer TOKEN-1"
    # 금액(0), 통합(3)
    assert server.bodies() == [
        {"mrkt_tp": market_type, "amt_qty_tp": "0", "base_dt": "20261230", "stex_tp": "3"}
    ]


def test_market_flow_accepts_the_krx_only_total_code() -> None:
    # KRX만 조회한 응답은 종합 행의 코드가 `001_AL`이 아니라 `001`이다
    server = FakeKiwoom(_always(_sample("ka10051_001_krx")))
    assert server.adapter().market_flow("001", DAY) == _flow(-2446, -9283, 11490)


def test_market_flow_signed_zero_is_zero() -> None:
    sample = _sample("ka10051_001")
    sample["response_body"][ROWS][0] |= {"frgnr_netprps": "-0", "orgn_netprps": "+0"}
    server = FakeKiwoom(_always(sample))
    assert server.adapter().market_flow("001", DAY) == _flow(0, 0, 16021)


@pytest.mark.parametrize(
    ("index_code", "sample", "first"),
    [
        ("001", "ka10051_001", 1),  # 종합 행이 빠져 업종 행(`002_AL`)이 첫 행이 됐다
        ("001", "ka10051_101", 0),  # 다른 시장의 종합 행
    ],
)
def test_market_flow_first_row_not_market_total_raises_format_changed(
    index_code: str, sample: str, first: int
) -> None:
    body = _sample(sample)
    body["response_body"][ROWS] = body["response_body"][ROWS][first:]
    error = contract.check_missing_field(
        lambda: [FakeKiwoom(_always(body)).adapter().market_flow(index_code, DAY)]
    )
    assert "inds_cd" in error.cause and "inds_cd" in (error.raw_response or "")


def test_market_flow_missing_field_raises_format_changed() -> None:
    sample = _sample("ka10051_001")
    del sample["response_body"][ROWS][0]["orgn_netprps"]
    error = contract.check_missing_field(
        lambda: [FakeKiwoom(_always(sample)).adapter().market_flow("001", DAY)]
    )
    assert "orgn_netprps" in error.cause and error.adapter == "kiwoom"


def test_market_flow_empty_list_raises_format_changed() -> None:
    # 하루치 값 하나를 돌려주는 조회라 빈 결과로 넘길 수 없다
    sample = {"http_status": 200, "response_body": {ROWS: [], "return_code": 0}}
    server = FakeKiwoom(_always(sample))
    with pytest.raises(FormatChangedError, match="비어"):
        server.adapter().market_flow("001", DAY)


def test_market_flow_unknown_index_is_not_supported_without_call() -> None:
    server = FakeKiwoom(_always(_sample("ka10051_001")))
    with pytest.raises(NotSupportedError):
        server.adapter().market_flow("201", DAY)
    assert server.requests == [] and server.token_requests == []


def test_market_flow_rate_limit_retries_then_temporary() -> None:
    server = FakeKiwoom(_always(_sample("error_rate_limit")))  # HTTP 429, `return_code: 5`
    error = contract.check_temporary(
        lambda: [server.adapter().market_flow("001", DAY)], lambda: len(server.requests)
    )
    assert "HTTP 429" in error.cause  # 수집기가 한도 초과를 이 문구로 가린다


def test_market_flow_auth_error() -> None:
    server = FakeKiwoom(_always(_sample("error_invalid_token")))
    adapter = server.adapter()
    with pytest.raises(AuthError, match="8005"):
        adapter.market_flow("001", DAY)
    # 토큰을 한 번 다시 받아 재시도한 뒤에 포기한다
    assert len(server.token_requests) == 2 and len(server.requests) == 2


def test_market_flow_error_text_has_no_token_or_key() -> None:
    server = FakeKiwoom(_always(_error(9999, f"알 수 없음 TOKEN-1 {APP_KEY}")))
    with pytest.raises(FormatChangedError) as info:
        server.adapter().market_flow("001", DAY)
    text = f"{info.value} {info.value.raw_response}"
    assert "9999" in text and MASK in text
    assert "TOKEN-1" not in text and APP_KEY not in text
