import pytest
from sqlalchemy.orm import Session

from alpha_desk import domain, settings
from alpha_desk.seed import MACRO_SERIES


def test_get_without_row_returns_default(session: Session) -> None:
    assert settings.get(session, "retention.collect_run_days") is None


def test_get_default_is_a_copy(session: Session) -> None:
    releases = settings.get(session, "event.releases")
    releases[0]["related"].append("DXY")
    releases.pop()
    settings.get(session, "route.daily_bars")["KR"].append("yahoo")

    assert len(settings.DEFAULTS["event.releases"]) == 5
    assert settings.DEFAULTS["event.releases"][0]["related"] == ["US_CPI", "US_BOND_10Y"]
    assert settings.DEFAULTS["route.daily_bars"]["KR"] == ["kiwoom"]
    assert settings.get(session, "event.releases") == settings.DEFAULTS["event.releases"]


def test_put_then_get_returns_value(session: Session) -> None:
    settings.put(session, "retention.collect_run_days", 30)
    session.commit()
    assert settings.get(session, "retention.collect_run_days") == 30
    settings.put(session, "retention.collect_run_days", None)
    session.commit()
    assert settings.get(session, "retention.collect_run_days") is None


def test_unknown_key_raises(session: Session) -> None:
    with pytest.raises(KeyError):
        settings.get(session, "no.such.key")
    with pytest.raises(KeyError):
        settings.put(session, "no.such.key", 1)


def test_m2_defaults(session: Session) -> None:
    assert settings.get(session, "backfill.years") == 5
    assert settings.get(session, "route.daily_bars") == {
        "KR": ["kiwoom"],
        "US": ["kiwoom", "yahoo"],
        "US_INDEX": ["yahoo"],
    }
    assert settings.get(session, "route.investor_flows") == {"KR": ["kiwoom"]}


def test_m3_defaults(session: Session) -> None:
    routes = {"KR": ["dart"], "US": ["edgar"]}
    assert settings.get(session, "route.disclosures") == routes
    assert settings.get(session, "route.financials") == routes
    assert settings.get(session, "backfill.disclosure_days") == 365
    assert settings.get(session, "disclosure.exclude") == {
        "dart": ["임원ㆍ주요주주특정증권등소유상황보고서"],
    }
    # 미국은 받을 서식을 정한다. 국내(`dart`)는 목록이 없어 모두 받는다
    assert settings.get(session, "disclosure.include") == {
        "edgar": [
            "10-K",
            "10-Q",
            "8-K",
            "SCHEDULE 13D",
            "SCHEDULE 13G",
            "SC 13D",
            "SC 13G",
            "DEF 14A",
            "S-1",
            "S-3",
            "S-4",
            "6-K",
            "20-F",
            "40-F",
        ],
    }


def test_m4_defaults(session: Session) -> None:
    assert settings.get(session, "event.upcoming_days") == 60
    assert settings.get(session, "event.past_days") == 30
    assert settings.get(session, "event.briefing_days") == 7
    # 작업 시각은 `scheduler.JOBS`에 있어 `schedule.*`는 설정에 두지 않는다
    assert not [key for key in settings.DEFAULTS if key.startswith("schedule.")]


def test_m5_defaults(session: Session) -> None:
    assert settings.get(session, "alert.move_pct") == 5
    assert settings.get(session, "alert.disclosure_max_age_hours") == 72
    assert settings.get(session, "alert.table_emoji") is True
    settings.put(session, "alert.table_emoji", False)
    session.commit()
    assert settings.get(session, "alert.table_emoji") is False


def test_m6_defaults(session: Session) -> None:
    assert settings.get(session, "route.news") == {"KR": ["naver"], "US": ["finnhub"]}
    assert settings.get(session, "briefing.news_per_symbol") == 5
    assert settings.get(session, "retention.news_days") == 90
    assert settings.get(session, "news.aliases") == {}
    settings.put(session, "news.aliases", {"US:GOOGL": ["Google"]})
    settings.put(session, "retention.news_days", None)
    session.commit()
    assert settings.get(session, "news.aliases") == {"US:GOOGL": ["Google"]}
    assert settings.get(session, "retention.news_days") is None
    assert settings.DEFAULTS["news.aliases"] == {}


def test_m7_defaults(session: Session) -> None:
    # DB 명세 4절, 주도 섹터 명세 7절의 초기값
    expected = {
        "route.sectors": {"KR": ["kiwoom"]},
        "leading.periods": [20, 60],
        "leading.top_n": 5,
        "leading.keep_rank": 8,
        "leading.min_members": 3,
        "leading.overlap_pct": 50,
        "leading.candidate_count": 20,
        "leading.benchmark": {"KR": "KOSPI", "US": "SPX"},
        "leading.stock_pool": 5,
        "leading.stocks_per_sector": 3,
        "strong.top_n": 5,
    }
    assert {key: settings.get(session, key) for key in expected} == expected
    m7_keys = [key for key in settings.DEFAULTS if key.startswith(("leading.", "strong."))]
    assert sorted(m7_keys) == sorted(key for key in expected if key != "route.sectors")
    for code in expected["leading.benchmark"]:
        domain.Market(code)
    # 받은 초기값을 고쳐도 초기값 표는 그대로다
    settings.get(session, "leading.periods").append(120)
    assert settings.DEFAULTS["leading.periods"] == [20, 60]
    settings.put(session, "leading.min_members", 5)
    session.commit()
    assert settings.get(session, "leading.min_members") == 5


def test_m4_event_releases_default(session: Session) -> None:
    releases = settings.get(session, "event.releases")
    fields = ["key", "title", "adapter", "source_code", "importance", "related", "note"]
    assert all(list(release) == fields for release in releases)
    rows = [tuple(release.values()) for release in releases]
    assert [row[:5] for row in rows] == [
        ("cpi", "미국 소비자물가", "bls", "Consumer Price Index", "high"),
        ("employment", "미국 고용 보고서", "bls", "Employment Situation", "high"),
        ("gdp", "미국 GDP", "bea", "Gross Domestic Product", "normal"),
        ("pce", "미국 개인소비지출 물가", "bea", "Personal Income and Outlays", "normal"),
        ("retail", "미국 소매판매", "fred", "9", "normal"),
    ]
    assert [row[5] for row in rows] == [
        ["US_CPI", "US_BOND_10Y"],
        ["US_BOND_10Y", "DXY"],
        ["US_BOND_10Y"],
        ["US_BOND_10Y"],
        ["US_BOND_10Y"],
    ]
    # 시각을 주지 않는 FRED의 발표에만 기본 메모가 있다
    assert [row[6] for row in rows] == [None, None, None, None, "한국시간 22:30 (서머타임 21:30)"]


def test_m4_event_rules_default(session: Session) -> None:
    rules = {rule["key"]: rule for rule in settings.get(session, "event.rules")}
    assert list(rules) == ["kr_option_expiry", "us_option_expiry", "kr_trade"]
    common = ["key", "title", "region", "category", "importance", "related", "note"]
    assert all(list(rule)[:7] == common for rule in rules.values())
    kr_expiry = rules["kr_option_expiry"]
    assert (kr_expiry["title"], kr_expiry["region"], kr_expiry["category"]) == (
        "한국 옵션 만기일",
        "KR",
        "market",
    )
    assert (kr_expiry["nth"], kr_expiry["weekday"], kr_expiry["importance"]) == (2, "thu", "normal")
    # 3·6·9·12월은 동시만기일이고 핵심이다
    assert kr_expiry["quarter_end"] == {"title": "한국 선물·옵션 동시만기일", "importance": "high"}
    us_expiry = rules["us_option_expiry"]
    assert (us_expiry["title"], us_expiry["region"]) == ("미국 옵션 만기일", "US")
    assert (us_expiry["nth"], us_expiry["weekday"]) == (3, "fri")
    assert "quarter_end" not in us_expiry
    trade = rules["kr_trade"]
    assert (trade["title"], trade["region"], trade["category"], trade["day"]) == (
        "한국 수출입동향",
        "KR",
        "data",
        1,
    )


def test_m4_event_settings_use_known_values(session: Session) -> None:
    codes = {row[0] for row in MACRO_SERIES}
    items = settings.get(session, "event.releases") + settings.get(session, "event.rules")
    for item in items:
        domain.Importance(item["importance"])
        assert set(item["related"]) <= codes
    for rule in settings.get(session, "event.rules"):
        domain.Region(rule["region"])
        domain.EventCategory(rule["category"])
