"""Async mirror of `test_fund.py`."""

from __future__ import annotations

import json
import warnings
from typing import Any

import httpx
import pandas as pd
import pytest
import respx

from gangtise_openapi._client import AsyncGangtiseClient
from gangtise_openapi._errors import GangtiseError, ValidationError
from gangtise_openapi.domains.fund import AsyncFund

_FUNDAMENTAL = "/application/open-fundamental/fund/"
_NAV = "/application/open-quote/fund/nav"

_BY_CODE = [
    ("basic_info", _FUNDAMENTAL + "basic-info"),
    ("nav", _NAV),
    ("fee_rate", _FUNDAMENTAL + "fee-rate"),
    ("manager_history", _FUNDAMENTAL + "manager-history"),
    ("asset_size", _FUNDAMENTAL + "asset-size"),
    ("holder_structure", _FUNDAMENTAL + "holder-structure"),
    ("top10_holders", _FUNDAMENTAL + "top10-holders"),
    ("asset_allocation", _FUNDAMENTAL + "asset-allocation"),
    ("stock_portfolio", _FUNDAMENTAL + "stock-portfolio"),
    ("industry_allocation", _FUNDAMENTAL + "industry-allocation"),
    ("bond_portfolio", _FUNDAMENTAL + "bond-portfolio"),
    ("bond_type_allocation", _FUNDAMENTAL + "bond-type-allocation"),
    ("fund_portfolio", _FUNDAMENTAL + "fund-portfolio"),
    ("fund_type_allocation", _FUNDAMENTAL + "fund-type-allocation"),
    ("etf_pcf_header", _FUNDAMENTAL + "etf-pcf-header"),
    ("etf_pcf_components", _FUNDAMENTAL + "etf-pcf-components"),
    ("etf_share_change", _FUNDAMENTAL + "etf-share-change"),
]


def _ok(rows: list[dict]) -> httpx.Response:
    return httpx.Response(200, json={"code": "000000", "status": True, "data": {"list": rows}})


def _body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.read())


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "path"), _BY_CODE)
async def test_async_security_goes_out_as_fund_code_list(seeded_config, method, path):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        route = router.post(path).mock(return_value=_ok([]))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            await getattr(AsyncFund(client), method)(
                security=["005827.OF", "159967.SZ", "005827.OF"]
            )
    assert route.call_count == 1
    assert _body(route) == {"fundCodeList": ["005827.OF", "159967.SZ"]}


@pytest.mark.anyio
async def test_async_manager_info_sends_names_whole_and_deduped(seeded_config):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        route = router.post(_FUNDAMENTAL + "manager-info").mock(return_value=_ok([]))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            await AsyncFund(client).manager_info(manager=["Morgan Stanley", "张坤", "张坤", "葛兰"])
    assert _body(route) == {"managerNameList": ["Morgan Stanley", "张坤", "葛兰"]}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "kwargs", "expected"),
    [
        (
            "basic_info",
            {"security": "005827.OF", "field": ["fundName", "setupDate", "fundName"]},
            {"fundCodeList": ["005827.OF"], "fieldList": ["fundName", "setupDate"]},
        ),
        (
            "nav",
            {"security": "159967.SZ", "start_date": "2026/08/25", "end_date": "20260827"},
            {"fundCodeList": ["159967.SZ"], "startDate": "2026-08-25", "endDate": "2026-08-27"},
        ),
        (
            "fee_rate",
            {"security": "003096.OF", "fee_type": ["managementFee", "custodianFee"]},
            {"fundCodeList": ["003096.OF"], "feeTypeList": ["managementFee", "custodianFee"]},
        ),
        (
            "asset_allocation",
            {
                "security": "005827.OF",
                "start_date": "2026-06-30",
                "end_date": "2026-06-30",
                "asset_level": "level1",
            },
            {
                "fundCodeList": ["005827.OF"],
                "startDate": "2026-06-30",
                "endDate": "2026-06-30",
                "assetLevelList": ["level1"],
            },
        ),
        (
            "stock_portfolio",
            {"security": "005827.OF", "position_type": "all"},
            {"fundCodeList": ["005827.OF"], "positionType": "all"},
        ),
        (
            "industry_allocation",
            {
                "security": "005827.OF",
                "industry_standard": "citicIndustry",
                "position_type": "all",
            },
            {
                "fundCodeList": ["005827.OF"],
                "industryStandard": "citicIndustry",
                "positionType": "all",
            },
        ),
        (
            "etf_share_change",
            {"security": "510300.SH", "start_date": "2026-09-17", "end_date": "2026-09-18"},
            {"fundCodeList": ["510300.SH"], "startDate": "2026-09-17", "endDate": "2026-09-18"},
        ),
        *[
            (
                m,
                {"security": "005827.OF", "start_date": "2026-03-31", "end_date": "2026-06-30"},
                {"fundCodeList": ["005827.OF"], "startDate": "2026-03-31", "endDate": "2026-06-30"},
            )
            for m in (
                "asset_size",
                "holder_structure",
                "top10_holders",
                "bond_portfolio",
                "bond_type_allocation",
                "fund_portfolio",
                "fund_type_allocation",
            )
        ],
    ],
)
async def test_async_options_map_to_the_documented_body_fields(
    seeded_config, method, kwargs, expected
):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        route = router.route(method="POST").mock(return_value=_ok([]))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            await getattr(AsyncFund(client), method)(**kwargs)
    assert _body(route) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "kwargs", "match"),
    [
        ("nav", {"security": ""}, "security is empty"),
        ("etf_pcf_components", {"security": [" ", ""]}, "security is empty"),
        ("manager_info", {"manager": " "}, "manager is empty"),
        ("nav", {"security": "159967.SZ", "start_date": "01-09-2026"}, "start_date"),
    ],
)
async def test_async_local_refusals_send_nothing(seeded_config, method, kwargs, match):
    with respx.mock(base_url="https://api.test", assert_all_called=False) as router:
        route = router.route().mock(return_value=_ok([]))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            with pytest.raises(ValidationError, match=match):
                await getattr(AsyncFund(client), method)(**kwargs)
    assert not route.called


@pytest.mark.anyio
async def test_async_rows_become_a_dataframe(seeded_config):
    rows = [
        {"fundCode": "510300.SH", "serialNumber": 1, "holderName": "A"},
        {"fundCode": "510300.SH", "serialNumber": 11, "holderName": "联接基金"},
    ]
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        router.post(_FUNDAMENTAL + "top10-holders").mock(return_value=_ok(rows))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            df = await AsyncFund(client).top10_holders(security="510300.SH")
    assert isinstance(df, pd.DataFrame)
    assert list(df["serialNumber"]) == [1, 11]


@pytest.mark.anyio
async def test_async_raw_returns_the_data_payload(seeded_config):
    rows = [{"fundCode": "510300.SH", "tradeDate": "2026-09-30", "componentCount": 300}]
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        router.post(_FUNDAMENTAL + "etf-pcf-header").mock(return_value=_ok(rows))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            out = await AsyncFund(client).etf_pcf_header(security="510300.SH", raw=True)
    assert out == {"list": rows}


@pytest.mark.anyio
async def test_async_a_5xx_is_not_replayed(seeded_config):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        route = router.post(_NAV).mock(return_value=httpx.Response(502))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            with pytest.raises(GangtiseError):
                await AsyncFund(client).nav(security="005827.OF")
    assert route.call_count == 1


# ---- etf_pcf_components: componentCode matched by name (TS v0.53.2) ----

_SECTORS = "/application/open-reference/sectors/constituents"
_REALTIME = "/application/open-quote/quote/realtime"
_DAY_KLINE = "/application/open-quote/kline/daily"
# Four sessions of each listing up to the dated quote's previous close (10-27), none at
# the other share class's price: that rules each listing out for the other's row.
_CLOSES = [
    {"securityCode": code, "tradeDate": day, "close": close}
    for code, closes in (
        ("600941.SH", (99.1, 99.6, 100.4, 101.3)),
        ("00941.HK", (76.2, 76.5, 77.0, 77.3)),
    )
    for day, close in zip(
        ("2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"), closes, strict=True
    )
]
_SECTOR_ROWS = {
    "1000000002": [{"gtsCode": "600941.SH", "gtsName": "中国移动"}],
    "1000002615": [{"gtsCode": "00941.HK", "gtsName": "中国移动"}],
    "1000002618": [{"gtsCode": "NVDA.O", "gtsName": "NVDA"}],
}
_COMPONENTS = [
    {"fundCode": "517180.SH", "serialNumber": 1, "componentName": "中国移动", "close": 77.3},
    {"fundCode": "517180.SH", "serialNumber": 2, "componentName": "中国移动", "close": 101.3},
    {"fundCode": "517180.SH", "serialNumber": 3, "componentName": "申赎现金", "close": None},
]


def _sector(request: httpx.Request) -> httpx.Response:
    return _ok(_SECTOR_ROWS[json.loads(request.content)["sectorId"]])


@pytest.mark.anyio
async def test_etf_components_fill_component_code_from_the_name(seeded_config):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        router.post(_FUNDAMENTAL + "etf-pcf-components").mock(return_value=_ok(_COMPONENTS))
        sectors = router.post(_SECTORS).mock(side_effect=_sector)
        router.post("/application/open-reference/securities/search").mock(return_value=_ok([]))
        router.post(_REALTIME).mock(
            return_value=_ok(
                [
                    {
                        "securityCode": "600941.SH",
                        "tradeDate": "2026-10-28",
                        "preClose": 101.3,
                        "latestPrice": 100.7,
                    },
                    {
                        "securityCode": "00941.HK",
                        "tradeDate": "2026-10-28",
                        "preClose": 77.3,
                        "latestPrice": 78.1,
                    },
                ]
            )
        )
        router.post(_DAY_KLINE).mock(return_value=_ok(_CLOSES))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            with pytest.warns(UserWarning, match=r"2 of 3 rows") as caught:
                df = await AsyncFund(client).etf_pcf_components(security="517180.SH")
    assert df["componentCode"].tolist()[:2] == ["00941.HK", "600941.SH"]
    assert df["componentCode"].isna().tolist() == [False, False, True]
    assert sectors.call_count == 3
    assert caught[0].filename == __file__


@pytest.mark.anyio
async def test_etf_components_without_component_code_send_one_request(seeded_config):
    with respx.mock(base_url="https://api.test", assert_all_called=True) as router:
        route = router.post(_FUNDAMENTAL + "etf-pcf-components").mock(return_value=_ok(_COMPONENTS))
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            out = await AsyncFund(client).etf_pcf_components(
                security="517180.SH", component_code=False, raw=True
            )
    assert route.call_count == 1
    assert out == {"list": _COMPONENTS}


# ---- etf_pcf_components through the public method: evidence of sessions, carried codes ----

_R4_DAYS = [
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
_R4_NAMES = {
    "600519.SH": "贵州茅台",
    "000858.SZ": "五粮液",
    "601857.SH": "中国石油",
    "601088.SH": "中国神华",
    "600276.SH": "恒瑞医药",
    "600036.SH": "招商银行",
    "00291.HK": "华润啤酒",
    "00700.HK": "腾讯控股",
    "01276.HK": "恒瑞医药",
    "03968.HK": "招商银行",
}


def _r4_bars(base: float, fixed: dict | None = None, skip: tuple = ()) -> list[tuple]:
    """A close on every one of _R4_DAYS no row has, but for ``fixed`` and ``skip``ped days."""
    fixed = fixed or {}
    return [
        (day, fixed[day] if day in fixed else round(base * (1 + 0.002 * i), 3))
        for i, day in enumerate(_R4_DAYS)
        if day not in skip
    ]


def _r4_routes(router: respx.MockRouter, rows: list[dict], bars: dict, quotes: list[dict]) -> None:
    """The component list, the three markets' securities, the realtime quote and the day
    K as the server answers them."""
    sectors = {
        "1000000002": [],
        "1000002615": [],
        "1000002618": [{"gtsCode": "NVDA.O", "gtsName": "NVDA"}],
    }
    for code, name in _R4_NAMES.items():
        sectors["1000002615" if code.endswith(".HK") else "1000000002"].append(
            {"gtsCode": code, "gtsName": name}
        )
    router.post(_FUNDAMENTAL + "etf-pcf-components").mock(return_value=_ok(rows))
    router.post(_SECTORS).mock(
        side_effect=lambda request: _ok(sectors[json.loads(request.content)["sectorId"]])
    )
    router.post("/application/open-reference/securities/search").mock(return_value=_ok([]))
    router.post(_REALTIME).mock(return_value=_ok(quotes))
    kline = [
        {"securityCode": code, "tradeDate": day, "close": close}
        for code, series in bars.items()
        for day, close in series
    ]
    router.post(_DAY_KLINE).mock(return_value=_ok(kline))


def _r4_quote(code: str, bars: dict, date: str = "2026-10-28", **prices: Any) -> dict:
    last = bars[code][-1][1]
    return {
        "securityCode": code,
        "tradeDate": date,
        "preClose": last,
        "latestPrice": round(last * 1.004, 3),
        **prices,
    }


def _r4_row(fund: str, serial: int, name: str, close: float | None, **extra: Any) -> dict:
    return {
        "fundCode": fund,
        "serialNumber": serial,
        "componentName": name,
        "close": close,
        **extra,
    }


_R4_HENGRUI = {
    "601857.SH": _r4_bars(12.0, {"2026-10-20": 13.38}),
    "601088.SH": _r4_bars(36.0, {"2026-10-20": 38.6}),
    "00291.HK": _r4_bars(18.0, {"2026-10-22": 19.48}),
    "00700.HK": _r4_bars(360.0, {"2026-10-22": 385.2}),
    "600276.SH": _r4_bars(45.0, {"2026-10-20": 46.9}),
    "01276.HK": _r4_bars(44.0, {"2026-10-22": 47.44}),
}


def _r4_hengrui(a_10_21: str) -> tuple[list[dict], dict, list[dict]]:
    # A shares dated to 10-20, Hong Kong ones to 10-22; 恒瑞医药's A share closed at 46.9
    # on 10-20, its H share at 47.44 on 10-22. Its A share's 10-21 record varies.
    bars = dict(_R4_HENGRUI)
    a_share = [bar for bar in bars["600276.SH"] if bar[0] != "2026-10-21"]
    if a_10_21 != "missing":
        a_share.append(("2026-10-21", {"valid": 47.0, "zero": 0, "null": None}[a_10_21]))
    quotes = [_r4_quote(code, bars) for code in bars]
    bars["600276.SH"] = sorted(a_share, key=lambda bar: bar[0])
    rows = [
        _r4_row("517180.SH", i + 1, name, close)
        for i, (name, close) in enumerate(
            [
                ("中国石油", 13.38),
                ("中国神华", 38.6),
                ("华润啤酒", 19.48),
                ("腾讯控股", 385.2),
                ("恒瑞医药", 47.44),
            ]
        )
    ]
    return rows, bars, quotes


_R4_PREV = {
    "600519.SH": [*_r4_bars(1300.0, skip=("2026-10-27",)), ("2026-10-28", 1360.0)],
    "000858.SZ": _r4_bars(70.0, skip=("2026-10-27",)),
    "600036.SH": [*_r4_bars(40.0, skip=("2026-10-27",)), ("2026-10-28", 42.7)],
    "03968.HK": _r4_bars(39.0, {"2026-10-27": 42.5}),
}


def _r4_prev(case: str) -> tuple[list[dict], dict, list[dict]]:
    # 招商银行 in an A-share ETF, both listings at 42.5 as their quotes' previous close; no A
    # share has a bar of 10-27, 贵州茅台's reach 10-28, and 五粮液's quote is of 10-27.
    bars = dict(_R4_PREV)
    wuliangye = {
        "securityCode": "000858.SZ",
        "tradeDate": "2026-10-27",
        "preClose": 75.5,
        "latestPrice": 76.0,
    }
    if case == "quote-of-10-27-without-prices":
        wuliangye = {**wuliangye, "preClose": None, "latestPrice": None}
    if case == "bar-of-10-27":
        bars["000858.SZ"] = sorted(
            [*bars["000858.SZ"], ("2026-10-27", 75.5)], key=lambda bar: bar[0]
        )
        wuliangye = {**wuliangye, "tradeDate": "2026-10-28"}
    quotes = [
        {
            "securityCode": "600519.SH",
            "tradeDate": "2026-10-28",
            "preClose": 1355.0,
            "latestPrice": 1360.0,
        },
        wuliangye,
        {
            "securityCode": "600036.SH",
            "tradeDate": "2026-10-28",
            "preClose": 42.5,
            "latestPrice": 42.7,
        },
        {
            "securityCode": "03968.HK",
            "tradeDate": "2026-10-28",
            "preClose": 42.5,
            "latestPrice": 42.6,
        },
    ]
    rows = [
        _r4_row("510300.SH", 1, "贵州茅台", 1360.0),
        _r4_row("510300.SH", 2, "五粮液", 76.0),
        _r4_row("510300.SH", 3, "招商银行", 42.5),
    ]
    return rows, bars, quotes


_R4_VOTE = {
    "600519.SH": _r4_bars(1300.0, {"2026-10-27": 1349.98}),
    "000858.SZ": _r4_bars(70.0, {"2026-10-27": 75.63}),
    "601857.SH": _r4_bars(12.0, {"2026-10-26": 13.38}),
    "601088.SH": _r4_bars(36.0, {"2026-10-26": 38.6}),
    "00700.HK": _r4_bars(360.0, {"2026-10-27": 390.0}),
    "600036.SH": _r4_bars(40.0, {"2026-10-26": 42.0}),
    "03968.HK": _r4_bars(44.0),
}


def _r4_vote(carry: bool) -> tuple[list[dict], dict, list[dict]]:
    # 贵州茅台 and 五粮液 at their 10-27 closes, 中国石油 and 中国神华 at their 10-26 ones: no
    # A-share list day; 招商银行 is the A share at its 10-26 close, 腾讯控股 makes it A+H.
    codes = {"贵州茅台": "600519.SH", "五粮液": "000858.SZ"} if carry else {}
    rows = [
        _r4_row(
            "517180.SH",
            i + 1,
            name,
            close,
            **({"componentCode": codes[name]} if name in codes else {}),
        )
        for i, (name, close) in enumerate(
            [
                ("贵州茅台", 1349.98),
                ("五粮液", 75.63),
                ("中国石油", 13.38),
                ("中国神华", 38.6),
                ("腾讯控股", 390.0),
                ("招商银行", 42.0),
            ]
        )
    ]
    return rows, _R4_VOTE, [_r4_quote(code, _R4_VOTE) for code in _R4_VOTE]


def _r4_copies(copies: int) -> tuple[list[dict], dict, list[dict]]:
    # 贵州茅台 at its 10-26 close, in one row or two; 招商银行 as above.
    bars = {**_R4_VOTE, "600519.SH": _r4_bars(1300.0, {"2026-10-26": 1349.98})}
    rows = [
        *[_r4_row("517180.SH", i + 1, "贵州茅台", 1349.98) for i in range(copies)],
        _r4_row("517180.SH", 8, "腾讯控股", 390.0),
        _r4_row("517180.SH", 9, "招商银行", 42.0),
    ]
    return (
        rows,
        bars,
        [_r4_quote(code, bars) for code in ("600519.SH", "00700.HK", "600036.SH", "03968.HK")],
    )


def _r4_twice(order: list[float]) -> tuple[list[dict], dict, list[dict]]:
    # 招商银行 in an A-share ETF; its A share has no bar of 10-27 (贵州茅台 has) and the
    # realtime answer lists it twice, with two previous closes.
    bars = {
        "600519.SH": _r4_bars(1300.0),
        "600036.SH": [*_r4_bars(40.0, skip=("2026-10-27",)), ("2026-10-28", 42.7)],
        "03968.HK": _r4_bars(39.0, {"2026-10-27": 42.5}),
    }
    quotes = [
        _r4_quote("600519.SH", bars),
        *[
            {
                "securityCode": "600036.SH",
                "tradeDate": "2026-10-28",
                "preClose": p,
                "latestPrice": 42.7,
            }
            for p in order
        ],
        {
            "securityCode": "03968.HK",
            "tradeDate": "2026-10-28",
            "preClose": 42.5,
            "latestPrice": 42.6,
        },
    ]
    rows = [
        _r4_row("510300.SH", 1, "贵州茅台", bars["600519.SH"][-1][1]),
        _r4_row("510300.SH", 2, "招商银行", 42.5),
    ]
    return rows, bars, quotes


def _r4_gap(position: str) -> tuple[list[dict], dict, list[dict]]:
    # 恒瑞医药's A share has one record without a close: its first, one in the middle, or
    # its last (with its quote of that day).
    rows, bars, quotes = _r4_hengrui("valid")
    day = {"start": "2026-10-14", "middle": "2026-10-21", "end": "2026-10-27"}[position]
    bars = {
        **bars,
        "600276.SH": [(d, None if d == day else c) for d, c in _R4_HENGRUI["600276.SH"]],
    }
    if position == "end":
        last = _R4_HENGRUI["600276.SH"][-2][1]
        quotes = [
            q
            if q["securityCode"] != "600276.SH"
            else {**q, "tradeDate": "2026-10-27", "preClose": last}
            for q in quotes
        ]
    return rows, bars, quotes


_R4_PREVDAY = {
    "600519.SH": _r4_bars(1300.0),
    "00700.HK": _r4_bars(380.0),
    "600036.SH": _r4_bars(40.0),
    "03968.HK": _r4_bars(39.0, {"2026-10-27": 42.5}),
}


def _r4_prevday(h_previous: float) -> tuple[list[dict], dict, list[dict]]:
    # No list day; 招商银行's A share ruled out, its H share at 42.5 on 10-27, the session
    # before its quote's day, whatever the quote's previous close says.
    quotes = [_r4_quote(code, _R4_PREVDAY) for code in ("600519.SH", "00700.HK", "600036.SH")]
    quotes.append(
        {
            "securityCode": "03968.HK",
            "tradeDate": "2026-10-28",
            "preClose": h_previous,
            "latestPrice": 42.7,
        }
    )
    rows = [
        _r4_row("517180.SH", 1, "贵州茅台", _R4_PREVDAY["600519.SH"][-1][1]),
        _r4_row("517180.SH", 2, "腾讯控股", _R4_PREVDAY["00700.HK"][-1][1]),
        _r4_row("517180.SH", 3, "招商银行", 42.5),
    ]
    return rows, _R4_PREVDAY, quotes


def _r4_lag(a_quote_day: str) -> tuple[list[dict], dict, list[dict]]:
    # As above, the A share's bars reaching 10-28; its quote of 10-28, or lagging at 10-23.
    rows, bars, quotes = _r4_prevday(42.5)
    bars = {**bars, "600036.SH": [*_r4_bars(40.0), ("2026-10-28", 41.2)]}
    quotes = [
        q
        if q["securityCode"] != "600036.SH"
        else {
            "securityCode": "600036.SH",
            "tradeDate": a_quote_day,
            "preClose": 41.0,
            "latestPrice": 41.2,
        }
        for q in quotes
    ]
    return rows, bars, quotes


# Cases the CLI (v0.54.0) still answers otherwise: the SDK matches the CLI, and these
# expectations wait for the upstream fix.
_XFAIL_CLI = pytest.mark.xfail(strict=True, reason="与 CLI v0.54.0 行为一致，待上游统一修复")  # noqa: RUF001
_R4_CLI_SHARED = {
    "gap-start",
    "gap-middle",
    "gap-end",
    "prevday-adjusted-40.5",
    "lag-quote-of-10-23",
    "copies-2",
    "hengrui-10-21-missing",
    "hengrui-10-21-null",
    "hengrui-10-21-zero",
    "prev-bar-of-10-27",
    "prev-quote-of-10-27-without-prices",
    "prev-quote-of-10-27",
    "twice-41.0-then-42.5",
    "twice-42.5-then-41.0",
    "vote-two-codes-given",
}


def _r4_params(cases: list[tuple]) -> list[Any]:
    return [
        pytest.param(*case[1:], id=case[0], marks=_XFAIL_CLI if case[0] in _R4_CLI_SHARED else ())
        for case in cases
    ]


_R4_CASES = [
    (
        "hengrui-10-21-valid",
        _r4_hengrui,
        "valid",
        ["601857.SH", "601088.SH", "00291.HK", "00700.HK", "01276.HK"],
    ),
    (
        "hengrui-10-21-zero",
        _r4_hengrui,
        "zero",
        ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None],
    ),
    (
        "hengrui-10-21-null",
        _r4_hengrui,
        "null",
        ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None],
    ),
    (
        "hengrui-10-21-missing",
        _r4_hengrui,
        "missing",
        ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None],
    ),
    ("prev-quote-of-10-27", _r4_prev, "quote-of-10-27", ["600519.SH", "000858.SZ", None]),
    (
        "prev-quote-of-10-27-without-prices",
        _r4_prev,
        "quote-of-10-27-without-prices",
        ["600519.SH", None, None],
    ),
    ("prev-bar-of-10-27", _r4_prev, "bar-of-10-27", ["600519.SH", "000858.SZ", None]),
    ("vote-names-only", _r4_vote, False, ["600519.SH", "000858.SZ", None, None, "00700.HK", None]),
    (
        "vote-two-codes-given",
        _r4_vote,
        True,
        ["600519.SH", "000858.SZ", None, None, "00700.HK", None],
    ),
    ("copies-1", _r4_copies, 1, [None, "00700.HK", None]),
    ("copies-2", _r4_copies, 2, [None, None, "00700.HK", None]),
    ("twice-42.5-then-41.0", _r4_twice, [42.5, 41.0], ["600519.SH", None]),
    ("twice-41.0-then-42.5", _r4_twice, [41.0, 42.5], ["600519.SH", None]),
    ("gap-start", _r4_gap, "start", ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]),
    ("gap-middle", _r4_gap, "middle", ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]),
    ("gap-end", _r4_gap, "end", ["601857.SH", "601088.SH", "00291.HK", "00700.HK", None]),
    ("prevday-42.5", _r4_prevday, 42.5, ["600519.SH", "00700.HK", "03968.HK"]),
    ("prevday-adjusted-40.5", _r4_prevday, 40.5, ["600519.SH", "00700.HK", "03968.HK"]),
    ("lag-quote-of-10-28", _r4_lag, "2026-10-28", ["600519.SH", "00700.HK", "03968.HK"]),
    ("lag-quote-of-10-23", _r4_lag, "2026-10-23", ["600519.SH", "00700.HK", None]),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("build", "arg", "codes"), _r4_params(_R4_CASES))
async def test_etf_components_weigh_sessions_and_codes_the_server_answers(
    seeded_config, build, arg, codes
):
    rows, bars, quotes = build(arg)
    with respx.mock(base_url="https://api.test", assert_all_called=False) as router:
        _r4_routes(router, rows, bars, quotes)
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                out = await AsyncFund(client).etf_pcf_components(
                    security=rows[0]["fundCode"], raw=True
                )
    assert [r.get("componentCode") for r in out["list"]] == codes


@pytest.mark.anyio
@pytest.mark.parametrize(("build", "arg"), [pytest.param(c[1], c[2], id=c[0]) for c in _R4_CASES])
async def test_etf_components_raw_and_dataframe_carry_the_same_codes(seeded_config, build, arg):
    rows, bars, quotes = build(arg)
    with respx.mock(base_url="https://api.test", assert_all_called=False) as router:
        _r4_routes(router, rows, bars, quotes)
        async with AsyncGangtiseClient(_config=seeded_config) as client:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                raw = await AsyncFund(client).etf_pcf_components(
                    security=rows[0]["fundCode"], raw=True
                )
                df = await AsyncFund(client).etf_pcf_components(security=rows[0]["fundCode"])
    assert [None if pd.isna(v) else v for v in df["componentCode"]] == [
        r.get("componentCode") for r in raw["list"]
    ]
