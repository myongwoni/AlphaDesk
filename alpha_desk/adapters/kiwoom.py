"""키움 REST API 어댑터(조회 전용). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    DailyBar,
    FormatChangedError,
    InvestorFlow,
    Market,
    NotSupportedError,
    SectorGroupKind,
    SectorGroupRef,
    SectorMember,
    SectorSnapshot,
    SymbolKind,
)

logger = logging.getLogger(__name__)

HOST = "https://api.kiwoom.com"
TOKEN_PATH = "/oauth2/token"
KR_CHART_PATH = "/api/dostk/chart"
KR_STOCK_INFO_PATH = "/api/dostk/stkinfo"
US_CHART_PATH = "/api/us/chart"
THEME_PATH = "/api/dostk/thme"  # 인포스탁 테마
MARKET_FLOW_PATH = "/api/dostk/sect"  # 업종별 투자자 순매수. 첫 행이 시장 종합이다

MIN_INTERVAL = 0.5  # 모든 API의 호출 간격(초)
TOKEN_MARGIN = dt.timedelta(minutes=5)  # 만료 이만큼 전에 토큰을 다시 받는다
KST = dt.timezone(dt.timedelta(hours=9))  # 토큰 만료 시각(`expires_dt`)의 시간대
MILLION = 1_000_000  # 거래대금과 수급 금액은 백만원 단위로 온다
HUNDRED_MILLION = 100_000_000  # 시장 수급 금액은 억원 단위로 온다
FLOW_MARKETS = {"001": "0", "101": "1"}  # 지수 코드 → 시장 수급의 `mrkt_tp`(코스피, 코스닥)
US_EXCHANGES = ("ND", "NY", "NA")  # 나스닥, 뉴욕, 아멕스
CHECK_CODE = "005930"
MAX_THEME_PAGES = 10  # 테마 연속 조회의 상한(1쪽 20행). 관측한 최대는 5쪽이다
_STOCK_CODE = re.compile(r"[0-9A-Z]{6}")  # 영문이 섞인 종목 코드가 있다(`0015G0`)

TOKEN_INVALID = 8005
NO_DATA_CODES = (1901, 1902, 1903)  # 없는 종목 등. 오류가 아니라 빈 결과로 본다
_ERROR_CODE = re.compile(r"\[(\d+):")  # `return_msg`의 `[코드:설명]`
_JSON_HEADERS = {"Content-Type": "application/json;charset=UTF-8"}


def _error_code(payload: object) -> int | None:
    """`return_msg`에 든 세부 코드. 정상 응답에는 없다."""
    if not isinstance(payload, dict):
        return None
    found = _ERROR_CODE.search(str(payload.get("return_msg", "")))
    return int(found.group(1)) if found else None


def _is_rate_limited(response: httpx.Response) -> bool:
    """HTTP 200으로 온 한도 초과(1700번대)인지. 공용 호출부가 재시도하게 알려 준다."""
    try:
        code = _error_code(response.json())
    except ValueError:
        return False
    return code is not None and 1700 <= code < 1800


# --- 행 변환. 항목이 없거나 형식이 다르면 `ValueError`를 낸다 ---


def _text(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 항목이 없거나 비어 있습니다")
    return value.strip()


def _date(row: dict[str, Any], field: str = "dt") -> dt.date:
    text = _text(row, field)
    try:
        return dt.datetime.strptime(text, "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"{field} 값이 날짜가 아닙니다: {text!r}") from exc


def _number(row: dict[str, Any], field: str) -> float:
    """부호가 있는 실수(등락률, 수익률). 보합은 부호 없이 온다."""
    text = _text(row, field)
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{field} 값이 숫자가 아닙니다: {text!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{field} 값이 숫자가 아닙니다: {text!r}")
    return value


def _price(row: dict[str, Any], field: str) -> float:
    """가격. API마다 `+`, `-`가 붙기도 해서 절댓값으로 읽는다."""
    return abs(_number(row, field))


def _integer(row: dict[str, Any], field: str) -> int:
    """부호가 있는 정수(순매수 금액 등)."""
    text = _text(row, field)
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f"{field} 값이 정수가 아닙니다: {text!r}") from exc


def _volume(row: dict[str, Any], field: str) -> int:
    """거래량. 순매수와 달리 음수가 될 수 없다."""
    value = _integer(row, field)
    if value < 0:
        raise ValueError(f"{field} 값이 음수입니다: {value}")
    return value


def _trade_value(row: dict[str, Any]) -> int | None:
    """거래대금(백만원 → 원). 선택 항목이라 비어 있으면 `None`이다."""
    if row.get("trde_prica") in (None, ""):
        return None
    return _integer(row, "trde_prica") * MILLION


def _kr_stock_bar(row: dict[str, Any]) -> DailyBar:
    return DailyBar(
        date=_date(row),
        open=_price(row, "open_pric"),
        high=_price(row, "high_pric"),
        low=_price(row, "low_pric"),
        close=_price(row, "cur_prc"),
        volume=_volume(row, "trde_qty"),
        trade_value=_trade_value(row),
    )


def _kr_index_bar(row: dict[str, Any]) -> DailyBar:
    """지수는 값이 100배로 오고 거래량은 천주 단위다."""
    return DailyBar(
        date=_date(row),
        open=round(_price(row, "open_pric") / 100, 2),
        high=round(_price(row, "high_pric") / 100, 2),
        low=round(_price(row, "low_pric") / 100, 2),
        close=round(_price(row, "cur_prc") / 100, 2),
        volume=_volume(row, "trde_qty") * 1000,
        trade_value=_trade_value(row),
    )


def _us_bar(row: dict[str, Any]) -> DailyBar:
    """미국 일봉. 거래대금은 달러라 넣지 않는다."""
    return DailyBar(
        date=_date(row),
        open=round(_price(row, "open_pric"), 4),
        high=round(_price(row, "high_pric"), 4),
        low=round(_price(row, "low_pric"), 4),
        close=round(_price(row, "cur_prc"), 4),
        volume=_volume(row, "acc_trde_qty"),
    )


def _flow(row: dict[str, Any]) -> InvestorFlow:
    return InvestorFlow(
        date=_date(row),
        foreign_net=_integer(row, "frgnr_invsr") * MILLION,
        institution_net=_integer(row, "orgn") * MILLION,
        individual_net=_integer(row, "ind_invsr") * MILLION,
    )


def _market_flow(row: dict[str, Any], index_code: str, day: dt.date) -> InvestorFlow:
    """시장 종합 행(억원 → 원). 응답에 날짜가 없어 요청한 날짜를 쓴다."""
    # 종합 행의 코드는 통합 조회면 `001_AL`, KRX만 조회하면 `001`이다
    code = _text(row, "inds_cd")
    if code.partition("_")[0] != index_code:
        raise ValueError(f"첫 행이 {index_code}의 시장 종합이 아닙니다: inds_cd {code!r}")
    return InvestorFlow(
        date=day,
        foreign_net=_integer(row, "frgnr_netprps") * HUNDRED_MILLION,
        institution_net=_integer(row, "orgn_netprps") * HUNDRED_MILLION,
        individual_net=_integer(row, "ind_netprps") * HUNDRED_MILLION,
    )


def _theme_group(row: dict[str, Any]) -> SectorGroupRef:
    return SectorGroupRef(code=_text(row, "code"), name=_text(row, "name"))


def _theme_values(payload: dict[str, Any]) -> tuple[float, float]:
    """테마 응답의 최상위 값: 일간 등락률과 기간 수익률."""
    return _number(payload, "flu_rt"), _number(payload, "dt_prft_rt")


def _theme_member(row: dict[str, Any]) -> SectorMember:
    code = _text(row, "stk_cd")
    if not _STOCK_CODE.fullmatch(code):
        raise ValueError(f"stk_cd 값이 종목 코드가 아닙니다: {code!r}")
    return SectorMember(
        code=code,
        name=_text(row, "stk_nm"),
        change_pct=_number(row, "flu_rt"),
        return_pct=_number(row, "dt_prft_rt_n"),
        trade_value=_trade_value(row),
    )


def _is_blank(row: object) -> bool:
    """없는 국내 종목은 값이 모두 빈 행 하나로 온다. 키가 없는 `{}`는 형식 변경으로 본다."""
    return isinstance(row, dict) and bool(row) and all(value == "" for value in row.values())


class KiwoomAdapter:
    """일봉(국내 전체, 미국 종목·ETF), 수급(종목, 시장 전체), 섹터(인포스탁 테마)."""

    name = "kiwoom"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._app_key = config.kiwoom_app_key
        self._secret_key = config.kiwoom_secret_key
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[key for key in (self._app_key, self._secret_key) if key],
            transport=transport,
            sleep=sleep,
        )
        self._now = now
        # 토큰은 메모리에만 둔다. 발급은 잠금으로 한 번에 하나만 한다
        self._token_lock = threading.Lock()
        self._token_value: str | None = None
        self._token_expires = dt.datetime.min.replace(tzinfo=dt.UTC)

    def available(self) -> bool:
        return bool(self._app_key and self._secret_key)

    def check(self) -> None:
        """토큰을 받고 `005930`의 최근 일봉을 한 번 부른다."""
        today = self._now().astimezone(KST).date()
        body = {"stk_cd": CHECK_CODE, "base_dt": f"{today:%Y%m%d}", "upd_stkpc_tp": "1"}
        rows, *_ = self._page(
            "check", "ka10081", KR_CHART_PATH, body, "stk_dt_pole_chart_qry", None
        )
        bars = [self._parse("check", _kr_stock_bar, row) for row in rows if not _is_blank(row)]
        if not bars:
            raise FormatChangedError(self.name, "check", f"{CHECK_CODE}의 일봉이 비어 있습니다")

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        """일봉. 미국 종목은 코드를 `거래소:티커`(예: `NY:SPY`)로 받는다."""
        operation = "daily_bars"
        base = f"{end:%Y%m%d}"
        if market == Market.KR and kind == SymbolKind.INDEX:
            body = {"inds_cd": code, "base_dt": base}
            return self._collect(
                operation,
                "ka20006",
                KR_CHART_PATH,
                body,
                "inds_dt_pole_qry",
                _kr_index_bar,
                start,
                end,
            )
        if market == Market.KR:
            body = {"stk_cd": code, "base_dt": base, "upd_stkpc_tp": "1"}
            return self._collect(
                operation,
                "ka10081",
                KR_CHART_PATH,
                body,
                "stk_dt_pole_chart_qry",
                _kr_stock_bar,
                start,
                end,
            )
        if market == Market.US and kind != SymbolKind.INDEX:
            exchange, _, ticker = code.partition(":")
            if exchange not in US_EXCHANGES or not ticker:
                raise NotSupportedError(
                    self.name, operation, f"미국 코드는 `거래소:티커` 형식이어야 합니다: {code!r}"
                )
            # `strt_dt`는 이름과 달리 기준일이다. 이 날짜부터 과거로 내려간다
            body = {
                "stex_tp": exchange,
                "stk_cd": ticker,
                "strt_dt": base,
                "upd_stkpc_tp": "1",
                "exrt_appl_tp": "0",
            }
            return self._collect(
                operation, "usa06012", US_CHART_PATH, body, "result_list", _us_bar, start, end
            )
        raise NotSupportedError(self.name, operation, f"지원하지 않는 대상: {market} {kind}")

    def investor_flows(self, code: str, start: dt.date, end: dt.date) -> list[InvestorFlow]:
        """국내 종목의 투자자별 순매수 금액(원)."""
        # 금액(1), 순매수(0). 금액 조회의 단위는 `unit_tp`와 관계없이 백만원이다
        body = {
            "dt": f"{end:%Y%m%d}",
            "stk_cd": code,
            "amt_qty_tp": "1",
            "trde_tp": "0",
            "unit_tp": "1000",
        }
        return self._collect(
            "investor_flows",
            "ka10059",
            KR_STOCK_INFO_PATH,
            body,
            "stk_invsr_orgn",
            _flow,
            start,
            end,
        )

    def market_flow(self, index_code: str, day: dt.date) -> InvestorFlow:
        """시장 전체(코스피·코스닥)의 하루 순매수 금액(원). 통합 거래소 기준이다.

        휴장일을 물으면 전 거래일 값이 오므로, 부르는 쪽이 거래일만 넘긴다.
        """
        operation = "market_flow"
        market_type = FLOW_MARKETS.get(index_code)
        if market_type is None:
            raise NotSupportedError(self.name, operation, f"지원하지 않는 지수: {index_code!r}")
        # 금액(0: 종목 수급 `ka10059`와 값이 반대다), 통합(3)
        body = {
            "mrkt_tp": market_type,
            "amt_qty_tp": "0",
            "base_dt": f"{day:%Y%m%d}",
            "stex_tp": "3",
        }
        rows, *_ = self._page(operation, "ka10051", MARKET_FLOW_PATH, body, "inds_netprps", None)
        if not rows:
            raise FormatChangedError(
                self.name, operation, f"{index_code}의 시장 수급이 비어 있습니다"
            )
        return self._parse(operation, lambda row: _market_flow(row, index_code, day), rows[0])

    def sector_groups(self, group_kind: SectorGroupKind) -> list[SectorGroupRef]:
        """인포스탁 테마 목록. 다른 종류의 그룹은 주지 않는다."""
        operation = "sector_groups"
        if group_kind != SectorGroupKind.THEME:
            raise NotSupportedError(self.name, operation, f"지원하지 않는 그룹 종류: {group_kind}")
        found: dict[str, SectorGroupRef] = {}
        next_key: str | None = None
        for _ in range(MAX_THEME_PAGES):
            rows, next_key, _ = self._page(operation, "ka10106", THEME_PATH, {}, "list", next_key)
            for row in rows:
                if not _is_blank(row):
                    group = self._parse(operation, _theme_group, row)
                    found.setdefault(group.code, group)
            if next_key is None:
                break
        else:
            logger.warning(
                "%s %s: 테마 목록이 %d쪽을 넘어 멈춤", self.name, operation, MAX_THEME_PAGES
            )
        return list(found.values())

    def sector_snapshot(
        self, group_code: str, days: int, *, members: bool = True
    ) -> SectorSnapshot | None:
        """테마의 일간 등락률과 `days`일 수익률. 값이 모두 빈 테마는 `None`이다.

        `members`가 거짓이면 첫 쪽만 부르고 구성 종목을 비운다(테마의 값은 모든 쪽에 같다).
        """
        operation = "sector_snapshot"
        body = {"date_tp": str(days), "thema_grp_cd": group_code, "stex_tp": "1"}
        rows, next_key, payload = self._page(
            operation, "ka06550", THEME_PATH, body, "result_list", None
        )
        # 없는 테마(조회 결과 없음)이거나, 최상위 값과 행이 모두 빈 테마다
        top_blank = payload.get("flu_rt") == "" and payload.get("dt_prft_rt") == ""
        if not payload or (top_blank and all(_is_blank(row) for row in rows)):
            return None
        change_pct, return_pct = self._parse(operation, _theme_values, payload)
        found: dict[str, SectorMember] = {}
        pages = 1
        while members:
            for row in rows:
                if not _is_blank(row):
                    member = self._parse(operation, _theme_member, row)
                    found.setdefault(member.code, member)  # 같은 코드는 먼저 온 것만 남긴다
            if next_key is None:
                break
            if pages == MAX_THEME_PAGES:
                logger.warning(
                    "%s %s: 테마 %s가 %d쪽을 넘어 멈춤", self.name, operation, group_code, pages
                )
                break
            rows, next_key, _ = self._page(
                operation, "ka06550", THEME_PATH, body, "result_list", next_key
            )
            pages += 1
        return SectorSnapshot(
            code=group_code,
            change_pct=change_pct,
            return_pct=return_pct,
            members=tuple(found.values()),
        )

    # --- 연속 조회 ---

    def _collect[T: (DailyBar, InvestorFlow)](
        self,
        operation: str,
        api_id: str,
        path: str,
        body: dict[str, str],
        rows_key: str,
        parse: Callable[[dict[str, Any]], T],
        start: dt.date,
        end: dt.date,
    ) -> list[T]:
        """기준일(종료일)부터 시작일까지 이어 받아 범위 안의 행만 오름차순으로 돌려준다."""
        if start > end:
            return []
        found: dict[dt.date, T] = {}
        oldest: dt.date | None = None
        next_key: str | None = None
        while True:
            rows, next_key, _ = self._page(operation, api_id, path, body, rows_key, next_key)
            items = [self._parse(operation, parse, row) for row in rows if not _is_blank(row)]
            for item in items:
                if start <= item.date <= end:
                    found.setdefault(item.date, item)
            if not items or next_key is None:
                break
            page_oldest = min(item.date for item in items)
            # 마지막 쪽에도 `cont-yn`이 `Y`로 올 수 있다.
            # 시작일에 닿았거나 더 과거로 가지 못하면 멈춘다
            if page_oldest <= start or (oldest is not None and page_oldest >= oldest):
                break
            oldest = page_oldest
        return [found[date] for date in sorted(found)]

    def _parse[T](self, operation: str, parse: Callable[[dict[str, Any]], T], row: object) -> T:
        try:
            if not isinstance(row, dict):
                raise ValueError("행이 객체가 아닙니다")
            return parse(row)
        except ValueError as exc:
            raw = self._caller.sanitize(json.dumps(row, ensure_ascii=False))
            raise FormatChangedError(self.name, operation, str(exc), raw) from exc

    # --- 호출과 오류 판정 ---

    def _page(
        self,
        operation: str,
        api_id: str,
        path: str,
        body: dict[str, str],
        rows_key: str,
        next_key: str | None,
    ) -> tuple[list[Any], str | None, dict[str, Any]]:
        """한 쪽을 받아 행 목록, 다음 쪽의 `next-key`(더 없으면 `None`), 응답 본문을 돌려준다.

        본문은 최상위 값을 읽는 조회(테마)가 쓴다. 조회 결과가 없으면 빈 본문이다.
        """
        for may_reissue in (True, False):
            token = self._token()
            headers = {**_JSON_HEADERS, "api-id": api_id, "authorization": f"Bearer {token}"}
            if next_key is not None:
                headers |= {"cont-yn": "Y", "next-key": next_key}
            response = self._caller.request(
                operation,
                "POST",
                HOST + path,
                headers=headers,
                json=body,
                is_temporary=_is_rate_limited,
            )
            payload = self._payload(operation, response)
            code = _error_code(payload)
            # 토큰이 서버에서 먼저 무효가 된 경우다. 한 번만 다시 받아 재시도한다
            if code == TOKEN_INVALID and may_reissue:
                self._forget_token(token)
                continue
            break
        if str(payload.get("return_code")) != "0":
            if code in NO_DATA_CODES:
                return [], None, {}
            raise self._failure(operation, response, code)
        rows = payload.get(rows_key)
        if not isinstance(rows, list):
            raise FormatChangedError(
                self.name,
                operation,
                f"응답에 {rows_key} 목록이 없습니다",
                self._caller.sanitize(response.text),
            )
        has_more = response.headers.get("cont-yn") == "Y"
        return rows, (response.headers.get("next-key") or None) if has_more else None, payload

    def _payload(self, operation: str, response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if response.status_code in (401, 403):
                raise AuthError(
                    self.name,
                    operation,
                    f"HTTP {response.status_code}",
                    self._caller.sanitize(response.text),
                )
            raise FormatChangedError(
                self.name,
                operation,
                f"응답이 JSON 객체가 아닙니다(HTTP {response.status_code})",
                self._caller.sanitize(response.text),
            )
        return payload

    def _failure(self, operation: str, response: httpx.Response, code: int | None) -> AdapterError:
        """`return_code`가 0이 아닌 응답을 오류로 바꾼다. 한도 초과는 공용 호출부가 먼저 거른다."""
        payload = response.json()
        cause = f"return_code={payload.get('return_code')} {payload.get('return_msg')}"
        raw = self._caller.sanitize(response.text)
        is_auth = (code is not None and 8000 <= code < 9000) or response.status_code in (401, 403)
        error = AuthError if is_auth else FormatChangedError
        return error(self.name, operation, self._caller.sanitize(cause), raw)

    # --- 토큰 ---

    def _token(self) -> str:
        with self._token_lock:
            if self._token_value is None or self._now() >= self._token_expires - TOKEN_MARGIN:
                self._token_value, self._token_expires = self._issue_token()
            return self._token_value

    def _forget_token(self, token: str) -> None:
        with self._token_lock:
            # 그사이 다른 스레드가 새 토큰을 받았으면 그대로 둔다
            if self._token_value == token:
                self._token_value = None

    def _issue_token(self) -> tuple[str, dt.datetime]:
        operation = "token"
        if not self.available():
            raise AuthError(self.name, operation, "앱키 또는 시크릿이 설정되지 않았습니다")
        response = self._caller.request(
            operation,
            "POST",
            HOST + TOKEN_PATH,
            headers={**_JSON_HEADERS, "api-id": "au10001"},
            json={
                "grant_type": "client_credentials",
                "appkey": self._app_key,
                "secretkey": self._secret_key,
            },
            is_temporary=_is_rate_limited,
        )
        payload = self._payload(operation, response)
        token = payload.get("token")
        if isinstance(token, str):
            self._caller.add_secret(token)
        if str(payload.get("return_code")) != "0":
            raise self._failure(operation, response, _error_code(payload))
        try:
            if not isinstance(token, str) or not token:
                raise ValueError("token 항목이 없습니다")
            # 만료 시각은 한국시간 문자열로 온다
            expires = dt.datetime.strptime(str(payload.get("expires_dt")), "%Y%m%d%H%M%S")
        except ValueError as exc:
            raw = self._caller.sanitize(response.text)
            raise FormatChangedError(
                self.name, operation, f"토큰 응답 형식이 다릅니다: {exc}", raw
            ) from exc
        logger.info("%s 토큰 발급", self.name)
        return token, expires.replace(tzinfo=KST).astimezone(dt.UTC)
