# ruff: noqa: RUF002
# (RUF002 disabled file-wide: method docstrings are user-facing Chinese
# text that intentionally uses fullwidth punctuation.)
from __future__ import annotations

import datetime as dt
import re
import time
import warnings
from collections.abc import Callable, Generator
from typing import Any

import pandas as pd

from gangtise_openapi._client import AsyncGangtiseClient, GangtiseClient
from gangtise_openapi._errors import ApiError, ValidationError
from gangtise_openapi._normalize import to_dataframe
from gangtise_openapi.domains._common import (
    _BEIJING,
    FilterValue,
    _as_list,
    _extract_rows,
    _refuse_empty,
    _request_body,
    _result_to_dataframe,
    _validate_date,
)


def _flatten_earning_forecast(result: Any, *, latest: bool) -> list[dict[str, Any]]:
    """Flatten the nested earning-forecast payload into a flat row list.

    The endpoint returns
    ``{securityCode, securityName, updateList: [{date, fieldList: [{...}]}]}``;
    this produces one row per (update date x forecast year), prefixed with
    ``securityCode`` / ``securityName`` / ``date``. With ``latest=True`` only the
    most recent update date is kept.
    """
    if not isinstance(result, dict):
        return []
    security_code = result.get("securityCode")
    security_name = result.get("securityName")
    updates = result.get("updateList")
    if not isinstance(updates, list):
        return []
    valid = [u for u in updates if isinstance(u, dict)]
    if latest and valid:
        # ISO date strings sort lexically; newest = max.
        valid = [max(valid, key=lambda u: u.get("date") or "")]
    rows: list[dict[str, Any]] = []
    for upd in valid:
        forecasts = upd.get("fieldList")
        if not isinstance(forecasts, list):
            continue
        for forecast in forecasts:
            if not isinstance(forecast, dict):
                continue
            rows.append(
                {
                    "securityCode": security_code,
                    "securityName": security_name,
                    "date": upd.get("date"),
                    **forecast,
                }
            )
    return rows


def _earning_forecast_dates(
    start_date: str | None,
    end_date: str | None,
) -> tuple[str, str]:
    # "Today" is BEIJING's day, whatever the machine's zone: the data is published on
    # Beijing dates, and a UTC host (CI, a cloud server) is still on yesterday until
    # 08:00 Beijing, so the day's new rows went missing (TS v0.43.0 ⑪). The registry's
    # credit estimate (``_endpoints._estimate_earning_forecast_rows``) uses the same
    # defaults, so a wrapper call and a direct ``_call`` are priced alike.
    end = end_date or dt.datetime.now(_BEIJING).date().isoformat()
    if start_date is not None:
        return start_date, end
    # end_date is consumed locally to anchor the default start_date, ahead of
    # ``_request_body`` — validate here so a bad layout raises ValidationError with
    # the explanation rather than a bare ValueError from ``fromisoformat``. Keep the
    # NORMALIZED value: ``fromisoformat`` cannot read ``2026/09/30``.
    end = _validate_date(end, "endDate")
    anchor = dt.date.fromisoformat(end)
    return (anchor - dt.timedelta(days=365)).isoformat(), end


# ---- valuation-analysis helpers (TS v0.39.0 ⑥, v0.41.1 ②-④, v0.42.0 ⑤) ----

# The endpoint's own default, sent explicitly so the sent limit and the truncation
# check compare the same number by construction. Omitted, the server applies it
# anyway and keeps the MOST RECENT rows: a ten-year start_date silently came back as
# its last 2000 days (probed by the CLI 2026-09-24: 茅台 peTtm 2016-01-01..2026-09-24 →
# 2000 rows from 2021-04-04; limit=5000 → all 3920). One row per CALENDAR day.
_VALUATION_DEFAULT_LIMIT = 2000
# Every column but ``tradeDate``. A fieldList with none of them — ``tradeDate`` alone,
# or only names the endpoint does not know — is answered with an EMPTY list, not an
# error (probed 2026-09-25, three samples each).
_VALUATION_VALUE_COLUMNS = (
    "value",
    "percentileRank",
    "average",
    "median",
    "upper1Std",
    "lower1Std",
)
# The two columns ``skip_null`` judges.
_VALUATION_FILTER_COLUMNS = ("value", "percentileRank")


def _valuation_limit(limit: int | None) -> int:
    """``limit`` as sent: the API default when omitted, else a positive integer — a
    ``limit`` below 1 would make the ``rows >= limit`` truncation check fire on every
    answer (TS parses it with ``{integer: true, min: 1}``)."""
    if limit is None:
        return _VALUATION_DEFAULT_LIMIT
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValidationError(f"limit must be a positive integer (got {limit!r})")
    return limit


def _valuation_fields_to_send(fields: list[Any]) -> list[Any]:
    """The fieldList actually sent: each name once, and no ``tradeDate`` unless it is
    all that was asked for.

    The endpoint always answers with ``tradeDate`` first. Asking for it anyway, or
    naming a column twice, once repeated that value in every row while the echoed field
    list named it once (probed 2026-09-25); since 2026-10-14 names and values line up
    and an unknown name is refused with 100005. Kept because the request means the same
    without the repeats. ``tradeDate`` alone is kept: dropping it would ask for every
    column, and the endpoint answers it with no rows.
    """
    unique = list(dict.fromkeys(fields))
    values = [f for f in unique if f != "tradeDate"]
    return values or unique


_VALUATION_INDICATORS = ("peTtm", "pbMrq", "peg", "psTtm", "pcfTtm", "em")


def _valuation_request(
    *,
    security_code: str,
    indicator: str,
    start_date: str | None,
    end_date: str | None,
    limit: int | None,
    field: FilterValue | None,
    skip_null: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Request body plus the columns fetched only for ``skip_null`` (dropped again
    before output, so ``field`` still decides which columns the caller gets).

    ``skip_null`` judges ``value`` and ``percentileRank``; a ``field`` that names
    neither never brought them back, the filter read them as null and dropped EVERY
    row — an empty frame that reads as "no valuation history" (TS v0.39.0 ⑥)."""
    if indicator not in _VALUATION_INDICATORS:
        # The CLI refuses other values locally (commander ``.choices``); the server's
        # answer to an unknown indicator was never pinned, so refuse before sending.
        raise ValidationError(
            f"invalid indicator: {indicator!r} is not one of {'/'.join(_VALUATION_INDICATORS)}"
        )
    _refuse_empty(field, "field")
    requested = _as_list(field, "field") or None
    filter_fields = (
        [f for f in _VALUATION_FILTER_COLUMNS if f not in requested]
        if skip_null and requested
        else []
    )
    field_list = _valuation_fields_to_send([*requested, *filter_fields]) if requested else None
    body = _request_body(
        {
            "securityCode": security_code,
            "indicator": indicator,
            "startDate": start_date,
            "endDate": end_date,
            "limit": _valuation_limit(limit),
            "fieldList": field_list,
        }
    )
    return body, filter_fields


def _valuation_first_row(result: Any) -> tuple[int, str | None]:
    """Row count and the first row's ``tradeDate``, read straight off the columnar or
    object layout — without normalizing, so ``raw=True`` never raises on a layout the
    DataFrame path would refuse."""
    rows = result.get("list") if isinstance(result, dict) else result
    if not isinstance(rows, list) or not rows:
        return 0, None
    first = rows[0]
    value: Any = None
    if isinstance(first, dict):
        value = first.get("tradeDate")
    elif isinstance(first, list) and isinstance(result, dict):
        fields = result.get("fieldList")
        if isinstance(fields, list) and "tradeDate" in fields:
            index = fields.index("tradeDate")
            value = first[index] if index < len(first) else None
    return len(rows), value if isinstance(value, str) else None


def _check_valuation_result(result: Any, body: dict[str, Any], *, stacklevel: int = 3) -> None:
    """The three completeness signals of one valuation-analysis answer.

    The series is ascending with one row per calendar day, so its first date settles
    what a full page cannot: a first row ON ``start_date`` means nothing was cut (a
    range of exactly ``limit`` days), and a first row AFTER it on a page that did not
    fill means the server started late on its own — a later listing, or a range that
    reaches past the account's history window, which this endpoint clips without an
    error (probed 2026-09-24: 2015-01-01..2016-03-31 starts at the 2016-01-01 bound).
    """
    field_list = body.get("fieldList")
    limit: int = body["limit"]
    start = body.get("startDate")
    count, first_date = _valuation_first_row(result)
    if (
        field_list is not None
        and not any(f in _VALUATION_VALUE_COLUMNS for f in field_list)
        and count == 0
    ):
        warnings.warn(
            "fundamental.valuation_analysis: no rows came back, and field names no value "
            f"column ({', '.join(str(f) for f in field_list)}). This endpoint answers such "
            "a request with an empty list rather than an error, so it says nothing about "
            f"whether data exists: add one of {' / '.join(_VALUATION_VALUE_COLUMNS)}, or "
            "drop field.",
            stacklevel=stacklevel,
        )
    already_partial = isinstance(result, dict) and result.get("partial") is True
    if not (start and first_date == start) and not already_partial and count >= limit:
        if isinstance(result, dict):
            result["partial"] = True
        warnings.warn(
            f"fundamental.valuation_analysis returned {count} rows = the {limit}-row "
            "limit; results are likely truncated (this endpoint has no pagination). The "
            "API keeps the most recent rows, so it is the START of the range that is "
            "missing. The series has one row per calendar day (weekends included): raise "
            "limit to at least the number of days in the range (366 per year covers it, "
            "e.g. limit=1830 for five years), or move start_date later.",
            stacklevel=stacklevel,
        )
    partial = isinstance(result, dict) and result.get("partial") is True
    if start and first_date and first_date > start and not partial:
        warnings.warn(
            f"fundamental.valuation_analysis: the series starts at {first_date}, later "
            f"than start_date {start}. Either the security listed later, or the range "
            "reaches past your account's history window — this endpoint returns what "
            "lies inside the window without an error.",
            stacklevel=stacklevel,
        )


def _valuation_rows(rows: list[Any], *, skip_null: bool, filter_fields: list[str]) -> list[Any]:
    """DataFrame rows, with ``skip_null`` applied and the filter-only columns removed.
    Works on the normalized rows, so the bare-array and ``{…, list}`` layouts are
    filtered alike (TS v0.42.0 ⑤)."""
    if not skip_null:
        return rows
    kept = [
        r
        for r in rows
        if isinstance(r, dict)
        and r.get("value") is not None
        and r.get("percentileRank") is not None
    ]
    if not filter_fields:
        return kept
    return [{k: v for k, v in r.items() if k not in filter_fields} for r in kept]


# ---- Statement notes: latest outside the range, a range cut at the history window ----

_EIGHT_DIGITS = re.compile(r"\d{8}", re.ASCII)
_ISO_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_INTEGER = re.compile(r"\s*[+-]?\d+\s*", re.ASCII)


def _iso_day(value: Any) -> str | None:
    """``yyyyMMdd`` (the statements' ``endDate``) or ``yyyy-MM-dd…`` (top holders'
    ``reportPeriod``) as ``yyyy-MM-dd``; None for a day that does not exist
    (``00000000``), so the row is not placed."""
    text = "" if value is None else str(value)
    if _EIGHT_DIGITS.fullmatch(text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    elif _ISO_PREFIX.match(text):
        text = text[:10]
    else:
        return None
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _statement_year(row: dict[str, Any]) -> str | None:
    year = row.get("fiscalYear")
    return None if year is None or year == "" else str(year)


def _asked_years(body: dict[str, Any]) -> list[str]:
    """``fiscalYear`` as the rows carry it: the endpoints take 02020 and +2020 for 2020."""
    return [
        str(int(year)) if _INTEGER.fullmatch(str(year)) else str(year)
        for year in body.get("fiscalYear") or []
    ]


def _asks_a_range(body: dict[str, Any]) -> bool:
    """Both statement notes are about the years or dates asked: without them there is
    nothing to say, and the rows (the whole history then, the largest answer) are not read."""
    return bool(body.get("startDate") or body.get("endDate") or body.get("fiscalYear"))


def _row_dicts(result: Any) -> list[dict[str, Any]]:
    """The rows as dicts, whatever shape they came in; none for a layout the DataFrame path
    refuses (``raw=True`` hands it back as it came, and the DataFrame path raises after)."""
    try:
        rows = _extract_rows(result)
    except ValidationError:
        return []
    return [row for row in rows if isinstance(row, dict)]


def _latest_outside(
    rows: list[dict[str, Any]],
    body: dict[str, Any],
    date_of: Callable[[dict[str, Any]], str | None],
    year_of: Callable[[dict[str, Any]], str | None],
    *,
    years_windowed: bool = True,
) -> str | None:
    """What to say when ``latest`` brought a report outside the years or dates asked for.

    ``latest`` ignores the years and dates: alone it answers the newest report whatever
    they say, and beside another period the A-share statements and top holders add the
    newest report on top (probed 2026-11-28: 600519.SH fiscalYear 2020 + latest →
    2026-09-30; + annual → 2020-12-31 and 2026-09-30). Said so that a year's export does
    not quietly carry another year's report. Beside another period, when every row is
    placed and lies outside, none of what was asked came back and dropping latest brings
    110003 or no rows: said instead of "drop latest", with the history window among the
    causes unless ``years_windowed`` is False (top holders by years, which answered 2005
    on an account whose window opens in 2016). A row without a date or year might be one
    that was asked, so then nothing is said (TS v0.54.0 ``noteLatestOutside``)."""
    requested = body.get("period") or []
    if "latest" not in requested:
        return None
    start, end = body.get("startDate"), body.get("endDate")
    years = _asked_years(body)
    dated = bool(start or end)
    if not dated and not years:
        return None

    def outside(row: dict[str, Any]) -> bool:
        day = date_of(row)
        if day is None:
            return False
        if dated:
            return bool(start and day < start) or bool(end and day > end)
        year = year_of(row)
        return year is not None and year not in years

    outside_rows = [row for row in rows if outside(row)]
    if not outside_rows:
        return None
    ends = list(dict.fromkeys(str(date_of(row)) for row in outside_rows))
    asked = f"the dates {start or ''}..{end or ''}" if dated else f"fiscal_year {', '.join(years)}"
    if any(p != "latest" for p in requested) and len(outside_rows) == len(rows):
        cause = (
            "either there is none, or the ones asked for lie before your account's history window"
            if dated or years_windowed
            else "there is none"
        )
        tail = (
            f"Nothing inside {asked} came back ({cause}), so dropping latest will not bring "
            "any either."
        )
    else:
        tail = "Drop latest to keep to what was asked."
    many = len(ends) > 1
    return (
        f"the report{'s' if many else ''} ending {', '.join(ends)} {'lie' if many else 'lies'} "
        f"outside {asked}: period 'latest' ignores fiscal_year and the dates and returns the "
        f"newest report. {tail}"
    )


# How long the window checks of one call may hold its rows up, all of them together. They
# answer in a fraction of a second; a slow server is not waited out.
_WINDOW_CHECK_SECONDS = 5.0


def _window_checks(
    rows: list[dict[str, Any]], body: dict[str, Any]
) -> Generator[dict[str, Any], str, str | None]:
    """The questions that tell whether a statement query was cut at the account's history
    window, and what to say if it was.

    Yields the fields to ask the endpoint again with (over ``securityCode``), and is sent
    what the endpoint said: ``"before"`` (refused as wholly before the window, 110003),
    ``"inside"`` (answered) or ``"unknown"`` (anything else, which tells nothing). Returns
    the note, or None.

    The statements answer dates or fiscal years that reach before the window with the
    reports inside it and no error, and refuse (110003) dates or years wholly before it —
    a single day as well, whatever the security or period (probed 2026-11-28 on the
    A-share, single-quarter, HK and US statements of an account whose window opens on
    2016-01-01: 2015-12-31 alone → 110003, 2016-01-01 alone → no rows; 688981.SH, listed
    in 2020, alike). So whether a range was cut is asked, not guessed from the rows: when
    the earliest report inside the range ends after ``startDate``, or none came back, that
    day alone is asked once more (not for a one-day range, which asked it already); when
    requested fiscal years below the earliest one returned came back empty — below the
    latest year asked, when none did — the latest of them is asked alone, and then, unless
    refused, the others from the earliest on while 110003 comes back (the window is a lower
    bound, so the years before it come first). Rows or no rows say nothing — a company that
    listed later or reported less often is not cut. What did come back is told only when
    every row has a date (a year). Top holders answer a day before the window with no rows,
    not 110003, so they cannot be asked (TS v0.54.0 ``noteCutAtWindow``)."""
    requested = body.get("period") or []
    # latest alone answers the newest report whatever the range: nothing was cut from it.
    if requested and all(p == "latest" for p in requested):
        return None
    start, end = body.get("startDate"), body.get("endDate")
    if start:
        days = [_iso_day(row.get("endDate")) for row in rows]
        first = min(
            (d for d in days if d is not None and d >= start and (not end or d <= end)),
            default=None,
        )
        # A one-day range was that question already.
        if first == start or start == end:
            return None
        if (yield {"startDate": start, "endDate": start}) != "before":
            return None
        tail = ""
        if all(d is not None for d in days):
            tail = (
                f" The earliest report returned ends {first}."
                if first
                else " No report inside the range came back."
            )
        return (
            f"start_date {start} lies before your account's history window: the reports "
            f"ending before the window are not returned, and no error says so.{tail}"
        )
    if end:
        return None
    years = sorted({y for y in _asked_years(body) if _INTEGER.fullmatch(y)}, key=int)
    if not years:
        return None
    years_of = [_statement_year(row) for row in rows]
    returned = [int(y) for y in years_of if y is not None and y in years]
    # The years below the earliest that came back may be cut. With none back and no latest,
    # the request was not refused, so the latest year asked lies inside the window; with
    # latest it may not (latest answers years wholly before it with the newest report).
    earliest: float
    if returned:
        earliest = min(returned)
    elif "latest" in requested:
        earliest = float("inf")
    else:
        earliest = int(years[-1])
    below = [y for y in years if int(y) < earliest]
    if not below:
        return None
    # The latest of them refused means every earlier one is too; otherwise they are asked
    # from the earliest on, while 110003 comes back.
    cut = below
    answer = yield {"fiscalYear": [below[-1]]}
    if answer == "unknown":
        return None
    if answer == "inside":
        cut = []
        for year in below[:-1]:
            answer = yield {"fiscalYear": [year]}
            if answer == "unknown":
                return None
            if answer == "inside":
                break
            cut.append(year)
    if not cut:
        return None
    rest = [y for y in years if y not in cut]
    tail = ""
    if all(y is not None for y in years_of):
        if returned:
            tail = f" The earliest fiscal year returned is {int(earliest)}."
        elif rest:
            tail = f" No report of fiscal_year {', '.join(rest)} came back either."
    many = len(cut) > 1
    return (
        f"fiscal_year {', '.join(cut)} {'lie' if many else 'lies'} before your account's "
        f"history window: {'they are' if many else 'it is'} not returned, and no error says "
        f"so.{tail}"
    )


def _window_answer(error: Exception | None) -> str:
    if error is None:
        return "inside"
    return "before" if isinstance(error, ApiError) and error.code == "110003" else "unknown"


def _note_statement_rows(
    client: GangtiseClient, endpoint_key: str, result: Any, body: dict[str, Any]
) -> None:
    """The two statement notes as UserWarnings; the rows come back unchanged. The window
    checks go out before the rows are returned, each only once — no retry, no login, the
    token at hand (``_call_once``) — within ``_WINDOW_CHECK_SECONDS`` from the first: one
    still out at the deadline is aborted and tells nothing, and none is sent after it."""
    if not _asks_a_range(body):
        return
    rows = _row_dicts(result)
    method = endpoint_key.replace("-", "_")
    latest = _latest_outside(rows, body, lambda row: _iso_day(row.get("endDate")), _statement_year)
    if latest:
        warnings.warn(f"{method}: {latest}", stacklevel=4)
    until = time.monotonic() + _WINDOW_CHECK_SECONDS
    checks = _window_checks(rows, body)
    try:
        ask = next(checks)
        while True:
            left = until - time.monotonic()
            error: Exception | None = TimeoutError()
            if left > 0:
                try:
                    client._call_once(
                        endpoint_key, {"securityCode": body["securityCode"], **ask}, seconds=left
                    )
                    error = None
                except Exception as failure:
                    error = failure
                # An answer past the deadline, an error (a 110003) as well, tells nothing.
                if time.monotonic() > until:
                    error = TimeoutError()
            ask = checks.send(_window_answer(error))
    except StopIteration as done:
        if done.value:
            warnings.warn(f"{method}: {done.value}", stacklevel=4)


async def _note_statement_rows_async(
    client: AsyncGangtiseClient, endpoint_key: str, result: Any, body: dict[str, Any]
) -> None:
    """Async mirror of :func:`_note_statement_rows`."""
    if not _asks_a_range(body):
        return
    rows = _row_dicts(result)
    method = endpoint_key.replace("-", "_")
    latest = _latest_outside(rows, body, lambda row: _iso_day(row.get("endDate")), _statement_year)
    if latest:
        warnings.warn(f"{method}: {latest}", stacklevel=4)
    until = time.monotonic() + _WINDOW_CHECK_SECONDS
    checks = _window_checks(rows, body)
    try:
        ask = next(checks)
        while True:
            left = until - time.monotonic()
            error: Exception | None = TimeoutError()
            if left > 0:
                try:
                    await client._call_once(
                        endpoint_key, {"securityCode": body["securityCode"], **ask}, seconds=left
                    )
                    error = None
                except Exception as failure:
                    error = failure
                # An answer past the deadline, an error (a 110003) as well, tells nothing.
                if time.monotonic() > until:
                    error = TimeoutError()
            ask = checks.send(_window_answer(error))
    except StopIteration as done:
        if done.value:
            warnings.warn(f"{method}: {done.value}", stacklevel=4)


def _note_top_holder_rows(result: Any, body: dict[str, Any]) -> None:
    """``latest`` outside the years or dates (:func:`_latest_outside`); not judged by the
    window, which this endpoint cannot be asked about (a range before it comes back empty,
    not refused)."""

    def date_of(row: dict[str, Any]) -> str | None:
        return _iso_day(row.get("reportPeriod"))

    def year_of(row: dict[str, Any]) -> str | None:
        day = date_of(row)
        return day[:4] if day else None

    # Its one note is about latest: without it the rows are not read.
    if not _asks_a_range(body) or "latest" not in (body.get("period") or []):
        return
    note = _latest_outside(_row_dicts(result), body, date_of, year_of, years_windowed=False)
    if note:
        warnings.warn(f"fundamental.top_holders: {note}", stacklevel=3)


class Fundamental:
    """`gangtise.fundamental.*` — financial statements + valuation + holders + forecasts."""

    def __init__(self, client: GangtiseClient) -> None:
        self._client = client

    # ---- Internal helpers ----

    def _statement(
        self,
        endpoint_key: str,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """Shared body builder for the eleven statement endpoints.

        ⚠️ **The values are the latest version, restatements included** — also under
        ``consolidated``. ``announcementDate`` is the date of the announcement those
        values come from; ``earliestAnncDate`` (首次公告日, added server-side
        2026-08-14) is when the period was first disclosed. 五粮液 restated 2025
        Q1–Q3 on 2026-04-30: 2025Q1 ``consolidated`` returns the restated 44.16 亿
        归母净利 (as ``consolidatedRestated`` does; first disclosed 148.60 亿) with
        ``announcementDate`` 20260430 and ``earliestAnncDate`` 20250426. So
        ``earliestAnncDate`` tells whether a period was public on a date, but pairing
        it with these values backfills numbers that only became known later
        (look-ahead); a value is knowable from its ``announcementDate``, and the
        first-disclosed numbers of a restated period are not in this response. No
        column pinning here (``schema=None``), so both fields flow through as the
        server sends them.
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "fiscalYear": _as_list(fiscal_year, "fiscal_year"),
                "period": _as_list(period, "period"),
                "reportType": _as_list(report_type, "report_type"),
                "fieldList": _as_list(field, "field"),
            }
        )
        result = self._client._call(endpoint_key, body=body)
        _note_statement_rows(self._client, endpoint_key, result, body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    # ---- 11 statement endpoints ----

    def income_statement(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股利润表累计口径（fundamental.income-statement）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return self._statement(
            "fundamental.income-statement",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def income_statement_quarterly(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股利润表单季口径（fundamental.income-statement-quarterly）。

        period 单季报告期取值 q1/interim/q3/annual/latest，支持单值或列表；interim、annual 分别是
        截至 6/30、12/31 的那一季（q2 / q4 服务端报 100005）。
        🔴 period、fiscal_year、日期的规则同累计表：都不传时返回全部历史报告期，只要最新一期就传
        period="latest"；年份或日期单传返回该范围内各期，都给时按日期取；latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期。多期结果按 endDate 升序返回。账号可查下界的规则与
        补查提示同累计表。
        ⚠️ 返回行的 period 是报告名，不说明是单季值：除一季报外都是该季度单季值——中报、三季报两行
        与累计表同名（「2025年中报」「2025年三季报」），年报行写作「2025年报」（累计表是
        「2025年年报」）。别按 period 标签与累计表合并或对位。
        """
        return self._statement(
            "fundamental.income-statement-quarterly",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def balance_sheet(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股资产负债表（fundamental.balance-sheet）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return self._statement(
            "fundamental.balance-sheet",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def cash_flow(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股现金流量表累计口径（fundamental.cash-flow）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return self._statement(
            "fundamental.cash-flow",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def cash_flow_quarterly(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股现金流量表单季口径（fundamental.cash-flow-quarterly）。

        period 单季报告期取值 q1/interim/q3/annual/latest，支持单值或列表；interim、annual 分别是
        截至 6/30、12/31 的那一季（q2 / q4 服务端报 100005）。
        🔴 period、fiscal_year、日期的规则同累计表：都不传时返回全部历史报告期，只要最新一期就传
        period="latest"；年份或日期单传返回该范围内各期，都给时按日期取；latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期。多期结果按 endDate 升序返回。账号可查下界的规则与
        补查提示同累计表。
        ⚠️ 返回行的 period 是报告名，不说明是单季值：除一季报外都是该季度单季值——中报、三季报两行
        与累计表同名（「2025年中报」「2025年三季报」），年报行写作「2025年报」（累计表是
        「2025年年报」）。别按 period 标签与累计表合并或对位。
        """
        return self._statement(
            "fundamental.cash-flow-quarterly",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def income_statement_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股利润表，中国会计准则（fundamental.income-statement-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return self._statement(
            "fundamental.income-statement-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def balance_sheet_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股资产负债表，中国会计准则（fundamental.balance-sheet-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return self._statement(
            "fundamental.balance-sheet-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def cash_flow_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股现金流量表，中国会计准则（fundamental.cash-flow-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return self._statement(
            "fundamental.cash-flow-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def income_statement_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股利润表（fundamental.income-statement-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return self._statement(
            "fundamental.income-statement-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def balance_sheet_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股资产负债表（fundamental.balance-sheet-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return self._statement(
            "fundamental.balance-sheet-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    def cash_flow_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股现金流量表（fundamental.cash-flow-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return self._statement(
            "fundamental.cash-flow-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    # ---- main-business ----

    def main_business(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        breakdown: str = "product",
        period: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询主营业务构成（fundamental.main-business）。

        breakdown 取值 product=产品 / industry=行业 / region=地区；
        period 取值 interim=中报 / annual=年报，支持单值或列表。field 写了不存在的字段名时
        整条报 100005 并点名，不确定字段名就别传。
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "breakdown": breakdown,
                # Not CLI's ``periodList``: the server ignores it and answers every period;
                # it filters by ``period`` (probed 2026-11-14).
                "period": _as_list(period, "period"),
                "fieldList": _as_list(field, "field"),
            }
        )
        result = self._client._call("fundamental.main-business", body=body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    # ---- valuation-analysis (with client-side skip_null filter) ----

    def valuation_analysis(
        self,
        *,
        security_code: str,
        indicator: str,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
        field: FilterValue | None = None,
        skip_null: bool = False,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询估值分析与历史分位（fundamental.valuation-analysis），仅 A 股。

        indicator 取值 peTtm=滚动PE / pbMrq=PB / peg=PEG / psTtm=滚动PS / pcfTtm=滚动PCF /
        em=企业倍数。返回字段只有 7 个：tradeDate / value / percentileRank / average /
        median / upper1Std / lower1Std（**没有 securityCode**）。

        🔴 percentileRank / average / median / upper1Std / lower1Std 都**按查询区间**（start_date 到
        end_date）统计，不是全历史：同一天的 value 不随区间变，这五列会变——区间越短越不是「历史
        分位」（只查一天时分位恒为 100）。不给 start_date 得到的是近一年内的分位；要 N 年的历史分位，
        把 start_date 设到 N 年前，并把 limit 设到不小于区间天数。limit 只截返回的行，不改变统计区间。

        🔴 **序列按自然日逐日一行（含周末）**，行数超过 limit 时接口**保留最近的行、丢掉
        区间开头**。limit 省略时按接口默认 2000 显式发送；行数撞满 limit 即在 raw 结果上
        标 partial 并发 UserWarning（首行恰好就是 start_date 说明一行没丢，不标）。取长
        区间把 limit 设到不小于区间天数：取 N 年就设 limit ≥ 366 × N（如 5 年 1830）。

        🔴 start_date 早于账号回溯下界时，接口从下界起返回、不报错（整段都在界外才报
        110003）。首行晚于 start_date 时发 UserWarning——可能该证券上市较晚，也可能撞了
        权限窗口，看首行日期判断。

        field 里**至少要有一个数值列**（value / percentileRank / average / median /
        upper1Std / lower1Std）：只传 tradeDate 时接口返回 0 行、不报错（SDK 发 UserWarning
        说明原因）；不存在的名字（含 securityCode）整条报 100005 并点名。tradeDate 总在第一
        列返回，不用写进 field——写了 SDK 会在发请求前去掉，同一字段写两次也只发一次（只传
        tradeDate 一项时照常发送）。不确定字段名就别传 field。

        skip_null=True 时丢弃 value 或 percentileRank 为空的行（最新交易日可能未入库）；
        field 没点名这两列时 SDK 会补取、过滤后再删掉，输出列仍由 field 决定。raw=True 时
        skip_null 不生效（原样返回服务端 data）。
        """
        body, filter_fields = _valuation_request(
            security_code=security_code,
            indicator=indicator,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            field=field,
            skip_null=skip_null and not raw,
        )
        result = self._client._call("fundamental.valuation-analysis", body=body)
        if raw:
            _check_valuation_result(result, body)
            return result  # type: ignore[no-any-return]
        # Normalize FIRST: a field list the widths do not line up with is refused here,
        # before any note could read as if the rows were fine.
        rows = _extract_rows(result)
        _check_valuation_result(result, body)
        return to_dataframe(
            _valuation_rows(rows, skip_null=skip_null, filter_fields=filter_fields), schema=None
        )

    # ---- top-holders ----

    def top_holders(
        self,
        *,
        security_code: str,
        holder_type: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询前十大股东 / 前十大流通股东（fundamental.top-holders）。

        holder_type 取值 top10=前十大股东 / top10Float=前十大流通股东；
        period 取值 q1/interim/q3/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部报告期，只要最新一期就传 period="latest"；
        fiscal_year 或日期单传返回该范围内各期，年份与日期都给时按日期取。latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期（返回了范围外的报告期时发 UserWarning）。多期结果按
        reportPeriod 分组、期内按 rank 排，每期行数不固定（早年有的期只有 6～8 名），别按十行切分。
        🔴 按日期区间取时，早于账号可查下界的报告期不返回、不报错：跨过下界从下界那期起返回，整段在
        界外返回空结果、不报 110003（与三大报表不同；带 latest 时只返回最新一期）。这个接口问不出
        下界，SDK 不提示截断；空结果先核对起止日期是否落在可查范围内，取长区间时按返回行的
        reportPeriod 核对首期。
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "holderType": holder_type,
                "startDate": start_date,
                "endDate": end_date,
                "fiscalYear": _as_list(fiscal_year, "fiscal_year"),
                "period": _as_list(period, "period"),
            }
        )
        result = self._client._call("fundamental.top-holders", body=body)
        _note_top_holder_rows(result, body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    # ---- earning-forecast ----

    def earning_forecast(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        consensus: FilterValue | None = None,
        latest: bool = True,
        confirm: bool = False,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询盈利预测一致预期（fundamental.earning-forecast），仅 A 股。

        start_date/end_date 缺省时取截至**北京时间今天**、向前一年（与机器所在时区无关）；
        可查范围前溯 1 年（各档相同，个别账号更长，以实际返回为准）。
        latest=True（默认）仅保留最新一次更新。consensus 取值 netIncome/netIncomeYoy/eps/
        pe/bps/pb/peg/roe/ps，支持单值或列表。

        💰 **0.5 积分/条，行数随日期区间增长**（每个交易日一组、每组 3 年预测），长区间一次
        可达数千积分，所以超时 / 5xx **不自动重试**；长区间按年分段拉。发请求前按区间估算
        （工作日数 × 3 条 × 0.5 积分，节假日按工作日算，是上限），**超过 1000 积分（约两年半
        的区间）抛 ValidationError、不发请求**，报错写明估算值；确认要取就传 confirm=True，
        或缩短区间。

        ⚠️ **roe 的单位是百分比**（35.6 就是 35.6%），做过 ×100 换算的脚本要撤掉。
        """
        # Default window: the year before endDate, endDate defaulting to Beijing's today.
        start_date, end_date = _earning_forecast_dates(start_date, end_date)
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "consensusList": _as_list(consensus, "consensus"),
            }
        )
        # Priced before it is sent (``_client._refuse_unconfirmed``): billed per row with
        # the rows growing with the range; ``confirm`` lets a costly range through.
        result = self._client._call("fundamental.earning-forecast", body=body, confirm=confirm)
        if raw:
            return result  # type: ignore[no-any-return]
        return to_dataframe(_flatten_earning_forecast(result, latest=latest), schema=None)


class AsyncFundamental:
    """Async mirror of `Fundamental`."""

    def __init__(self, client: AsyncGangtiseClient) -> None:
        self._client = client

    async def _statement(
        self,
        endpoint_key: str,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """Shared body builder for the eleven statement endpoints.

        ⚠️ **The values are the latest version, restatements included** — also under
        ``consolidated``. ``announcementDate`` is the date of the announcement those
        values come from; ``earliestAnncDate`` (首次公告日, added server-side
        2026-08-14) is when the period was first disclosed. 五粮液 restated 2025
        Q1–Q3 on 2026-04-30: 2025Q1 ``consolidated`` returns the restated 44.16 亿
        归母净利 (as ``consolidatedRestated`` does; first disclosed 148.60 亿) with
        ``announcementDate`` 20260430 and ``earliestAnncDate`` 20250426. So
        ``earliestAnncDate`` tells whether a period was public on a date, but pairing
        it with these values backfills numbers that only became known later
        (look-ahead); a value is knowable from its ``announcementDate``, and the
        first-disclosed numbers of a restated period are not in this response. No
        column pinning here (``schema=None``), so both fields flow through as the
        server sends them.
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "fiscalYear": _as_list(fiscal_year, "fiscal_year"),
                "period": _as_list(period, "period"),
                "reportType": _as_list(report_type, "report_type"),
                "fieldList": _as_list(field, "field"),
            }
        )
        result = await self._client._call(endpoint_key, body=body)
        await _note_statement_rows_async(self._client, endpoint_key, result, body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    async def income_statement(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股利润表累计口径（fundamental.income-statement）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return await self._statement(
            "fundamental.income-statement",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def income_statement_quarterly(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股利润表单季口径（fundamental.income-statement-quarterly）。

        period 单季报告期取值 q1/interim/q3/annual/latest，支持单值或列表；interim、annual 分别是
        截至 6/30、12/31 的那一季（q2 / q4 服务端报 100005）。
        🔴 period、fiscal_year、日期的规则同累计表：都不传时返回全部历史报告期，只要最新一期就传
        period="latest"；年份或日期单传返回该范围内各期，都给时按日期取；latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期。多期结果按 endDate 升序返回。账号可查下界的规则与
        补查提示同累计表。
        ⚠️ 返回行的 period 是报告名，不说明是单季值：除一季报外都是该季度单季值——中报、三季报两行
        与累计表同名（「2025年中报」「2025年三季报」），年报行写作「2025年报」（累计表是
        「2025年年报」）。别按 period 标签与累计表合并或对位。
        """
        return await self._statement(
            "fundamental.income-statement-quarterly",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def balance_sheet(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股资产负债表（fundamental.balance-sheet）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return await self._statement(
            "fundamental.balance-sheet",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def cash_flow(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股现金流量表累计口径（fundamental.cash-flow）。

        period 报告期取值 q1/interim/q3/annual/latest，支持单值或列表；年份放 fiscal_year
        （"2025annual" 这种写法服务端报 100005）。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，不是最新一期——只要最新一期就传
        period="latest"。fiscal_year 或 start_date/end_date 单传返回该范围内各期，period 单传返回
        所有该类报告（如 "annual" 即历年年报）；年份与日期都给时按日期取。latest 不受年份 / 日期
        约束（返回全部报告里的最新一期），与其他取值同传时另加上最新一期，按年份 / 日期取时别带它
        （返回了范围外的报告期时发 UserWarning）。多期结果按 endDate 升序返回。
        🔴 早于账号可查下界的报告期不返回、不报错，按返回行的 endDate / fiscalYear 核对实际覆盖了
        哪几期。整段日期在界外报 110003（带 latest 也照样报）；全部年份在界外同样报 110003，但带
        latest 时只返回最新一期、不报错（返回的是所问年份之外的那期）。起始日或较早的 fiscal_year
        早于下界时发 UserWarning：SDK 用同一接口补查确认（免费，接口报 110003 才算；带日期的查询通常
        多一个请求，每个只发一次、不重试也不为它登录，合计约 5 秒），上市较晚或那段时间本来没有
        报告的不误报。
        """
        return await self._statement(
            "fundamental.cash-flow",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def cash_flow_quarterly(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询 A 股现金流量表单季口径（fundamental.cash-flow-quarterly）。

        period 单季报告期取值 q1/interim/q3/annual/latest，支持单值或列表；interim、annual 分别是
        截至 6/30、12/31 的那一季（q2 / q4 服务端报 100005）。
        🔴 period、fiscal_year、日期的规则同累计表：都不传时返回全部历史报告期，只要最新一期就传
        period="latest"；年份或日期单传返回该范围内各期，都给时按日期取；latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期。多期结果按 endDate 升序返回。账号可查下界的规则与
        补查提示同累计表。
        ⚠️ 返回行的 period 是报告名，不说明是单季值：除一季报外都是该季度单季值——中报、三季报两行
        与累计表同名（「2025年中报」「2025年三季报」），年报行写作「2025年报」（累计表是
        「2025年年报」）。别按 period 标签与累计表合并或对位。
        """
        return await self._statement(
            "fundamental.cash-flow-quarterly",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def income_statement_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股利润表，中国会计准则（fundamental.income-statement-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return await self._statement(
            "fundamental.income-statement-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def balance_sheet_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股资产负债表，中国会计准则（fundamental.balance-sheet-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return await self._statement(
            "fundamental.balance-sheet-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def cash_flow_hk(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询港股现金流量表，中国会计准则（fundamental.cash-flow-hk）。

        period 港股报告期取值 q1/h1/q3/h2/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期，period 单传返回所有该类报告；年份与日期都给时按日期
        取。latest 单传时不受年份 / 日期约束（返回全部报告里的最新一期），与其他取值同传时不另加
        最新一期——年份整段早于账号可查下界时例外：只返回最新一期、不报错。多期结果按 endDate 升序
        返回。账号可查下界的规则与补查提示同 A 股 income_statement。
        🔴 非 12 月财年的公司，fiscal_year 与返回的 fiscalYear 都按公司财年，与 period 标签的年份一致：
        如 3 月财年的公司，fiscal_year=2027 返回「2027一季报」「2027半年报告」（期末 2026-06-30、
        2026-09-30），fiscal_year=2026 是 2025 年 4 月到 2026 年 3 月的四期。按 endDate 所在的自然年
        取数改用日期区间。
        返回的固定字段没有 A 股的 earliestAnncDate；timeCovered（报告覆盖的月数）多为 null。
        """
        return await self._statement(
            "fundamental.cash-flow-hk",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def income_statement_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股利润表（fundamental.income-statement-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return await self._statement(
            "fundamental.income-statement-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def balance_sheet_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股资产负债表（fundamental.balance-sheet-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return await self._statement(
            "fundamental.balance-sheet-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def cash_flow_us(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        report_type: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询美股现金流量表（fundamental.cash-flow-us）。

        period 美股报告期取值 q1/h1/q3/nsd/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部历史报告期，只要最新一期就传 period="latest"。
        fiscal_year 或日期单传返回该范围内各期（跨多个财年时逐年返回），period 单传返回所有该类报告
        （如 "annual" 即历年年报）；年份与日期都给时按日期取。财年按公司财年计（如苹果的财年在 9 月底
        结束）。latest 不受年份 / 日期约束，与其他取值同传时不另加最新一期——年份整段早于账号可查下界
        时例外：只返回最新一期、不报错。多期结果按 endDate 升序返回。账号可查下界的规则与补查提示同
        A 股 income_statement。
        返回的固定字段没有 earliestAnncDate；timeCovered 是报告覆盖的月数（如「12个月」），可为 null。
        """
        return await self._statement(
            "fundamental.cash-flow-us",
            security_code=security_code,
            start_date=start_date,
            end_date=end_date,
            fiscal_year=fiscal_year,
            period=period,
            report_type=report_type,
            field=field,
            raw=raw,
        )

    async def main_business(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        breakdown: str = "product",
        period: FilterValue | None = None,
        field: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询主营业务构成（fundamental.main-business）。

        breakdown 取值 product=产品 / industry=行业 / region=地区；
        period 取值 interim=中报 / annual=年报，支持单值或列表。field 写了不存在的字段名时
        整条报 100005 并点名，不确定字段名就别传。
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "breakdown": breakdown,
                # Not CLI's ``periodList``: the server ignores it and answers every period;
                # it filters by ``period`` (probed 2026-11-14).
                "period": _as_list(period, "period"),
                "fieldList": _as_list(field, "field"),
            }
        )
        result = await self._client._call("fundamental.main-business", body=body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    async def valuation_analysis(
        self,
        *,
        security_code: str,
        indicator: str,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
        field: FilterValue | None = None,
        skip_null: bool = False,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询估值分析与历史分位（fundamental.valuation-analysis），仅 A 股。

        indicator 取值 peTtm=滚动PE / pbMrq=PB / peg=PEG / psTtm=滚动PS / pcfTtm=滚动PCF /
        em=企业倍数。返回字段只有 7 个：tradeDate / value / percentileRank / average /
        median / upper1Std / lower1Std（**没有 securityCode**）。

        🔴 percentileRank / average / median / upper1Std / lower1Std 都**按查询区间**（start_date 到
        end_date）统计，不是全历史：同一天的 value 不随区间变，这五列会变——区间越短越不是「历史
        分位」（只查一天时分位恒为 100）。不给 start_date 得到的是近一年内的分位；要 N 年的历史分位，
        把 start_date 设到 N 年前，并把 limit 设到不小于区间天数。limit 只截返回的行，不改变统计区间。

        🔴 **序列按自然日逐日一行（含周末）**，行数超过 limit 时接口**保留最近的行、丢掉
        区间开头**。limit 省略时按接口默认 2000 显式发送；行数撞满 limit 即在 raw 结果上
        标 partial 并发 UserWarning（首行恰好就是 start_date 说明一行没丢，不标）。取长
        区间把 limit 设到不小于区间天数：取 N 年就设 limit ≥ 366 × N（如 5 年 1830）。

        🔴 start_date 早于账号回溯下界时，接口从下界起返回、不报错（整段都在界外才报
        110003）。首行晚于 start_date 时发 UserWarning——可能该证券上市较晚，也可能撞了
        权限窗口，看首行日期判断。

        field 里**至少要有一个数值列**（value / percentileRank / average / median /
        upper1Std / lower1Std）：只传 tradeDate 时接口返回 0 行、不报错（SDK 发 UserWarning
        说明原因）；不存在的名字（含 securityCode）整条报 100005 并点名。tradeDate 总在第一
        列返回，不用写进 field——写了 SDK 会在发请求前去掉，同一字段写两次也只发一次（只传
        tradeDate 一项时照常发送）。不确定字段名就别传 field。

        skip_null=True 时丢弃 value 或 percentileRank 为空的行（最新交易日可能未入库）；
        field 没点名这两列时 SDK 会补取、过滤后再删掉，输出列仍由 field 决定。raw=True 时
        skip_null 不生效（原样返回服务端 data）。
        """
        body, filter_fields = _valuation_request(
            security_code=security_code,
            indicator=indicator,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            field=field,
            skip_null=skip_null and not raw,
        )
        result = await self._client._call("fundamental.valuation-analysis", body=body)
        if raw:
            _check_valuation_result(result, body)
            return result  # type: ignore[no-any-return]
        # Normalize FIRST: a field list the widths do not line up with is refused here,
        # before any note could read as if the rows were fine.
        rows = _extract_rows(result)
        _check_valuation_result(result, body)
        return to_dataframe(
            _valuation_rows(rows, skip_null=skip_null, filter_fields=filter_fields), schema=None
        )

    async def top_holders(
        self,
        *,
        security_code: str,
        holder_type: str,
        start_date: str | None = None,
        end_date: str | None = None,
        fiscal_year: FilterValue | None = None,
        period: FilterValue | None = None,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询前十大股东 / 前十大流通股东（fundamental.top-holders）。

        holder_type 取值 top10=前十大股东 / top10Float=前十大流通股东；
        period 取值 q1/interim/q3/annual/latest，支持单值或列表。
        🔴 period、fiscal_year、日期都不传时返回全部报告期，只要最新一期就传 period="latest"；
        fiscal_year 或日期单传返回该范围内各期，年份与日期都给时按日期取。latest 不受年份 / 日期
        约束，与其他取值同传时另加上最新一期（返回了范围外的报告期时发 UserWarning）。多期结果按
        reportPeriod 分组、期内按 rank 排，每期行数不固定（早年有的期只有 6～8 名），别按十行切分。
        🔴 按日期区间取时，早于账号可查下界的报告期不返回、不报错：跨过下界从下界那期起返回，整段在
        界外返回空结果、不报 110003（与三大报表不同；带 latest 时只返回最新一期）。这个接口问不出
        下界，SDK 不提示截断；空结果先核对起止日期是否落在可查范围内，取长区间时按返回行的
        reportPeriod 核对首期。
        """
        body = _request_body(
            {
                "securityCode": security_code,
                "holderType": holder_type,
                "startDate": start_date,
                "endDate": end_date,
                "fiscalYear": _as_list(fiscal_year, "fiscal_year"),
                "period": _as_list(period, "period"),
            }
        )
        result = await self._client._call("fundamental.top-holders", body=body)
        _note_top_holder_rows(result, body)
        if raw:
            return result  # type: ignore[no-any-return]
        return _result_to_dataframe(result)

    async def earning_forecast(
        self,
        *,
        security_code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        consensus: FilterValue | None = None,
        latest: bool = True,
        confirm: bool = False,
        raw: bool = False,
    ) -> pd.DataFrame | dict[str, Any]:
        """查询盈利预测一致预期（fundamental.earning-forecast），仅 A 股。

        start_date/end_date 缺省时取截至**北京时间今天**、向前一年（与机器所在时区无关）；
        可查范围前溯 1 年（各档相同，个别账号更长，以实际返回为准）。
        latest=True（默认）仅保留最新一次更新。consensus 取值 netIncome/netIncomeYoy/eps/
        pe/bps/pb/peg/roe/ps，支持单值或列表。

        💰 **0.5 积分/条，行数随日期区间增长**（每个交易日一组、每组 3 年预测），长区间一次
        可达数千积分，所以超时 / 5xx **不自动重试**；长区间按年分段拉。发请求前按区间估算
        （工作日数 × 3 条 × 0.5 积分，节假日按工作日算，是上限），**超过 1000 积分（约两年半
        的区间）抛 ValidationError、不发请求**，报错写明估算值；确认要取就传 confirm=True，
        或缩短区间。

        ⚠️ **roe 的单位是百分比**（35.6 就是 35.6%），做过 ×100 换算的脚本要撤掉。
        """
        # Default window: the year before endDate, endDate defaulting to Beijing's today.
        start_date, end_date = _earning_forecast_dates(start_date, end_date)
        body = _request_body(
            {
                "securityCode": security_code,
                "startDate": start_date,
                "endDate": end_date,
                "consensusList": _as_list(consensus, "consensus"),
            }
        )
        # Priced before it is sent (``_client._refuse_unconfirmed``): billed per row with
        # the rows growing with the range; ``confirm`` lets a costly range through.
        result = await self._client._call(
            "fundamental.earning-forecast", body=body, confirm=confirm
        )
        if raw:
            return result  # type: ignore[no-any-return]
        return to_dataframe(_flatten_earning_forecast(result, latest=latest), schema=None)
