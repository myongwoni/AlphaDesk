"""키움 어댑터의 섹터(인포스탁 테마) 계약 테스트. 가짜 서버는 `test_kiwoom`의 것을 쓴다."""

import copy
import logging
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.adapters.kiwoom import MAX_THEME_PAGES
from alpha_desk.domain import (
    AuthError,
    FormatChangedError,
    NotSupportedError,
    SectorGroupKind,
    SectorGroupRef,
    SectorMember,
    SectorSnapshot,
)
from tests import adapter_contract as contract
from tests.test_kiwoom import APP_KEY, MILLION, FakeKiwoom, Respond, _always, _error, _sample

OLED_PAGES = ("ka06550_009_p1", "ka06550_009_p2", "ka06550_009_p3", "ka06550_009_p4")
OLED_CODES = ["371950", "0015G0", "051910", "049120", "014680", "083930", "110990", "171090"]


def _reply(sample: dict[str, Any]) -> httpx.Response:
    """표본의 응답 헤더(`cont-yn`, `next-key`)를 그대로 실어 보낸다."""
    return httpx.Response(
        sample["http_status"], headers=sample["response_headers"], json=sample["response_body"]
    )


def _oled(request: httpx.Request, _count: int) -> httpx.Response:
    """OLED 테마 네 쪽. 요청의 `next-key`에 맞는 쪽을 준다."""
    pages = {sample["request_next_key"]: sample for sample in map(_sample, OLED_PAGES)}
    return _reply(pages[request.headers.get("next-key")])


def _with(name: str, **changes: Any) -> Respond:
    """표본의 최상위 값을 바꾼 응답."""
    sample = _sample(name)
    sample["response_body"] |= changes
    return _always(sample)


def _with_row(name: str, index: int, **changes: Any) -> Respond:
    """표본의 행 하나를 바꾼 응답. 값이 `None`인 항목은 뺀다."""
    sample = _sample(name)
    row = sample["response_body"]["result_list"][index]
    row |= changes
    for field in [field for field, value in changes.items() if value is None]:
        del row[field]
    return _always(sample)


# --- 목록 ---


def test_sector_groups_reads_theme_list() -> None:
    server = FakeKiwoom(lambda _request, _count: _reply(_sample("ka10106_list")))
    groups = server.adapter().sector_groups(SectorGroupKind.THEME)
    assert len(groups) == 5 and all(type(group) is SectorGroupRef for group in groups)
    assert groups[1] == SectorGroupRef(code="030", name="조선")
    request = server.requests[0]
    assert len(server.requests) == 1 and server.bodies() == [{}]
    assert (request.headers["api-id"], request.url.path) == ("ka10106", "/api/dostk/thme")
    assert request.headers["authorization"] == "Bearer TOKEN-1"


def test_sector_groups_follows_next_key_without_duplicates() -> None:
    sample = _sample("ka10106_list")
    rows = sample["response_body"]["list"]

    def respond(request: httpx.Request, _count: int) -> httpx.Response:
        begin = int(request.headers.get("next-key", "0"))
        page = copy.deepcopy(sample)
        page["response_body"]["list"] = rows[begin : begin + 3]  # 둘째 쪽은 한 행이 겹친다
        more = begin + 3 < len(rows)
        page["response_headers"] = {
            "cont-yn": "Y" if more else "N",
            "next-key": "2" if more else "",
        }
        return _reply(page)

    server = FakeKiwoom(respond)
    groups = server.adapter().sector_groups(SectorGroupKind.THEME)
    assert [group.code for group in groups] == ["009", "030", "155", "279", "619"]
    assert [request.headers.get("next-key") for request in server.requests] == [None, "2"]


def test_sector_groups_stops_at_page_limit_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    # 마지막 쪽이 계속 `cont-yn` `Y`로 와도 끝나고, 목록이 잘렸을 수 있음을 로그로 알린다
    sample = _sample("ka10106_list")
    sample["response_headers"] = {"cont-yn": "Y", "next-key": "2"}
    server = FakeKiwoom(lambda _request, _count: _reply(sample))
    with caplog.at_level(logging.WARNING, logger="alpha_desk.adapters.kiwoom"):
        groups = server.adapter().sector_groups(SectorGroupKind.THEME)
    assert len(groups) == 5 and len(server.requests) == MAX_THEME_PAGES
    assert f"테마 목록이 {MAX_THEME_PAGES}쪽을 넘어 멈춤" in caplog.text


@pytest.mark.parametrize(
    "kind", [SectorGroupKind.INDUSTRY, SectorGroupKind.ETF, SectorGroupKind.CUSTOM]
)
def test_sector_groups_other_kind_is_not_supported(kind: SectorGroupKind) -> None:
    server = FakeKiwoom(_always(_sample("ka10106_list")))
    with pytest.raises(NotSupportedError):
        server.adapter().sector_groups(kind)
    assert server.requests == [] and server.token_requests == []


def test_sector_groups_missing_name_raises_format_changed() -> None:
    sample = _sample("ka10106_list")
    del sample["response_body"]["list"][2]["name"]
    error = contract.check_missing_field(
        lambda: FakeKiwoom(_always(sample)).adapter().sector_groups(SectorGroupKind.THEME)
    )
    assert "name" in error.cause and error.operation == "sector_groups"


# --- 테마 조회 ---


def test_sector_snapshot_single_page() -> None:
    server = FakeKiwoom(lambda _request, _count: _reply(_sample("ka06550_030")))
    snapshot = server.adapter().sector_snapshot("030", 20)
    assert snapshot == SectorSnapshot(
        code="030",
        change_pct=0.08,
        return_pct=5.74,
        members=(
            SectorMember(
                code="042660",
                name="한화오션",
                change_pct=0.76,
                return_pct=8.83,
                trade_value=24817 * MILLION,  # 백만원 → 원
            ),
            SectorMember(
                code="010140",
                name="삼성중공업",
                change_pct=0.25,
                return_pct=-2.81,
                trade_value=25363 * MILLION,
            ),
            SectorMember(
                code="329180",
                name="HD현대중공업",
                change_pct=-0.35,  # `cur_prc`와 달리 부호를 살린다
                return_pct=8.05,
                trade_value=45840 * MILLION,
            ),
        ),
    )
    assert server.bodies() == [{"date_tp": "20", "thema_grp_cd": "030", "stex_tp": "1"}]
    request = server.requests[0]
    assert (request.headers["api-id"], request.url.path) == ("ka06550", "/api/dostk/thme")
    assert "cont-yn" not in request.headers and len(server.token_requests) == 1


def test_sector_snapshot_follows_next_key_until_last_page() -> None:
    server = FakeKiwoom(_oled)
    snapshot = server.adapter().sector_snapshot("009", 20)
    assert snapshot is not None
    assert (snapshot.change_pct, snapshot.return_pct) == (2.04, 5.17)
    assert [member.code for member in snapshot.members] == OLED_CODES  # 받은 순서, 중복 없음
    headers = [(r.headers.get("cont-yn"), r.headers.get("next-key")) for r in server.requests]
    assert headers == [
        (None, None),
        ("Y", "0090020000020"),
        ("Y", "0090020000040"),
        ("Y", "0090020000060"),
    ]
    assert len(set(map(str, server.bodies()))) == 1 and len(server.token_requests) == 1


def test_sector_snapshot_reads_signs_and_alphanumeric_code() -> None:
    snapshot = FakeKiwoom(_oled).adapter().sector_snapshot("009", 20)
    assert snapshot is not None
    members = {member.code: member for member in snapshot.members}
    assert members["0015G0"] == SectorMember(
        code="0015G0",
        name="그린광학",
        change_pct=3.31,
        return_pct=51.82,
        trade_value=2432 * MILLION,
    )
    assert members["083930"].change_pct == 0.0  # 보합은 부호 없이 `0.00`으로 온다
    assert (members["171090"].change_pct, members["171090"].return_pct) == (-3.44, -9.99)
    assert (members["014680"].change_pct, members["014680"].return_pct) == (1.08, -7.25)


def test_sector_snapshot_without_members_calls_first_page_only() -> None:
    server = FakeKiwoom(_oled)
    snapshot = server.adapter().sector_snapshot("009", 60, members=False)
    assert snapshot == SectorSnapshot(code="009", change_pct=2.04, return_pct=5.17)
    assert len(server.requests) == 1
    assert server.bodies() == [{"date_tp": "60", "thema_grp_cd": "009", "stex_tp": "1"}]


def test_sector_snapshot_sixty_days_reads_negative_values() -> None:
    server = FakeKiwoom(lambda _request, _count: _reply(_sample("ka06550_155_d60")))
    snapshot = server.adapter().sector_snapshot("155", 60, members=False)
    assert snapshot == SectorSnapshot(code="155", change_pct=-1.92, return_pct=-40.32)


def test_sector_snapshot_keeps_first_of_duplicate_codes() -> None:
    sample = _sample("ka06550_030")
    rows = sample["response_body"]["result_list"]
    rows.append(rows[0] | {"stk_nm": "두 번째", "flu_rt": "-9.99"})
    snapshot = FakeKiwoom(_always(sample)).adapter().sector_snapshot("030", 20)
    assert snapshot is not None
    assert [member.code for member in snapshot.members] == ["042660", "010140", "329180"]
    assert snapshot.members[0].name == "한화오션"


def test_sector_snapshot_empty_trade_value_is_none() -> None:
    server = FakeKiwoom(_with_row("ka06550_030", 0, trde_prica=""))
    snapshot = server.adapter().sector_snapshot("030", 20)
    assert snapshot is not None and snapshot.members[0].trade_value is None


def test_sector_snapshot_stops_at_page_limit() -> None:
    # 마지막 쪽이 계속 `cont-yn` `Y`로 와도 끝난다
    sample = _sample("ka06550_009_p1")
    server = FakeKiwoom(lambda _request, _count: _reply(sample))
    snapshot = server.adapter().sector_snapshot("009", 20)
    assert snapshot is not None and len(snapshot.members) == 2
    assert len(server.requests) == MAX_THEME_PAGES


# --- 빈 테마와 형식 변경 ---


@pytest.mark.parametrize("members", [True, False])
def test_sector_snapshot_blank_theme_returns_none(members: bool) -> None:
    server = FakeKiwoom(lambda _request, _count: _reply(_sample("ka06550_279")))
    assert server.adapter().sector_snapshot("279", 20, members=members) is None
    assert len(server.requests) == 1


def test_sector_snapshot_no_data_code_returns_none() -> None:
    server = FakeKiwoom(_always(_error(1901, "조회 결과 없음")))
    assert server.adapter().sector_snapshot("999", 20) is None


@pytest.mark.parametrize("members", [True, False])
def test_sector_snapshot_blank_top_values_with_rows_raises_format_changed(members: bool) -> None:
    server = FakeKiwoom(_with("ka06550_030", flu_rt="", dt_prft_rt=""))
    with pytest.raises(FormatChangedError, match="flu_rt") as info:
        server.adapter().sector_snapshot("030", 20, members=members)
    assert info.value.operation == "sector_snapshot"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stk_cd", None),
        ("stk_nm", ""),
        ("flu_rt", None),
        ("dt_prft_rt_n", ""),
        ("dt_prft_rt_n", "많음"),
        ("stk_cd", "04266"),  # 5자리
        ("stk_cd", "0015g0"),  # 소문자
        ("trde_prica", "많음"),
    ],
)
def test_sector_snapshot_bad_member_field_raises_format_changed(
    field: str, value: str | None
) -> None:
    server = FakeKiwoom(_with_row("ka06550_030", 1, **{field: value}))
    error = contract.check_missing_field(lambda: server.adapter().sector_snapshot("030", 20))
    assert field in error.cause and error.adapter == "kiwoom"
    assert "삼성중공업" in (error.raw_response or "") or field == "stk_nm"


@pytest.mark.parametrize("field", ["flu_rt", "dt_prft_rt", "result_list"])
def test_sector_snapshot_missing_top_field_raises_format_changed(field: str) -> None:
    sample = _sample("ka06550_030")
    del sample["response_body"][field]
    with pytest.raises(FormatChangedError, match=field):
        FakeKiwoom(_always(sample)).adapter().sector_snapshot("030", 20)


def test_sector_snapshot_empty_object_row_raises_format_changed() -> None:
    sample = _sample("ka06550_030")
    sample["response_body"]["result_list"] = [{}]
    with pytest.raises(FormatChangedError):
        FakeKiwoom(_always(sample)).adapter().sector_snapshot("030", 20)


# --- 한도, 인증, 비밀값 ---


def test_sector_snapshot_rate_limit_retries_then_temporary() -> None:
    server = FakeKiwoom(_always(_sample("error_rate_limit")))  # HTTP 429, `return_code` 5
    error = contract.check_temporary(
        lambda: server.adapter().sector_snapshot("030", 20), lambda: len(server.requests)
    )
    assert "HTTP 429" in error.cause and "1700" in (error.raw_response or "")
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)


def test_sector_snapshot_rate_limit_on_later_page_raises_temporary() -> None:
    def respond(request: httpx.Request, count: int) -> httpx.Response:
        return _oled(request, count) if count == 1 else _reply(_sample("error_rate_limit"))

    server = FakeKiwoom(respond)
    contract.check_temporary(
        lambda: server.adapter().sector_snapshot("009", 20), lambda: len(server.requests) - 1
    )


def test_sector_groups_rate_limit_raises_temporary() -> None:
    server = FakeKiwoom(_always(_sample("error_rate_limit")))
    error = contract.check_temporary(
        lambda: server.adapter().sector_groups(SectorGroupKind.THEME), lambda: len(server.requests)
    )
    assert "HTTP 429" in error.cause


def test_sector_snapshot_invalid_token_reissues_once_then_auth_error() -> None:
    server = FakeKiwoom(_always(_sample("error_invalid_token")))
    error = contract.check_auth(lambda: server.adapter().sector_snapshot("030", 20))
    assert "8005" in error.cause
    assert len(server.token_requests) == 2 and len(server.requests) == 2


def test_sector_groups_auth_code_raises_auth_error() -> None:
    server = FakeKiwoom(_always(_error(8001, "App Key와 Secret Key 검증에 실패했습니다")))
    with pytest.raises(AuthError):
        server.adapter().sector_groups(SectorGroupKind.THEME)
    assert len(server.token_requests) == 1 and len(server.requests) == 1


def test_sector_errors_hide_token_and_keys() -> None:
    # 형식 변경(행의 원본)과 알 수 없는 오류 코드(응답 원본) 모두 비밀값을 가린다
    row = _with_row("ka06550_030", 0, flu_rt="많음", stk_nm=f"TOKEN-1 {APP_KEY}")
    unknown = _always(_error(9999, f"알 수 없음 TOKEN-1 {APP_KEY}"))
    for respond in (row, unknown):
        with pytest.raises(FormatChangedError) as info:
            FakeKiwoom(respond).adapter().sector_snapshot("030", 20)
        text = f"{info.value} {info.value.raw_response}"
        assert MASK in text and "TOKEN-1" not in text and APP_KEY not in text
