"""ETF component codes matched by name (TS v0.53.2 ``core/etfComponents.ts``).

Names, codes and prices follow the CLI's live answers of 2026-10-27 / 2026-11-13; the
cases mirror ``tests/unit/etfComponents.test.ts`` and ``tests/fixtures/etfCases.ts`` in
the TS repo. Every matching test runs through both drivers (the ``fill`` fixture).
"""

from __future__ import annotations

import copy
import datetime as dt
from typing import Any

import anyio
import pytest

from gangtise_openapi._errors import ApiError
from gangtise_openapi._etf_components import (
    AsyncCodeLookup,
    CodeLookup,
    _Fill,
    _Quote,
    _TableSearch,
    fill_component_codes,
    fill_component_codes_async,
)

Listing = tuple  # (code, name) or (code, name, category)
Bar = tuple  # (date, close) or (date, close, change)

# Regression tests for evidence the CLI (v0.54.0) still misreads: the SDK matches the
# CLI, and these expectations wait for the upstream fix.
XFAIL_CLI = pytest.mark.xfail(strict=True, reason="与 CLI v0.54.0 行为一致，待上游统一修复")  # noqa: RUF001

# Quotes are of the trading day after the fixtures' last daily bars (10-27):
# [previous close, latest] — a third element is the quote's date (None: a quote
# without one).
QUOTE_DATE = "2026-10-28"


class _Api:
    """A fake lookup: search hits per keyword, quote prices per code, daily closes.
    ``history=None`` is a lookup that brings no daily closes."""

    def __init__(
        self,
        search: dict[str, list[Listing]],
        prices: dict[str, list[Any]] | None = None,
        *,
        fail_search: str | None = None,
        fail_quote: str | None = None,
        quote_date: str | None = QUOTE_DATE,
        history: dict[str, list[Bar]] | None = None,
        shown: dict[str, list[Any]] | None = None,
        unquoted: tuple[str, ...] = (),
        quotes_error: Exception | None = None,
        closes_error: Exception | None = None,
    ) -> None:
        self.search_hits = search
        self.prices = prices or {}
        self.fail_search = fail_search
        self.fail_quote = fail_quote
        self.quote_date = quote_date
        self.history = history
        # Quotes for listings ``prices`` does not quote itself (see ``showing``).
        self.shown = shown or {}
        self.unquoted = unquoted
        self.quotes_error = quotes_error
        self.closes_error = closes_error
        self.searched: list[str] = []
        self.quoted: list[list[str]] = []
        self.asked: list[list[str]] = []
        self.windows: list[tuple[str, str]] = []

    def but(self, **changes: Any) -> _Api:
        api = copy.copy(self)
        for key, value in changes.items():
            setattr(api, key, value)
        api.searched, api.quoted, api.asked, api.windows = [], [], [], []
        return api

    def search(self, keyword: str) -> list[dict[str, Any]]:
        self.searched.append(keyword)
        if keyword == self.fail_search:
            raise RuntimeError("search failed")
        return [
            {"gtsCode": hit[0], "gtsName": hit[1], "category": hit[2] if len(hit) > 2 else "stock"}
            for hit in self.search_hits.get(keyword, [])
        ]

    def quotes(self, codes: list[str]) -> dict[str, _Quote]:
        self.quoted.append(list(codes))
        if self.quotes_error is not None:
            raise self.quotes_error
        # The quote answers 120001 for the whole batch when one code is unknown.
        if self.fail_quote and self.fail_quote in codes:
            raise ApiError("证券代码无效", code="120001")
        out: dict[str, _Quote] = {}
        for code in codes:
            price = self.prices.get(code, self.shown.get(code))
            if price is None or code in self.unquoted:
                continue
            out[code] = _Quote(
                previous=price[0],
                latest=price[1] if len(price) > 1 else None,
                date=price[2] if len(price) > 2 else self.quote_date,
            )
        return out

    def closes(self, codes: list[str], start: str, end: str) -> dict[str, list[Bar]]:
        self.asked.append(list(codes))
        self.windows.append((start, end))
        if self.closes_error is not None:
            raise self.closes_error
        history = self.history or {}
        return {code: list(history[code]) for code in codes if code in history}


class _AsyncApi:
    """The same fake behind async methods."""

    def __init__(self, api: _Api) -> None:
        self.api = api

    async def search(self, keyword: str) -> list[dict[str, Any]]:
        return self.api.search(keyword)

    async def quotes(self, codes: list[str]) -> dict[str, _Quote]:
        return self.api.quotes(codes)

    async def closes(self, codes: list[str], start: str, end: str) -> dict[str, list[Bar]]:
        return self.api.closes(codes, start, end)


def _fill_sync(rows: list[Any], api: _Api) -> tuple[list[Any], list[dict[str, Any]]]:
    return fill_component_codes(_Fill(rows), api, concurrency=5).result()  # type: ignore[arg-type]


async def _fill_async(rows: list[Any], api: _Api) -> tuple[list[Any], list[dict[str, Any]]]:
    filled = await fill_component_codes_async(_Fill(rows), _AsyncApi(api), concurrency=5)  # type: ignore[arg-type]
    return filled.result()


@pytest.fixture(params=["sync", "async"])
def fill(request: pytest.FixtureRequest) -> Any:
    """``fill(rows, api)`` → (rows, unresolved), through the sync or the async driver."""
    if request.param == "sync":
        return _fill_sync
    return lambda rows, api: anyio.run(_fill_async, rows, api)


def row(fund_code: str, serial: int, name: str, close: float | None) -> dict[str, Any]:
    return {"fundCode": fund_code, "serialNumber": serial, "componentName": name, "close": close}


def with_change(fund_code: str, serial: int, name: str, close: float, change: float) -> dict:
    return {**row(fund_code, serial, name, close), "pctChange": change}


def codes_of(rows: list[Any]) -> list[Any]:
    return [r.get("componentCode") for r in rows]


def lookup(
    search: dict[str, list[Listing]], prices: dict[str, list[Any]] | None = None, **kw: Any
) -> _Api:
    return _Api(search, prices, **kw)


def with_closes(api: _Api, history: dict[str, list[Bar]]) -> _Api:
    return api.but(history=history)


# `bars` with earlier sessions in front, at closes no row here has, up to `n` sessions:
# where no list day is known for its market, a listing is ruled out only when its bars
# hold four.
PAD_DAYS = ["2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16"]


def sessions(bars: list[Bar], n: int = 4) -> list[Bar]:
    pad = [
        (day, round(bars[0][1] * (0.9 - i * 0.01), 2))
        for i, day in enumerate(PAD_DAYS[: max(0, n - len(bars))])
    ]
    return [*pad, *bars]


def next_weekday(day: str) -> str:
    date = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    while date.weekday() >= 5:
        date += dt.timedelta(days=1)
    return date.isoformat()


def _bar(day: str, close: float, change: float | None) -> Bar:
    return (day, close) if change is None else (day, close, change)


def shown(history: Any) -> tuple[dict[str, list[Bar]], dict[str, list[float]]]:
    """A listing's closes as a lookup brings them on QUOTE_DATE: four sessions at least,
    running up to the session before that day — the sessions added, in front and behind,
    at closes no row has — each with its change, and a quote of that day: the previous
    close the last bar's, the latest price one no row has."""
    bars: dict[str, list[Bar]] = {}
    quotes: dict[str, list[float]] = {}
    for code, series in dict(history).items():
        full = sessions(series)
        day, k = next_weekday(full[-1][0]), 1
        while day < QUOTE_DATE:
            full.append((day, round(series[-1][1] * (1 + 0.0137 * k), 3)))
            day, k = next_weekday(day), k + 1
        out = []
        for n, bar in enumerate(full):
            change = bar[2] if len(bar) > 2 and bar[2] is not None else None
            if change is None and n:
                change = (bar[1] / full[n - 1][1] - 1) * 100
            out.append(_bar(bar[0], bar[1], change))
        bars[code] = out
        close = full[-1][1]
        quotes[code] = [close, round(close * 1.0123, 3)]
    return bars, quotes


def showing(api: _Api, history: Any) -> _Api:
    """`api` with those closes, and those quotes for the listings it does not quote."""
    bars, quotes = shown(history)
    return api.but(history=bars, shown=quotes)


def barred(api: _Api, prices: dict[str, list[float]]) -> _Api:
    """A four-session bar series for each quoted listing, ending at the quote's previous
    close."""
    return with_closes(
        api, {code: sessions([("2026-10-27", p[0])]) for code, p in prices.items() if p[0] > 0}
    )


DOWN = ApiError("服务故障", code="999999")
AH_MOBILE = [("600941.SH", "中国移动"), ("00941.HK", "中国移动")]
MOBILE_PRICES = {"600941.SH": [101.3, 100.7], "00941.HK": [77.3, 78.1]}


# ---- matching ----


@pytest.mark.parametrize("order", [[77.3, 101.3], [101.3, 77.3]])
def test_tells_the_a_and_h_rows_of_one_name_apart_by_price_whichever_comes_first(fill, order):
    api = barred(lookup({"中国移动": AH_MOBILE}, MOBILE_PRICES), MOBILE_PRICES)
    rows, unresolved = fill(
        [row("517180.SH", i + 1, "中国移动", c) for i, c in enumerate(order)], api
    )
    assert codes_of(rows) == ["00941.HK" if c == 77.3 else "600941.SH" for c in order]
    assert unresolved == []


def test_takes_the_confirmed_listing_and_puts_component_code_after_serial_number(fill):
    prices = {
        "00939.HK": [9.92, 9.95],
        "601939.SH": [9.1, 9.2],
        "01810.HK": [26.9, 27.1],
        "81810.HK": [24.6, 24.8],
    }
    api = lookup(
        {
            "建设银行": [("00939.HK", "建设银行"), ("601939.SH", "建设银行")],
            "小米集团": [
                ("01810.HK", "小米集团-W"),
                ("81810.HK", "小米集团-WR"),
                ("XC180001.SH", "小米集团-D", "dr"),
            ],
        },
        prices,
    )
    rows, _ = fill(
        [row("159920.SZ", 4, "建设银行", 9.92), row("159920.SZ", 5, "小米集团", 26.9)],
        barred(api, prices),
    )
    assert codes_of(rows) == ["00939.HK", "01810.HK"]
    assert list(rows[0]) == ["fundCode", "serialNumber", "componentCode", "componentName", "close"]


def test_searches_a_padded_name_without_its_spaces(fill):
    api = lookup({"五粮液": [("000858.SZ", "五粮液")]}, {"000858.SZ": [75.63, 75.1]})
    rows, _ = fill([row("510300.SH", 9, "五 粮 液", 75.63)], api)
    assert api.searched == ["五粮液"]
    assert codes_of(rows) == ["000858.SZ"]


def test_an_exact_name_in_the_etfs_market_stands_when_no_price_agrees_never_a_prefix(fill):
    # Ex-dividend day: the previous close is adjusted (9.25), the component list keeps 9.55.
    api = lookup(
        {
            "上海银行": [("601229.SH", "上海银行"), ("212480009.IB", "24上海银行债01", "bond")],
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "中海油": [("601808.SH", "中海油服"), ("02883.HK", "中海油田服务")],
        },
        {
            "601229.SH": [9.25, 9.45],
            "600519.SH": [1335, 1349.98],
            "601808.SH": [14.6, 14.7],
            "02883.HK": [7.5, 7.6],
        },
    )
    rows3 = [
        row("510300.SH", 1, "贵州茅台", 1349.98),
        row("510300.SH", 2, "上海银行", 9.55),
        row("510300.SH", 3, "中海油", 20.1),
    ]
    # 中海油's prefix candidates trade in two markets; their recent closes rule both out.
    closes = {
        "601808.SH": sessions([("2026-10-27", 14.6)]),
        "02883.HK": sessions([("2026-10-27", 7.5)]),
    }
    rows, unresolved = fill(rows3, with_closes(api, closes))
    assert codes_of(rows) == ["600519.SH", "601229.SH", None]
    assert unresolved == [{"fundCode": "510300.SH", "serialNumber": 3, "componentName": "中海油"}]
    # Without daily closes 中海油's listings are not ruled out: the ETF could hold both
    # markets, and no name stands.
    assert codes_of(fill(rows3, api)[0]) == ["600519.SH", None, None]


def test_a_name_match_outside_the_etfs_market_does_not_stand_on_the_name_alone(fill):
    # A Hong Kong ETF's 中国石化 row is the H share, which the search lists as
    # 中国石油化工股份.
    api = lookup(
        {
            "中国石化": [("600028.SH", "中国石化")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "汇丰控股": [("00005.HK", "汇丰控股")],
        },
        {"600028.SH": [5.56, 5.51], "00700.HK": [386.4, 390], "00005.HK": [120, 121]},
    )
    rows, _ = fill(
        [
            row("159920.SZ", 1, "腾讯控股", 386.4),
            row("159920.SZ", 2, "汇丰控股", 120),
            row("159920.SZ", 3, "中国石化", 4.64),
        ],
        api,
    )
    assert codes_of(rows) == ["00700.HK", "00005.HK", None]


def test_a_price_confirmed_listing_goes_to_its_row_before_a_same_name_row_takes_it(fill):
    # The H row (中国建筑国际, 8.44) is not found under this name; the A row's price
    # confirms 601668.SH.
    api = lookup({"中国建筑": [("601668.SH", "中国建筑")]}, {"601668.SH": [4.58, 4.6]})
    rows, _ = fill(
        [row("517180.SH", 1, "中国建筑", 8.44), row("517180.SH", 2, "中国建筑", 4.58)], api
    )
    assert codes_of(rows) == [None, "601668.SH"]


def test_matches_a_longer_hong_kong_name_by_prefix_when_the_price_confirms_it(fill):
    prices = {
        "002594.SZ": [82.4, 82.01],
        "00285.HK": [22.58, 22.3],
        "01211.HK": [70.8, 70.05],
        "00700.HK": [386.4, 390],
    }
    api = lookup(
        {
            "比亚迪": [
                ("002594.SZ", "比亚迪"),
                ("00285.HK", "比亚迪电子"),
                ("01211.HK", "比亚迪股份"),
            ],
            "腾讯控股": [("00700.HK", "腾讯控股")],
        },
        prices,
    )
    rows, _ = fill(
        [row("159920.SZ", 1, "腾讯控股", 386.4), row("159920.SZ", 2, "比亚迪", 70.8)],
        barred(api, prices),
    )
    assert codes_of(rows) == ["00700.HK", "01211.HK"]


def test_asks_for_a_us_ticker_with_its_exchange_suffix_when_the_search_finds_it_elsewhere(fill):
    api = lookup(
        {
            "TRI": [("TRI.LON", "Trifast")],
            "TRI.O": [("TRI.O", "汤森路透"), ("ITRI.O", "埃创")],
            "NVDA": [("NVDA.O", "英伟达")],
        },
        {"TRI.O": [122.08, 121], "NVDA.O": [216, 218]},
    )
    rows, _ = fill([row("513100.SH", 1, "NVDA", 216), row("513100.SH", 2, "TRI", 122.08)], api)
    assert codes_of(rows) == ["NVDA.O", "TRI.O"]
    assert sorted(api.searched) == ["NVDA", "TRI", "TRI.N", "TRI.O"]


def test_quotes_no_bond_and_takes_the_bond_listed_on_the_etfs_own_exchange(fill):
    # 26国债08 has one listing, which shows the ETF holds Shanghai/Shenzhen/Beijing bonds.
    api = lookup(
        {
            "26国债15": [("802615.BJ", "26国债15", "bond"), ("019848.SH", "26国债15", "bond")],
            "26国债08": [("019834.SH", "26国债08", "bond")],
        },
        {},
    )
    rows, _ = fill(
        [row("511010.SH", 1, "26国债15", 100.264), row("511010.SH", 2, "26国债08", 100.746)], api
    )
    assert codes_of(rows) == ["019848.SH", "019834.SH"]
    assert api.quoted == []


def test_leaves_cash_lines_and_unmatched_names_none_and_a_row_with_a_code_untouched(fill):
    api = lookup({"申赎现金": [], "黄金9999": []}, {})
    carried = {
        "fundCode": "510300.SH",
        "serialNumber": 1,
        "componentCode": "600519",
        "componentName": "贵州茅台",
        "close": 1,
    }
    rows, unresolved = fill(
        [carried, row("510300.SH", 2, "申赎现金", None), row("518880.SH", 1, "黄金9999", None)], api
    )
    assert rows[0] is carried
    assert codes_of(rows) == ["600519", None, None]
    assert [u["componentName"] for u in unresolved] == ["申赎现金", "黄金9999"]
    assert sorted(api.searched) == ["申赎现金", "黄金9999"]


def test_isolates_a_code_the_quote_rejects_instead_of_losing_its_whole_batch(fill):
    api = lookup(
        {"中国移动": AH_MOBILE, "某某控股": [("00001.HK", "某某控股")]},
        MOBILE_PRICES,
        fail_quote="00001.HK",
    )
    api = barred(api, MOBILE_PRICES)
    rows, _ = fill(
        [
            row("517180.SH", 1, "某某控股", 5),
            row("517180.SH", 2, "中国移动", 77.3),
            row("517180.SH", 3, "中国移动", 101.3),
        ],
        api,
    )
    # The pair still gets its prices; the rejected code has none, and in an A+H ETF a row
    # its price cannot place stays null.
    assert codes_of(rows) == [None, "00941.HK", "600941.SH"]
    assert len(api.quoted) > 1


AH_SEARCH = {
    "龙源电力": [("001289.SZ", "龙源电力"), ("00916.HK", "龙源电力")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    "中国石油": [("601857.SH", "中国石油")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "贵州茅台": [("600519.SH", "贵州茅台")],
}


def test_an_ah_name_stays_none_unless_the_other_listings_closes_rule_it_out(fill):
    failing = lookup(AH_SEARCH, {}, quotes_error=DOWN)
    mixed, _ = fill(
        [
            row("517180.SH", 1, "中国石油", 13.38),
            row("517180.SH", 2, "华润啤酒", 19.48),
            row("517180.SH", 70, "龙源电力", 5.065),
        ],
        failing,
    )
    assert codes_of(mixed) == [None, None, None]
    # 招商银行 could be the H share: 贵州茅台 alone does not make the ETF an A-share one.
    pure = [row("510300.SH", 1, "贵州茅台", 1349.98), row("510300.SH", 5, "招商银行", 42.5)]
    assert codes_of(fill(pure, failing)[0]) == [None, None]
    # With the quote down no day after the bars is covered: no listing is ruled out.
    quote_down = with_closes(failing, {"03968.HK": sessions([("2026-10-27", 39.0)])})
    assert codes_of(fill(pure, quote_down)[0]) == [None, None]
    # Quoted: the H share's bars and quote cover its recent sessions, none at 42.5. The A
    # share is ex-dividend (its previous close adjusted) and has no bars, so no price
    # confirms it, and the name stands in what is now an A-share ETF.
    quoted = lookup(
        AH_SEARCH,
        {"600519.SH": [1335, 1349.98], "600036.SH": [42.0, 42.2], "03968.HK": [39.0, 39.2]},
    )
    ruled_out = with_closes(
        quoted, {"03968.HK": sessions([("2026-10-26", 38.8), ("2026-10-27", 39.0)])}
    )
    assert codes_of(fill(pure, ruled_out)[0]) == ["600519.SH", "600036.SH"]


@pytest.mark.parametrize("mobile_a", [[0, 0], [99.9, 100.7]])
def test_in_a_two_market_etf_a_row_stays_none_when_its_price_decides_nothing(fill, mobile_a):
    # 中国移动 is the A row: suspended (quote 0) or ex-dividend (quote off the list), and the
    # H quote is missing. Neither says which listing the row is.
    api = lookup(
        {
            "中国移动": AH_MOBILE,
            "中国石油": [("601857.SH", "中国石油")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
        },
        {"600941.SH": mobile_a, "601857.SH": [13.38, 13.2], "00291.HK": [19.48, 19.6]},
    )
    rows, unresolved = fill(
        [
            row("517180.SH", 1, "中国石油", 13.38),
            row("517180.SH", 2, "华润啤酒", 19.48),
            row("517180.SH", 3, "中国移动", 101.3),
        ],
        api,
    )
    assert codes_of(rows) == ["601857.SH", "00291.HK", None]
    assert [u["componentName"] for u in unresolved] == ["中国移动"]


def test_a_listing_in_a_market_the_prices_never_confirmed_does_not_stand_on_the_name(fill):
    # The search found only London's TRI (Trifast); the Nasdaq ETF's other rows are US.
    api = lookup(
        {"NVDA": [("NVDA.O", "英伟达")], "TRI": [("TRI.LON", "Trifast")]}, {"NVDA.O": [216, 218]}
    )
    rows, _ = fill([row("513100.SH", 1, "NVDA", 216), row("513100.SH", 2, "TRI", 122.08)], api)
    assert codes_of(rows) == ["NVDA.O", None]


def test_a_price_counts_only_when_it_is_the_rows_own(fill):
    # The H quote is missing; 紫金矿业's A share (27.85) is close to the H row (27.74) by
    # chance. Not confirmed by it, the row falls to the name once the A share's recent
    # closes rule it out — in a Hong Kong ETF the H share. With too few of them, or none,
    # the row could be either and stays null.
    api = lookup(
        {
            "紫金矿业": [("02899.HK", "紫金矿业"), ("601899.SH", "紫金矿业")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
        },
        {"00700.HK": [386.4, 390], "601899.SH": [27.47, 27.85]},
    )
    rows2 = [row("159920.SZ", 1, "腾讯控股", 386.4), row("159920.SZ", 2, "紫金矿业", 27.74)]
    a_bars = [("2026-10-26", 27.47), ("2026-10-27", 27.85)]
    assert codes_of(fill(rows2, with_closes(api, {"601899.SH": sessions(a_bars)}))[0]) == [
        "00700.HK",
        "02899.HK",
    ]
    assert codes_of(fill(rows2, with_closes(api, {"601899.SH": a_bars}))[0]) == ["00700.HK", None]
    assert codes_of(fill(rows2, api)[0]) == ["00700.HK", None]


NAMES16 = [f"名称{i}" for i in range(16)]
SEARCH16 = {name: [(f"{600000 + i}.SH", name)] for i, name in enumerate(NAMES16)}
ROWS16 = [row("510300.SH", i, name, 1) for i, name in enumerate(NAMES16)]


@pytest.mark.parametrize("code", ["999999", "429"])
def test_a_failed_quote_batch_is_sent_once_unless_it_failed_on_120001(fill, code):
    api = lookup(SEARCH16, {}, quotes_error=ApiError("x", code=code))
    fill(ROWS16, api)
    assert len(api.quoted) == 1


class _Splitting(_Api):
    def quotes(self, codes: list[str]) -> dict[str, _Quote]:
        self.quoted.append(list(codes))
        if "600003.SH" in codes:
            raise ApiError("证券代码无效", code="120001")
        return {c: _Quote(previous=1) for c in codes}


def test_a_batch_failing_on_120001_is_halved_until_the_bad_code_is_alone(fill):
    api = _Splitting(SEARCH16, {})
    rows, _ = fill(ROWS16, api)
    # The rejected code has no price; in an ETF of one market its exact name stands.
    assert len([c for c in codes_of(rows) if c]) == 16
    # 16 → 8 + 8 → 4 + 4 → 2 + 2 → 1 + 1, each half after the other.
    assert [len(batch) for batch in api.quoted] == [16, 8, 4, 2, 2, 1, 1, 4, 8]


@pytest.mark.parametrize("given", [None, ""])
def test_fills_a_row_answered_with_a_none_or_empty_code_once_after_serial_number(fill, given):
    api = lookup({"贵州茅台": [("600519.SH", "贵州茅台")]}, {"600519.SH": [1335, 1349.98]})
    source = {
        "fundCode": "510300.SH",
        "serialNumber": 1,
        "componentCode": given,
        "componentName": "贵州茅台",
        "close": 1349.98,
    }
    rows, unresolved = fill([source], api)
    assert rows[0] == {**source, "componentCode": "600519.SH"}
    assert list(rows[0]) == ["fundCode", "serialNumber", "componentCode", "componentName", "close"]
    assert unresolved == []


def test_passes_rows_that_are_not_objects_through(fill):
    api = lookup({"贵州茅台": [("600519.SH", "贵州茅台")]}, {"600519.SH": [1349.98]})
    rows, _ = fill([None, row("510300.SH", 1, "贵州茅台", 1349.98)], api)
    assert rows[0] is None
    assert rows[1]["componentCode"] == "600519.SH"


LAG_SEARCH = {
    "中国移动": AH_MOBILE,
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "中国铁建": [("601186.SH", "中国铁建"), ("01186.HK", "中国铁建")],
}
LAG_HISTORY = {
    code: sessions(bars)
    for code, bars in {
        "601186.SH": [("2026-10-23", 6.11), ("2026-10-26", 6.11), ("2026-10-27", 6.11)],
        "01186.HK": [
            ("2026-10-22", 4.3),
            ("2026-10-23", 4.4),
            ("2026-10-26", 4.5),
            ("2026-10-27", 4.6),
        ],
        "600941.SH": [("2026-10-23", 99.14), ("2026-10-26", 101.3), ("2026-10-27", 100.7)],
        "00941.HK": [("2026-10-23", 77.1), ("2026-10-26", 77.3), ("2026-10-27", 78.1)],
        "601857.SH": [("2026-10-23", 12.75), ("2026-10-26", 13.38), ("2026-10-27", 13.2)],
        "601088.SH": [("2026-10-23", 38.1), ("2026-10-26", 38.6), ("2026-10-27", 38.4)],
        "00291.HK": [("2026-10-26", 19.3), ("2026-10-27", 19.48)],
    }.items()
}
LAG_PRICES = {
    "600941.SH": [100.7, 100.7],
    "00941.HK": [78.1, 78.1],
    "601857.SH": [13.2, 13.2],
    "601088.SH": [38.4, 38.4],
    "00291.HK": [19.48, 19.48],
    "01186.HK": [4.6, 4.62],
    "601186.SH": [0, 0],
}


def test_checks_a_list_whose_prices_lag_the_quote_against_the_closes_of_their_day(fill):
    # 517180.SH's 10-28 list carried 10-26 closes for its A shares (its H shares were
    # current); the quote has moved on to 10-27. 中国铁建's A share has not traded since
    # 10-23 (suspended): its bars repeat that close and its quote carries no price.
    rows = [
        row("517180.SH", 1, "中国石油", 13.38),
        row("517180.SH", 2, "中国神华", 38.6),
        row("517180.SH", 3, "中国移动", 101.3),
        row("517180.SH", 4, "中国移动", 78.1),
        row("517180.SH", 5, "华润啤酒", 19.48),
        row("517180.SH", 6, "中国铁建", 6.11),
    ]
    base = lookup(LAG_SEARCH, LAG_PRICES)
    api = with_closes(base, LAG_HISTORY)
    out, _ = fill(rows, api)
    assert codes_of(out) == [
        "601857.SH",
        "601088.SH",
        "600941.SH",
        "00941.HK",
        "00291.HK",
        "601186.SH",
    ]
    assert len(api.asked) == 1
    # The H share's bars must hold four sessions to rule it out.
    short_h = {**LAG_HISTORY, "01186.HK": [("2026-10-26", 4.5), ("2026-10-27", 4.6)]}
    assert codes_of(fill(rows, with_closes(base, short_h))[0])[5] is None
    # Two Hong Kong rows showing that market's list day (10-27) do not change that: the day
    # says which close is the sure one, and ruling a listing out takes the same sessions.
    hk_day = {**short_h, "00700.HK": [("2026-10-26", 388), ("2026-10-27", 390)]}
    quoted = lookup(
        {**LAG_SEARCH, "腾讯控股": [("00700.HK", "腾讯控股")]},
        {**LAG_PRICES, "00700.HK": [390, 391]},
        history=hk_day,
    )
    known, _ = fill([*rows, row("517180.SH", 7, "腾讯控股", 390)], quoted)
    assert codes_of(known)[5] is None
    # Without the daily closes nothing is ruled out, and the lagging rows are left to the
    # name: an A+H ETF places only the row with one listing to its name its quote confirms.
    assert codes_of(fill(rows, base)[0]) == [None, None, None, None, "00291.HK", None]


def _lagging(history: list[tuple[str, list[Bar]]], extra: dict | None = None) -> _Api:
    """An A+H ETF (华润啤酒 is Hong Kong only and current) whose A rows lag: the quote has
    moved on."""
    search = {
        "中国移动": AH_MOBILE,
        "中国石油": [("601857.SH", "中国石油")],
        "中国神华": [("601088.SH", "中国神华")],
        "华润啤酒": [("00291.HK", "华润啤酒")],
        **(extra or {}),
    }
    return showing(lookup(search, {"00291.HK": [19.48, 19.48]}), history)


MOBILE_A = row("517180.SH", 3, "中国移动", 101.3)
BEER = row("517180.SH", 2, "华润啤酒", 19.48)


def test_does_not_settle_a_lists_date_on_a_single_row(fill):
    # Only 中国石油 has a single listing with daily closes: one row says 10-26.
    api = _lagging(
        [
            ("600941.SH", [("2026-10-26", 101.3)]),
            ("00941.HK", [("2026-10-26", 77.3)]),
            ("601857.SH", [("2026-10-26", 13.38)]),
        ]
    )
    rows, _ = fill([row("517180.SH", 1, "中国石油", 13.38), BEER, MOBILE_A], api)
    assert codes_of(rows) == [None, "00291.HK", None]


def test_does_not_settle_a_markets_date_on_a_tie_between_two_days(fill):
    # 中国石油 and 中国神华 say the A shares are 10-26; 贵州茅台 and 五粮液 say 10-27.
    api = _lagging(
        [
            ("600941.SH", [("2026-10-26", 101.3)]),
            ("00941.HK", [("2026-10-26", 77.3)]),
            ("601857.SH", [("2026-10-26", 13.38)]),
            ("601088.SH", [("2026-10-26", 38.6)]),
            ("600519.SH", [("2026-10-27", 1349.98)]),
            ("000858.SZ", [("2026-10-27", 75.63)]),
        ],
        {"贵州茅台": [("600519.SH", "贵州茅台")], "五粮液": [("000858.SZ", "五粮液")]},
    )
    rows, _ = fill(
        [
            row("517180.SH", 1, "中国石油", 13.38),
            row("517180.SH", 4, "中国神华", 38.6),
            row("517180.SH", 5, "贵州茅台", 1349.98),
            row("517180.SH", 6, "五粮液", 75.63),
            BEER,
            MOBILE_A,
        ],
        api,
    )
    # 贵州茅台 and 五粮液 sit at the quote's previous close, which settles a name with one
    # listing.
    assert codes_of(rows) == [None, None, "600519.SH", "000858.SZ", "00291.HK", None]


def test_the_list_day_alone_does_not_rule_out_a_listing_at_the_close_on_another_session(fill):
    # On 10-23 the H share closed at 101.3 HKD — the A row's 10-26 price, by chance. The H
    # shares' day is 10-27, and its 10-27 close is another: that makes the A share the sure
    # one, not the H share impossible. The row's change does settle it.
    api = _lagging(
        [
            ("600941.SH", [("2026-10-23", 99.14), ("2026-10-26", 101.3)]),
            ("00941.HK", [("2026-10-23", 101.3), ("2026-10-26", 77.3), ("2026-10-27", 78.1)]),
            ("601857.SH", [("2026-10-26", 13.38)]),
            ("601088.SH", [("2026-10-26", 38.6)]),
            ("00291.HK", [("2026-10-27", 19.48)]),
            ("00700.HK", [("2026-10-27", 385.2)]),
        ],
        {"腾讯控股": [("00700.HK", "腾讯控股")]},
    )
    others = [
        row("517180.SH", 1, "中国石油", 13.38),
        row("517180.SH", 4, "中国神华", 38.6),
        BEER,
        row("517180.SH", 5, "腾讯控股", 385.2),
    ]
    settled = ["601857.SH", "601088.SH", "00291.HK", "00700.HK"]
    assert codes_of(fill([*others, MOBILE_A], api)[0]) == [*settled, None]
    # The row's change is the A share's on 10-26 (99.14 → 101.3), not the H share's on 10-23.
    changed = {**MOBILE_A, "pctChange": 2.1787}
    assert codes_of(fill([*others, changed], api)[0]) == [*settled, "600941.SH"]


@pytest.mark.parametrize("with_tencent", [False, True])
def test_does_not_rule_out_a_listing_its_quote_does_not_show_list_day_known_or_not(
    fill, with_tencent
):
    history = [
        ("600941.SH", [("2026-10-23", 99.14), ("2026-10-26", 101.3)]),
        ("00941.HK", [("2026-10-23", 77.1), ("2026-10-26", 77.3), ("2026-10-27", 78.1)]),
        ("601857.SH", [("2026-10-26", 13.38)]),
        ("601088.SH", [("2026-10-26", 38.6)]),
        ("00291.HK", [("2026-10-27", 19.48)]),
        ("00700.HK", [("2026-10-27", 385.2)]),
    ]
    api = _lagging(history, {"腾讯控股": [("00700.HK", "腾讯控股")]})
    unquoted = api.but(unquoted=("00941.HK",))
    # With 腾讯控股 the Hong Kong rows show their list day (10-27); without it, none.
    hk_rows = [BEER, row("517180.SH", 5, "腾讯控股", 385.2)] if with_tencent else [BEER]
    rows = [
        row("517180.SH", 1, "中国石油", 13.38),
        row("517180.SH", 4, "中国神华", 38.6),
        *hk_rows,
        MOBILE_A,
    ]
    assert codes_of(fill(rows, api)[0])[-1] == "600941.SH"
    assert codes_of(fill(rows, unquoted)[0])[-1] is None


# An A+H list whose A rows carry 10-20 closes and whose H rows 10-22's: the quote has moved
# on. 恒瑞医药's H row (47.44 HKD on 10-22) is within 0.05% of the A share's 10-20 close.
SPLIT_DATES: dict[str, list[Bar]] = {
    "601857.SH": [("2026-10-20", 13.38), ("2026-10-22", 13.0)],
    "601088.SH": [("2026-10-20", 38.6), ("2026-10-22", 38.0)],
    "600519.SH": [("2026-10-20", 1400), ("2026-10-22", 1420)],
    "600941.SH": [("2026-10-20", 101.3), ("2026-10-22", 100.2)],
    "00941.HK": [("2026-10-20", 77.0), ("2026-10-22", 77.3)],
    "00291.HK": [("2026-10-20", 19.0), ("2026-10-22", 19.48)],
    "00700.HK": [("2026-10-20", 380), ("2026-10-22", 385.2)],
    "00005.HK": [("2026-10-20", 118), ("2026-10-22", 120)],
    "600276.SH": [("2026-10-20", 47.45), ("2026-10-22", 48.3)],
    "01276.HK": [("2026-10-20", 46.1), ("2026-10-22", 47.44)],
    "001289.SZ": [("2026-10-20", 5.065), ("2026-10-22", 5.1)],
}
SPLIT_SEARCH = {
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "中国移动": AH_MOBILE,
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "汇丰控股": [("00005.HK", "汇丰控股")],
    "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
    "龙源电力": [("001289.SZ", "龙源电力"), ("00916.HK", "龙源电力")],
}


def _split_dates(history: dict[str, list[Bar]] = SPLIT_DATES) -> _Api:
    return showing(lookup(SPLIT_SEARCH, {}), history)


def _etf517(*rows: tuple[str, float]) -> list[dict[str, Any]]:
    return [row("517180.SH", i + 1, name, close) for i, (name, close) in enumerate(rows)]


def test_dates_each_markets_prices_on_their_own(fill):
    rows, _ = fill(
        _etf517(
            ("中国石油", 13.38),
            ("中国神华", 38.6),
            ("华润啤酒", 19.48),
            ("腾讯控股", 385.2),
            ("汇丰控股", 120),
            ("中国移动", 101.3),
        ),
        _split_dates(),
    )
    assert codes_of(rows) == [
        "601857.SH",
        "601088.SH",
        "00291.HK",
        "00700.HK",
        "00005.HK",
        "600941.SH",
    ]


def test_leaves_a_row_none_when_a_listing_it_could_be_is_undated_or_agrees_as_well(fill):
    # Two H rows date the H shares to 10-22: both of 恒瑞医药's listings agree with the H row.
    dated, _ = fill(
        _etf517(
            ("中国石油", 13.38),
            ("中国神华", 38.6),
            ("贵州茅台", 1400),
            ("华润啤酒", 19.48),
            ("腾讯控股", 385.2),
            ("恒瑞医药", 47.44),
        ),
        _split_dates(),
    )
    assert codes_of(dated) == ["601857.SH", "601088.SH", "600519.SH", "00291.HK", "00700.HK", None]
    # One H row dates nothing: the H share can be neither confirmed nor ruled out — by an
    # agreeing close (恒瑞医药), or by none at all (龙源电力's H share has no daily closes).
    undated, _ = fill(
        _etf517(
            ("中国石油", 13.38),
            ("中国神华", 38.6),
            ("贵州茅台", 1400),
            ("华润啤酒", 19.48),
            ("恒瑞医药", 47.44),
            ("龙源电力", 5.065),
        ),
        _split_dates(),
    )
    assert codes_of(undated) == ["601857.SH", "601088.SH", "600519.SH", None, None, None]


def test_leaves_a_row_none_when_a_listing_it_could_be_has_no_close_on_its_markets_day(fill):
    # Both markets are dated; 恒瑞医药's H share alone has no daily closes, and its A
    # share's 10-20 close agrees with the H row.
    api = _split_dates()
    api = api.but(history={k: v for k, v in api.history.items() if k != "01276.HK"})
    rows, _ = fill(
        _etf517(
            ("中国石油", 13.38),
            ("中国神华", 38.6),
            ("贵州茅台", 1400),
            ("华润啤酒", 19.48),
            ("腾讯控股", 385.2),
            ("恒瑞医药", 47.44),
        ),
        api,
    )
    assert codes_of(rows) == ["601857.SH", "601088.SH", "600519.SH", "00291.HK", "00700.HK", None]


@pytest.mark.parametrize("quote_h", [None, [0, 0]])
def test_does_not_take_a_quoted_listing_when_another_has_no_quote_or_quotes_zero(fill, quote_h):
    # 恒瑞医药's H row; the A share's latest price happens to agree with it.
    search = {
        "中国石油": [("601857.SH", "中国石油")],
        "华润啤酒": [("00291.HK", "华润啤酒")],
        "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
    }
    prices = {"601857.SH": [13.38, 13.2], "00291.HK": [19.48, 19.6], "600276.SH": [47.1, 47.45]}
    if quote_h:
        prices["01276.HK"] = quote_h
    rows, _ = fill(
        _etf517(("中国石油", 13.38), ("华润啤酒", 19.48), ("恒瑞医药", 47.44)),
        lookup(search, prices),
    )
    assert codes_of(rows) == ["601857.SH", "00291.HK", None]


def test_an_exact_listing_does_not_outrank_a_longer_name_without_a_price(fill):
    # 中国石油股份 (the H share's name) starts with the A row's name and quotes 0
    # (suspended): an exact name does not outrank it, and nothing rules it out.
    search = {
        "中国石油": [("601857.SH", "中国石油"), ("00857.HK", "中国石油股份")],
        "华润啤酒": [("00291.HK", "华润啤酒")],
    }
    rows2 = _etf517(("中国石油", 13.38), ("华润啤酒", 19.48))
    api = lookup(
        search, {"601857.SH": [13.38, 13.2], "00857.HK": [0, 0], "00291.HK": [19.48, 19.6]}
    )
    assert codes_of(fill(rows2, api)[0]) == [None, "00291.HK"]
    # Trading, with its recent sessions in the bars and none at 13.38, it is ruled out.
    trading = lookup(
        search, {"601857.SH": [13.38, 13.2], "00857.HK": [7.2, 7.25], "00291.HK": [19.48, 19.6]}
    )
    ruled_out = with_closes(
        trading, {"00857.HK": sessions([("2026-10-26", 7.1), ("2026-10-27", 7.2)])}
    )
    assert codes_of(fill(rows2, ruled_out)[0]) == ["601857.SH", "00291.HK"]


def test_does_not_hold_a_row_back_for_a_listing_another_rows_price_has_taken(fill):
    # The H row of 中国移动 is current (the quote's previous close, 10-27) and takes
    # 00941.HK; 00941.HK's 10-20 close happens to equal the A row's price.
    history = {
        **SPLIT_DATES,
        "600941.SH": [("2026-10-20", 101.3), ("2026-10-22", 100.2), ("2026-10-27", 100.7)],
        "00941.HK": [("2026-10-20", 101.3), ("2026-10-22", 77.3), ("2026-10-27", 78.1)],
    }
    rows, _ = fill(
        _etf517(("中国石油", 13.38), ("中国神华", 38.6), ("中国移动", 78.1), ("中国移动", 101.3)),
        _split_dates(history),
    )
    assert codes_of(rows) == ["601857.SH", "601088.SH", "00941.HK", "600941.SH"]


def test_a_name_whose_exact_listings_all_trade_in_one_market_is_a_sign_of_that_market(fill):
    # 腾讯控股 has two Hong Kong listings (the HKD and the RMB counter): the ETF holds Hong
    # Kong stocks too, so with no price to decide, the 中国移动 row is not the A share.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "腾讯控股": [("00700.HK", "腾讯控股"), ("80700.HK", "腾讯控股-R")],
        "中国移动": AH_MOBILE,
    }
    rows, _ = fill(
        [
            row("517180.SH", 1, "贵州茅台", 1349.98),
            row("517180.SH", 2, "腾讯控股", 386.4),
            row("517180.SH", 3, "中国移动", 78.1),
        ],
        lookup(search, {}, quotes_error=DOWN),
    )
    assert codes_of(rows) == [None, None, None]


@pytest.mark.parametrize("order", [[77.3, 101.3], [101.3, 77.3]])
def test_an_ah_name_no_price_decides_is_not_filled_from_the_other_rows_market(fill, order):
    search = {"贵州茅台": [("600519.SH", "贵州茅台")], "中国移动": AH_MOBILE}
    rows = [row("517180.SH", 1, "贵州茅台", 1349.98)] + [
        row("517180.SH", i + 2, "中国移动", close) for i, close in enumerate(order)
    ]
    assert codes_of(fill(rows, lookup(search, {}, quotes_error=DOWN))[0])[1:] == [None, None]


@pytest.mark.parametrize("order", [[7.2, 13.38], [13.38, 7.2]])
def test_a_longer_hong_kong_name_is_a_market_the_row_could_be_in(fill, order):
    # The H share is listed as 中国石油股份; quote and daily closes both fail.
    search = {"中国石油": [("601857.SH", "中国石油"), ("00857.HK", "中国石油股份")]}
    api = lookup(search, {}, quotes_error=DOWN, closes_error=DOWN)
    rows = [row("517180.SH", i + 1, "中国石油", close) for i, close in enumerate(order)]
    assert codes_of(fill(rows, api)[0]) == [None, None]


HENGRUI_SEARCH = {
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
}
HENGRUI_PRICES = {
    "601857.SH": [13.0, 13.1],
    "601088.SH": [38.0, 38.1],
    "00291.HK": [19.6, 19.7],
    "00700.HK": [390, 392],
    "600276.SH": [47.1, 47.44],
    "01276.HK": [48.3, 48.5],
}
HENGRUI_HISTORY = {
    "601857.SH": [("2026-10-20", 13.38), ("2026-10-22", 13.0)],
    "601088.SH": [("2026-10-20", 38.6), ("2026-10-22", 38.0)],
    "00291.HK": [("2026-10-20", 19.0), ("2026-10-22", 19.48)],
    "00700.HK": [("2026-10-20", 380), ("2026-10-22", 385.2)],
    "600276.SH": [("2026-10-20", 46.9), ("2026-10-22", 47.6)],
    "01276.HK": [("2026-10-20", 46.1), ("2026-10-22", 47.44)],
}


def test_takes_neither_listing_while_one_is_on_its_list_day_and_the_other_on_a_quote_only_day(fill):
    # The list carries A shares at 10-20 closes and H shares at 10-22's. 恒瑞医药 is the H
    # row (47.44 on 10-22); the A share's latest price is 47.44 by chance, on a day its bars
    # do not show: the quote is not taken for the A share, nor the A share ruled out.
    rows5 = _etf517(
        ("中国石油", 13.38),
        ("中国神华", 38.6),
        ("华润啤酒", 19.48),
        ("腾讯控股", 385.2),
        ("恒瑞医药", 47.44),
    )
    rows, _ = fill(rows5, showing(lookup(HENGRUI_SEARCH, HENGRUI_PRICES), HENGRUI_HISTORY))
    assert codes_of(rows) == ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]
    # The A share quoted at another price: its sessions are all shown, none at 47.44.
    moved = lookup(HENGRUI_SEARCH, {**HENGRUI_PRICES, "600276.SH": [47.1, 47.3]})
    assert codes_of(fill(rows5, showing(moved, HENGRUI_HISTORY))[0])[4] == "01276.HK"
    # Without the H share's closes nothing shows it at the row's price.
    no_h = {k: v for k, v in HENGRUI_HISTORY.items() if k != "01276.HK"}
    assert codes_of(fill(rows5, showing(moved, no_h))[0])[4] is None


def test_a_failed_lookup_leaves_the_etfs_market_unknown(fill):
    api = lookup(
        {"贵州茅台": [("600519.SH", "贵州茅台")], "中国移动": AH_MOBILE},
        {},
        fail_search="腾讯控股",
        quotes_error=DOWN,
    )
    rows, unresolved = fill(
        [
            row("517180.SH", 1, "贵州茅台", 1349.98),
            row("517180.SH", 2, "腾讯控股", 386.4),
            row("517180.SH", 3, "中国移动", 78.1),
        ],
        api,
    )
    assert codes_of(rows) == [None, None, None]
    assert len(unresolved) == 3
    # What it guards when every row has a price: 腾讯控股 would have shown the ETF holds
    # Hong Kong stocks, so 招商银行's A/H price tie is not settled for the A share.
    tie = lookup(
        {
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        {"600519.SH": [1335, 1349.98], "600036.SH": [42.5, 42.3], "03968.HK": [42.5, 42.6]},
        fail_search="腾讯控股",
    )
    tied, _ = fill(
        [
            row("517180.SH", 1, "贵州茅台", 1349.98),
            row("517180.SH", 2, "腾讯控股", 386.4),
            row("517180.SH", 3, "招商银行", 42.5),
        ],
        tie,
    )
    assert codes_of(tied) == ["600519.SH", None, None]
    # A name that merely finds nothing (a cash line) hides nothing.
    cash = lookup({"贵州茅台": [("600519.SH", "贵州茅台")], "申赎现金": []}, {}, quotes_error=DOWN)
    assert codes_of(
        fill(
            [row("510300.SH", 1, "贵州茅台", 1349.98), row("510300.SH", 2, "申赎现金", None)], cash
        )[0]
    ) == ["600519.SH", None]


def test_a_listing_two_searches_find_is_one_candidate(fill):
    api = lookup(
        {
            "TRI": [("TRI.LON", "Trifast")],
            "TRI.O": [("TRI.O", "汤森路透")],
            "TRI.N": [("TRI.O", "汤森路透")],
            "NVDA": [("NVDA.O", "英伟达")],
        },
        {"TRI.O": [122.08, 121], "NVDA.O": [216, 218]},
    )
    rows, _ = fill([row("513100.SH", 1, "NVDA", 216), row("513100.SH", 2, "TRI", 122.08)], api)
    assert codes_of(rows) == ["NVDA.O", "TRI.O"]


CMB_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
}
CMB_PRICES = {
    "600519.SH": [1335, 1349.98],
    "600036.SH": [42.5, 42.3],
    "03968.HK": [42.5, 42.6],
    "00291.HK": [19.48, 19.6],
}


def test_a_price_tie_across_markets_is_settled_once_the_other_listings_closes_rule_it_out(fill):
    # 招商银行's A share (42.5 CNY) and H share (42.5 HKD) both agree with the row. The H
    # share's quote ties by its previous close (adjusted: an ex-dividend day), but its bars
    # show its 10-27 close and the sessions before, none at 42.5: the row is not it.
    ruled_out = lookup(
        CMB_SEARCH,
        CMB_PRICES,
        history={"03968.HK": sessions([("2026-10-26", 44.1), ("2026-10-27", 44.3)])},
    )
    pure = [row("510300.SH", 1, "贵州茅台", 1349.98), row("510300.SH", 5, "招商银行", 42.5)]
    assert codes_of(fill(pure, ruled_out)[0]) == ["600519.SH", "600036.SH"]
    # Without its closes the H share cannot be ruled out.
    assert codes_of(fill(pure, lookup(CMB_SEARCH, CMB_PRICES, history={}))[0]) == [
        "600519.SH",
        None,
    ]
    # The H share ruled out, the row is the A share in an ETF holding both markets too.
    both = [
        row("517180.SH", 1, "贵州茅台", 1349.98),
        row("517180.SH", 2, "华润啤酒", 19.48),
        row("517180.SH", 3, "招商银行", 42.5),
    ]
    assert codes_of(fill(both, ruled_out)[0]) == ["600519.SH", "00291.HK", "600036.SH"]


def test_a_quote_the_other_markets_recent_closes_contest_is_not_filled_from_the_etfs_market(fill):
    # 恒瑞医药's list price equals its A share's quote and an H share close: the row could
    # be either, and two A-share rows do not show which.
    api = lookup(
        {
            "中国石油": [("601857.SH", "中国石油")],
            "中国神华": [("601088.SH", "中国神华")],
            "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
        },
        {
            "601857.SH": [13.38, 13.2],
            "601088.SH": [38.5, 38.1],
            "600276.SH": [47.44, 47.0],
            "01276.HK": [52.1, 51.8],
        },
        history={"01276.HK": [("2026-10-27", 47.44)]},
    )
    rows, unresolved = fill(
        [
            row("510300.SH", 1, "中国石油", 13.38),
            row("510300.SH", 2, "中国神华", 38.5),
            row("510300.SH", 3, "恒瑞医药", 47.44),
        ],
        api,
    )
    assert codes_of(rows) == ["601857.SH", "601088.SH", None]
    assert [u["componentName"] for u in unresolved] == ["恒瑞医药"]


# ---- a row's own change decides between listings its price leaves open ----

# 招商银行's A share (CNY) and H share (HKD) both closed at 42.5 on 10-27, moving +0.47% and
# -0.23%.
CMB_BARS = {
    "600036.SH": sessions([("2026-10-27", 42.5, 0.4728)]),
    "03968.HK": sessions([("2026-10-27", 42.5, -0.2347)]),
}


def _two_market(change: float) -> list[dict[str, Any]]:
    return [
        with_change("517180.SH", 1, "贵州茅台", 1349.98, 1.12),
        with_change("517180.SH", 2, "华润啤酒", 19.48, -0.61),
        with_change("517180.SH", 3, "招商银行", 42.5, change),
    ]


def _a_only(change: float) -> list[dict[str, Any]]:
    return [
        with_change("510300.SH", 1, "贵州茅台", 1349.98, 1.12),
        with_change("510300.SH", 5, "招商银行", 42.5, change),
    ]


def test_a_rows_change_settles_a_tie_across_markets_also_in_an_etf_holding_both(fill):
    api = lookup(CMB_SEARCH, CMB_PRICES, history=CMB_BARS)
    assert codes_of(fill(_a_only(0.4728), api)[0]) == ["600519.SH", "600036.SH"]
    assert codes_of(fill(_two_market(-0.2347), api)[0]) == ["600519.SH", "00291.HK", "03968.HK"]


@pytest.mark.parametrize(("change", "settled"), [(0.9362, "600276.SH"), (2.5065, "01276.HK")])
def test_a_rows_change_settles_a_quote_the_other_markets_close_contested(fill, change, settled):
    # 恒瑞医药's A share quotes 47.44; its H share closed at 47.44 on 10-27, on another change.
    api = lookup(
        {
            "中国石油": [("601857.SH", "中国石油")],
            "中国神华": [("601088.SH", "中国神华")],
            "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
        },
        {
            "601857.SH": [13.38, 13.2],
            "601088.SH": [38.5, 38.1],
            "600276.SH": [47.44, 47.0],
            "01276.HK": [52.1, 51.8],
        },
        history={
            "600276.SH": sessions([("2026-10-27", 47.44, 0.9362)]),
            "01276.HK": sessions([("2026-10-27", 47.44, 2.5065)]),
        },
    )
    rows = [
        with_change("510300.SH", 1, "中国石油", 13.38, 1.36),
        with_change("510300.SH", 2, "中国神华", 38.5, 1.05),
        with_change("510300.SH", 3, "恒瑞医药", 47.44, change),
    ]
    assert codes_of(fill(rows, api)[0]) == ["601857.SH", "601088.SH", settled]


def test_a_rows_change_decides_nothing_without_every_listings_bars_or_when_it_fits_neither(fill):
    partial = lookup(CMB_SEARCH, CMB_PRICES, history={"600036.SH": CMB_BARS["600036.SH"]})
    assert codes_of(fill(_two_market(0.4728), partial)[0]) == ["600519.SH", "00291.HK", None]
    api = lookup(CMB_SEARCH, CMB_PRICES, history=CMB_BARS)
    assert codes_of(fill(_two_market(3.1), api)[0]) == ["600519.SH", "00291.HK", None]


def test_a_listing_whose_day_at_the_rows_close_has_no_change_is_not_ruled_out(fill):
    # The H share closed at 42.5 too, but without a previous close its change is unknown.
    api = lookup(
        CMB_SEARCH,
        CMB_PRICES,
        history={"600036.SH": CMB_BARS["600036.SH"], "03968.HK": sessions([("2026-10-27", 42.5)])},
    )
    assert codes_of(fill(_a_only(0.4728), api)[0]) == ["600519.SH", None]
    assert codes_of(fill(_two_market(0.4728), api)[0]) == ["600519.SH", "00291.HK", None]
    # A day at another close without a change rules nothing out either way: the bar that
    # fits still decides.
    elsewhere = lookup(
        CMB_SEARCH,
        CMB_PRICES,
        history={
            "600036.SH": CMB_BARS["600036.SH"],
            "03968.HK": sessions([("2026-10-24", 41.9), ("2026-10-27", 42.5, -0.2347)]),
        },
    )
    assert codes_of(fill(_a_only(0.4728), elsewhere)[0]) == ["600519.SH", "600036.SH"]


def test_a_listing_whose_bars_do_not_reach_the_day_in_question_is_not_ruled_out(fill):
    h_share = [("2026-10-24", 42.5, 0.4728), ("2026-10-27", 42.6, 0.2353)]

    def fill_with(quote_a: list[float], a_share: list[Bar]) -> list[Any]:
        prices = {**CMB_PRICES, "600036.SH": quote_a, "03968.HK": [42.6, 42.9]}
        api = lookup(CMB_SEARCH, prices, history={"600036.SH": a_share, "03968.HK": h_share})
        return codes_of(fill(_two_market(0.4728), api)[0])

    # The quote runs a day ahead of the daily bars: the A share closed at 42.5 today, its
    # bars end the day before, and the H share happened to close at 42.5 on that change.
    ahead = [("2026-10-24", 42.43, 0.2), ("2026-10-27", 42.3, -0.3064)]
    assert fill_with([42.3, 42.5], ahead) == ["600519.SH", "00291.HK", None]
    # The A share's bars begin after the day the H share fits.
    assert fill_with([43.1, 43.4], [("2026-10-28", 43.1, 0.6)]) == ["600519.SH", "00291.HK", None]
    # Bars that reach back to that day and show another close do rule it out.
    covered = sessions([("2026-10-24", 42.9, 0.1), ("2026-10-27", 43.1, 0.4662)])
    assert fill_with([43.1, 43.4], covered) == ["600519.SH", "00291.HK", "03968.HK"]


HK_CMB = {
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}


def test_a_listing_whose_bars_miss_its_quotes_day_stays_open_against_the_etfs_market(fill):
    # A Hong Kong ETF: 招商银行's A and H shares both closed at 42.5 on 10-27, the day
    # before the quote.
    quoted = {
        "00700.HK": [390, 392],
        "00291.HK": [19.48, 19.6],
        "600036.SH": [42.5, 42.7],
        "03968.HK": [42.5, 42.6],
    }
    h_share = [("2026-10-24", 42.3, 0.2), ("2026-10-27", 42.5, 0.4728)]

    def fill_with(a_share: list[Bar], change: float | None = None) -> list[Any]:
        cmb = row("513180.SH", 3, "招商银行", 42.5)
        if change is not None:
            cmb["pctChange"] = change
        rows = [
            with_change("513180.SH", 1, "腾讯控股", 390, 0.5),
            with_change("513180.SH", 2, "华润啤酒", 19.48, -0.61),
            cmb,
        ]
        return codes_of(
            fill(rows, lookup(HK_CMB, quoted, history={"600036.SH": a_share, "03968.HK": h_share}))[
                0
            ]
        )

    # The A share's bars stop at 10-23, none at 42.5: its 10-27 close is not in them, so
    # the other rows' market (Hong Kong) does not settle the row — with its change or not.
    short = [("2026-10-22", 42.43, 0.2), ("2026-10-23", 42.0, -1.0141)]
    assert fill_with(short, 0.4728) == ["00700.HK", "00291.HK", None]
    assert fill_with(short) == ["00700.HK", "00291.HK", None]
    # Bars that reach 10-27 show the A share's change there, and it is another.
    reach = sessions([("2026-10-23", 42.0, -1.0141), ("2026-10-27", 42.5, 1.1905)])
    assert fill_with(reach, 0.4728) == ["00700.HK", "00291.HK", "03968.HK"]


def test_a_listing_whose_bars_begin_after_the_other_listings_day_stays_open_at_every_step(fill):
    # A Hong Kong ETF; its other rows show no list day. The H share closed at 42.5
    # (+0.4728%) on 10-26.
    def fill_with(h_quote: list[float], a_share: list[Bar], hk_list_day: bool = False) -> list[Any]:
        h_share = [
            ("2026-10-23", 42.3, 0.24),
            ("2026-10-26", 42.5, 0.4728),
            ("2026-10-27", h_quote[0], 0),
        ]
        # With these the rows show the Hong Kong list day (10-27) — and nothing of the A
        # shares'.
        hk_rows = (
            {"00700.HK": [("2026-10-27", 390, 0.26)], "00291.HK": [("2026-10-27", 19.48, -0.1)]}
            if hk_list_day
            else {}
        )
        prices = {
            "00700.HK": [390, 392],
            "00291.HK": [19.48, 19.6],
            "600036.SH": [43.0, 43.2],
            "03968.HK": h_quote,
        }
        api = lookup(HK_CMB, prices, history={"600036.SH": a_share, "03968.HK": h_share, **hk_rows})
        rows = [
            with_change("513180.SH", 1, "腾讯控股", 390, 0.5),
            with_change("513180.SH", 2, "华润啤酒", 19.48, -0.61),
            with_change("513180.SH", 3, "招商银行", 42.5, 0.4728),
        ]
        return codes_of(fill(rows, api)[0])

    # The A share's bars begin on 10-27: what it closed at on 10-26 is not known.
    late = [("2026-10-27", 43.0, 0.7026)]
    assert fill_with([42.8, 42.9], late) == ["00700.HK", "00291.HK", None]
    assert fill_with([42.5, 42.8], late) == ["00700.HK", "00291.HK", None]
    assert fill_with([42.8, 42.9], []) == ["00700.HK", "00291.HK", None]
    # The Hong Kong list day says nothing of the A share's: still unsettled.
    assert fill_with([42.8, 42.9], late, True) == ["00700.HK", "00291.HK", None]
    assert fill_with([42.5, 42.8], late, True) == ["00700.HK", "00291.HK", None]
    # Bars that reach back to 10-26 and show another close do rule it out.
    early = sessions(
        [("2026-10-23", 42.9, 0.1), ("2026-10-26", 42.7, -0.4662), ("2026-10-27", 43.0, 0.7026)]
    )
    assert fill_with([42.8, 42.9], early) == ["00700.HK", "00291.HK", "03968.HK"]
    assert fill_with([42.5, 42.8], early) == ["00700.HK", "00291.HK", "03968.HK"]


def test_a_listing_whose_bars_begin_after_its_own_markets_list_day_stays_open(fill):
    # 中国石油 and 中国神华 show the A-share list day (10-26). The H share's quote puts it at
    # 42.5; the A share's bars begin on 10-27, after that day.
    search = {
        "中国石油": [("601857.SH", "中国石油")],
        "中国神华": [("601088.SH", "中国神华")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    quoted = {
        "601857.SH": [13.2, 13.5],
        "601088.SH": [38.4, 38.7],
        "600036.SH": [43.0, 43.2],
        "03968.HK": [42.5, 42.8],
    }

    def fill_with(a_share: list[Bar]) -> list[Any]:
        history = {
            "601857.SH": [("2026-10-23", 12.9), ("2026-10-26", 13.38), ("2026-10-27", 13.2)],
            "601088.SH": [("2026-10-23", 38.1), ("2026-10-26", 38.6), ("2026-10-27", 38.4)],
            "600036.SH": a_share,
            "03968.HK": [("2026-10-27", 42.5)],
        }
        rows = [
            row("517180.SH", 1, "中国石油", 13.38),
            row("517180.SH", 2, "中国神华", 38.6),
            row("517180.SH", 3, "招商银行", 42.5),
        ]
        return codes_of(fill(rows, lookup(search, quoted, history=history))[0])

    assert fill_with([("2026-10-27", 43.0, 0.7026)]) == ["601857.SH", "601088.SH", None]
    # Bars that reach 10-26 and show another close rule it out: the H share's quote stands.
    reach = sessions([("2026-10-26", 42.7), ("2026-10-27", 43.0, 0.7026)])
    assert fill_with(reach) == ["601857.SH", "601088.SH", "03968.HK"]


_Q_H_SHARE = [("2026-10-24", 42.5, 0.4728), ("2026-10-27", 42.6, 0.2353)]


@pytest.mark.parametrize(
    ("quote_a", "a_share", "quote_date", "code"),
    [
        # The A share's latest price (10-28) is 42.5, a day its bars do not reach; 10-22 at
        # 42.5 on another change says nothing about it.
        (
            [42.3, 42.5],
            [("2026-10-22", 42.5, 1.2), ("2026-10-24", 42.43, 0.2), ("2026-10-27", 42.3, -0.3064)],
            QUOTE_DATE,
            None,
        ),
        # Its previous close (10-27) is 42.5, and its bars end days before, on a close that
        # happens to equal it.
        ([42.5, 42.7], [("2026-10-22", 42.43, 0.2), ("2026-10-23", 42.5, 1.2)], QUOTE_DATE, None),
        # A quote that did not move: the latest price's day is not reached.
        ([42.5, 42.5], [("2026-10-24", 42.5, 0.9), ("2026-10-27", 42.5, 0)], QUOTE_DATE, None),
        # A quote without its date shows no day, whatever the bars reach.
        ([42.5, 42.7], [("2026-10-24", 42.43, 0.2), ("2026-10-27", 42.5, 1.2)], None, None),
        # The bars reach the previous close's day (the weekday before the quote's) and show
        # another change there.
        (
            [42.5, 42.7],
            sessions([("2026-10-24", 42.43, 0.2), ("2026-10-27", 42.5, 1.2)]),
            QUOTE_DATE,
            "03968.HK",
        ),
        # A Monday quote: the weekday before is the Friday.
        (
            [42.5, 42.7],
            sessions([("2026-10-24", 42.43, 0.2), ("2026-10-30", 42.5, 1.2)]),
            "2026-11-02",
            "03968.HK",
        ),
        # Bars that reach the quote's day reach the previous close's too, even past a
        # weekday without a bar (a holiday).
        (
            [42.5, 42.7],
            sessions(
                [
                    ("2026-10-23", 42.43, 0.2),
                    ("2026-10-26", 42.5, 1.2),
                    ("2026-10-28", 42.7, 0.4706),
                ]
            ),
            QUOTE_DATE,
            "03968.HK",
        ),
        # Bars that reach the quote's day show that day's change, and it is another.
        (
            [42.0, 42.5],
            sessions(
                [
                    ("2026-10-24", 42.43, 0.2),
                    ("2026-10-27", 42.0, -1.0141),
                    ("2026-10-28", 42.5, 1.1905),
                ]
            ),
            QUOTE_DATE,
            "03968.HK",
        ),
    ],
)
def test_a_listing_its_quote_puts_at_the_rows_close_is_judged_by_the_quotes_date(
    fill, quote_a, a_share, quote_date, code
):
    prices = {**CMB_PRICES, "600036.SH": quote_a, "03968.HK": [42.6, 42.9]}
    api = lookup(
        CMB_SEARCH,
        prices,
        quote_date=quote_date,
        history={"600036.SH": a_share, "03968.HK": _Q_H_SHARE},
    )
    assert codes_of(fill(_two_market(0.4728), api)[0]) == ["600519.SH", "00291.HK", code]


def test_bars_reach_the_previous_close_past_a_weekday_no_listing_traded(fill):
    # As above, with 贵州茅台's bars skipping 10-27 too and reaching 10-28: 10-27 was no
    # A-share session, the quote's previous close is the 10-26 bar's, and that day's change
    # is another than the row's.
    a_share = sessions(
        [("2026-10-23", 42.43, 0.2), ("2026-10-26", 42.5, 1.2), ("2026-10-28", 42.7, 0.4706)]
    )
    history = {
        "600036.SH": a_share,
        "03968.HK": _Q_H_SHARE,
        "600519.SH": [
            ("2026-10-22", 1320),
            ("2026-10-23", 1330),
            ("2026-10-26", 1340),
            ("2026-10-28", 1349.98),
        ],
    }
    prices = {**CMB_PRICES, "600036.SH": [42.5, 42.7], "03968.HK": [42.6, 42.9]}
    api = lookup(CMB_SEARCH, prices, history=history)
    assert codes_of(fill(_two_market(0.4728), api)[0]) == ["600519.SH", "00291.HK", "03968.HK"]


def test_leaves_only_the_name_whose_search_failed_none(fill):
    api = barred(
        lookup({"中国移动": AH_MOBILE}, MOBILE_PRICES, fail_search="腾讯控股"), MOBILE_PRICES
    )
    rows, _ = fill(
        [row("517180.SH", 1, "腾讯控股", 386.4), row("517180.SH", 2, "中国移动", 101.3)], api
    )
    assert codes_of(rows) == [None, "600941.SH"]


def test_a_listings_earlier_close_does_not_stand_in_for_its_list_days_close(fill):
    # Both markets' list day is 10-27 (two single-listing rows each). 招商银行 is the A
    # share at its 10-27 close, 42.5 (+0.4728%) — its quote's previous close; its bars stop
    # at 10-26 on 42.3. The H share closed at 42.5 on 10-27 as well, on another change. The
    # A share's 10-26 close says nothing of its 10-27 one, so it is not ruled out, and the
    # row is not the H share.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "中国石油": [("601857.SH", "中国石油")],
        "华润啤酒": [("00291.HK", "华润啤酒")],
        "腾讯控股": [("00700.HK", "腾讯控股")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    prices = {
        "600519.SH": [1349.98, 1355.9],
        "601857.SH": [13.38, 13.4],
        "00291.HK": [19.48, 19.6],
        "00700.HK": [390, 392],
        "600036.SH": [42.5, 42.6],
        "03968.HK": [42.5, 42.7],
    }
    bars = {
        "600519.SH": sessions([("2026-10-26", 1340), ("2026-10-27", 1349.98)]),
        "601857.SH": sessions([("2026-10-26", 13.2), ("2026-10-27", 13.38)]),
        "00291.HK": sessions([("2026-10-26", 19.3), ("2026-10-27", 19.48)]),
        "00700.HK": sessions([("2026-10-26", 388), ("2026-10-27", 390)]),
        "600036.SH": sessions([("2026-10-23", 42.1), ("2026-10-26", 42.3)]),
        "03968.HK": sessions([("2026-10-26", 43.9), ("2026-10-27", 42.5, -0.7009)]),
    }
    rows = _etf517(
        ("贵州茅台", 1349.98),
        ("中国石油", 13.38),
        ("华润啤酒", 19.48),
        ("腾讯控股", 390),
        ("招商银行", 42.5),
    )
    rows[4]["pctChange"] = 0.4728
    out, unresolved = fill(rows, lookup(search, prices, history=bars))
    assert codes_of(out) == ["600519.SH", "601857.SH", "00291.HK", "00700.HK", None]
    assert [u["componentName"] for u in unresolved] == ["招商银行"]
    # Bars that reach 10-27 and show the A share there on the row's change settle it.
    reach = {**bars, "600036.SH": sessions([("2026-10-26", 42.3), ("2026-10-27", 42.5, 0.4728)])}
    assert codes_of(fill(rows, lookup(search, prices, history=reach))[0])[4] == "600036.SH"


# ---- what the evidence settles (the CLI's case fixtures) ----


def _case_api(case: dict[str, Any]) -> _Api:
    return _Api(
        case["search"],
        case["quotes"],
        quote_date=case.get("quote_date", QUOTE_DATE),
        history=case.get("bars"),
    )


def _case_rows(case: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for i, (name, close, *change) in enumerate(case["rows"]):
        r = row(case["fund"], i + 1, name, close)
        if change:
            r["pctChange"] = change[0]
        rows.append(r)
    return rows


# Each leaves the row at `at` null: the evidence does not tell its listing, and the code a
# looser rule would fill there is another component's.
UNDECIDABLE: list[dict[str, Any]] = [
    {
        "name": "a same-market prefix listing whose previous close equals a lagging row",
        # Hong Kong ETF, list a day behind: 网易 is 09999.HK at its 10-26 close; 09899.HK
        # (网易云音乐) closed there on 10-27.
        "fund": "513180.SH",
        "search": {
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "网易": [("09999.HK", "网易-S"), ("09899.HK", "网易云音乐")],
        },
        "quotes": {"00700.HK": [390, 392], "09999.HK": [155.0, 156.2], "09899.HK": [152.3, 150.1]},
        "bars": {
            "00700.HK": [("2026-10-26", 388), ("2026-10-27", 390)],
            "09999.HK": [("2026-10-26", 152.3), ("2026-10-27", 155.0)],
            "09899.HK": [("2026-10-26", 149.0), ("2026-10-27", 152.3)],
        },
        "rows": [("腾讯控股", 390), ("网易", 152.3)],
        "at": 1,
    },
    {
        "name": "the other counter of one name, at a lagging row's close the day after",
        # 腾讯控股 is 00700.HK at its 10-26 close; the RMB counter closed there on 10-27.
        "fund": "513180.SH",
        "search": {
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股"), ("80700.HK", "腾讯控股-R")],
        },
        "quotes": {"00291.HK": [19.48, 19.6], "00700.HK": [386.4, 390], "80700.HK": [380, 383]},
        "bars": {
            "00291.HK": [("2026-10-26", 19.3), ("2026-10-27", 19.48)],
            "00700.HK": [("2026-10-26", 380), ("2026-10-27", 386.4)],
            "80700.HK": [("2026-10-26", 374), ("2026-10-27", 380)],
        },
        "rows": [("华润啤酒", 19.48), ("腾讯控股", 380)],
        "at": 1,
    },
    {
        "name": "list days voted on prices that did not move into a day the bars do not reach",
        # A+H list of the quote's day (10-28); bars end 10-27. 招商银行 is the A share's 10-28
        # close (its latest price); the H share closed at 42.5 on 10-27.
        "fund": "517180.SH",
        "search": {
            "中国石油": [("601857.SH", "中国石油")],
            "中国神华": [("601088.SH", "中国神华")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {
            "601857.SH": [13.2, 13.2],
            "601088.SH": [38.4, 38.4],
            "00291.HK": [19.48, 19.48],
            "00700.HK": [390, 390],
            "600036.SH": [42.3, 42.5],
            "03968.HK": [42.5, 44.2],
        },
        "bars": {
            "601857.SH": [("2026-10-26", 13.38), ("2026-10-27", 13.2)],
            "601088.SH": [("2026-10-26", 38.6), ("2026-10-27", 38.4)],
            "00291.HK": [("2026-10-26", 19.3), ("2026-10-27", 19.48)],
            "00700.HK": [("2026-10-26", 388), ("2026-10-27", 390)],
            "600036.SH": [("2026-10-26", 42.43), ("2026-10-27", 42.3)],
            "03968.HK": [("2026-10-26", 43.9), ("2026-10-27", 42.5)],
        },
        "rows": [
            ("中国石油", 13.2),
            ("中国神华", 38.4),
            ("华润啤酒", 19.48),
            ("腾讯控股", 390),
            ("招商银行", 42.5),
        ],
        "at": 4,
    },
    {
        "name": "a market's list day known, the listing's bars ending before it",
        # A day 11-11, H day 11-12; the A share's bars stop at 11-10 and its previous close
        # (11-12) is 42.5; the H share closed at 42.5 on 11-12.
        "fund": "517180.SH",
        "quote_date": "2026-11-13",
        "search": {
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "中国石油": [("601857.SH", "中国石油")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {
            "600519.SH": [1360, 1362],
            "601857.SH": [13.5, 13.6],
            "00291.HK": [19.6, 19.7],
            "00700.HK": [392, 393],
            "600036.SH": [42.5, 43.1],
            "03968.HK": [42.5, 42.9],
        },
        "bars": {
            "600519.SH": [("2026-11-11", 1349.98), ("2026-11-12", 1360)],
            "601857.SH": [("2026-11-11", 13.38), ("2026-11-12", 13.5)],
            "00291.HK": [("2026-11-11", 19.3), ("2026-11-12", 19.48)],
            "00700.HK": [("2026-11-11", 388), ("2026-11-12", 390)],
            "600036.SH": [("2026-11-10", 42.3)],
            "03968.HK": [("2026-11-10", 42.3), ("2026-11-11", 42.8), ("2026-11-12", 42.5)],
        },
        "rows": [
            ("贵州茅台", 1349.98),
            ("中国石油", 13.38),
            ("华润啤酒", 19.48),
            ("腾讯控股", 390),
            ("招商银行", 42.5),
        ],
        "at": 4,
    },
    {
        "name": "bars ending before the row's day, the quote showing neither of its sessions at the close",
        # 招商银行 is the A share's 11-11 close; its bars stop at 11-10 and its quote (11-13)
        # is 43.1 / 43.4.
        "fund": "517180.SH",
        "quote_date": "2026-11-13",
        "search": {
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {
            "00291.HK": [19.48, 19.6],
            "00700.HK": [390, 392],
            "600036.SH": [43.1, 43.4],
            "03968.HK": [42.5, 42.9],
        },
        "bars": {
            "600036.SH": [("2026-11-10", 42.3)],
            "03968.HK": [("2026-11-10", 42.3), ("2026-11-11", 42.8), ("2026-11-12", 42.5)],
        },
        "rows": [("腾讯控股", 390), ("华润啤酒", 19.48), ("招商银行", 42.5)],
        "at": 2,
    },
    {
        "name": "bars beginning on the quote's day, so the previous session is not in them",
        # 招商银行 is the A share's 11-12 close (its previous close); its bars begin 11-13; the
        # H share's latest price (11-13) is 42.5.
        "fund": "517180.SH",
        "quote_date": "2026-11-13",
        "search": {
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {
            "00291.HK": [19.3, 19.48],
            "00700.HK": [388, 390],
            "600036.SH": [42.5, 42.7],
            "03968.HK": [42.3, 42.5],
        },
        "bars": {
            "00291.HK": [("2026-11-13", 19.48)],
            "00700.HK": [("2026-11-13", 390)],
            "600036.SH": [("2026-11-13", 42.7, 0.4706)],
            "03968.HK": [("2026-11-12", 42.3), ("2026-11-13", 42.5)],
        },
        "rows": [("腾讯控股", 390), ("华润啤酒", 19.48), ("招商银行", 42.5)],
        "at": 2,
    },
    {
        "name": "an exact listing at the close on the list day beside a prefix listing in another market",
        # 比亚迪 is the H share 01211.HK (比亚迪股份, a prefix match) at its 10-27 close; the A
        # share closed at the same price on the A list day, 10-26.
        "fund": "517180.SH",
        "search": {
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "中国神华": [("601088.SH", "中国神华")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "比亚迪": [("002594.SZ", "比亚迪"), ("01211.HK", "比亚迪股份")],
        },
        "quotes": {
            "600519.SH": [1360, 1362],
            "601088.SH": [38.9, 39.0],
            "00291.HK": [19.48, 19.6],
            "00700.HK": [390, 392],
            "002594.SZ": [101.5, 102.0],
            "01211.HK": [100.0, 103.0],
        },
        "bars": {
            "600519.SH": [("2026-10-26", 1349.98), ("2026-10-27", 1360)],
            "601088.SH": [("2026-10-26", 38.6), ("2026-10-27", 38.9)],
            "00291.HK": [("2026-10-26", 19.3), ("2026-10-27", 19.48)],
            "00700.HK": [("2026-10-26", 388), ("2026-10-27", 390)],
            "002594.SZ": [("2026-10-26", 100.0), ("2026-10-27", 101.5)],
            "01211.HK": [("2026-10-26", 98.0), ("2026-10-27", 100.0)],
        },
        "rows": [
            ("贵州茅台", 1349.98),
            ("中国神华", 38.6),
            ("华润啤酒", 19.48),
            ("腾讯控股", 390),
            ("比亚迪", 100.0),
        ],
        "at": 4,
    },
    {
        "name": "bars beginning after the row's day, no list day known",
        # One single-listing row per market: no list day. 招商银行 is the A share's 10-26
        # close; its bars begin 10-27; the H share's previous close (10-27) is 42.5.
        "fund": "517180.SH",
        "search": {
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {
            "600519.SH": [1349.98, 1352],
            "00291.HK": [19.48, 19.6],
            "600036.SH": [43.0, 43.2],
            "03968.HK": [42.5, 42.8],
        },
        "bars": {
            "600036.SH": [("2026-10-27", 43.0, 0.7026)],
            "03968.HK": [
                ("2026-10-23", 42.1, 0.1),
                ("2026-10-26", 42.3, 0.4751),
                ("2026-10-27", 42.5, 0.4728),
            ],
        },
        "rows": [("贵州茅台", 1349.98), ("华润啤酒", 19.48), ("招商银行", 42.5)],
        "at": 2,
    },
    {
        "name": "a name whose one listing its quote and bars contradict",
        # An ETF of A shares otherwise: 中国石化 4.64 is the H share (listed as
        # 中国石油化工股份, not a candidate).
        "fund": "510300.SH",
        "search": {
            "贵州茅台": [("600519.SH", "贵州茅台")],
            "中国石化": [("600028.SH", "中国石化")],
        },
        "quotes": {"600519.SH": [1349.98, 1352], "600028.SH": [5.56, 5.51]},
        "bars": {
            "600519.SH": [("2026-10-23", 1335), ("2026-10-26", 1340), ("2026-10-27", 1349.98)],
            "600028.SH": [
                ("2026-10-21", 5.5),
                ("2026-10-22", 5.52),
                ("2026-10-23", 5.55),
                ("2026-10-26", 5.58),
                ("2026-10-27", 5.56),
            ],
        },
        "rows": [("贵州茅台", 1349.98), ("中国石化", 4.64)],
        "at": 1,
    },
    {
        "name": "the quote down, the listing's bars behind",
        # No quote at all; Hong Kong rows otherwise. 招商银行 is the A share's 10-27 close;
        # its bars stop at 10-24.
        "fund": "517180.SH",
        "search": {
            "腾讯控股": [("00700.HK", "腾讯控股")],
            "华润啤酒": [("00291.HK", "华润啤酒")],
            "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
        },
        "quotes": {},
        "bars": {
            "00700.HK": [("2026-10-27", 390)],
            "00291.HK": [("2026-10-27", 19.48)],
            "600036.SH": [("2026-10-23", 42.9), ("2026-10-24", 43.1)],
            "03968.HK": [("2026-10-24", 52.1), ("2026-10-27", 52.6)],
        },
        "rows": [("腾讯控股", 390), ("华润啤酒", 19.48), ("招商银行", 42.5)],
        "at": 2,
    },
]

D5 = ["2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"]


def five(*closes: float) -> list[Bar]:
    return [(D5[i], close) for i, close in enumerate(closes)]


def earlier5(*closes: float) -> list[Bar]:
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23"]
    return [(days[i], close) for i, close in enumerate(closes)]


AH = {
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
HK5 = {
    "00291.HK": five(19.1, 19.2, 19.3, 19.4, 19.48),
    "00700.HK": five(380, 383, 385, 388, 390),
    "03968.HK": five(43.5, 43.2, 43.0, 42.8, 42.5),
}
HKQ = {"00291.HK": [19.48, 19.6], "00700.HK": [390, 392], "03968.HK": [42.5, 42.9]}
# 招商银行 is the A share's 10-26 close: five bars that end 10-23, and a quote on neither
# 10-26 nor 10-27.
TAIL = {
    "fund": "517180.SH",
    "search": AH,
    "rows": [("腾讯控股", 390), ("华润啤酒", 19.48), ("贵州茅台", 1355.9), ("招商银行", 42.5)],
    "at": 3,
    "bars": {
        **HK5,
        "600519.SH": five(1320, 1335, 1340, 1349.98, 1355.9),
        "600036.SH": earlier5(41.8, 42.0, 42.2, 42.3, 42.4),
    },
}
UNDECIDABLE += [
    {
        **TAIL,
        "name": "five bars ending two weekdays before the quote's day",
        "quotes": {**HKQ, "600519.SH": [1355.9, 1360], "600036.SH": [43.1, 43.4]},
    },
    {
        **TAIL,
        "name": "five bars ending two weekdays before, the quote without its date",
        "quotes": {**HKQ, "600519.SH": [1355.9, 1360], "600036.SH": [43.1, 43.4, None]},
    },
    {
        **TAIL,
        "name": "five bars ending two weekdays before, no quote for the listing",
        "quotes": {**HKQ, "600519.SH": [1355.9, 1360]},
    },
    {
        "name": "a plurality of single-listing rows at one day's close, short of a majority",
        # Two of five A rows sit at a 10-27 close; 招商银行 is the A share's 10-23 close, the
        # H share closed there on the Hong Kong list day (10-27).
        "fund": "517180.SH",
        "search": {
            **AH,
            "中国石油": [("601857.SH", "中国石油")],
            "中国神华": [("601088.SH", "中国神华")],
            "五粮液": [("000858.SZ", "五粮液")],
            "美的集团": [("000333.SZ", "美的集团")],
        },
        "quotes": {
            "00291.HK": [19.48, 19.6],
            "00700.HK": [390, 392],
            "03968.HK": [42.2, 42.9],
            "600519.SH": [1355.9, 1360],
            "601857.SH": [13.2, 13.3],
            "601088.SH": [38.4, 38.5],
            "000858.SZ": [75.1, 75.3],
            "000333.SZ": [85.5, 85.9],
            "600036.SH": [42.5, 42.7],
        },
        "bars": {
            "00291.HK": five(19.1, 19.2, 19.3, 19.4, 19.48),
            "00700.HK": five(380, 383, 385, 388, 390),
            "03968.HK": five(43.5, 43.2, 43.0, 42.8, 42.2),
            "600519.SH": five(1320, 1335, 1340, 1349.98, 1355.9),
            "601857.SH": five(12.6, 12.75, 12.9, 13.38, 13.2),
            "601088.SH": five(38.0, 38.1, 38.3, 38.6, 38.4),
            "000858.SZ": five(74, 74.5, 75.63, 75.3, 75.1),
            "000333.SZ": five(84, 84.5, 85, 85.2, 85.5),
            "600036.SH": five(42.0, 42.1, 42.2, 42.3, 42.5),
        },
        "rows": [
            ("腾讯控股", 390),
            ("华润啤酒", 19.48),
            ("贵州茅台", 1355.9),
            ("中国石油", 13.2),
            ("中国神华", 38.6),
            ("五粮液", 75.63),
            ("美的集团", 84.5),
            ("招商银行", 42.2),
        ],
        "at": 7,
    },
]


def series(*closes: float) -> list[Bar]:
    """Bars on the last sessions of D5, each with its change from the one before."""
    days = D5[len(D5) - len(closes) :]
    return [
        _bar(days[i], close, (close / closes[i - 1] - 1) * 100 if i else None)
        for i, close in enumerate(closes)
    ]


S = {
    "moutai": series(1320, 1335, 1340, 1349.98, 1355.9),
    "petro": series(12.6, 12.75, 12.9, 13.38, 13.2),
    "shenhua": series(38.0, 38.1, 38.3, 38.6, 38.4),
    "beer": series(19.1, 19.2, 19.3, 19.4, 19.48),
    "tencent": series(380, 383, 385, 388, 390),
    "mobileA": series(98.5, 99.14, 100.2, 101.3, 100.7),
    "mobileH": series(76.5, 77.1, 77.0, 77.3, 78.1),
    "cmbA": series(42.0, 42.2, 42.43, 42.3, 42.5),
    "cmbH": series(51.0, 51.5, 52.0, 52.15, 52.6),
}
BASE = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
}
BASE_BARS = {
    "600519.SH": S["moutai"],
    "601857.SH": S["petro"],
    "601088.SH": S["shenhua"],
    "00291.HK": S["beer"],
    "00700.HK": S["tencent"],
}
BASE_LATEST = {
    "600519.SH": 1360,
    "601857.SH": 13.3,
    "601088.SH": 38.5,
    "00291.HK": 19.6,
    "00700.HK": 392,
}


def quotes_of(
    bars: dict[str, list[Bar]], latest: dict[str, float], override: dict | None = None
) -> dict:
    """Quotes for every listing with bars and a latest price: the previous close is the
    last bar's."""
    return {
        **{code: [bars[code][-1][1], price] for code, price in latest.items() if code in bars},
        **(override or {}),
    }


def _decidable() -> list[dict[str, Any]]:
    cases = []
    mobile = {**BASE, "中国移动": AH_MOBILE}
    bars = {**BASE_BARS, "600941.SH": S["mobileA"], "00941.HK": S["mobileH"]}
    mobile_quotes = quotes_of(bars, {**BASE_LATEST, "600941.SH": 101, "00941.HK": 78.5})
    cases.append(
        {
            "name": "an A/H pair whose list is yesterday's closes (the quote's previous)",
            "fund": "517180.SH",
            "search": mobile,
            "bars": bars,
            "quotes": mobile_quotes,
            "rows": [
                ("贵州茅台", 1355.9),
                ("华润啤酒", 19.48),
                ("中国移动", 100.7),
                ("中国移动", 78.1),
            ],
            "want": ["600519.SH", "00291.HK", "600941.SH", "00941.HK"],
        }
    )
    cases.append(
        {
            "name": "a lagging list: A rows two sessions back, Hong Kong rows one",
            "fund": "517180.SH",
            "search": mobile,
            "bars": bars,
            "quotes": mobile_quotes,
            "rows": [
                ("中国石油", 13.38),
                ("中国神华", 38.6),
                ("华润啤酒", 19.48),
                ("腾讯控股", 390),
                ("中国移动", 101.3),
                ("中国移动", 78.1),
            ],
            "want": ["601857.SH", "601088.SH", "00291.HK", "00700.HK", "600941.SH", "00941.HK"],
        }
    )
    cmb_h = series(42.9, 42.7, 42.6, 42.55, 42.5)
    bars = {**BASE_BARS, "600036.SH": S["cmbA"], "03968.HK": cmb_h}
    cases.append(
        {
            "name": "one close in both markets on the list day, told apart by the row's change",
            "fund": "517180.SH",
            "search": {**BASE, "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")]},
            "bars": bars,
            "quotes": quotes_of(bars, {**BASE_LATEST, "600036.SH": 42.7, "03968.HK": 42.6}),
            "rows": [
                ("贵州茅台", 1355.9),
                ("华润啤酒", 19.48),
                ("招商银行", 42.5, S["cmbA"][-1][2]),
                ("招商银行", 42.5, (42.5 / 42.55 - 1) * 100),
            ],
            "want": ["600519.SH", "00291.HK", "600036.SH", "03968.HK"],
        }
    )
    # A suspended listing carries a bar on every session, its close repeated, and a quote
    # without a price.
    bars = {
        **BASE_BARS,
        "601186.SH": series(6.0, 6.05, 6.11, 6.11, 6.11),
        "01186.HK": series(4.3, 4.35, 4.4, 4.5, 4.6),
    }
    cases.append(
        {
            "name": "an A share suspended since 10-23, its H share trading",
            "fund": "517180.SH",
            "search": {**BASE, "中国铁建": [("601186.SH", "中国铁建"), ("01186.HK", "中国铁建")]},
            "bars": bars,
            "quotes": quotes_of(bars, {**BASE_LATEST, "01186.HK": 4.65}, {"601186.SH": [0, 0]}),
            "rows": [
                ("中国石油", 13.2),
                ("中国神华", 38.4),
                ("华润啤酒", 19.48),
                ("腾讯控股", 390),
                ("中国铁建", 6.11),
            ],
            "want": ["601857.SH", "601088.SH", "00291.HK", "00700.HK", "601186.SH"],
        }
    )
    bars = {**BASE_BARS, "601229.SH": series(9.4, 9.45, 9.5, 9.52, 9.55)}
    cases.append(
        {
            "name": "an ex-dividend day in an A-share ETF: the quote's previous close adjusted",
            "fund": "510300.SH",
            "search": {**BASE, "上海银行": [("601229.SH", "上海银行")]},
            "bars": bars,
            "quotes": quotes_of(
                bars, {**BASE_LATEST, "601229.SH": 9.45}, {"601229.SH": [9.25, 9.45]}
            ),
            "rows": [("贵州茅台", 1355.9), ("中国石油", 13.2), ("上海银行", 9.55)],
            "want": ["600519.SH", "601857.SH", "601229.SH"],
        }
    )
    bars = {
        **BASE_BARS,
        "002594.SZ": series(81, 81.5, 82, 82.4, 82.01),
        "01211.HK": series(69, 69.5, 70, 70.8, 70.05),
        "00285.HK": series(22, 22.2, 22.4, 22.58, 22.3),
    }
    cases.append(
        {
            "name": "a Hong Kong ETF: a longer H name by prefix, the A share ruled out by its bars",
            "fund": "159920.SZ",
            "search": {
                **BASE,
                "比亚迪": [
                    ("002594.SZ", "比亚迪"),
                    ("01211.HK", "比亚迪股份"),
                    ("00285.HK", "比亚迪电子"),
                ],
            },
            "bars": bars,
            "quotes": quotes_of(
                bars, {**BASE_LATEST, "002594.SZ": 82.3, "01211.HK": 70.4, "00285.HK": 22.5}
            ),
            "rows": [("腾讯控股", 390), ("华润啤酒", 19.48), ("比亚迪", 70.05)],
            "want": ["00700.HK", "00291.HK", "01211.HK"],
        }
    )
    bars = {
        "00291.HK": S["beer"],
        "00700.HK": S["tencent"],
        "80700.HK": series(350, 352, 354, 357, 359),
    }
    cases.append(
        {
            "name": "Hong Kong twin counters (HKD / RMB) told apart by their own bars",
            "fund": "513180.SH",
            "search": {
                "华润啤酒": BASE["华润啤酒"],
                "腾讯控股": [("00700.HK", "腾讯控股"), ("80700.HK", "腾讯控股-R")],
            },
            "bars": bars,
            "quotes": quotes_of(bars, {"00291.HK": 19.6, "00700.HK": 392, "80700.HK": 361}),
            "rows": [("华润啤酒", 19.48), ("腾讯控股", 390)],
            "want": ["00291.HK", "00700.HK"],
        }
    )
    bars = {
        **BASE_BARS,
        "600036.SH": S["cmbA"],
        "03968.HK": S["cmbH"],
        "600941.SH": S["mobileA"],
        "00941.HK": S["mobileH"],
    }
    cases.append(
        {
            "name": "an A-share ETF: every A/H name filled once the H listing's bars and quote cover the days",
            "fund": "510300.SH",
            "search": {
                **BASE,
                "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
                "中国移动": AH_MOBILE,
            },
            "bars": bars,
            "quotes": quotes_of(
                bars,
                {
                    **BASE_LATEST,
                    "600036.SH": 42.7,
                    "03968.HK": 52.9,
                    "600941.SH": 101,
                    "00941.HK": 78.5,
                },
            ),
            "rows": [("贵州茅台", 1355.9), ("招商银行", 42.5), ("中国移动", 100.7)],
            "want": ["600519.SH", "600036.SH", "600941.SH"],
        }
    )
    bars = {
        "NVDA.O": series(210, 212, 214, 215, 216),
        "TXN.O": series(290, 292, 295, 297, 298.12),
        "TXNM.N": series(55, 55.2, 55.4, 55.6, 55.8),
    }
    cases.append(
        {
            "name": "a US ticker beside a longer name of another company (TXN / TXNM)",
            "fund": "513100.SH",
            "search": {
                "NVDA": [("NVDA.O", "英伟达")],
                "TXN": [("TXN.O", "Texas Instruments"), ("TXNM.N", "TXNM Energy")],
            },
            "bars": bars,
            "quotes": quotes_of(bars, {"NVDA.O": 216, "TXN.O": 298.12, "TXNM.N": 55.8}),
            "rows": [("NVDA", 216), ("TXN", 298.12)],
            "want": ["NVDA.O", "TXN.O"],
        }
    )
    return cases


DECIDABLE = _decidable()


@pytest.mark.parametrize("case", UNDECIDABLE, ids=lambda c: c["name"])
def test_leaves_a_row_none_where_the_evidence_does_not_tell_its_listing(fill, case):
    rows, unresolved = fill(_case_rows(case), _case_api(case))
    assert rows[case["at"]]["componentCode"] is None
    assert case["at"] + 1 in [u["serialNumber"] for u in unresolved]


@pytest.mark.parametrize("case", DECIDABLE, ids=lambda c: c["name"])
@pytest.mark.parametrize("reverse", [False, True])
def test_fills_every_row_with_full_evidence_in_either_row_order(fill, case, reverse):
    rows = _case_rows(case)
    order = list(range(len(rows)))
    if reverse:
        order.reverse()
    out, _ = fill([rows[i] for i in order], _case_api(case))
    assert codes_of(out) == [case["want"][i] for i in order]


# 招商银行 twice in an A+H ETF: 42.6 is only the H share's (its previous close), 42.5 both
# listings' (the A share's previous close, the H share's latest price).
CMB2 = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
CMB2_QUOTES = {
    "600519.SH": [1349.98, 1355.9],
    "00700.HK": [390, 392],
    "600036.SH": [42.5, 42.3],
    "03968.HK": [42.6, 42.5],
}
CMB2_BARS = {
    "600519.SH": [
        ("2026-10-22", 1320),
        ("2026-10-23", 1335, 1.136),
        ("2026-10-26", 1340, 0.375),
        ("2026-10-27", 1349.98, 0.745),
    ],
    "00700.HK": [
        ("2026-10-22", 385),
        ("2026-10-23", 386, 0.26),
        ("2026-10-26", 388, 0.52),
        ("2026-10-27", 390, 0.52),
    ],
    "600036.SH": [
        ("2026-10-22", 42.0),
        ("2026-10-23", 42.2, 0.476),
        ("2026-10-26", 42.3, 0.237),
        ("2026-10-27", 42.5, 0.473),
    ],
    "03968.HK": [
        ("2026-10-22", 43.0),
        ("2026-10-23", 42.9, -0.233),
        ("2026-10-26", 42.8, -0.233),
        ("2026-10-27", 42.6, -0.467),
    ],
}


@pytest.mark.parametrize("order", [[0, 1, 2], [0, 2, 1], [2, 1, 0]])
def test_a_listing_another_row_took_is_out_of_a_rows_reach_whichever_row_comes_first(fill, order):
    lines = [("贵州茅台", 1349.98), ("招商银行", 42.5), ("招商银行", 42.6)]
    rows = [row("517180.SH", n + 1, *lines[i]) for n, i in enumerate(order)]

    def by_close(api: _Api) -> list[Any]:
        out, _ = fill(rows, api)
        return [
            next(r["componentCode"] for r in out if r["close"] == close) for close in (42.5, 42.6)
        ]

    # The 42.6 row takes 03968.HK; the 42.5 row is left the A share.
    assert by_close(lookup(CMB2, CMB2_QUOTES, history=CMB2_BARS)) == ["600036.SH", "03968.HK"]
    # No daily closes: nothing is ruled out.
    assert by_close(lookup(CMB2, CMB2_QUOTES)) == [None, None]


@pytest.mark.parametrize("fund", ["517180.SH", "159920.SZ"])
@pytest.mark.parametrize("history", [CMB2_BARS, None], ids=["bars", "no-bars"])
def test_the_listing_left_over_is_not_filled_when_nothing_shows_it_at_the_rows_close(
    fill, fund, history
):
    # The other 招商银行 row takes 03968.HK; the 41.0 row agrees with nothing the A share
    # shows.
    first = (
        row(fund, 1, "贵州茅台", 1349.98) if fund == "517180.SH" else row(fund, 1, "腾讯控股", 390)
    )
    rows, _ = fill(
        [first, row(fund, 2, "招商银行", 42.6), row(fund, 3, "招商银行", 41.0)],
        lookup(CMB2, CMB2_QUOTES, history=history),
    )
    assert rows[2]["componentCode"] is None


@pytest.mark.parametrize("order", [[0, 1], [1, 0]])
def test_a_row_with_two_listings_is_weighed_alike_wherever_the_row_taking_the_other_stands(
    fill, order
):
    # 中国石油 could be 601857.SH or 00857.HK (中国石油股份), which the 中国石油股份 row takes.
    # The A share's quote shows 13.38 as its previous close; its bars reach that session and
    # show another close there: the quote alone settles only a name with one listing.
    api = lookup(
        {
            "中国石油": [("601857.SH", "中国石油"), ("00857.HK", "中国石油股份")],
            "中国石油股份": [("00857.HK", "中国石油股份")],
        },
        {"601857.SH": [13.38, 13.2], "00857.HK": [7.2, 7.25]},
        history={
            "601857.SH": sessions([("2026-10-26", 13.3), ("2026-10-27", 13.5)]),
            "00857.HK": sessions([("2026-10-26", 7.15), ("2026-10-27", 7.2)]),
        },
    )
    lines = [("中国石油", 13.38), ("中国石油股份", 7.2)]
    rows, _ = fill([row("517180.SH", n + 1, *lines[i]) for n, i in enumerate(order)], api)
    assert [r["componentCode"] for r in rows] == ["00857.HK" if i == 1 else None for i in order]


TENCENT = {"腾讯控股": [("00700.HK", "腾讯控股")]}
TENCENT_QUOTE = {"00700.HK": [386.4, 390]}


@pytest.mark.parametrize("order", [[0, 1], [1, 0]])
def test_a_listing_two_rows_could_each_be_goes_to_neither(fill, order):
    # Two rows under a name with one listing, each at a price its quote shows (and its bars).
    api = lookup(TENCENT, TENCENT_QUOTE)
    bars = with_closes(api, {"00700.HK": sessions([("2026-10-26", 385), ("2026-10-27", 386.4)])})
    rows = [row("159920.SZ", n + 1, "腾讯控股", [390, 386.4][i]) for n, i in enumerate(order)]
    assert codes_of(fill(rows, api)[0]) == [None, None]
    assert codes_of(fill(rows, bars)[0]) == [None, None]
    # Two rows without a price under one exact name, in what is a Hong Kong ETF.
    named = lookup({**TENCENT, "小米集团": [("01810.HK", "小米集团")]}, TENCENT_QUOTE)
    unpriced = [
        row("159920.SZ", 1, "腾讯控股", 390),
        *[row("159920.SZ", i + 2, "小米集团", None) for i in order],
    ]
    assert codes_of(fill(unpriced, named)[0]) == ["00700.HK", None, None]
    # One row under the name: it is taken, on the quote and on the name alone.
    assert codes_of(fill([row("159920.SZ", 1, "腾讯控股", 390)], bars)[0]) == ["00700.HK"]
    one_each = [row("159920.SZ", 1, "腾讯控股", 390), row("159920.SZ", 2, "小米集团", None)]
    assert codes_of(fill(one_each, named)[0]) == ["00700.HK", "01810.HK"]


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 2, 0]])
def test_a_listing_two_priced_rows_both_pick_is_not_a_third_rows_on_its_name(fill, order):
    # 腾讯控股 three times in a Hong Kong ETF: two rows at prices its quote shows (390 and
    # 386.4), one without a price.
    closes = [390, 386.4, None]
    rows = [row("159920.SZ", n + 1, "腾讯控股", closes[i]) for n, i in enumerate(order)]
    assert codes_of(fill(rows, lookup(TENCENT, TENCENT_QUOTE))[0]) == [None, None, None]


def test_one_priced_row_takes_the_listing_and_leaves_none_for_the_name(fill):
    rows = [row("159920.SZ", 1, "腾讯控股", 390), row("159920.SZ", 2, "腾讯控股", None)]
    assert codes_of(fill(rows, lookup(TENCENT, TENCENT_QUOTE))[0]) == ["00700.HK", None]


@pytest.mark.parametrize("closes", [[42.3, 42.5], [42.5, 42.3]])
def test_a_listing_the_evidence_leaves_two_rows_with_two_listings_goes_to_neither(fill, closes):
    # The 招商银行 rows sit at the A share's previous close and latest price, the two
    # sessions its quote shows, where the H share's bars show other closes.
    api = lookup(
        {"招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")]},
        {"600036.SH": [42.5, 42.3], "03968.HK": [52.6, 52.4]},
        history={
            "600036.SH": sessions([("2026-10-26", 42.2), ("2026-10-27", 42.5)]),
            "03968.HK": sessions([("2026-10-26", 52.1), ("2026-10-27", 52.6)]),
        },
    )
    rows = [row("510300.SH", n + 1, "招商银行", close) for n, close in enumerate(closes)]
    assert codes_of(fill(rows, api)[0]) == [None, None]
    assert codes_of(fill([row("510300.SH", 1, "招商银行", 42.3)], api)[0]) == ["600036.SH"]


def test_a_listing_that_only_starts_with_the_rows_name_never_stands_on_the_name(fill):
    # 比亚迪电 (a name the exchange cut short) finds 比亚迪电子 only as a longer name, and no
    # price of it.
    api = lookup({**TENCENT, "比亚迪电": [("00285.HK", "比亚迪电子")]}, TENCENT_QUOTE)
    rows = [row("159920.SZ", 1, "腾讯控股", 390), row("159920.SZ", 2, "比亚迪电", 30.2)]
    assert codes_of(fill(rows, api)[0]) == ["00700.HK", None]
    assert codes_of(fill(rows, with_closes(api, {}))[0]) == ["00700.HK", None]
    # Under its full name the same listing stands, in what is a Hong Kong ETF.
    exact = lookup({**TENCENT, "比亚迪电子": [("00285.HK", "比亚迪电子")]}, TENCENT_QUOTE)
    assert codes_of(fill([rows[0], row("159920.SZ", 2, "比亚迪电子", 30.2)], exact)[0]) == [
        "00700.HK",
        "00285.HK",
    ]


def test_a_name_does_not_stand_in_an_etf_where_another_names_lookup_failed(fill):
    # 上海银行 is ex-dividend (previous close adjusted, the list keeps 9.55): only its name
    # tells it. 腾讯控股's lookup failed; found, it would have shown Hong Kong stocks too.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "上海银行": [("601229.SH", "上海银行")],
        "腾讯控股": [],
    }
    prices = {"600519.SH": [1335, 1349.98], "601229.SH": [9.25, 9.45]}
    rows = [
        row("510300.SH", 1, "贵州茅台", 1349.98),
        row("510300.SH", 2, "腾讯控股", 386.4),
        row("510300.SH", 3, "上海银行", 9.55),
    ]
    failed = lookup(search, prices, fail_search="腾讯控股", history={})
    assert codes_of(fill(rows, failed)[0]) == ["600519.SH", None, None]
    # A name that merely finds nothing hides nothing.
    assert codes_of(fill(rows, lookup(search, prices, history={}))[0]) == [
        "600519.SH",
        None,
        "601229.SH",
    ]


# 丙丙 has an exact listing in Shenzhen and a longer name (another company) in Shanghai.
TWO_IN_ONE_MARKET = {
    "甲甲": [("600001.SH", "甲甲")],
    "乙乙": [("600002.SH", "乙乙")],
    "丙丙": [("000003.SZ", "丙丙"), ("600003.SH", "丙丙丁")],
}
THREE_ROWS = [
    row("510300.SH", 1, "甲甲", 10),
    row("510300.SH", 2, "乙乙", 20),
    row("510300.SH", 3, "丙丙", 30),
]


@pytest.mark.parametrize(("longer", "code"), [(30.01, None), (31.5, "000003.SZ")])
def test_takes_neither_of_two_listings_in_one_market_at_the_rows_close(fill, longer, code):
    prices = {
        "600001.SH": [10, 10.1],
        "600002.SH": [20, 20.2],
        "000003.SZ": [30, 30.3],
        "600003.SH": [longer, longer + 0.2],
    }
    api = barred(lookup(TWO_IN_ONE_MARKET, prices), prices)
    assert codes_of(fill(THREE_ROWS, api)[0]) == ["600001.SH", "600002.SH", code]


@pytest.mark.parametrize(("longer_change", "code"), [(1.5, None), (-0.7, "000003.SZ")])
def test_two_listings_at_the_close_with_the_rows_change_too_are_still_two(
    fill, longer_change, code
):
    api = showing(
        lookup(TWO_IN_ONE_MARKET, {}),
        [
            ("600001.SH", [("2026-10-27", 10)]),
            ("600002.SH", [("2026-10-27", 20)]),
            ("000003.SZ", [("2026-10-27", 30, 1.5)]),
            ("600003.SH", [("2026-10-27", 30.01, longer_change)]),
        ],
    )
    changed = [*THREE_ROWS[:2], {**THREE_ROWS[2], "pctChange": 1.5}]
    assert codes_of(fill(changed, api)[0]) == ["600001.SH", "600002.SH", code]


@pytest.mark.parametrize(
    ("longer", "quote", "code"),
    [
        # The longer name's bars stop at 10-23 on the row's price, and its quote has moved
        # since: its 10-27 close is not shown.
        (sessions([("2026-10-22", 29.5), ("2026-10-23", 30.01)]), [31.5, 31.6], None),
        # Its bars reaching the list day, at that close: the one listing left.
        (
            sessions([("2026-10-23", 29.5), ("2026-10-26", 30.4), ("2026-10-27", 30.01)]),
            [30.01, 30.3],
            "600003.SH",
        ),
    ],
)
def test_a_listings_last_close_is_not_the_list_days_when_its_bars_end_before_it(
    fill, longer, quote, code
):
    # The list day is 10-27, and the exact listing closed elsewhere.
    prices = {
        "600001.SH": [10, 10.1],
        "600002.SH": [20, 20.2],
        "000003.SZ": [28, 28.3],
        "600003.SH": quote,
    }
    api = barred(
        lookup(TWO_IN_ONE_MARKET, prices), {"600001.SH": [10], "600002.SH": [20], "000003.SZ": [28]}
    )
    api = api.but(history={**api.history, "600003.SH": longer})
    assert codes_of(fill(THREE_ROWS, api)[0]) == ["600001.SH", "600002.SH", code]


def test_a_name_stands_for_the_one_priced_listing_still_open_and_for_none_of_several(fill):
    # No daily closes came, and no quote is at the row's price: nothing is ruled out.
    prices = {
        "600001.SH": [10, 10.1],
        "600002.SH": [20, 20.2],
        "000003.SZ": [28, 28.3],
        "600003.SH": [31.5, 31.6],
    }
    assert codes_of(fill(THREE_ROWS, lookup(TWO_IN_ONE_MARKET, prices, history={}))[0]) == [
        "600001.SH",
        "600002.SH",
        None,
    ]
    alone = {**TWO_IN_ONE_MARKET, "丙丙": [("000003.SZ", "丙丙")]}
    assert codes_of(fill(THREE_ROWS, lookup(alone, prices, history={}))[0]) == [
        "600001.SH",
        "600002.SH",
        "000003.SZ",
    ]
    # The longer name alone never stands on the name.
    longer_only = {**TWO_IN_ONE_MARKET, "丙丙": [("600003.SH", "丙丙丁")]}
    assert codes_of(fill(THREE_ROWS, lookup(longer_only, prices, history={}))[0]) == [
        "600001.SH",
        "600002.SH",
        None,
    ]


def test_daily_closes_reach_back_far_enough_to_leave_four_sessions_after_a_long_holiday(fill):
    api = lookup({"中国移动": AH_MOBILE}, MOBILE_PRICES, history={})
    fill([row("517180.SH", 1, "中国移动", 101.3)], api)
    start, end = api.windows[0]
    weekdays, day = 0, start
    while day <= end:
        if dt.date.fromisoformat(day).weekday() < 5:
            weekdays += 1
        day = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    # A week of closed sessions and a weekday the bars have not reached yet, and four
    # sessions are left.
    assert weekdays - 6 - 1 >= 4


# 517180.SH's A rows carry 10-20 closes, its H rows 10-22's. 恒瑞医药 is the H row (47.44
# on 10-22); its A share's bars end before the A shares' list day.
LATE_A_SEARCH = {
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
}
LATE_A_BARS = {
    "601857.SH": [("2026-10-20", 13.38), ("2026-10-22", 13.0)],
    "601088.SH": [("2026-10-20", 38.6), ("2026-10-22", 38.0)],
    "600519.SH": [("2026-10-20", 1400), ("2026-10-22", 1420)],
    "00291.HK": [("2026-10-20", 19.0), ("2026-10-22", 19.48)],
    "00700.HK": [("2026-10-20", 380), ("2026-10-22", 385.2)],
    "01276.HK": [("2026-10-20", 46.1), ("2026-10-22", 47.44)],
}
LATE_A_SHARE = [("2026-10-19", 46.9)]


def _late_a(
    fill: Any, a_quote: list[float], a_bars: list[Bar] = LATE_A_SHARE, quote_date: str = QUOTE_DATE
) -> Any:
    """The other listings as a lookup brings them; the A share's bars as given."""
    api = showing(
        lookup(
            LATE_A_SEARCH, {"600276.SH": a_quote, "01276.HK": [47.6, 47.8]}, quote_date=quote_date
        ),
        LATE_A_BARS,
    )
    api = api.but(history={**api.history, "600276.SH": a_bars})
    rows = _etf517(
        ("中国石油", 13.38),
        ("中国神华", 38.6),
        ("贵州茅台", 1400),
        ("华润啤酒", 19.48),
        ("腾讯控股", 385.2),
        ("恒瑞医药", 47.44),
    )
    return fill(rows, api)


def test_a_listings_last_close_does_not_rule_it_out_when_the_quote_shows_it_traded_since(fill):
    # The A share's bars stop at 10-19 (not suspended: its previous close is 47.44, its
    # latest 48.3); its 10-20 close is not known.
    rows, unresolved = _late_a(fill, [47.44, 48.3])
    assert rows[5]["componentCode"] is None
    assert [u["componentName"] for u in unresolved] == ["恒瑞医药"]


def test_a_listing_is_checked_on_its_markets_list_day_once_its_bars_reach_it(fill):
    reach = sessions([("2026-10-19", 46.9), ("2026-10-20", 46.95), ("2026-10-22", 47.6)])
    assert _late_a(fill, [47.6, 48.3], reach, "2026-10-23")[0][5]["componentCode"] == "01276.HK"


@pytest.mark.parametrize(
    ("a_quote", "quote_date"),
    [
        ([46.9, 46.9], QUOTE_DATE),
        ([46.9, 0], QUOTE_DATE),
        ([46.9, 47.5], QUOTE_DATE),
        ([46.9, 46.9], "2026-10-19"),
    ],
)
def test_a_quote_still_at_the_last_close_does_not_stand_in_for_the_bars(fill, a_quote, quote_date):
    # A suspended listing would have a bar on the list day all the same, so this shows
    # nothing of that day; a quote of a day before the list day says nothing of it.
    assert _late_a(fill, a_quote, LATE_A_SHARE, quote_date)[0][5]["componentCode"] is None


# ---- what a listing's evidence covers, and who owns a code ----

# Both markets' list days are known: 10-20 for the A shares (中国石油, 中国神华), 10-22 for
# the Hong Kong ones (华润啤酒, 腾讯控股). 恒瑞医药 is the A share at its 10-20 close; the H
# share closed at 47.44 on 10-22.
COVER_DAYS = [
    "2026-10-16",
    "2026-10-19",
    "2026-10-20",
    "2026-10-21",
    "2026-10-22",
    "2026-10-23",
    "2026-10-26",
    "2026-10-27",
]


def _cover_bars(*closes: float) -> list[Bar]:
    return list(zip(COVER_DAYS, closes, strict=True))


COVER_SEARCH = {
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "华润啤酒": [("00291.HK", "华润啤酒")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "恒瑞医药": [("600276.SH", "恒瑞医药"), ("01276.HK", "恒瑞医药")],
}
COVER_HISTORY = {
    "601857.SH": _cover_bars(12.9, 13.1, 13.38, 13.2, 13.0, 13.1, 13.2, 13.3),
    "601088.SH": _cover_bars(38.0, 38.2, 38.6, 38.4, 38.0, 38.1, 38.2, 38.3),
    "00291.HK": _cover_bars(18.6, 18.8, 19.0, 19.2, 19.48, 19.5, 19.6, 19.7),
    "00700.HK": _cover_bars(375, 378, 380, 383, 385.2, 386, 388, 389),
    "01276.HK": _cover_bars(45.5, 45.8, 46.1, 46.8, 47.44, 47.5, 47.6, 47.7),
}
COVER_PRICES = {
    "601857.SH": [13.3, 13.4],
    "601088.SH": [38.3, 38.5],
    "00291.HK": [19.7, 19.8],
    "00700.HK": [389, 390],
    "01276.HK": [47.7, 47.8],
}
COVER_ROWS = _etf517(
    ("中国石油", 13.38),
    ("中国神华", 38.6),
    ("华润啤酒", 19.48),
    ("腾讯控股", 385.2),
    ("恒瑞医药", 47.44),
)


@pytest.mark.parametrize(
    "a_bars",
    [
        [("2026-10-19", 46.9)],
        pytest.param(
            [
                ("2026-10-14", 46.0),
                ("2026-10-15", 46.3),
                ("2026-10-16", 46.6),
                ("2026-10-19", 46.9),
            ],
            marks=XFAIL_CLI,
        ),
    ],
    ids=["one-bar", "four-bars"],
)
def test_a_listing_is_not_ruled_out_by_bars_and_a_quote_that_stop_before_its_list_day(fill, a_bars):
    # The A share's quote and bars stop at 10-19: its 10-20 close is not known, however
    # many earlier sessions the bars hold.
    prices = {**COVER_PRICES, "600276.SH": [46.9, 46.9, "2026-10-19"]}
    api = lookup(COVER_SEARCH, prices, history={**COVER_HISTORY, "600276.SH": a_bars})
    rows, unresolved = fill(COVER_ROWS, api)
    assert codes_of(rows) == ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]
    assert [u["componentName"] for u in unresolved] == ["恒瑞医药"]


def test_a_listing_whose_bars_reach_its_list_day_at_another_close_is_ruled_out(fill):
    a_bars = [
        ("2026-10-15", 46.3),
        ("2026-10-16", 46.6),
        ("2026-10-19", 46.9),
        ("2026-10-20", 46.95),
    ]
    prices = {**COVER_PRICES, "600276.SH": [46.95, 47.0, "2026-10-21"]}
    api = lookup(COVER_SEARCH, prices, history={**COVER_HISTORY, "600276.SH": a_bars})
    assert codes_of(fill(COVER_ROWS, api)[0])[4] == "01276.HK"


@XFAIL_CLI
def test_a_listing_whose_quote_is_behind_its_markets_is_not_ruled_out(fill):
    # No list day is known. The A share's quote is of 10-19 while 贵州茅台's is of the
    # quote day, and its bars stop with it: what it closed at since is not known.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "腾讯控股": [("00700.HK", "腾讯控股")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    prices = {"600519.SH": [1349.98, 1355.9], "00700.HK": [390, 392], "03968.HK": [42.5, 42.6]}
    history = {
        "600036.SH": sessions([("2026-10-16", 42.2), ("2026-10-19", 42.3)]),
        "03968.HK": sessions([("2026-10-26", 42.2), ("2026-10-27", 42.5)]),
    }
    rows = [
        row("517180.SH", 1, "贵州茅台", 1349.98),
        row("517180.SH", 2, "腾讯控股", 390),
        row("517180.SH", 3, "招商银行", 42.5),
    ]
    behind = lookup(search, {**prices, "600036.SH": [42.3, 42.3, "2026-10-19"]}, history=history)
    assert codes_of(fill(rows, behind)[0]) == ["600519.SH", "00700.HK", None]
    # The A share's quote of the quote day, at another price, does rule it out.
    current = {**history, "600036.SH": sessions([("2026-10-26", 42.2), ("2026-10-27", 42.3)])}
    assert codes_of(
        fill(rows, lookup(search, {**prices, "600036.SH": [42.3, 42.4]}, history=current))[0]
    ) == [
        "600519.SH",
        "00700.HK",
        "03968.HK",
    ]


@pytest.mark.parametrize(
    ("dates", "code"),
    [
        pytest.param(["2026-10-27"] * 4, None, marks=XFAIL_CLI),
        (["2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"], "03968.HK"),
    ],
    ids=["one-day-four-times", "four-days"],
)
def test_a_day_the_bars_hold_twice_counts_as_one_session(fill, dates, code):
    # A Hong Kong ETF, no list day: the A share is ruled out only by four sessions.
    search = {
        "腾讯控股": [("00700.HK", "腾讯控股")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    history = {
        "600036.SH": [(day, 42.3) for day in dates],
        "03968.HK": [
            ("2026-10-22", 42.0),
            ("2026-10-23", 42.1),
            ("2026-10-26", 42.2),
            ("2026-10-27", 42.5),
        ],
    }
    api = lookup(
        search,
        {"00700.HK": [390, 392], "600036.SH": [42.3, 42.4], "03968.HK": [42.5, 42.6]},
        history=history,
    )
    rows, _ = fill(
        [row("159920.SZ", 1, "腾讯控股", 390), row("159920.SZ", 2, "招商银行", 42.5)], api
    )
    assert codes_of(rows) == ["00700.HK", code]


# 中国石油 can be the A share or 00857.HK (中国石油股份, a longer name); its bars and quote rule
# the A share out at 7.2. 中国石油股份 has 00857.HK alone, which its quote confirms.
PETRO_SEARCH = {
    "中国石油": [("601857.SH", "中国石油"), ("00857.HK", "中国石油股份")],
    "中国石油股份": [("00857.HK", "中国石油股份")],
}
PETRO = lookup(
    PETRO_SEARCH,
    {"601857.SH": [13.38, 13.2], "00857.HK": [7.2, 7.25]},
    history={
        "601857.SH": sessions([("2026-10-26", 13.3), ("2026-10-27", 13.38)]),
        "00857.HK": sessions([("2026-10-26", 7.15), ("2026-10-27", 7.2)]),
    },
)


@XFAIL_CLI
@pytest.mark.parametrize("order", [[0, 1], [1, 0]])
def test_a_listing_two_rows_claim_in_different_steps_goes_to_neither(fill, order):
    # Each row alone is 00857.HK — one by its quote, the other by its bars once the A
    # share is ruled out — so together one of them is not, and which is not known.
    for name in ("中国石油", "中国石油股份"):
        assert codes_of(fill([row("517180.SH", 1, name, 7.2)], PETRO)[0]) == ["00857.HK"]
    names = ["中国石油", "中国石油股份"]
    rows, unresolved = fill(
        [row("517180.SH", n + 1, names[i], 7.2) for n, i in enumerate(order)], PETRO
    )
    assert codes_of(rows) == [None, None]
    assert len(unresolved) == 2


@XFAIL_CLI
def test_a_listing_two_rows_claim_is_not_a_third_rows_on_its_name(fill):
    rows = [
        row("517180.SH", 1, "中国石油", 7.2),
        row("517180.SH", 2, "中国石油股份", 7.2),
        row("517180.SH", 3, "中国石油股份", None),
    ]
    assert codes_of(fill(rows, PETRO)[0]) == [None, None, None]


@XFAIL_CLI
def test_a_code_the_api_carried_on_another_row_is_not_filled_into_a_second_row(fill):
    carried = {
        "fundCode": "517180.SH",
        "serialNumber": 2,
        "componentCode": "00857.HK",
        "componentName": "中国石油股份",
        "close": 7.2,
    }
    rows, unresolved = fill([row("517180.SH", 1, "中国石油", 7.2), carried], PETRO)
    assert codes_of(rows) == [None, "00857.HK"]
    assert rows[1] is carried
    assert [u["componentName"] for u in unresolved] == ["中国石油"]
    # Nor on the quote alone, nor on the name alone; another ETF's code is no obstacle.
    alone = [row("517180.SH", 1, "中国石油股份", 7.2), carried]
    assert codes_of(fill(alone, PETRO)[0]) == [None, "00857.HK"]
    unpriced = [row("517180.SH", 1, "中国石油股份", None), carried]
    assert codes_of(fill(unpriced, PETRO)[0]) == [None, "00857.HK"]
    elsewhere = [row("513180.SH", 1, "中国石油股份", 7.2), carried]
    assert codes_of(fill(elsewhere, PETRO)[0]) == ["00857.HK", "00857.HK"]


@XFAIL_CLI
@pytest.mark.parametrize("carried_code", ["600036.SH", "600036"])
def test_a_code_the_api_carried_is_out_of_a_rows_reach_like_one_another_row_took(
    fill, carried_code
):
    # The 42.5 row agrees with both 招商银行 listings; the A share is carried on another row
    # (with or without its exchange suffix), which leaves the row the H share.
    carried = {
        "fundCode": "517180.SH",
        "serialNumber": 2,
        "componentCode": carried_code,
        "componentName": "招商银行",
        "close": 42.3,
    }
    rows = [
        row("517180.SH", 1, "贵州茅台", 1349.98),
        carried,
        row("517180.SH", 3, "招商银行", 42.5),
    ]
    out, _ = fill(rows, lookup(CMB2, CMB2_QUOTES, history=CMB2_BARS))
    assert codes_of(out) == ["600519.SH", carried_code, "03968.HK"]


@XFAIL_CLI
@pytest.mark.parametrize("fund", ["510300.SH", "159919.SZ"])
def test_two_stocks_of_one_name_on_two_exchanges_stay_null_without_a_price(fill, fund):
    # The ETF's own exchange settles one bond listed on two exchanges, not two companies.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "甲乙": [("600010.SH", "甲乙"), ("000010.SZ", "甲乙")],
    }
    api = lookup(search, {"600519.SH": [1335, 1349.98]})
    rows, unresolved = fill([row(fund, 1, "贵州茅台", 1349.98), row(fund, 2, "甲乙", None)], api)
    assert codes_of(rows) == ["600519.SH", None]
    assert [u["componentName"] for u in unresolved] == ["甲乙"]


def test_the_etfs_exchange_settles_only_bonds_of_one_name(fill):
    bonds = lookup(
        {"26国债15": [("802615.BJ", "26国债15", "bond"), ("019848.SH", "26国债15", "bond")]}, {}
    )
    assert codes_of(fill([row("511010.SH", 1, "26国债15", None)], bonds)[0]) == ["019848.SH"]
    # A bond and a stock that share a name are two securities.
    mixed = lookup({"甲乙": [("600010.SH", "甲乙"), ("019848.SH", "甲乙", "bond")]}, {})
    assert codes_of(fill([row("511010.SH", 1, "甲乙", None)], mixed)[0]) == [None]


@XFAIL_CLI
def test_a_code_the_api_carried_counts_as_evidence_of_the_etfs_market(fill):
    # 513180.SH holds Hong Kong stocks: 00700.HK shows it, placed by its quote or carried
    # by the API alike. With the day K down nothing rules 600028.SH out, but in a Hong
    # Kong ETF the 中国石化 row at 4.9 is not taken for it on its name.
    search = {"中国石化": [("600028.SH", "中国石化")], "腾讯控股": [("00700.HK", "腾讯控股")]}
    api = lookup(search, {"600028.SH": [5.56, 5.51], "00700.HK": [386.4, 390]}, closes_error=DOWN)
    carried = {
        "fundCode": "513180.SH",
        "serialNumber": 1,
        "componentCode": "00700.HK",
        "componentName": "腾讯控股",
        "close": 390,
    }
    placed = row("513180.SH", 1, "腾讯控股", 390)
    for first in (placed, carried):
        assert codes_of(fill([first, row("513180.SH", 2, "中国石化", 4.9)], api)[0]) == [
            "00700.HK",
            None,
        ]


@pytest.mark.parametrize(
    ("carried_codes", "code"),
    [
        pytest.param(["00700.HK", "600519.SH"], None, marks=XFAIL_CLI),
        (["600519.SH"], "019848.SH"),
        (["600519"], "019848.SH"),
    ],
    ids=["hong-kong-and-a-share", "a-share", "bare-code"],
)
def test_carried_codes_decide_whether_the_etf_trades_in_one_market(fill, carried_codes, code):
    # A priceless bond on two exchanges is taken on the ETF's exchange only in an ETF of one
    # market. A code without an exchange suffix says nothing of the market: the bond's own
    # listings show it, as with no carried code at all.
    bonds = lookup(
        {"26国债15": [("802615.BJ", "26国债15", "bond"), ("019848.SH", "26国债15", "bond")]}, {}
    )
    carried = [
        {
            "fundCode": "511010.SH",
            "serialNumber": i + 2,
            "componentCode": c,
            "componentName": f"成分{i}",
            "close": 1.0,
        }
        for i, c in enumerate(carried_codes)
    ]
    rows, _ = fill([row("511010.SH", 1, "26国债15", None), *carried], bonds)
    assert codes_of(rows) == [code, *carried_codes]


# 510300.SH-style A rows date the A shares to 10-26 (贵州茅台, 五粮液); 腾讯控股 makes it an
# A+H ETF. 招商银行 is the A share at its 10-26 close (42.0); the H share's bars and quote
# show every recent session, none at 42.0.
DUP_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "五粮液": [("000858.SZ", "五粮液")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
DUP_HISTORY = {
    "600519.SH": [
        ("2026-10-21", 1300),
        ("2026-10-22", 1310),
        ("2026-10-23", 1320),
        ("2026-10-26", 1349.98),
        ("2026-10-27", 1360),
    ],
    "000858.SZ": [
        ("2026-10-21", 70),
        ("2026-10-22", 71),
        ("2026-10-23", 72),
        ("2026-10-26", 75.63),
        ("2026-10-27", 76),
    ],
    "600036.SH": [
        ("2026-10-21", 41.5),
        ("2026-10-22", 41.7),
        ("2026-10-23", 41.8),
        ("2026-10-26", 42.0),
        ("2026-10-27", 41.9),
    ],
    "03968.HK": [
        ("2026-10-21", 44.5),
        ("2026-10-22", 44.7),
        ("2026-10-23", 44.8),
        ("2026-10-26", 44.9),
        ("2026-10-27", 45.1),
    ],
}
DUP_PRICES = {
    "600519.SH": [1360, 1370],
    "000858.SZ": [76, 77],
    "00700.HK": [390, 392],
    "600036.SH": [41.9, 42.1],
    "03968.HK": [45.1, 45.3],
}
DUP_ROWS = [
    row("517180.SH", 1, "贵州茅台", 1349.98),
    row("517180.SH", 2, "五粮液", 75.63),
    row("517180.SH", 3, "腾讯控股", 390),
    row("517180.SH", 4, "招商银行", 42.0),
]


@pytest.mark.parametrize("times", [1, pytest.param(2, marks=XFAIL_CLI)], ids=["once", "twice"])
def test_a_bar_given_twice_still_dates_the_list(fill, times):
    history = {
        code: [bar for bar in bars for _ in range(times)] for code, bars in DUP_HISTORY.items()
    }
    rows, _ = fill(DUP_ROWS, lookup(DUP_SEARCH, DUP_PRICES, history=history))
    # The A shares' list day (10-26) is what makes the A share's 42.0 the sure one.
    assert codes_of(rows) == ["600519.SH", "000858.SZ", "00700.HK", "600036.SH"]


@XFAIL_CLI
@pytest.mark.parametrize("driver", ["sync", "async"])
def test_the_list_day_is_voted_on_dates_not_on_bars(driver):
    history = {code: [bar for bar in bars for _ in (0, 1)] for code, bars in DUP_HISTORY.items()}
    fill = _Fill([dict(r) for r in DUP_ROWS])
    api = lookup(DUP_SEARCH, DUP_PRICES, history=history)
    if driver == "sync":
        fill_component_codes(fill, api, concurrency=1)  # type: ignore[arg-type]
    else:
        anyio.run(lambda: fill_component_codes_async(fill, _AsyncApi(api), concurrency=1))  # type: ignore[arg-type]
    assert fill.market_days == {"517180.SH": {"CN": "2026-10-26"}}


@XFAIL_CLI
def test_a_listing_without_a_bar_on_its_list_day_is_not_ruled_out(fill):
    # 恒瑞医药's A share has no bar of 10-20, the A shares' list day, though 中国石油 and
    # 中国神华 show 10-20 was a session: its close that day is not known, and the last bar
    # before it is not that close.
    rows5 = _etf517(
        ("中国石油", 13.38),
        ("中国神华", 38.6),
        ("华润啤酒", 19.48),
        ("腾讯控股", 385.2),
        ("恒瑞医药", 47.44),
    )
    moved = lookup(HENGRUI_SEARCH, {**HENGRUI_PRICES, "600276.SH": [47.1, 47.3]})
    assert codes_of(fill(rows5, showing(moved, HENGRUI_HISTORY))[0])[4] == "01276.HK"
    rows, unresolved = fill(rows5, _hengrui_with_a(HENGRUI_A))
    assert codes_of(rows)[4] is None
    assert [u["componentName"] for u in unresolved] == ["恒瑞医药"]


A_UP_TO_YESTERDAY = [
    ("2026-10-22", 42.0),
    ("2026-10-23", 42.1),
    ("2026-10-26", 42.2),
    ("2026-10-27", 42.3),
]
A_TODAY_NOT_YESTERDAY = [
    ("2026-10-21", 41.9),
    ("2026-10-22", 42.0),
    ("2026-10-23", 42.1),
    ("2026-10-26", 42.2),
    ("2026-10-28", 42.4),
]


@pytest.mark.parametrize(
    ("a_quote", "a_bars", "code"),
    [
        pytest.param([42.3, None], A_UP_TO_YESTERDAY, None, marks=XFAIL_CLI),
        pytest.param([42.3, 0], A_UP_TO_YESTERDAY, None, marks=XFAIL_CLI),
        ([42.3, 42.4], A_UP_TO_YESTERDAY, "03968.HK"),
        pytest.param([None, 42.4], A_TODAY_NOT_YESTERDAY, None, marks=XFAIL_CLI),
        ([42.3, 42.4], A_TODAY_NOT_YESTERDAY, "03968.HK"),
    ],
    ids=[
        "no-latest",
        "latest-0",
        "both",
        "no-bar-or-previous-for-yesterday",
        "previous-for-yesterday",
    ],
)
def test_each_of_the_quotes_sessions_needs_a_price_of_its_own(fill, a_quote, a_bars, code):
    # No list day; the quote is of today (10-28). The A share is ruled out only with a price
    # of today and of yesterday (10-27): a bar of that date, or the quote's latest price for
    # today and its previous close for yesterday. A price of 0 is none.
    search = {
        "腾讯控股": [("00700.HK", "腾讯控股")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    history = {
        "600036.SH": a_bars,
        "03968.HK": [
            ("2026-10-22", 42.0),
            ("2026-10-23", 42.1),
            ("2026-10-26", 42.2),
            ("2026-10-27", 42.5),
        ],
    }
    prices = {"00700.HK": [390, 392], "600036.SH": a_quote, "03968.HK": [42.5, 42.6]}
    rows, _ = fill(
        [row("159920.SZ", 1, "腾讯控股", 390), row("159920.SZ", 2, "招商银行", 42.5)],
        lookup(search, prices, history=history),
    )
    assert codes_of(rows) == ["00700.HK", code]


# ---- quote prices for days without a bar, bars that are no price, duplicate bars ----

# 517180.SH, no list day: 贵州茅台 (its quote confirms it) shows 10-27 was an A-share
# session, 腾讯控股 makes the ETF A+H. Both 招商银行 listings closed at 42.5 on 10-27 —
# each quote's previous close.
QDAY_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
QDAY_PRICES = {
    "600519.SH": [1360, 1365],
    "00700.HK": [390, 392],
    "600036.SH": [42.5, 42.6],
    "03968.HK": [42.5, 42.7],
}
QDAY_A = [
    ("2026-10-21", 42.0),
    ("2026-10-22", 42.1),
    ("2026-10-23", 42.2),
    ("2026-10-26", 42.3),
    ("2026-10-27", 42.5),
    ("2026-10-28", 42.6),
]
QDAY_HISTORY = {
    "600519.SH": [
        ("2026-10-22", 1330),
        ("2026-10-23", 1340),
        ("2026-10-26", 1350),
        ("2026-10-27", 1360),
        ("2026-10-28", 1365),
    ],
    "600036.SH": QDAY_A,
    "03968.HK": [
        ("2026-10-21", 42.9),
        ("2026-10-22", 42.8),
        ("2026-10-23", 42.7),
        ("2026-10-26", 42.6),
        ("2026-10-27", 42.5),
    ],
}
QDAY_ROWS = [
    row("517180.SH", 1, "贵州茅台", 1360),
    row("517180.SH", 2, "腾讯控股", 390),
    row("517180.SH", 3, "招商银行", 42.5),
]


@pytest.mark.parametrize(
    "a_bars",
    [QDAY_A, pytest.param([bar for bar in QDAY_A if bar[0] != "2026-10-27"], marks=XFAIL_CLI)],
    ids=["with-10-27", "without-10-27"],
)
def test_a_quote_price_counts_for_its_day_when_the_bars_skip_that_day(fill, a_bars):
    # The A share's quote puts it at 42.5 on 10-27; a bar of 10-28 does not stand for its
    # 10-27 close. Both listings may be the row, whether or not its 10-27 bar is there.
    api = lookup(QDAY_SEARCH, QDAY_PRICES, history={**QDAY_HISTORY, "600036.SH": a_bars})
    rows, unresolved = fill(QDAY_ROWS, api)
    assert codes_of(rows) == ["600519.SH", "00700.HK", None]
    assert [u["componentName"] for u in unresolved] == ["招商银行"]


@pytest.mark.parametrize("driver", ["sync", "async"])
def test_a_weekday_no_listing_traded_is_not_the_previous_closes_day(driver):
    # 10-26 (a Monday) is a holiday: no A share has a bar of it, while the bars reach the
    # quote's day (10-27). The quote's previous close is of 10-23, where the bars show it —
    # so it adds no session of its own, and the list day stays 10-23. 招商银行, left open by
    # its quote, has the day K fetched.
    search = {
        "贵州茅台": [("600519.SH", "贵州茅台")],
        "五粮液": [("000858.SZ", "五粮液")],
        "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
    }
    days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-27"]
    hk_days = ["2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"]
    history = {
        "600519.SH": list(zip(days, (1300, 1310, 1320, 1330, 1349.98, 1360), strict=True)),
        "000858.SZ": list(zip(days, (70, 71, 72, 73, 75.63, 76), strict=True)),
        "600036.SH": list(zip(days, (41.5, 41.6, 41.7, 41.8, 42.0, 42.3), strict=True)),
        "03968.HK": list(zip(hk_days, (44.5, 44.6, 44.7, 44.8, 44.9, 45.1), strict=True)),
    }
    prices = {
        "600519.SH": [1349.98, 1360, "2026-10-27"],
        "000858.SZ": [75.63, 76, "2026-10-27"],
        "600036.SH": [42.0, 42.3, "2026-10-27"],
        "03968.HK": [45.1, 45.3, "2026-10-27"],
    }
    fill = _Fill(
        [
            row("510300.SH", 1, "贵州茅台", 1349.98),
            row("510300.SH", 2, "五粮液", 75.63),
            row("510300.SH", 3, "招商银行", 42.0),
        ]
    )
    api = lookup(search, prices, history=history)
    if driver == "sync":
        fill_component_codes(fill, api, concurrency=1)  # type: ignore[arg-type]
    else:
        anyio.run(lambda: fill_component_codes_async(fill, _AsyncApi(api), concurrency=1))  # type: ignore[arg-type]
    assert fill.market_days == {"510300.SH": {"CN": "2026-10-23"}}
    assert codes_of(fill.result()[0]) == ["600519.SH", "000858.SZ", "600036.SH"]


# 恒瑞医药's A share, its list day (10-20) aside, written out in full; the other listings as
# a lookup brings them.
HENGRUI_A = [
    ("2026-10-14", 46.0),
    ("2026-10-15", 46.2),
    ("2026-10-16", 46.5),
    ("2026-10-19", 46.7),
    ("2026-10-21", 47.0),
    ("2026-10-22", 47.6),
    ("2026-10-23", 47.4),
    ("2026-10-26", 47.2),
    ("2026-10-27", 47.1),
]
HENGRUI_ROWS = _etf517(
    ("中国石油", 13.38),
    ("中国神华", 38.6),
    ("华润啤酒", 19.48),
    ("腾讯控股", 385.2),
    ("恒瑞医药", 47.44),
)


def _hengrui_with_a(a_bars: list[Bar]) -> _Api:
    others = {k: v for k, v in HENGRUI_HISTORY.items() if k != "600276.SH"}
    api = showing(lookup(HENGRUI_SEARCH, {**HENGRUI_PRICES, "600276.SH": [47.1, 47.3]}), others)
    return api.but(history={**api.history, "600276.SH": sorted(a_bars, key=lambda bar: bar[0])})


@pytest.mark.parametrize(
    ("list_day_bar", "code"),
    [
        (("2026-10-20", 46.9), "01276.HK"),
        pytest.param(None, None, marks=XFAIL_CLI),
        pytest.param(("2026-10-20", 0), None, marks=XFAIL_CLI),
        pytest.param(("2026-10-20", -1.0), None, marks=XFAIL_CLI),
        pytest.param(("2026-10-20", "n/a"), None, marks=XFAIL_CLI),
        pytest.param(("2026-10-20", None), None, marks=XFAIL_CLI),
    ],
    ids=["valid", "missing", "zero", "negative", "text", "none"],
)
def test_a_bar_whose_close_is_not_a_positive_number_is_no_price(fill, list_day_bar, code):
    a_bars = [*HENGRUI_A, *([list_day_bar] if list_day_bar else [])]
    assert codes_of(fill(HENGRUI_ROWS, _hengrui_with_a(a_bars))[0])[4] == code


# 招商银行 in a Hong Kong ETF, no list day. Both listings closed at 42.5: the A share on
# 10-27 (+0.4%), the H share on 10-26 — the day its two records give.
DUP_DAY_SEARCH = {
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
DUP_DAY_PRICES = {"00700.HK": [390, 392], "600036.SH": [42.5, 42.6], "03968.HK": [42.4, 42.7]}
DUP_DAY_A = [
    ("2026-10-21", 41.9, 0.1),
    ("2026-10-22", 42.0, 0.2),
    ("2026-10-23", 42.1, 0.2),
    ("2026-10-26", 42.33, 0.5),
    ("2026-10-27", 42.5, 0.4),
]


def _dup_day(records: list[Bar]) -> list[Any]:
    h_bars = [
        ("2026-10-21", 40.0, 0.1),
        ("2026-10-22", 40.4, 1.0),
        ("2026-10-23", 40.48, 0.2),
        *records,
        ("2026-10-27", 42.4, -0.2),
    ]
    api = lookup(
        DUP_DAY_SEARCH, DUP_DAY_PRICES, history={"600036.SH": DUP_DAY_A, "03968.HK": h_bars}
    )
    rows = [
        row("159920.SZ", 1, "腾讯控股", 390),
        with_change("159920.SZ", 2, "招商银行", 42.5, 5.0),
    ]
    return api, rows


@pytest.mark.parametrize(
    ("records", "code"),
    [
        ([("2026-10-26", 42.5, 5.0), ("2026-10-26", 42.5, 5.0)], "03968.HK"),
        pytest.param([("2026-10-26", 42.5, 2.0), ("2026-10-26", 42.5, 5.0)], None, marks=XFAIL_CLI),
        pytest.param([("2026-10-26", 42.5, 5.0), ("2026-10-26", 42.5, 2.0)], None, marks=XFAIL_CLI),
        pytest.param([("2026-10-26", 42.5, 5.0), ("2026-10-26", 42.6, 5.0)], None, marks=XFAIL_CLI),
        pytest.param([("2026-10-26", 42.6, 5.0), ("2026-10-26", 42.5, 5.0)], None, marks=XFAIL_CLI),
    ],
    ids=[
        "agree",
        "change-2-then-5",
        "change-5-then-2",
        "close-42.5-then-42.6",
        "close-42.6-then-42.5",
    ],
)
def test_records_of_one_day_that_disagree_leave_that_value_unknown_whatever_their_order(
    fill, records, code
):
    # The row's change (+5%) is the H share's on 10-26 only if its records say so: two that
    # disagree on the change leave it unknown, two that disagree on the close leave the day
    # without a price.
    api, rows = _dup_day(records)
    assert codes_of(fill(rows, api)[0]) == ["00700.HK", code]


# 517180.SH: 中国石油 and 中国神华 sit at their 10-26 closes; 招商银行 is the A share at its
# 10-26 close (42.0), which only that list day makes the sure one (腾讯控股 makes the ETF
# A+H, so no name stands). 贵州茅台 and 五粮液 sit at their quotes' previous close and bring
# no bars of the days in question.
VOTE_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "五粮液": [("000858.SZ", "五粮液")],
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
VOTE_DAYS = ["2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"]
VOTE_HISTORY = {
    "601857.SH": list(zip(VOTE_DAYS, (12.9, 13.0, 13.1, 13.38, 13.2), strict=True)),
    "601088.SH": list(zip(VOTE_DAYS, (38.0, 38.1, 38.2, 38.6, 38.4), strict=True)),
    "600036.SH": list(zip(VOTE_DAYS, (41.5, 41.7, 41.8, 42.0, 41.9), strict=True)),
    "03968.HK": list(zip(VOTE_DAYS, (44.5, 44.7, 44.8, 44.9, 45.1), strict=True)),
}
VOTE_ROWS = [
    row("517180.SH", 1, "贵州茅台", 1349.98),
    row("517180.SH", 2, "五粮液", 75.63),
    row("517180.SH", 3, "中国石油", 13.38),
    row("517180.SH", 4, "中国神华", 38.6),
    row("517180.SH", 5, "腾讯控股", 390),
    row("517180.SH", 6, "招商银行", 42.0),
]


VOTE_SETTLED_10_26 = ["601857.SH", "601088.SH", "00700.HK", "600036.SH"]
VOTE_SETTLED_10_27 = [None, None, "00700.HK", None]


@pytest.mark.parametrize(
    ("old_bar", "quote_day", "settled"),
    [
        (False, "2026-10-27", VOTE_SETTLED_10_26),
        pytest.param(True, "2026-10-27", VOTE_SETTLED_10_26, marks=XFAIL_CLI),
        pytest.param(False, "2026-10-28", VOTE_SETTLED_10_27, marks=XFAIL_CLI),
        (True, "2026-10-28", VOTE_SETTLED_10_27),
    ],
    ids=[
        "no-bars-previous-close-of-10-26",
        "one-old-bar-previous-close-of-10-26",
        "no-bars-previous-close-of-10-27",
        "one-old-bar-previous-close-of-10-27",
    ],
)
def test_a_component_with_only_its_quote_votes_on_the_list_day_by_the_quotes_date(
    fill, quote_day, settled, old_bar
):
    # Their quotes' previous close is of 10-26 (a quote of 10-27) or of 10-27 (a quote of
    # 10-28). That is their vote either way, with no bars or with one old, unrelated bar:
    # with 10-26 the list day stands, with 10-27 the A shares' rows split two to two and
    # no row of an A+H ETF is settled on a day no list day makes sure.
    prices = {
        "600519.SH": [1349.98, 1352, quote_day],
        "000858.SZ": [75.63, 76, quote_day],
        "601857.SH": [13.2, 13.3],
        "601088.SH": [38.4, 38.5],
        "00700.HK": [390, 392],
        "600036.SH": [41.9, 42.1],
        "03968.HK": [45.1, 45.3],
    }
    extra = (
        {"600519.SH": [("2026-10-14", 1200.0)], "000858.SZ": [("2026-10-14", 60.0)]}
        if old_bar
        else {}
    )
    rows, _ = fill(VOTE_ROWS, lookup(VOTE_SEARCH, prices, history={**VOTE_HISTORY, **extra}))
    assert codes_of(rows) == ["600519.SH", "000858.SZ", *settled]


# ---- known sessions, rows the API gave a code, one vote per security ----

R4_DAYS = [
    "2026-10-14",
    "2026-10-15",
    "2026-10-16",
    "2026-10-19",
    "2026-10-20",
    "2026-10-21",
    "2026-10-22",
    "2026-10-23",
    "2026-10-26",
    "2026-10-27",
]


def r4_bars(
    base: float, fixed: dict[str, float | None] | None = None, skip: tuple[str, ...] = ()
) -> list[Bar]:
    """A bar on every one of R4_DAYS, at closes no row has (``base`` and up), but for
    ``fixed`` dates and ``skip``ped ones."""
    fixed = fixed or {}
    return [
        (day, fixed[day] if day in fixed else round(base * (1 + 0.002 * i), 3))
        for i, day in enumerate(R4_DAYS)
        if day not in skip
    ]


def r4_quote(bars: list[Bar], date: str = QUOTE_DATE) -> list[Any]:
    """A quote of ``date`` whose previous close is the last bar's."""
    return [bars[-1][1], round(bars[-1][1] * 1.004, 3), date]


# 恒瑞医药 in an A+H ETF: the A shares' list day is 10-20 (中国石油, 中国神华), the Hong Kong
# ones' 10-22 (华润啤酒, 腾讯控股). The A share closed at 46.9 on 10-20; the H share at
# 47.44 on 10-22. Every listing has a bar of every session.
R4_HENGRUI_SEARCH = HENGRUI_SEARCH
R4_HENGRUI_BARS = {
    "601857.SH": r4_bars(12.0, {"2026-10-20": 13.38}),
    "601088.SH": r4_bars(36.0, {"2026-10-20": 38.6}),
    "00291.HK": r4_bars(18.0, {"2026-10-22": 19.48}),
    "00700.HK": r4_bars(360.0, {"2026-10-22": 385.2}),
    "600276.SH": r4_bars(45.0, {"2026-10-20": 46.9}),
    "01276.HK": r4_bars(44.0, {"2026-10-22": 47.44}),
}
R4_HENGRUI_ROWS = _etf517(
    ("中国石油", 13.38),
    ("中国神华", 38.6),
    ("华润啤酒", 19.48),
    ("腾讯控股", 385.2),
    ("恒瑞医药", 47.44),
)


@pytest.mark.parametrize(
    ("a_10_21", "code"),
    [
        ("valid", "01276.HK"),
        pytest.param("zero", None, marks=XFAIL_CLI),
        pytest.param("null", None, marks=XFAIL_CLI),
        pytest.param("missing", None, marks=XFAIL_CLI),
    ],
    ids=["valid", "zero", "null", "missing"],
)
def test_a_known_session_without_a_price_of_its_own_keeps_a_listing_open(fill, a_10_21, code):
    # The other A shares have a bar of 10-21; the A share's record of it has a close of
    # 47.0, of 0, of null, or is missing. Only with a price of its own is it ruled out.
    a_bars = [bar for bar in R4_HENGRUI_BARS["600276.SH"] if bar[0] != "2026-10-21"]
    if a_10_21 != "missing":
        a_bars.append(("2026-10-21", {"valid": 47.0, "zero": 0, "null": None}[a_10_21]))
    history = {**R4_HENGRUI_BARS, "600276.SH": sorted(a_bars, key=lambda bar: bar[0])}
    prices = {listing: r4_quote(bars) for listing, bars in R4_HENGRUI_BARS.items()}
    rows, _ = fill(R4_HENGRUI_ROWS, lookup(R4_HENGRUI_SEARCH, prices, history=history))
    assert codes_of(rows) == ["601857.SH", "601088.SH", "00291.HK", "00700.HK", code]


# 招商银行 in an A-share ETF, both listings at 42.5 as their quotes' previous close. No A
# share has a bar of 10-27 and 贵州茅台's bars reach 10-28 — but 五粮液's quote is of 10-27,
# so that was a session, and the A share's previous close is its 10-27 price.
R4_PREV_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "五粮液": [("000858.SZ", "五粮液")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
R4_PREV_BARS = {
    "600519.SH": [*r4_bars(1300.0, skip=("2026-10-27",)), ("2026-10-28", 1360.0)],
    "000858.SZ": r4_bars(70.0, skip=("2026-10-27",)),
    "600036.SH": [*r4_bars(40.0, skip=("2026-10-27",)), ("2026-10-28", 42.7)],
    "03968.HK": r4_bars(39.0, {"2026-10-27": 42.5}),
}
R4_PREV_ROWS = [
    row("510300.SH", 1, "贵州茅台", 1360.0),
    row("510300.SH", 2, "五粮液", 76.0),
    row("510300.SH", 3, "招商银行", 42.5),
]


@XFAIL_CLI
@pytest.mark.parametrize(
    ("wuliangye_quote", "wuliangye_10_27_bar"),
    [
        ([75.5, 76.0, "2026-10-27"], False),
        ([None, None, "2026-10-27"], False),
        ([75.5, 76.0], True),
    ],
    ids=["quote-of-10-27", "quote-of-10-27-without-prices", "bar-of-10-27"],
)
def test_a_dated_quote_shows_its_day_was_a_session(fill, wuliangye_quote, wuliangye_10_27_bar):
    bars = dict(R4_PREV_BARS)
    if wuliangye_10_27_bar:
        bars["000858.SZ"] = sorted(
            [*bars["000858.SZ"], ("2026-10-27", 75.5)], key=lambda bar: bar[0]
        )
    prices = {
        "600519.SH": [1355.0, 1360.0],
        "000858.SZ": wuliangye_quote,
        "600036.SH": [42.5, 42.7],
        "03968.HK": [42.5, 42.6],
    }
    rows, _ = fill(R4_PREV_ROWS, lookup(R4_PREV_SEARCH, prices, history=bars))
    assert codes_of(rows)[2] is None


# 517180.SH: 贵州茅台 and 五粮液 sit at their 10-27 closes, 中国石油 and 中国神华 at their 10-26
# ones — no A-share list day. 招商银行 is the A share at its 10-26 close (42.0), which only a
# list day of 10-26 would make the sure one; 腾讯控股 makes the ETF A+H.
R4_VOTE_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "五粮液": [("000858.SZ", "五粮液")],
    "中国石油": [("601857.SH", "中国石油")],
    "中国神华": [("601088.SH", "中国神华")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
R4_VOTE_BARS = {
    "600519.SH": r4_bars(1300.0, {"2026-10-27": 1349.98}),
    "000858.SZ": r4_bars(70.0, {"2026-10-27": 75.63}),
    "601857.SH": r4_bars(12.0, {"2026-10-26": 13.38}),
    "601088.SH": r4_bars(36.0, {"2026-10-26": 38.6}),
    "00700.HK": r4_bars(360.0, {"2026-10-27": 390.0}),
    "600036.SH": r4_bars(40.0, {"2026-10-26": 42.0}),
    "03968.HK": r4_bars(44.0),
}
R4_VOTE_PRICES = {listing: r4_quote(bars) for listing, bars in R4_VOTE_BARS.items()}


def _r4_vote_rows(carry: bool) -> list[dict[str, Any]]:
    rows = [
        row("517180.SH", 1, "贵州茅台", 1349.98),
        row("517180.SH", 2, "五粮液", 75.63),
        row("517180.SH", 3, "中国石油", 13.38),
        row("517180.SH", 4, "中国神华", 38.6),
        row("517180.SH", 5, "腾讯控股", 390.0),
        row("517180.SH", 6, "招商银行", 42.0),
    ]
    if carry:
        rows[0] = {**rows[0], "componentCode": "600519.SH"}
        rows[1] = {**rows[1], "componentCode": "000858.SZ"}
    return rows


@pytest.mark.parametrize(
    "carry", [False, pytest.param(True, marks=XFAIL_CLI)], ids=["names-only", "two-codes-given"]
)
def test_rows_the_api_gave_a_code_still_vote_on_the_list_day(fill, carry):
    # Two rows date the A shares to 10-27 and two to 10-26 whether or not the API gave the
    # first two their codes: no list day, and 招商银行 stays null.
    rows, _ = fill(
        _r4_vote_rows(carry), lookup(R4_VOTE_SEARCH, R4_VOTE_PRICES, history=R4_VOTE_BARS)
    )
    assert codes_of(rows)[:2] == (["600519.SH", "000858.SZ"])
    assert codes_of(rows)[5] is None


@pytest.mark.parametrize("copies", [1, pytest.param(2, marks=XFAIL_CLI)])
def test_rows_pointing_to_one_listing_are_one_vote_on_the_list_day(fill, copies):
    # 贵州茅台 at its 10-26 close is one listing's evidence, however many rows carry it: one
    # vote dates nothing, and 招商银行 stays null. 贵州茅台 itself stays null too: nothing
    # makes its 10-26 close the sure one, and in an A+H ETF no name stands.
    search = {k: R4_VOTE_SEARCH[k] for k in ("贵州茅台", "腾讯控股", "招商银行")}
    bars = {**R4_VOTE_BARS, "600519.SH": r4_bars(1300.0, {"2026-10-26": 1349.98})}
    prices = {listing: r4_quote(series) for listing, series in bars.items()}
    rows = [
        *[row("517180.SH", i + 1, "贵州茅台", 1349.98) for i in range(copies)],
        row("517180.SH", 8, "腾讯控股", 390.0),
        row("517180.SH", 9, "招商银行", 42.0),
    ]
    out, _ = fill(rows, lookup(search, prices, history=bars))
    assert codes_of(out) == [*[None] * copies, "00700.HK", None]


@XFAIL_CLI
@pytest.mark.parametrize("order", [[42.5, 41.0], [41.0, 42.5]])
def test_quote_entries_of_one_code_that_disagree_leave_the_price_unknown(order):
    # A realtime answer that lists one code twice, with two previous closes: neither is
    # taken, whichever comes first; a field they agree on is kept.
    payload = {
        "list": [
            {
                "securityCode": "600036.SH",
                "tradeDate": "2026-10-28",
                "preClose": p,
                "latestPrice": 42.6,
            }
            for p in order
        ]
    }
    assert CodeLookup(_PayloadClient(payload)).quotes(["600036.SH"]) == {  # type: ignore[arg-type]
        "600036.SH": _Quote(previous=None, latest=42.6, date="2026-10-28")
    }


@XFAIL_CLI
def test_a_day_kline_record_without_a_close_stays_a_session_without_a_price():
    payload = {
        "list": [
            {"securityCode": "600276.SH", "tradeDate": "2026-10-20", "close": 46.9},
            {"securityCode": "600276.SH", "tradeDate": "2026-10-21", "close": None},
            {"securityCode": "600276.SH", "tradeDate": "2026-10-22", "close": 0},
        ]
    }
    assert CodeLookup(_PayloadClient(payload)).closes(
        ["600276.SH"], "2026-10-08", "2026-10-28"
    ) == {  # type: ignore[arg-type]
        "600276.SH": [("2026-10-20", 46.9), ("2026-10-21", None), ("2026-10-22", None)]
    }


@XFAIL_CLI
def test_answers_of_several_batches_merge_alike_whatever_their_order():
    from gangtise_openapi._etf_components import (  # type: ignore[attr-defined]
        _clean_bars,
        _merged_history,
        _merged_quotes,
    )

    # Two answers (two batches, or the halves of a split one) that both carry 600036.SH:
    # what they agree on stays, what they disagree on is unknown, in either order.
    first = {
        "600036.SH": _Quote(previous=42.5, latest=42.6, date="2026-10-28"),
        "600519.SH": _Quote(previous=1360.0),
    }
    second = {"600036.SH": _Quote(previous=41.0, latest=42.6, date="2026-10-28")}
    for parts in ([first, second], [second, first]):
        assert _merged_quotes(parts) == {
            "600036.SH": _Quote(previous=None, latest=42.6, date="2026-10-28"),
            "600519.SH": _Quote(previous=1360.0),
        }
    one = {"600036.SH": [("2026-10-26", 42.3), ("2026-10-27", 42.5, 0.4)]}
    other = {"600036.SH": [("2026-10-27", 42.5, 2.0)], "03968.HK": [("2026-10-27", 42.4)]}
    for parts in ([one, other], [other, one]):
        merged = _merged_history(parts)
        assert _clean_bars(merged["600036.SH"]) == (
            [("2026-10-26", 42.3), ("2026-10-27", 42.5)],
            set(),
        )
        assert merged["03968.HK"] == [("2026-10-27", 42.4)]


@pytest.mark.parametrize("position", ["start", "middle", "end"])
@XFAIL_CLI
def test_a_record_without_a_price_anywhere_in_the_bars_keeps_a_listing_open(fill, position):
    # 恒瑞医药's A share has one record whose close is null — its first (10-14), one in the
    # middle (10-21), or its last (10-27, with its quote of that day) — while the other A
    # shares price every one of those sessions. What it closed at that day is not known.
    day = {"start": "2026-10-14", "middle": "2026-10-21", "end": "2026-10-27"}[position]
    a_bars = [(d, None) if d == day else (d, c) for d, c in R4_HENGRUI_BARS["600276.SH"]]
    prices = {listing: r4_quote(bars) for listing, bars in R4_HENGRUI_BARS.items()}
    if position == "end":
        prices["600276.SH"] = [a_bars[-2][1], round(a_bars[-2][1] * 1.004, 3), "2026-10-27"]
    history = {**R4_HENGRUI_BARS, "600276.SH": a_bars}
    rows, _ = fill(R4_HENGRUI_ROWS, lookup(R4_HENGRUI_SEARCH, prices, history=history))
    assert codes_of(rows) == ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]


# 517180.SH, no list day: 贵州茅台 and 腾讯控股 are confirmed by their quotes. 招商银行's A
# share is ruled out (every recent close shown, none at 42.5); its H share closed at 42.5
# on 10-27, the session before its quote's day.
R4_PREVDAY_SEARCH = {
    "贵州茅台": [("600519.SH", "贵州茅台")],
    "腾讯控股": [("00700.HK", "腾讯控股")],
    "招商银行": [("600036.SH", "招商银行"), ("03968.HK", "招商银行")],
}
R4_PREVDAY_BARS = {
    "600519.SH": r4_bars(1300.0),
    "00700.HK": r4_bars(380.0),
    "600036.SH": r4_bars(40.0),
    "03968.HK": r4_bars(39.0, {"2026-10-27": 42.5}),
}
R4_PREVDAY_ROWS = [
    row("517180.SH", 1, "贵州茅台", R4_PREVDAY_BARS["600519.SH"][-1][1]),
    row("517180.SH", 2, "腾讯控股", R4_PREVDAY_BARS["00700.HK"][-1][1]),
    row("517180.SH", 3, "招商银行", 42.5),
]


@pytest.mark.parametrize(
    "h_previous", [42.5, pytest.param(40.5, marks=XFAIL_CLI)], ids=["42.5", "adjusted-40.5"]
)
def test_a_bar_at_the_price_on_the_quotes_previous_session_counts_whatever_the_previous_close(
    fill, h_previous
):
    # The H share's 10-27 bar is at the row's price; its quote's previous close is that
    # price, or an adjusted 40.5 (an ex-dividend day). The bar shows the session either way.
    prices = {listing: r4_quote(bars) for listing, bars in R4_PREVDAY_BARS.items()}
    prices["03968.HK"] = [h_previous, 42.7, QUOTE_DATE]
    rows, _ = fill(R4_PREVDAY_ROWS, lookup(R4_PREVDAY_SEARCH, prices, history=R4_PREVDAY_BARS))
    assert codes_of(rows) == ["600519.SH", "00700.HK", "03968.HK"]


@pytest.mark.parametrize(
    ("a_quote_day", "code"),
    [("2026-10-28", "03968.HK"), pytest.param("2026-10-23", None, marks=XFAIL_CLI)],
    ids=["quote-of-10-28", "quote-of-10-23"],
)
def test_a_listing_whose_quote_lags_its_market_is_not_ruled_out(fill, a_quote_day, code):
    # No list day. 招商银行's A share has bars up to 10-28 at closes away from 42.5; its quote
    # is of 10-28 like the other A shares', or lags at 10-23. The H share closed at 42.5 on
    # 10-27, its quote's previous close.
    bars = {**R4_PREVDAY_BARS, "600036.SH": [*r4_bars(40.0), ("2026-10-28", 41.2)]}
    prices = {listing: r4_quote(series) for listing, series in bars.items()}
    prices["03968.HK"] = [42.5, 42.7, QUOTE_DATE]
    prices["600036.SH"] = [41.0, 41.2, a_quote_day]
    rows, _ = fill(R4_PREVDAY_ROWS, lookup(R4_PREVDAY_SEARCH, prices, history=bars))
    assert codes_of(rows) == ["600519.SH", "00700.HK", code]


class _PayloadClient:
    """Answers every call with one payload."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def _call(self, endpoint: str, body: Any = None) -> Any:
        return self.payload


# ---- request batching ----


def test_quotes_go_out_500_codes_a_request_and_daily_closes_600(fill):
    names = [f"成分{i}" for i in range(1001)]
    api = lookup({n: [(f"{600000 + i}.SH", n)] for i, n in enumerate(names)}, {})
    fill([row("510300.SH", i, n, 1.0) for i, n in enumerate(names)], api)
    assert sorted(len(batch) for batch in api.quoted) == [1, 500, 500]
    assert sorted(len(batch) for batch in api.asked) == [401, 600]


# ---- the securities table and the client lookups ----

# The three whole-market lists (全部A股 / 全部港股 / 全部美股), a few rows each.
SECTORS: dict[str, list[dict[str, str]]] = {
    "1000000002": [
        {"gtsCode": "600941.SH", "gtsName": "中国移动"},
        {"gtsCode": "002594.SZ", "gtsName": "比亚迪"},
        {"gtsCode": "000858.SZ", "gtsName": "五粮液"},
    ],
    "1000002615": [
        {"gtsCode": "00941.HK", "gtsName": "中国移动"},
        {"gtsCode": "01211.HK", "gtsName": "比亚迪股份"},
        {"gtsCode": "00285.HK", "gtsName": "比亚迪电子"},
        {"gtsCode": "01810.HK", "gtsName": "小米集团-W"},
        {"gtsCode": "81810.HK", "gtsName": "小米集团-WR"},
    ],
    "1000002618": [
        {"gtsCode": "TRI.O", "gtsName": "Thomson Reuters"},
        {"gtsCode": "BESS.A", "gtsName": "Bimergen Energy"},
    ],
}


class _Config:
    page_concurrency = 3


class _Client:
    """Answers the four endpoints the lookups call, and records every call."""

    config = _Config()

    def __init__(self, sectors: dict[str, Any] = SECTORS, day_kline: Any = None) -> None:
        self.sectors = sectors
        self.day_kline = day_kline
        self.calls: list[tuple[str, Any]] = []

    def _answer(self, endpoint: str, body: Any) -> Any:
        self.calls.append((endpoint, body))
        if endpoint == "reference.sector-constituents":
            listed = self.sectors[body["sectorId"]]
            if isinstance(listed, Exception):
                raise listed
            return {"total": 0, "list": listed}
        if endpoint == "reference.securities-search":
            return {"list": [{"gtsCode": "00285.HK", "gtsName": "比亚迪电子", "category": "stock"}]}
        if endpoint == "quote.realtime":
            return {"list": []}
        if endpoint == "quote.day-kline":
            return self.day_kline
        raise AssertionError(f"unexpected {endpoint}")

    def _call(self, endpoint: str, body: Any = None) -> Any:
        return self._answer(endpoint, body)


class _AsyncClient(_Client):
    async def _call(self, endpoint: str, body: Any = None) -> Any:
        return self._answer(endpoint, body)


def _table() -> _TableSearch:
    return _TableSearch([(r["gtsCode"], r["gtsName"]) for rows in SECTORS.values() for r in rows])


def _codes(search: _TableSearch, keyword: str) -> list[str] | None:
    hits = search(keyword)
    return None if hits is None else [hit["gtsCode"] for hit in hits]


def test_the_table_finds_a_name_exactly_by_ticker_or_code_with_the_names_starting_with_it():
    search = _table()
    assert _codes(search, "中国移动") == ["600941.SH", "00941.HK"]
    assert _codes(search, "比亚迪") == ["002594.SZ", "01211.HK", "00285.HK"]
    assert _codes(search, "小米集团") == ["01810.HK", "81810.HK"]
    assert _codes(search, "五 粮 液") == ["000858.SZ"]
    assert _codes(search, "TRI") == ["TRI.O"]
    assert _codes(search, "TRI.O") == ["TRI.O"]
    # Nothing carries these exactly: a truncated name, a bond, a cash line — left to search.
    for keyword in ("比亚迪电", "26国债15", "申赎现金"):
        assert search(keyword) is None


def _table_rows() -> list[dict[str, Any]]:
    return [
        row("159920.SZ", 1, "中国移动", None),
        row("159920.SZ", 2, "小米集团", None),
        row("159920.SZ", 3, "比亚迪电", None),
    ]


def test_the_table_is_three_markets_fetched_once_and_only_names_it_lacks_are_searched():
    client = _Client()
    fill_component_codes(_Fill(_table_rows()), CodeLookup(client), concurrency=3)  # type: ignore[arg-type]
    sectors = [
        body["sectorId"]
        for endpoint, body in client.calls
        if endpoint == "reference.sector-constituents"
    ]
    assert sorted(sectors) == ["1000000002", "1000002615", "1000002618"]
    assert [c for c in client.calls if c[0] == "reference.securities-search"] == [
        ("reference.securities-search", {"keyword": "比亚迪电", "top": 10})
    ]


@pytest.mark.anyio
async def test_the_async_table_is_fetched_once_under_concurrent_searches():
    client = _AsyncClient()
    await fill_component_codes_async(_Fill(_table_rows()), AsyncCodeLookup(client), concurrency=3)  # type: ignore[arg-type]
    assert len([c for c in client.calls if c[0] == "reference.sector-constituents"]) == 3
    assert [c[1]["keyword"] for c in client.calls if c[0] == "reference.securities-search"] == [
        "比亚迪电"
    ]


@pytest.mark.parametrize("broken", [ApiError("120001", code="120001"), []])
def test_the_table_is_not_used_when_a_market_fails_or_lists_nothing(broken):
    client = _Client({**SECTORS, "1000002615": broken})
    assert CodeLookup(client)._local() is None  # type: ignore[arg-type]
    hits = CodeLookup(client).search("中国移动")  # type: ignore[arg-type]
    assert [h["gtsCode"] for h in hits] == ["00285.HK"]  # the search service's answer


def test_daily_closes_are_read_oldest_first_per_code_with_each_days_change():
    # The change comes from the two closes; without a previous close, none.
    client = _Client(
        day_kline={
            "total": 3,
            "fieldList": ["securityCode", "tradeDate", "close", "preClose"],
            "list": [
                ["00941.HK", "2026-10-27", 78.1, 77.3],
                ["00941.HK", "2026-10-26", 77.3, None],
                ["600941.SH", "2026-10-26", 101.3, 100],
            ],
        }
    )
    closes = CodeLookup(client).closes(["00941.HK", "600941.SH"], "2026-10-18", "2026-10-28")  # type: ignore[arg-type]
    rounded = {
        code: [(*bar[:2], round(bar[2], 4)) if len(bar) > 2 else bar for bar in bars]
        for code, bars in closes.items()
    }
    assert rounded == {
        "00941.HK": [("2026-10-26", 77.3), ("2026-10-27", 78.1, 1.0349)],
        "600941.SH": [("2026-10-26", 101.3, 1.3)],
    }
    assert client.calls == [
        (
            "quote.day-kline",
            {
                "securityList": ["00941.HK", "600941.SH"],
                "startDate": "2026-10-18",
                "endDate": "2026-10-28",
                "fieldList": ["securityCode", "tradeDate", "close", "preClose"],
                "limit": 10_000,
            },
        )
    ]


def test_reads_a_realtime_answers_previous_close_latest_price_and_trading_day():
    class Realtime(_Client):
        def _answer(self, endpoint: str, body: Any) -> Any:
            assert endpoint == "quote.realtime"
            return {
                "list": [
                    {
                        "securityCode": "600036.SH",
                        "tradeDate": "2026-11-13",
                        "preClose": 42.63,
                        "latestPrice": 42.93,
                    },
                    {
                        "securityCode": "03968.HK",
                        "tradeDate": "20261113",
                        "preClose": 54,
                        "latestPrice": None,
                    },
                    {
                        "securityCode": "00941.HK",
                        "tradeDate": "2026-11-13",
                        "preClose": None,
                        "latestPrice": None,
                    },
                ]
            }

    quotes = CodeLookup(Realtime()).quotes(["600036.SH", "03968.HK", "00941.HK"])  # type: ignore[arg-type]
    assert quotes == {
        "600036.SH": _Quote(previous=42.63, latest=42.93, date="2026-11-13"),
        # A date in another form is not compared with the daily bars' days.
        "03968.HK": _Quote(previous=54, latest=None, date=None),
    }
