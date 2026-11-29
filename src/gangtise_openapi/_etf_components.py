"""``fund.etf_pcf_components``: the API answers each component's name but not its
code, so the SDK fills ``componentCode`` in from the name. A faithful port of the TS
CLI's ``core/etfComponents.ts`` (v0.54.0): same rules, same outputs. A row that already
carries a code keeps it, which makes this a no-op once the API returns codes again —
then remove the module.

A name is looked up — in the whole-market securities list, fetched once per call,
else with ``reference.securities-search`` — and every listing it can stand for is
weighed against the row's ``close``, a recent daily close of the component's own
listing (CLI probe on 14 ETFs — A share, Hong Kong, US, A+H, bond, gold). One rule
(:meth:`_Fill._view`) says what is known of a listing on the days the row's price could
be from: its daily closes, by date, and after them the quote's latest price and
previous close. A listing is ruled out only where those show every recent session and
none is at the row's close; a session nothing shows keeps it open. One place
(:meth:`_Fill._decide`) settles a row, on one listing only: by price, when the one
listing still open is seen at the close on an identified day — which tells apart the A
and H listings of one company, two rows under one name in an A+H ETF; else by the row's
own ``pctChange``, when one listing carries the close and that change on one day and
every other open listing is seen at the close only with another change. Two listings
the evidence cannot tell apart leave the row null. A placed row takes its listing out
of the others' reach, and the rows are weighed again until nothing moves; a listing two
rows pick goes to neither, so row order does not matter.

Where no price is left to choose (a bond, a listing the quote does not know), an exact
name match stands in an ETF known to trade in one market: for the one priced listing
still open, or among unpriced ones — the ETF's own exchange breaking a tie between two
listings of one bond. With several priced listings still open the name chooses none.
The ETF's market is not known while any row still open could be in two markets (an A/H
name, or a Hong Kong listing whose name starts with the row's), or a name's lookup
failed; then, as in an ETF holding several markets, the rows the prices did not settle
stay null. A failed quote or daily-close request shows nothing: the listings it was for
stay open.

Known limits, shared with the CLI: in edge cases — day bars that lag or miss a day, odd
records, listings that share a name — a wrong code can still be filled.

Every extra request is free (securities lists, search, realtime quote, day kline).
The matching itself lives in :class:`_Fill`; the sync and async drivers only send the
requests. Nothing here raises: the component list was fetched (and billed) already, and
is returned whatever the lookups do. Where JavaScript lets a bad value through a
comparison (``null``, a string, ``NaN``), the port gives the same outcome without
raising.
"""

from __future__ import annotations

import bisect
import datetime as dt
import re
import threading
import warnings
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar

import anyio

from gangtise_openapi._normalize import normalize_rows

if TYPE_CHECKING:
    from gangtise_openapi._client import AsyncGangtiseClient, GangtiseClient

_T = TypeVar("_T")
_R = TypeVar("_R")
_Row = dict[str, Any]
_Listing = tuple[str, str]
# A daily bar: date, close, and that day's change in percent when the previous close is
# known. Lookups other than the client's (test doubles) may hand over any values; they
# are compared the way the CLI compares them.
_Bar = tuple[Any, ...]
_History = dict[str, list[_Bar]]
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)

# A component's close is the quoted price itself: on 14 ETFs (CLI probe 2026-10-27)
# every confirmed row was equal to the cent, while the same name's listing in another
# market came as close as 0.15% (A and H shares of one company, 0.3% often). The slack
# stays well under that.
_PRICE_TOLERANCE = 0.0005
# A row's ``pctChange`` is its listing's change on the day the row's close belongs to —
# the close over the previous close, to the list's four decimals (CLI probe on 45 ETFs,
# 2026-11-07; a US row differed once, likely on an ex-dividend day). With the close it
# makes a second fingerprint: the A and H listings of one name whose closes coincide do
# not also share that day's change. It only decides between listings the price left
# open, never rules out the one listing a price confirmed. In percentage points.
_CHANGE_TOLERANCE = 0.005
# Code formats the realtime quote takes; nothing else is sent (bonds, listings in
# other markets, placeholder codes the search returns).
_QUOTABLE = re.compile(r"\d{6}\.(SH|SZ|BJ)|\d{5}\.HK|[A-Z][A-Z0-9.]*\.(O|N|A)", re.ASCII)
_QUOTE_BATCH = 500
# Daily closes are fetched for this many calendar days back: a component list's
# prices lag its trade date (before the open, a day's list carried the A shares'
# closes of two trading days earlier and the Hong Kong rows' of the day before; later
# in a day they move up a day), and after a week-long holiday the window still has to
# hold ``_SESSIONS`` sessions.
_CLOSES_WINDOW_DAYS = 20
# Codes per daily-close request: the window's trading days times this stays under
# the 10000-row cap of a day-kline request.
_CLOSES_BATCH = 600
_CLOSES_LIMIT = 10_000
# Sessions back a list price can be from: lists have been seen carrying closes two
# sessions before their trade date (before the open). A listing is ruled out only when
# its bars hold at least this many sessions, none at the row's close, and the quote
# shows the sessions after them.
_SESSIONS = 4
# The whole-market sectors of reference.sector-constituents — 全部A股, 全部港股,
# 全部美股: one request each instead of one search per component name.
_MARKET_SECTORS = ("1000000002", "1000002615", "1000002618")
_US_TICKER = re.compile(r"[A-Z][A-Z0-9]{0,6}", re.ASCII)
_SEARCH_TOP = 10
_SHOWN_UNRESOLVED = 20
_BEIJING = dt.timezone(dt.timedelta(hours=8))
# The vote a quote's day casts where the bars do not show it (:meth:`_Fill._list_days`).
_UNSEEN = object()


@dataclass(frozen=True)
class _Candidate:
    code: str
    name: str
    category: str
    prefix: bool = False


@dataclass(frozen=True)
class _Quote:
    """A realtime quote: previous close, latest price and the latest price's trading
    day (``YYYY-MM-DD``; ``None`` when the quote gives it in another form)."""

    previous: float | None = None
    latest: float | None = None
    date: str | None = None


@dataclass
class _Etf:
    """``market``: set only when everything known about this ETF's components points
    to one market; ``None`` for an ETF that holds several (an A+H ETF), or before
    that is known. ``contested``: the listings two rows picked at the last placing
    (:meth:`_Fill._place_alone`)."""

    exchange: str
    market: str | None = None
    used: set[str] = field(default_factory=set)
    contested: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Fit:
    """A day the listing is seen at the row's close, with that day's change where known.
    ``sure``: an identified day — the list's day, or one of the quote's two sessions —
    rather than any of the listing's recent sessions."""

    change: Any
    sure: bool


@dataclass(frozen=True)
class _View:
    """What is known of one listing against one row: the days it is seen at the row's
    close, and ``open`` — a day the row's price could be from that nothing covers."""

    fits: tuple[_Fit, ...]
    open: bool


def _number(value: Any) -> float | None:
    """A JavaScript ``typeof value === "number"``: an int or float (NaN included), not a
    bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _agrees(close: float, price: Any) -> bool:
    """``price > 0 && |close - price| / price <= tolerance``. A price that is not a
    number fails it, as ``null`` or a non-numeric string does in JavaScript."""
    value = _number(price)
    return value is not None and value > 0 and abs(close - value) / value <= _PRICE_TOLERANCE


def _change(bar: _Bar) -> Any:
    return bar[2] if len(bar) > 2 else None


def _change_fits(change: Any, row_change: float) -> bool:
    value = _number(change)
    return value is not None and abs(value - row_change) <= _CHANGE_TOLERANCE


def _weekday_before(day: str) -> str:
    """The weekday before a ``YYYY-MM-DD`` day."""
    date = dt.date.fromisoformat(day) - dt.timedelta(days=1)
    while date.weekday() >= 5:
        date -= dt.timedelta(days=1)
    return date.isoformat()


def _squash(name: str) -> str:
    return re.sub(r"\s+", "", name)


def _base(name: str) -> str:
    """The exchange's short name drops the share-class suffix the search keeps
    ("小米集团-W")."""
    return re.sub(r"-[A-Z]+\Z", "", _squash(name))


def _ticker(code: str) -> str:
    return code[: code.rfind(".")]


def _exchange(code: str) -> str:
    return code[code.rfind(".") + 1 :]


def _market(code: str) -> str:
    suffix = _exchange(code)
    if suffix in ("SH", "SZ", "BJ"):
        return "CN"
    return "US" if suffix in ("O", "N", "A") else suffix


def _is_quotable(candidate: _Candidate) -> bool:
    return candidate.category in ("stock", "dr") and bool(_QUOTABLE.fullmatch(candidate.code))


def _to_candidates(rows: Any) -> list[_Candidate]:
    return [
        _Candidate(row["gtsCode"], row["gtsName"], str(row.get("category")))
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and isinstance(row.get("gtsCode"), str)
        and isinstance(row.get("gtsName"), str)
        and row.get("category") != "index"
    ]


def _exact(found: list[_Candidate], key: str) -> list[_Candidate]:
    return [c for c in found if _base(c.name) == _base(key) or _ticker(c.code) == key]


def _wants_us_suffix(key: str, exact: list[_Candidate]) -> bool:
    """A US ticker the fuzzy search misses is asked for again with its exchange
    suffix: "TRI" finds TRI.LON by ticker but not Thomson Reuters' TRI.O."""
    return bool(_US_TICKER.fullmatch(key)) and not any(_market(c.code) == "US" for c in exact)


def _by_ticker(rows: Any, key: str) -> list[_Candidate]:
    return [c for c in _to_candidates(rows) if _ticker(c.code) == key]


def _with_suffixed(exact: list[_Candidate], by_suffix: list[_Candidate]) -> list[_Candidate]:
    """Both suffix searches can find the same listing: one candidate, not a tie with
    itself."""
    out = list(exact)
    for c in by_suffix:
        if not any(e.code == c.code for e in out):
            out.append(c)
    return out


def _with_prefixes(found: list[_Candidate], exact: list[_Candidate], key: str) -> list[_Candidate]:
    """The listings a component name can stand for: exact name (or ticker) matches,
    and names that only start with it — the exchange truncates long names ("比亚迪电"),
    and a Hong Kong listing can carry a longer name than the A share ("中国石油" /
    "中国石油股份"). A prefix match never stands on its name alone."""
    name = _base(key)
    prefix = (
        [c for c in found if not any(c is e for e in exact) and _base(c.name).startswith(name)]
        if len(name) >= 2
        else []
    )
    return [*exact, *(replace(c, prefix=True) for c in prefix)]


def _narrow(candidates: list[_Candidate], etf: _Etf) -> str | None:
    """Among exact names in the ETF's one market: the one listing, or — a bond listed
    on two exchanges — the one on the ETF's own exchange."""
    same = [c for c in candidates if _exchange(c.code) == etf.exchange]
    left = same if len(candidates) > 1 and same else candidates
    return left[0].code if len(left) == 1 else None


def _rejects_a_code(error: Exception) -> bool:
    """One code the quote does not know fails its whole batch with 120001."""
    return getattr(error, "code", None) == "120001"


def _in_batches(codes: list[str], size: int) -> list[list[str]]:
    return [codes[i : i + size] for i in range(0, len(codes), size)]


def _carries_code(row: _Row) -> bool:
    """A row the API answered with a code of its own; ``None`` or ``""`` is no code."""
    return isinstance(row.get("componentCode"), str) and row["componentCode"] != ""


def _needs_code(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and not _carries_code(row)
        and isinstance(row.get("componentName"), str)
    )


def _key(value: Any) -> Any:
    """``value`` as a dict key, as a JavaScript Map keys it: by value where Python can
    hash it, else by identity."""
    try:
        hash(value)
    except TypeError:
        return ("identity", id(value))
    return value


class _Fill:
    """The matching, step by step; the drivers feed it the lookups' answers:
    :meth:`take_candidates`, :meth:`place_by_quote`, then :meth:`settle` with the daily
    closes of :meth:`closes_wanted` (none when it wants none)."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.pending: list[_Row] = [row for row in rows if _needs_code(row)]
        self.names = list(dict.fromkeys(row["componentName"] for row in self.pending))
        self.candidates: dict[str, list[_Candidate]] = {}
        self.codes: dict[int, str | None] = {}
        # Names whose lookup failed: they may trade in any market.
        self.failed: set[str] = set()
        self.quotes: dict[str, _Quote] = {}
        self.history: _History = {}
        # Each ETF's rows and context, by fundCode.
        self.etfs: dict[Any, tuple[list[_Row], _Etf]] = {}
        # Each ETF's list day per market (:meth:`_list_days`), by fundCode.
        self.market_days: dict[Any, dict[str, str]] = {}

    def _of(self, row: _Row) -> list[_Candidate]:
        return self.candidates.get(row["componentName"], [])

    def _place(self, row: _Row, code: str | None, etf: _Etf) -> None:
        self.codes[id(row)] = code
        if code:
            etf.used.add(code)

    def _place_alone(self, picks: dict[int, tuple[_Row, str]], etf: _Etf) -> bool:
        """Places the listing picked for each row, but none that two rows picked: which
        of them it is must not hang on which came first. Returns whether a row was
        placed, and leaves the listings two rows picked in ``etf.contested``."""
        taken = Counter(code for _, code in picks.values())
        etf.contested = {code for code, count in taken.items() if count > 1}
        placed = False
        for row, code in picks.values():
            if code not in etf.contested:
                self._place(row, code, etf)
                placed = True
        return placed

    def _quote_fits(self, close: float, c: _Candidate) -> bool:
        quote = self.quotes.get(c.code)
        return quote is not None and any(
            _number(p) is not None and _agrees(close, p) for p in (quote.previous, quote.latest)
        )

    def _view(self, row: _Row, c: _Candidate) -> _View:
        """The one rule of what is known of listing ``c`` on the days the row's price
        could be from; every step that places a row or rules a listing out asks it.

        Sessions are told apart by date, never by price — a close repeats. The bars show
        every session from their first day to their last: a suspended listing carries a
        bar too, its close repeated (CLI probe on every suspended A and Hong Kong
        listing). After them the quote shows its own day (``latest``) and the session
        before it (``previous``); the bars show that session when they reach the quote's
        day and hold an earlier bar, or end on the weekday before the quote's day. A
        holiday on that weekday leaves it unshown: the listing stays open.

        ``fits`` holds every session the listing is seen at the row's close, and a
        listing is ruled out only when the recent sessions are all shown (``covered``)
        and none is at the close. A known list day says which fit is ``sure`` and
        nothing else: it does not rule out a listing at the close on another recent
        session — the rows of one market are not known to share a day, and a day taken
        from few rows can be wrong."""
        close = _number(row.get("close"))
        assert close is not None
        bars = self.history.get(c.code, [])
        quote = self.quotes.get(c.code) or _Quote()
        previous, latest, date = quote.previous, quote.latest, quote.date
        on_latest = latest is not None and _agrees(close, latest)
        on_previous = previous is not None and _agrees(close, previous)
        last = bars[-1][0] if bars else None
        shows_quote_day = date is not None and last is not None and last >= date
        previous_bar: _Bar | None = None
        if date is not None:
            earlier = [bar for bar in bars if bar[0] < date]
            previous_bar = earlier[-1] if earlier else None
        shows_previous = previous_bar is not None and (
            shows_quote_day or previous_bar[0] >= _weekday_before(date)  # type: ignore[arg-type]
        )
        # At the close on a session only the quote shows: its own day, or the one before.
        on_quote_day = on_latest and not shows_quote_day
        on_day_before = on_previous and not shows_previous
        # The recent sessions are all shown: enough bars, and the quote taking over
        # where they end.
        covered = (
            date is not None and (shows_quote_day or shows_previous) and len(bars) >= _SESSIONS
        )
        at_close = [bar for bar in bars if _agrees(close, bar[1])]
        day = self.market_days.get(_key(row.get("fundCode")), {}).get(_market(c.code))
        if day is None:
            quoted: set[str] = set()
            if on_previous and shows_previous and previous_bar is not None:
                quoted.add(previous_bar[0])
            if on_latest and shows_quote_day and date is not None:
                quoted.add(date)
            fits = [_Fit(_change(bar), bar[0] in quoted) for bar in at_close]
            if on_quote_day or on_day_before:
                fits.append(_Fit(None, True))
            return _View(tuple(fits), not covered)
        # The list day's close: the bar of that day (the last before it, should the day
        # have none), or, where the bars do not span the day, what the quote shows of it —
        # its own day, or the session before. A list day before the first bar is a
        # session not shown.
        bar_of_day: _Bar | None = None
        if last is not None and bars[0][0] <= day <= last:
            bar_of_day = [bar for bar in bars if bar[0] <= day][-1]
        fits = [
            _Fit(_change(bar) if bar[0] == day else None, True)
            if bar_of_day is not None and bar[0] == bar_of_day[0]
            else _Fit(_change(bar), False)
            for bar in at_close
        ]
        if on_quote_day:
            fits.append(_Fit(None, bar_of_day is None and date == day))
        if on_day_before:
            fits.append(
                _Fit(
                    None,
                    bar_of_day is None
                    and date is not None
                    and date > day
                    and day >= _weekday_before(date),
                )
            )
        return _View(tuple(fits), not covered or day < bars[0][0])

    def _list_days(self, own: list[_Row]) -> dict[str, str]:
        """The ETF's list day per market — one list can carry its A shares' closes of
        one day and its H shares' of another: the day most rows with a single listing to
        their name sit at that listing's close — more than half of those seen at their
        close at all, at least two, no tie. A row its quote shows at the close on a
        session the bars do not show votes for that session too (``_UNSEEN``), and a
        market whose top vote is such a session gets no day. Asked before the ETF has a
        day of its own, so :meth:`_view` reads every listing here as undated."""
        voters: dict[str, int] = {}
        tally: dict[str, dict[Any, int]] = {}
        for row in own:
            close = _number(row.get("close"))
            if close is None:
                continue
            listed = self._of(row)
            if len(listed) != 1 or not _is_quotable(listed[0]):
                continue
            c = listed[0]
            bars = self.history.get(c.code)
            if not bars:
                continue
            days: dict[Any, None] = dict.fromkeys(bar[0] for bar in bars if _agrees(close, bar[1]))
            if len(self._view(row, c).fits) > len(days):
                days[_UNSEEN] = None
            if not days:
                continue
            where = _market(c.code)
            voters[where] = voters.get(where, 0) + 1
            counts = tally.setdefault(where, {})
            for day in days:
                counts[day] = counts.get(day, 0) + 1
        out: dict[str, str] = {}
        for where, counts in tally.items():
            ranked = sorted(counts.items(), key=lambda item: -item[1])
            top_day, top = ranked[0]
            if (
                top_day is not _UNSEEN
                and top >= 2
                and top * 2 > voters[where]
                and (len(ranked) < 2 or ranked[1][1] != top)
            ):
                out[where] = top_day
        return out

    def _decide(self, row: _Row, etf: _Etf) -> str | None:
        """The listing the evidence leaves the row, where it leaves one: two it cannot
        tell apart are two securities, and the row stays null."""
        alive: list[tuple[_Candidate, _View]] = []
        for c in self._of(row):
            if _is_quotable(c) and c.code not in etf.used:
                view = self._view(row, c)
                if view.fits or view.open:
                    alive.append((c, view))
        # The one listing still open, seen at the row's close on an identified day.
        if len(alive) == 1 and any(f.sure for f in alive[0][1].fits):
            return alive[0][0].code
        # Else the row's own change: one listing carries close and change on one day,
        # and every other listing still open is seen at the close only on days of
        # another change.
        change = _number(row.get("pctChange"))
        if change is None:
            return None
        strong = [
            i
            for i, (_, view) in enumerate(alive)
            if any(_change_fits(f.change, change) for f in view.fits)
        ]
        unknown = any(
            i not in strong and (view.open or any(f.change is None for f in view.fits))
            for i, (_, view) in enumerate(alive)
        )
        return alive[strong[0]][0].code if len(strong) == 1 and not unknown else None

    def _could(self, row: _Row, etf: _Etf) -> list[_Candidate]:
        """The listings a row without a code could still be: not taken, and not ruled
        out (a listing without a price to check never is)."""
        priced = _number(row.get("close")) is not None
        out = []
        for c in self._of(row):
            if c.code in etf.used:
                continue
            if not (priced and _is_quotable(c)):
                out.append(c)
                continue
            view = self._view(row, c)
            if view.fits or view.open:
                out.append(c)
        return out

    def _place_by_name(self, own: list[_Row], etf: _Etf) -> None:
        """Where no price is left to choose. The markets this ETF holds, as far as
        anything shows: the listings placed, and the rows without a code whose remaining
        listings all trade in one market. A row that could be in two markets (an A/H
        name, or a Hong Kong listing whose name starts with the row's: 中国石油 /
        中国石油股份) leaves the ETF's market unknown, as does a name whose lookup
        failed. A prefix listing counts here; a code is still filled from exact names
        only."""
        markets = {_market(code) for code in etf.used}
        undecided = any(row["componentName"] in self.failed for row in own)
        for row in own:
            if self.codes.get(id(row)):
                continue
            held = {_market(c.code) for c in self._could(row, etf)}
            if len(held) > 1:
                undecided = True
            else:
                markets |= held
        if not undecided and len(markets) == 1:
            etf.market = next(iter(markets))
        # A listing the prices left two rows picking is not a third row's to take on its
        # name.
        contested = etf.contested
        picks: dict[int, tuple[_Row, str]] = {}
        for row in own:
            if id(row) in self.codes:
                continue
            # A name stands only where no price is left to choose: an exact name, in the
            # ETF's one market, not ruled out. With one priced listing still open it
            # stands for that one alone; with several — the prices could not tell them
            # apart — for none.
            could = self._could(row, etf)
            priced = (
                [c for c in could if _is_quotable(c)]
                if _number(row.get("close")) is not None
                else []
            )
            left = priced if len(priced) == 1 else ([] if priced else could)
            pool = [c for c in left if not c.prefix and _market(c.code) == etf.market]
            code = _narrow(pool, etf) if etf.market and pool else None
            if code and code not in contested:
                picks[id(row)] = (row, code)
        self._place_alone(picks, etf)
        for row in own:
            if id(row) not in self.codes:
                self._place(row, None, etf)

    def take_candidates(self, found: list[list[_Candidate] | None]) -> None:
        """Each name's candidates, in ``names`` order; ``None`` for a failed lookup."""
        for name, listed in zip(self.names, found, strict=True):
            self.candidates[name] = listed or []
            if listed is None:
                self.failed.add(name)

    def quotable(self) -> list[str]:
        return list(
            dict.fromkeys(
                c.code for found in self.candidates.values() for c in found if _is_quotable(c)
            )
        )

    def place_by_quote(self, quotes: dict[str, _Quote]) -> None:
        """The quote alone settles a row with one listing to its name: there is nothing
        to rule out. A name left with one because another row took the other is weighed
        like the rest (:meth:`settle`), or the answer would depend on which of the two
        rows came first."""
        self.quotes = quotes
        for fund_code in dict.fromkeys(_key(row.get("fundCode")) for row in self.pending):
            own = [row for row in self.pending if _key(row.get("fundCode")) == fund_code]
            etf = _Etf(exchange=_exchange(str(own[0].get("fundCode"))))
            self.etfs[fund_code] = (own, etf)
            picks: dict[int, tuple[_Row, str]] = {}
            for row in own:
                close = _number(row.get("close"))
                if close is None:
                    continue
                listed = [c for c in self._of(row) if _is_quotable(c)]
                if len(listed) == 1 and self._quote_fits(close, listed[0]):
                    picks[id(row)] = (row, listed[0].code)
            self._place_alone(picks, etf)

    def closes_wanted(self) -> list[str]:
        """The codes whose daily closes :meth:`settle` needs: every quotable listing of
        an ETF with a priced row the quote left open — the placed rows' too, whose
        listings vote on the list's day."""

        def waiting(own: list[_Row]) -> bool:
            return any(
                id(row) not in self.codes
                and _number(row.get("close")) is not None
                and any(_is_quotable(c) for c in self._of(row))
                for row in own
            )

        return list(
            dict.fromkeys(
                c.code
                for own, _etf in self.etfs.values()
                if waiting(own)
                for row in own
                for c in self._of(row)
                if _is_quotable(c)
            )
        )

    def settle(self, history: _History) -> None:
        """Every row left, by price or change (:meth:`_decide`), again while a row was
        placed — a listing one row took is no longer one another could be — then by name
        (:meth:`_place_by_name`). Rows still without a code end up null."""
        self.history = history
        for fund_code, (own, _etf) in self.etfs.items():
            self.market_days[fund_code] = self._list_days(own)
        for own, etf in self.etfs.values():
            moved = True
            while moved:
                picks: dict[int, tuple[_Row, str]] = {}
                for row in own:
                    if id(row) in self.codes or _number(row.get("close")) is None:
                        continue
                    code = self._decide(row, etf)
                    if code:
                        picks[id(row)] = (row, code)
                moved = self._place_alone(picks, etf)
        for own, etf in self.etfs.values():
            self._place_by_name(own, etf)

    def result(self) -> tuple[list[Any], list[_Row]]:
        """The rows with ``componentCode`` filled in, and the rows left without one
        (cash lines, commodities, names without a confident match)."""
        unresolved: list[_Row] = []
        filled: list[Any] = []
        for row in self.rows:
            if id(row) not in self.codes:
                filled.append(row)
                continue
            code = self.codes[id(row)]
            if not code:
                unresolved.append(
                    {key: row.get(key) for key in ("fundCode", "serialNumber", "componentName")}
                )
            # Where the API used to put it, so the DataFrame columns read as before.
            out: _Row = {}
            for key, value in row.items():
                if key == "componentCode":
                    continue
                out[key] = value
                if key == "serialNumber":
                    out["componentCode"] = code
            out.setdefault("componentCode", code)
            filled.append(out)
        return filled, unresolved


def _beijing_window() -> tuple[str, str]:
    now = dt.datetime.now(_BEIJING)
    start = now - dt.timedelta(days=_CLOSES_WINDOW_DAYS)
    return start.date().isoformat(), now.date().isoformat()


def _merged(parts: list[dict[str, _T]]) -> dict[str, _T]:
    """The answers of every batch, a later one's code overwriting an earlier one's."""
    out: dict[str, _T] = {}
    for part in parts:
        out.update(part)
    return out


def _announce(label: str, pending: int, unresolved: list[_Row]) -> None:
    left = [f"{u['fundCode']} {u['componentName']}" for u in unresolved]
    shown = ", ".join(left[:_SHOWN_UNRESOLVED]) + (", …" if len(left) > _SHOWN_UNRESOLVED else "")
    warnings.warn(
        f"{label}: the API returns component names only; componentCode is the SDK's match "
        "for each name (looked up in the securities list, and checked against the "
        f"component's close where it can be quoted): {pending - len(left)} of {pending} "
        "rows."
        + (
            f" Left null (cash lines, commodities, names without a confident match): {shown}"
            if left
            else ""
        )
        + " Pass component_code=False for the API's rows as returned.",
        stacklevel=5,
    )


def _filled_result(data: Any, fill: _Fill, label: str) -> Any:
    rows, unresolved = fill.result()
    _announce(label, len(fill.pending), unresolved)
    return {**data, "list": rows}


def _pending_fill(data: Any) -> _Fill | None:
    rows = data.get("list") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    fill = _Fill(rows)
    return fill if fill.pending else None


def _rows(payload: Any) -> list[Any]:
    data = normalize_rows(payload)
    rows = data if isinstance(data, list) else (data or {}).get("list")
    return rows if isinstance(rows, list) else []


def _iso_day(value: Any) -> str | None:
    """A ``YYYY-MM-DD`` calendar day, else ``None``: a date in another form is not
    compared with the daily bars' days."""
    if not isinstance(value, str) or not _ISO_DAY.fullmatch(value):
        return None
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _quotes(payload: Any) -> dict[str, _Quote]:
    """Previous close, latest price and the latest price's trading day per code the
    realtime quote knows: a code with neither price is left out, and a code listed twice
    keeps its last entry."""
    out: dict[str, _Quote] = {}
    for row in _rows(payload):
        if not isinstance(row, dict) or not isinstance(row.get("securityCode"), str):
            continue
        quote = _Quote(
            previous=_number(row.get("preClose")),
            latest=_number(row.get("latestPrice")),
            date=_iso_day(row.get("tradeDate")),
        )
        if quote.previous is not None or quote.latest is not None:
            out[row["securityCode"]] = quote
    return out


def _daily_closes(payload: Any) -> _History:
    """Daily closes per code, oldest first, each with that day's change in percent when
    the previous close is known — from the two closes rather than the bar's own
    ``pctChange``, which Hong Kong rounds to two decimals. A bar whose close is not a
    number is left out."""
    out: _History = {}
    for bar in _rows(payload):
        if not isinstance(bar, dict):
            continue
        code, day, close = bar.get("securityCode"), bar.get("tradeDate"), _number(bar.get("close"))
        if isinstance(code, str) and isinstance(day, str) and close is not None:
            pre = _number(bar.get("preClose"))
            out.setdefault(code, []).append(
                (day, close, (close / pre - 1) * 100) if pre and pre > 0 else (day, close)
            )
    for series in out.values():
        series.sort(key=lambda item: item[0])
    return out


def _closes_body(codes: list[str], start_date: str, end_date: str) -> dict[str, Any]:
    return {
        "securityList": codes,
        "startDate": start_date,
        "endDate": end_date,
        "fieldList": ["securityCode", "tradeDate", "close", "preClose"],
        "limit": _CLOSES_LIMIT,
    }


def _sector_listings(data: Any) -> list[_Listing]:
    rows = data.get("list") if isinstance(data, dict) else None
    return [
        (row["gtsCode"], row["gtsName"])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and isinstance(row.get("gtsCode"), str)
        and isinstance(row.get("gtsName"), str)
    ]


class _TableSearch:
    """Search over the three markets' listings, shaped like securities-search rows:
    the listings carrying the name (or ticker, or code) exactly, plus those whose name
    starts with it. ``None`` when none carries it exactly — a bond, a name the exchange
    truncated, a cash line — so the caller asks the search service, which knows more
    than stocks."""

    def __init__(self, listings: list[_Listing]) -> None:
        self._by_base: dict[str, list[_Listing]] = {}
        self._by_ticker: dict[str, list[_Listing]] = {}
        self._by_code: dict[str, _Listing] = {}
        for listing in listings:
            self._by_base.setdefault(_base(listing[1]), []).append(listing)
            self._by_ticker.setdefault(_ticker(listing[0]), []).append(listing)
            self._by_code[listing[0]] = listing
        self._order = {name: i for i, name in enumerate(self._by_base)}
        self._sorted = sorted(self._by_base)

    def _starting_with(self, name: str) -> list[str]:
        """The other names that start with ``name``, in table order."""
        found = []
        index = bisect.bisect_left(self._sorted, name)
        while index < len(self._sorted) and self._sorted[index].startswith(name):
            if self._sorted[index] != name:
                found.append(self._sorted[index])
            index += 1
        return sorted(found, key=self._order.__getitem__)

    def __call__(self, keyword: str) -> list[_Row] | None:
        key = _squash(keyword)
        name = _base(key)
        coded = self._by_code.get(key)
        exact = [
            *self._by_base.get(name, []),
            *self._by_ticker.get(key, []),
            *([coded] if coded else []),
        ]
        if not exact:
            return None
        prefix = (
            [listing for other in self._starting_with(name) for listing in self._by_base[other]]
            if len(name) >= 2
            else []
        )
        # One entry per listing of the table, as a JavaScript Set of its rows keeps them:
        # by identity, so a row the table holds twice is two.
        listed = {id(listing): listing for listing in [*exact, *prefix]}
        return [
            {"gtsCode": code, "gtsName": gts_name, "category": "stock"}
            for code, gts_name in listed.values()
        ]


# ---------------------------------------------------------------- sync driver


class CodeLookup:
    """The lookups over a live client: names looked up in the securities table first
    (fetched once per lookup) and in securities-search when the table does not carry
    them; the realtime quote's previous close, latest price and trading day; daily
    closes."""

    def __init__(self, client: GangtiseClient) -> None:
        self._client = client
        self._lock = threading.Lock()
        self._loaded = False
        self._table: _TableSearch | None = None

    def _local(self) -> _TableSearch | None:
        with self._lock:
            if not self._loaded:
                self._table = self._load_table()
                self._loaded = True
        return self._table

    def _load_table(self) -> _TableSearch | None:
        """``None`` when a market fails or comes back empty — a table without one
        market would place the H row of an A+H name in the A market — and the lookup
        then falls back to searching."""
        listings: list[_Listing] = []
        try:
            for sector_id in _MARKET_SECTORS:
                found = _sector_listings(
                    self._client._call(
                        "reference.sector-constituents", body={"sectorId": sector_id}
                    )
                )
                if not found:
                    return None
                listings += found
        except Exception:
            return None
        return _TableSearch(listings)

    def search(self, keyword: str) -> Any:
        table = self._local()
        hits = table(keyword) if table else None
        if hits is not None:
            return hits
        data = self._client._call(
            "reference.securities-search", body={"keyword": keyword, "top": _SEARCH_TOP}
        )
        return data.get("list") if isinstance(data, dict) else []

    def quotes(self, codes: list[str]) -> dict[str, _Quote]:
        return _quotes(self._client._call("quote.realtime", body={"securityList": codes}))

    def closes(self, codes: list[str], start_date: str, end_date: str) -> _History:
        return _daily_closes(
            self._client._call("quote.day-kline", body=_closes_body(codes, start_date, end_date))
        )


def _run(items: Sequence[_T], fn: Callable[[_T], _R], concurrency: int) -> list[_R]:
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(items)))) as pool:
        return list(pool.map(fn, items))


def _splitting(codes: list[str], fetch: Callable[[list[str]], dict[str, _T]]) -> dict[str, _T]:
    """A batch failing on 120001 (one unknown code) is halved — one half after the
    other — until the codes that fail are on their own; they are left unquoted. Any
    other failure (throttling, auth, an outage) leaves the batch unquoted as it is:
    splitting would only multiply the requests."""
    try:
        return fetch(codes)
    except Exception as error:
        if len(codes) == 1 or not _rejects_a_code(error):
            return {}
        half = (len(codes) + 1) // 2
        first = _splitting(codes[:half], fetch)
        return {**first, **_splitting(codes[half:], fetch)}


def _candidates_for(name: str, lookup: CodeLookup) -> list[_Candidate] | None:
    """``None`` when a lookup failed (not the same as finding nothing)."""
    try:
        key = _squash(name)
        found = _to_candidates(lookup.search(key))
        exact = _exact(found, key)
        if _wants_us_suffix(key, exact):
            by_suffix = [
                c
                for suffix in ("O", "N")
                for c in _by_ticker(lookup.search(f"{key}.{suffix}"), key)
            ]
            exact = _with_suffixed(exact, by_suffix)
        return _with_prefixes(found, exact, key)
    except Exception:
        return None


def fill_component_codes(fill: _Fill, lookup: CodeLookup, *, concurrency: int) -> _Fill:
    fill.take_candidates(_run(fill.names, lambda name: _candidates_for(name, lookup), concurrency))
    fill.place_by_quote(
        _merged(
            _run(
                _in_batches(fill.quotable(), _QUOTE_BATCH),
                lambda batch: _splitting(batch, lookup.quotes),
                concurrency,
            )
        )
    )
    history: _History = {}
    wanted = fill.closes_wanted()
    if wanted:
        start, end = _beijing_window()
        history = _merged(
            _run(
                _in_batches(wanted, _CLOSES_BATCH),
                lambda batch: _splitting(batch, lambda c: lookup.closes(c, start, end)),
                concurrency,
            )
        )
    fill.settle(history)
    return fill


def add_component_codes(data: Any, client: GangtiseClient, *, label: str) -> Any:
    """The component list with ``componentCode`` filled in — ``None`` where nothing
    matched with confidence — and a ``UserWarning`` that the codes are the SDK's own
    matching, naming the rows left ``None``. The answer keeps its shape."""
    fill = _pending_fill(data)
    if fill is None:
        return data
    concurrency = client.config.page_concurrency
    return _filled_result(
        data, fill_component_codes(fill, CodeLookup(client), concurrency=concurrency), label
    )


# ---------------------------------------------------------------- async driver


class AsyncCodeLookup:
    """Async mirror of :class:`CodeLookup`."""

    def __init__(self, client: AsyncGangtiseClient) -> None:
        self._client = client
        self._lock = anyio.Lock()
        self._loaded = False
        self._table: _TableSearch | None = None

    async def _local(self) -> _TableSearch | None:
        async with self._lock:
            if not self._loaded:
                self._table = await self._load_table()
                self._loaded = True
        return self._table

    async def _load_table(self) -> _TableSearch | None:
        listings: list[_Listing] = []
        try:
            for sector_id in _MARKET_SECTORS:
                found = _sector_listings(
                    await self._client._call(
                        "reference.sector-constituents", body={"sectorId": sector_id}
                    )
                )
                if not found:
                    return None
                listings += found
        except Exception:
            return None
        return _TableSearch(listings)

    async def search(self, keyword: str) -> Any:
        table = await self._local()
        hits = table(keyword) if table else None
        if hits is not None:
            return hits
        data = await self._client._call(
            "reference.securities-search", body={"keyword": keyword, "top": _SEARCH_TOP}
        )
        return data.get("list") if isinstance(data, dict) else []

    async def quotes(self, codes: list[str]) -> dict[str, _Quote]:
        return _quotes(await self._client._call("quote.realtime", body={"securityList": codes}))

    async def closes(self, codes: list[str], start_date: str, end_date: str) -> _History:
        return _daily_closes(
            await self._client._call(
                "quote.day-kline", body=_closes_body(codes, start_date, end_date)
            )
        )


async def _run_async(
    items: Sequence[_T], fn: Callable[[_T], Awaitable[_R]], concurrency: int
) -> list[_R]:
    results: list[Any] = [None] * len(items)
    semaphore = anyio.Semaphore(max(1, concurrency))

    async def run_one(index: int, item: _T) -> None:
        async with semaphore:
            results[index] = await fn(item)

    async with anyio.create_task_group() as tg:
        for index, item in enumerate(items):
            tg.start_soon(run_one, index, item)
    return results


async def _splitting_async(
    codes: list[str], fetch: Callable[[list[str]], Awaitable[dict[str, _T]]]
) -> dict[str, _T]:
    """Async mirror of :func:`_splitting`."""
    try:
        return await fetch(codes)
    except Exception as error:
        if len(codes) == 1 or not _rejects_a_code(error):
            return {}
        half = (len(codes) + 1) // 2
        first = await _splitting_async(codes[:half], fetch)
        return {**first, **await _splitting_async(codes[half:], fetch)}


async def _candidates_for_async(name: str, lookup: AsyncCodeLookup) -> list[_Candidate] | None:
    """Async mirror of :func:`_candidates_for`."""
    try:
        key = _squash(name)
        found = _to_candidates(await lookup.search(key))
        exact = _exact(found, key)
        if _wants_us_suffix(key, exact):
            by_suffix = [
                c
                for suffix in ("O", "N")
                for c in _by_ticker(await lookup.search(f"{key}.{suffix}"), key)
            ]
            exact = _with_suffixed(exact, by_suffix)
        return _with_prefixes(found, exact, key)
    except Exception:
        return None


async def fill_component_codes_async(
    fill: _Fill, lookup: AsyncCodeLookup, *, concurrency: int
) -> _Fill:
    """Async mirror of :func:`fill_component_codes`."""

    async def candidates(name: str) -> list[_Candidate] | None:
        return await _candidates_for_async(name, lookup)

    async def quoted(batch: list[str]) -> dict[str, _Quote]:
        return await _splitting_async(batch, lookup.quotes)

    fill.take_candidates(await _run_async(fill.names, candidates, concurrency))
    batches = _in_batches(fill.quotable(), _QUOTE_BATCH)
    fill.place_by_quote(_merged(await _run_async(batches, quoted, concurrency)))
    history: _History = {}
    wanted = fill.closes_wanted()
    if wanted:
        start, end = _beijing_window()

        async def closes(codes: list[str]) -> _History:
            return await lookup.closes(codes, start, end)

        async def dated(batch: list[str]) -> _History:
            return await _splitting_async(batch, closes)

        history = _merged(await _run_async(_in_batches(wanted, _CLOSES_BATCH), dated, concurrency))
    fill.settle(history)
    return fill


async def add_component_codes_async(data: Any, client: AsyncGangtiseClient, *, label: str) -> Any:
    """Async mirror of :func:`add_component_codes`."""
    fill = _pending_fill(data)
    if fill is None:
        return data
    concurrency = client.config.page_concurrency
    filled = await fill_component_codes_async(
        fill, AsyncCodeLookup(client), concurrency=concurrency
    )
    return _filled_result(data, filled, label)
