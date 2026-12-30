import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import models, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, news
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    ErrorKind,
    FormatChangedError,
    Market,
    NewsItem,
    SymbolKind,
    TemporaryError,
)

NOW = dt.datetime(2026, 12, 30, 9, 0, tzinfo=dt.UTC)  # 한국시간 12-30 18:00
FLOOR = NOW - dt.timedelta(days=3)  # 저장한 기사가 없을 때의 기준 시각
PUBLISHED = NOW - dt.timedelta(hours=2)


class FakeNewsSource:
    """검색어별로 정해 둔 기사나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터.

    실제 어댑터처럼 기준 시각 이후(같은 시각 포함)의 기사를 게시 시각 오름차순으로 돌려준다.
    """

    def __init__(self, name: str, items: dict[str, list[NewsItem]], available: bool = True) -> None:
        self.name = name
        self.items = items
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, dt.datetime]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def news(self, query: str, since: dt.datetime) -> list[NewsItem]:
        self.calls.append((query, since))
        if query in self.errors:
            raise self.errors[query]
        found = [item for item in self.items.get(query, []) if item.published_at >= since]
        return sorted(found, key=lambda item: (item.published_at, item.url))


def _item(
    title: str,
    url: str | None = None,
    published_at: dt.datetime = PUBLISHED,
    snippet: str = "요약문",
) -> NewsItem:
    return NewsItem(
        title=title,
        url=url or f"https://news.example.com/{title}",
        publisher="news.example.com",
        published_at=published_at,
        snippet=snippet,
    )


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeNewsSource) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _add_symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> int:
    values = {"is_watch": True, "name": code, **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = models.Symbol(market=market, code=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _stored(session: Session, symbol_id: int) -> list[models.News]:
    session.expire_all()
    return list(
        session.scalars(
            select(models.News)
            .where(models.News.symbol_id == symbol_id)
            .order_by(models.News.published_at, models.News.url)
        )
    )


def _symbol(name: str, code: str, market: Market = Market.US) -> models.Symbol:
    return models.Symbol(market=market, code=code, name=name, kind=SymbolKind.STOCK)


def _matches(symbol: models.Symbol, title: str, aliases: list[str] | None = None) -> bool:
    return any(pattern.search(title) for pattern in news.title_patterns(symbol, aliases or []))


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Apple Inc.", "Apple"),
        ("Amazon.com, Inc.", "Amazon"),
        ("Alphabet Inc. Class A", "Alphabet"),
        ("Alphabet Inc. CLASS C", "Alphabet"),
        ("JPMorgan Chase & Co.", "JPMorgan Chase"),
        ("Microsoft Corporation", "Microsoft"),
        ("NVIDIA Corp", "NVIDIA"),
        ("Toyota Motor Corp Ltd", "Toyota Motor"),
        ("Shell PLC", "Shell"),
        ("Berkshire Hathaway Holdings Group Limited", "Berkshire Hathaway"),
        ("The Coca-Cola Company", "Coca-Cola"),  # 앞머리 `The`를 뗀다
        ("the Home Depot, Inc.", "Home Depot"),
        ("Eli Lilly and Company", "Eli Lilly"),  # 꼬리 앞의 `and`도 뗀다
        ("Theravance Inc", "Theravance"),  # 낱말의 일부인 `The`는 떼지 않는다
        ("Brand Co", "Brand"),  # 낱말의 일부인 `and`는 떼지 않는다
        ("The", "The"),
        ("Costco", "Costco"),  # 낱말의 일부인 `Co`는 떼지 않는다
        ("Johnson & Johnson", "Johnson & Johnson"),  # 가운데의 `&`는 꼬리가 아니다
        ("Class D Holdings", "Class D"),  # `Class A`~`C`만 뗀다
        ("Inc.", "Inc"),  # 남는 것이 없어지면 거기서 멈춘다
    ],
)
def test_strip_tails_removes_company_suffixes_repeatedly(name: str, expected: str) -> None:
    assert news._strip_tails(name) == expected


def test_title_match_us_name_uses_word_boundary_and_ignores_case() -> None:
    apple = _symbol("Apple Inc.", "AAPL")
    assert _matches(apple, "Apple unveils new iPhone")
    assert _matches(apple, "Why APPLE's stock fell")  # 대소문자를 가리지 않는다
    assert _matches(apple, "Is it time to buy (apple)?")
    assert not _matches(apple, "Applebee's opens new store")  # 뒤가 영문이다
    assert not _matches(apple, "Pineapple prices jump")  # 앞이 영문이다
    assert not _matches(apple, "Apple2 emulator released")  # 뒤가 숫자다
    assert not _matches(apple, "Tech stocks rally")
    # 꼬리를 뗀 이름으로 견준다. 제목에 `Inc`가 없어도 맞는다
    assert _matches(_symbol("JPMorgan Chase & Co.", "JPM"), "JPMorgan Chase raises dividend")


def test_title_match_us_code_is_case_sensitive_and_needs_two_letters() -> None:
    apple = _symbol("Apple Inc.", "AAPL")
    assert _matches(apple, "AAPL: 3 reasons to buy")
    assert not _matches(apple, "aapl is trending")  # 코드는 대문자 그대로 견준다
    assert not _matches(apple, "AAPLX fund update")
    ford = _symbol("Ford Motor Company", "F")
    assert _matches(ford, "Ford Motor recalls trucks")
    assert not _matches(ford, "Plan F for investors")  # 한 글자 코드는 쓰지 않는다
    visa = _symbol("Visa Inc. Class A", "V")
    assert not _matches(visa, "V shaped recovery")
    assert _matches(visa, "visa beats estimates")


def test_title_match_kr_name_is_contained_and_code_is_not_used() -> None:
    samsung = _symbol("삼성전자", "005930", Market.KR)
    assert _matches(samsung, "[특징주] 삼성전자우, 외국인 순매수에 강세")  # 들어 있기만 하면 된다
    assert _matches(samsung, "삼성전자,4분기 실적 발표")
    assert not _matches(samsung, "삼성 전자계열사 인사")
    assert not _matches(samsung, "005930 급등")  # 국내는 코드를 쓰지 않는다
    # 국내 이름은 꼬리를 떼지 않는다. 영문 이름은 낱말 경계를 본다
    naver = _symbol("NAVER", "035420", Market.KR)
    assert _matches(naver, "naver가 새 서비스를 냈다")
    assert not _matches(naver, "NAVERS 출시")
    assert not _matches(_symbol("LG Corp", "003550", Market.KR), "LG 그룹 인사")
    assert _matches(_symbol("LG전자", "066570", Market.KR), "신제품 내놓은 lg전자")  # 한글이 들었다


def test_title_match_word_joined_by_ampersand_is_another_name() -> None:
    kt = _symbol("KT", "030200", Market.KR)
    assert not _matches(kt, "KT&G, 배당 확대")  # 뒤에 `&`와 영문이 이어진다
    assert _matches(kt, "KT, 요금제 개편")
    assert _matches(kt, "KT가 새 요금제를 냈다")  # 한글이 뒤따르면 조사일 수 있다
    assert _matches(kt, "SK텔레콤·KT & LG유플러스 경쟁")  # 띄어 쓴 `&`는 이름의 일부가 아니다
    assert _matches(kt, "실적 좋은 KT&")  # `&` 뒤가 영문·숫자가 아니다
    assert _matches(kt, "KT&G와 다른 KT")
    # 앞쪽도 같다
    assert not _matches(_symbol("G Corp", "000001", Market.KR), "KT&G, 배당 확대", ["G"])
    assert not _matches(_symbol("Tesla Inc", "TS"), "AT&TS merger talk")
    assert _matches(_symbol("SK하이닉스", "000660", Market.KR), "SK하이닉스&삼성전자 강세")
    # 이름에 `&`가 든 종목은 그대로 맞는다
    assert _matches(_symbol("KT&G", "033780", Market.KR), "KT&G, 배당 확대")
    assert _matches(_symbol("AT&T Inc.", "T"), "AT&T raises outlook")
    assert not _matches(_symbol("AT&T Inc.", "T"), "BAT&T deal")
    assert _matches(_symbol("The Coca-Cola Company", "KO"), "Coca-Cola beats estimates")
    assert _matches(_symbol("Eli Lilly and Company", "LLY"), "Eli Lilly wins approval")


def test_title_match_aliases_follow_the_same_rules() -> None:
    hyundai = _symbol("현대자동차", "005380", Market.KR)
    assert not _matches(hyundai, "현대차, 신차 공개")
    assert _matches(hyundai, "현대차, 신차 공개", ["현대차"])
    google = _symbol("Alphabet Inc. Class A", "GOOGL")
    assert _matches(google, "google launches new model", ["Google"])  # 대소문자를 가리지 않는다
    assert not _matches(google, "Googleplex tour", ["Google"])  # 영문 별칭은 낱말 경계를 본다
    assert not _matches(google, "Google launches new model")  # 별칭이 없으면 맞지 않는다
    assert _matches(google, "S&P 500 hits record", [" S&P 500 "])  # 앞뒤 공백은 떼고 견준다


def test_collect_stores_only_articles_with_the_symbol_in_title(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    long_snippet = "가" * 1500
    naver = FakeNewsSource(
        "naver",
        {
            "삼성전자": [
                _item("삼성전자, 4분기 실적 발표", snippet=long_snippet),
                _item("코스피 상승 마감", snippet=""),
                _item("현대차 신차 공개"),
            ]
        },
    )
    finnhub = FakeNewsSource(
        "finnhub", {"AAPL": [_item("Apple unveils new iPhone"), _item("Stocks rally")]}
    )
    _register(monkeypatch, config, naver, finnhub)
    kr_id = _add_symbol(session, "005930", name="삼성전자")
    us_id = _add_symbol(session, "AAPL", Market.US, name="Apple Inc.")

    result = news.collect(context, NOW)

    # 두 시장을 한 번에 받는다. 건수는 새로 넣은 것만 센다
    assert result == JobResult(row_count=2, adapters=("naver", "finnhub"))
    # 국내는 종목 이름, 미국은 종목 코드로 찾는다. 저장한 기사가 없으면 3일 전부터다
    assert naver.calls == [("삼성전자", FLOOR)] and finnhub.calls == [("AAPL", FLOOR)]
    assert naver.calls[0][1].tzinfo is not None
    (row,) = _stored(session, kr_id)
    assert (row.title, row.url, row.publisher, row.published_at) == (
        "삼성전자, 4분기 실적 발표",
        "https://news.example.com/삼성전자, 4분기 실적 발표",
        "news.example.com",
        PUBLISHED,
    )
    assert row.snippet == "가" * 1000  # 요약문은 1,000자에서 자른다
    assert [row.title for row in _stored(session, us_id)] == ["Apple unveils new iPhone"]


def test_collect_incremental_starts_at_last_published_at_and_skips_stored(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    first = NOW - dt.timedelta(days=1)
    items = [_item("삼성전자 첫 기사", published_at=first)]
    naver = FakeNewsSource("naver", {"삼성전자": items})
    _register(monkeypatch, config, naver)
    symbol_id = _add_symbol(session, "005930", name="삼성전자")
    assert news.collect(context, NOW).row_count == 1

    # 같은 시각에 게시된 기사가 하나 더 생겼다. 마지막 게시 시각부터 다시 받아 없는 것만 넣는다
    items.append(_item("삼성전자 둘째 기사", published_at=first))
    later = NOW + dt.timedelta(hours=5)
    result = news.collect(context, later)

    assert result == JobResult(row_count=1, adapters=("naver",))
    assert [since for _, since in naver.calls] == [FLOOR, first]
    assert [row.title for row in _stored(session, symbol_id)] == [
        "삼성전자 둘째 기사",
        "삼성전자 첫 기사",
    ]
    # 한 번 더 실행해도 건수가 늘지 않는다
    assert news.collect(context, later) == JobResult(adapters=("naver",))
    assert len(_stored(session, symbol_id)) == 2


def test_collect_stale_last_article_starts_three_days_ago(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {})
    _register(monkeypatch, config, naver)
    symbol_id = _add_symbol(session, "005930", name="삼성전자")
    old = _item("삼성전자 옛 기사", published_at=NOW - dt.timedelta(days=10))
    session.add(models.News(symbol_id=symbol_id, publisher="p", collected_at=NOW, **_values(old)))
    session.commit()

    # 한국 시각으로 넘겨도 UTC의 같은 순간으로 견준다
    kst_now = NOW.astimezone(dt.timezone(dt.timedelta(hours=9)))
    assert news.collect(context, kst_now) == JobResult(adapters=("naver",))
    assert naver.calls == [("삼성전자", FLOOR)]


def _values(item: NewsItem) -> dict[str, object]:
    return {
        "url": item.url,
        "title": item.title,
        "published_at": item.published_at,
        "snippet": item.snippet,
    }


def test_collect_stores_shared_article_for_each_symbol_and_skips_repeats(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    shared = _item("Apple and Microsoft lead the rally", url="https://finnhub.io/api/news?id=1")
    # 같은 기사가 두 종목에 같은 주소로 오고, 한 응답 안에서도 되풀이된다
    finnhub = FakeNewsSource("finnhub", {"AAPL": [shared, shared], "MSFT": [shared]})
    _register(monkeypatch, config, finnhub)
    first_id = _add_symbol(session, "AAPL", Market.US, name="Apple Inc.")
    second_id = _add_symbol(session, "MSFT", Market.US, name="Microsoft Corporation")

    assert news.collect(context, NOW) == JobResult(row_count=2, adapters=("finnhub",))
    for symbol_id in (first_id, second_id):
        assert [row.url for row in _stored(session, symbol_id)] == [shared.url]
    assert news.collect(context, NOW) == JobResult(adapters=("finnhub",))


def test_collect_us_query_uses_provider_code_when_present(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    finnhub = FakeNewsSource("finnhub", {"BRK.B": [_item("BRK-B hits record high")]})
    _register(monkeypatch, config, finnhub)
    symbol_id = _add_symbol(session, "BRK-B", Market.US, name="Berkshire Hathaway Inc. Class B")
    session.add(models.SymbolCode(symbol_id=symbol_id, adapter="finnhub", code="BRK.B"))
    session.add(models.SymbolCode(symbol_id=symbol_id, adapter="yahoo", code="BRK-B"))
    session.commit()

    assert news.collect(context, NOW).row_count == 1  # 제목은 공통 코드로 판정한다
    assert finnhub.calls == [("BRK.B", FLOOR)]


def test_collect_aliases_follow_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {"현대자동차": [_item("현대차, 신차 공개")]})
    finnhub = FakeNewsSource("finnhub", {"GOOGL": [_item("Google launches new model")]})
    _register(monkeypatch, config, naver, finnhub)
    kr_id = _add_symbol(session, "005380", name="현대자동차")
    us_id = _add_symbol(session, "GOOGL", Market.US, name="Alphabet Inc. Class A")
    assert news.collect(context, NOW).row_count == 0

    # 다른 종목의 별칭은 쓰지 않는다
    settings.put(session, "news.aliases", {"KR:005380": ["현대차"], "US:GOOG": ["Google"]})
    session.commit()
    assert news.collect(context, NOW).row_count == 1
    assert len(_stored(session, kr_id)) == 1 and _stored(session, us_id) == []

    settings.put(session, "news.aliases", {"KR:005380": ["현대차"], "US:GOOGL": ["Google"]})
    session.commit()
    assert news.collect(context, NOW).row_count == 1
    assert len(_stored(session, us_id)) == 1


@pytest.mark.parametrize("value", [["현대차"], {"KR:005380": "현대차"}, {"KR:005380": [" "]}])
def test_collect_malformed_aliases_setting_fails_without_calling(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    value: object,
) -> None:
    naver = FakeNewsSource("naver", {})
    _register(monkeypatch, config, naver)
    _add_symbol(session, "005380", name="현대자동차")
    settings.put(session, "news.aliases", value)
    session.commit()

    with pytest.raises(ValueError, match=r"news\.aliases"):
        news.collect(context, NOW)
    assert naver.calls == []


def test_collect_one_symbol_failure_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    naver = FakeNewsSource("naver", {"가나": [_item("가나 기사")], "다라": [_item("다라 기사")]})
    # 한도 초과가 아닌 일시 오류는 그 종목만의 일일 수 있다
    naver.errors["실패"] = TemporaryError("naver", "news", "3회 재시도 후 실패: HTTP 503")
    finnhub = FakeNewsSource("finnhub", {"AAPL": [_item("AAPL jumps")]})
    _register(monkeypatch, config, naver, finnhub)
    first_id = _add_symbol(session, "000010", name="가나")
    failed_id = _add_symbol(session, "000020", name="실패")
    last_id = _add_symbol(session, "000030", name="다라")
    us_id = _add_symbol(session, "AAPL", Market.US)

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.news"):
        result = news.collect(context, NOW)

    assert result == JobResult(
        row_count=3,
        failed_targets=("KR:000020",),
        adapters=("naver", "finnhub"),
        error_kind=ErrorKind.TEMPORARY,
    )
    assert "뉴스 KR:000020 실패" in caplog.text
    assert len(_stored(session, first_id)) == 1 and len(_stored(session, last_id)) == 1
    assert _stored(session, failed_id) == [] and len(_stored(session, us_id)) == 1


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (AuthError("naver", "news", "HTTP 401 Authentication Failed"), ErrorKind.AUTH),
        (
            TemporaryError("naver", "news", "HTTP 429: 하루 호출 한도 초과(재시도하지 않음)"),
            ErrorKind.TEMPORARY,
        ),
    ],
)
def test_collect_auth_or_rate_limit_skips_the_rest_of_that_market(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    error: AdapterError,
    kind: ErrorKind,
) -> None:
    naver = FakeNewsSource("naver", {"가나": [_item("가나 기사")], "다라": [_item("다라 기사")]})
    naver.errors["실패"] = error
    finnhub = FakeNewsSource("finnhub", {"AAPL": [_item("AAPL jumps")]})
    _register(monkeypatch, config, naver, finnhub)
    first_id = _add_symbol(session, "000010", name="가나")
    _add_symbol(session, "000020", name="실패")
    last_id = _add_symbol(session, "000030", name="다라")
    _add_symbol(session, "000040", name="마바")
    us_id = _add_symbol(session, "AAPL", Market.US)

    result = news.collect(context, NOW)

    # 더 불러도 같은 오류다. 그 시장의 남은 종목은 부르지 않고 실패 대상으로만 남긴다
    assert [query for query, _ in naver.calls] == ["가나", "실패"]
    assert result == JobResult(
        row_count=2,
        failed_targets=("KR:000020", "KR:000030", "KR:000040"),
        adapters=("naver", "finnhub"),
        error_kind=kind,
    )
    assert len(_stored(session, first_id)) == 1 and _stored(session, last_id) == []
    assert len(_stored(session, us_id)) == 1  # 다른 시장(다른 어댑터)은 그대로 받는다


def test_collect_stores_collected_at_and_notes_truncated_source(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {"삼성전자": [_item("삼성전자 기사")]})
    naver.truncated = True  # 쪽 수 상한에서 멈춘 `naver`가 남기는 표시
    finnhub = FakeNewsSource("finnhub", {"AAPL": [_item("AAPL jumps")]})
    _register(monkeypatch, config, naver, finnhub)
    kr_id = _add_symbol(session, "005930", name="삼성전자")
    us_id = _add_symbol(session, "AAPL", Market.US)

    # 한국 시각으로 넘겨도 수집 시각은 UTC의 같은 순간이다
    result = news.collect(context, NOW.astimezone(dt.timezone(dt.timedelta(hours=9))))

    assert result == JobResult(
        row_count=2, adapters=("naver", "finnhub"), notes=("뉴스 더 있을 수 있음: KR:005930",)
    )
    for symbol_id in (kr_id, us_id):
        (row,) = _stored(session, symbol_id)
        assert (row.published_at, row.collected_at) == (PUBLISHED, NOW)


def test_collect_format_changed_keeps_raw_response(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {})
    naver.errors["삼성전자"] = FormatChangedError(
        "naver", "news", "items 없음", raw_response='{"total": 0}'
    )
    _register(monkeypatch, config, naver)
    _add_symbol(session, "005930", name="삼성전자")

    result = news.collect(context, NOW)

    assert result == JobResult(
        failed_targets=("KR:005930",),
        adapters=("naver",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response='{"total": 0}',
        format_changes=(FormatChange("naver", "items 없음"),),
    )


def test_collect_switch_on_format_changed_keeps_the_trace(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {})
    naver.errors["삼성전자"] = FormatChangedError(
        "naver", "news", "items 없음", raw_response="원본"
    )
    other = FakeNewsSource("other", {"삼성전자": [_item("삼성전자 기사")]})
    _register(monkeypatch, config, naver, other)
    symbol_id = _add_symbol(session, "005930", name="삼성전자")
    settings.put(session, "route.news", {"KR": ["naver", "other"]})
    session.commit()

    result = news.collect(context, NOW)

    # 뒤 어댑터가 성공해 실패 대상은 없지만 형식 변경은 남는다
    assert result == JobResult(
        row_count=1,
        adapters=("naver", "other"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("naver", "items 없음"),),
    )
    assert len(_stored(session, symbol_id)) == 1


def test_collect_targets_active_watch_stocks_only(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    naver = FakeNewsSource("naver", {})
    finnhub = FakeNewsSource("finnhub", {})
    _register(monkeypatch, config, naver, finnhub)
    _add_symbol(session, "005930", name="삼성전자")
    _add_symbol(session, "069500", kind=SymbolKind.ETF, name="KODEX 200")
    _add_symbol(session, "KOSPI", kind=SymbolKind.INDEX)
    _add_symbol(session, "000660", is_active=False)
    _add_symbol(session, "035420", is_watch=False)
    _add_symbol(session, "AAPL", Market.US)
    _add_symbol(session, "SPY", Market.US, kind=SymbolKind.ETF)

    assert news.collect(context, NOW) == JobResult(adapters=("naver", "finnhub"))
    assert [query for query, _ in naver.calls] == ["삼성전자"]
    assert [query for query, _ in finnhub.calls] == ["AAPL"]


def test_collect_skips_market_without_available_adapter(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    naver = FakeNewsSource("naver", {}, available=False)
    finnhub = FakeNewsSource("finnhub", {"AAPL": [_item("AAPL jumps")]})
    _register(monkeypatch, config, naver, finnhub)
    _add_symbol(session, "005930", name="삼성전자")
    _add_symbol(session, "AAPL", Market.US)

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.news"):
        result = news.collect(context, NOW)

    # 미설정인 시장은 실패가 아니고, 다른 시장은 그대로 받는다
    assert result == JobResult(row_count=1, adapters=("finnhub",))
    assert naver.calls == []
    assert "뉴스 KR 건너뜀" in caplog.text

    _register(monkeypatch, config, naver)  # 두 시장 모두 받을 어댑터가 없다
    assert news.collect(context, NOW) == JobResult()
