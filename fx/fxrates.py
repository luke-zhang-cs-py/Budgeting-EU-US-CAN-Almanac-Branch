"""
fx/fxrates.py
-------------
Euro reference rates from the European Central Bank, cached locally.

The ECB publishes one file covering every business day back to 1999-01-04 --
7,088 days, 638 KB zipped, no API key and no account. That is the whole
rate problem solved by one download, so this uses it as the single source
rather than stitching together a "latest" endpoint and a history endpoint.
One format, one parser.

The part that needs care is that **the ECB publishes on business days only.**
There are no weekend rows at all, and the longest gap in the series is five
days: Easter 2026 runs 2 April straight to 7 April, and Christmas 2025 runs
24 December to 29 December. So a purchase made on Easter Sunday has no rate
of its own and must use the preceding published day -- four days earlier, not
one. Code that reaches for "yesterday" is wrong several times a year, and
wrong quietly, because it just fails to find a rate and something downstream
substitutes a zero or today's figure.

Every conversion therefore carries the date of the rate it used, and that
date goes in the output file. If a euro amount was converted at Thursday's
rate because it was spent on Sunday, the file says so.
"""
import csv
import datetime as dt
import io
import os
import threading
import zipfile
from decimal import Decimal, InvalidOperation

from core import fetch
from core import money
from core import paths

HISTORY_URL = ("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip")

# Where the cache lives. Gitignored: it is derived data, it goes stale daily,
# and it is 150 KB of numbers anybody can re-download.
CACHE_NAME = "fx_rates.csv"

# The measured worst case is 5 days (Easter, Christmas). Ten gives room for a
# longer national holiday run without ever silently walking back far enough
# to use a materially different rate.
MAX_LOOKBACK_DAYS = 10

# ECB's own date format in the history file.
_DATE = "%Y-%m-%d"

_lock = threading.Lock()
_cache = None                # {date: {"CAD": Decimal, "USD": Decimal}}
_columns = None              # the currencies that cache carries
_columns_for = None          # the cache _columns was computed from
_cache_path = None


class RateError(Exception):
    """No rate could be established for a date.

    Deliberately not "return None". A transaction that cannot be converted
    must be visible, because the alternative is a row of zeroes sitting in a
    budget total looking like a free purchase.
    """


def cache_path(directory=None):
    """Absolute path to the rate cache.

    Resolved per call rather than captured at import, so tests and the app can
    point at different directories. The face project had seven modules that
    captured their paths at import and a use() that consequently did nothing.
    """
    return os.path.join(paths.data_dir(directory), CACHE_NAME)


def _parse_history(raw, wanted=None):
    """{date: {currency: Decimal}} from the ECB history zip.

    Only the currencies asked for are kept, `money.TARGETS` by default. The
    file carries 41, and holding the rest would be 20 times the cache for no
    reader -- but the ones it leaves out are real, so `wanted` is a parameter
    rather than a constant. tools/publish_pound_rates.py passes ("CAD", "GBP")
    to build the pound wallet's own file; nothing else passes anything, and
    the default keeps every existing caller identical.

    Two shapes in the file to be careful of: it appends a trailing comma, so
    every row has a final empty cell and the header has a phantom column; and
    a currency that did not exist yet is written "N/A" rather than left blank.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        name = archive.namelist()[0]
        with archive.open(name) as handle:
            rows = csv.reader(io.TextIOWrapper(handle, encoding="utf-8"))
            header = [cell.strip() for cell in next(rows)]
            wanted = tuple(wanted or money.TARGETS)
            columns = {cur: header.index(cur) for cur in wanted
                       if cur in header}
            missing = set(wanted) - set(columns)
            if missing:
                raise RateError(f"ECB file has no column for {sorted(missing)}")

            out = {}
            for row in rows:
                if not row or not row[0].strip():
                    continue
                try:
                    on = dt.datetime.strptime(row[0].strip(), _DATE).date()
                except ValueError:
                    continue
                day = _day((cur, row[index] if index < len(row) else "")
                           for cur, index in columns.items())
                if day:
                    out[on] = day
    return out


def _day(cells):
    """{currency: Decimal} from (currency, text) pairs; unreadable ones left out.

    One reader for both files. _parse_history and load each had their own
    copy of this loop, each wrapping Decimal() in `except Exception` -- broad
    enough to hide a real bug, and still not enough: Decimal("NaN") does not
    raise at all, and the first comparison against it later does, as an
    InvalidOperation nothing upstream catches.
    """
    day = {}
    for currency, text in cells:
        value = _rate_cell(text)
        if value is not None:
            day[currency] = value
    return day


def _rate_cell(text):
    """A rate cell as a Decimal, or None: blank, the ECB's "N/A", and anything
    that is not a finite number are all a day with no rate."""
    text = (text or "").strip()
    if not text or text == "N/A":
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def refresh(directory=None, timeout=120):
    """Download the history and write the cache. True on success.

    Returns False rather than raising when the network is unavailable: the app
    is useful offline against whatever was last cached, and a failed refresh
    should not take the page down.
    """
    raw = fetch.get(HISTORY_URL, timeout)
    if not raw:
        return False
    try:
        rates = _parse_history(raw)
    except (zipfile.BadZipFile, RateError, csv.Error):
        return False
    if not rates:
        return False

    path = cache_path(directory)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Written newest-first so a human opening the file sees current rates.
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["date"] + list(money.TARGETS))
        for on in sorted(rates, reverse=True):
            writer.writerow([on.isoformat()] +
                            [str(rates[on].get(cur, "")) for cur in money.TARGETS])
    reset()
    return True


def load(directory=None):
    """The cache, read once. None if it has never been built."""
    global _cache, _cache_path
    path = cache_path(directory)
    with _lock:
        if _cache is not None and _cache_path == path:
            return _cache
        if not os.path.exists(path):
            return None
        rates = _read_cache(path)
        if not rates:
            return None
        _cache, _cache_path = rates, path
        return _cache


def _read_cache(path):
    """{date: {currency: Decimal}} from the cache file; None if unreadable.

    Split out of load(), which measured cyclomatic complexity 14 with the
    file reading inline -- the one function the 5 October audit left over
    the threshold, with this split as the suggested fix.
    """
    rates = {}
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            # Whatever the file's header carries, not a fixed pair. For the
            # app's own cache that is exactly money.TARGETS; the pound wallet
            # ships a date,CAD,GBP file to the same reader.
            columns = [name for name in (reader.fieldnames or [])
                       if name and name.strip() != "date"]
            for row in reader:
                try:
                    on = dt.datetime.strptime(row["date"].strip(), _DATE).date()
                except (ValueError, KeyError, AttributeError):
                    continue
                day = _day((cur, row.get(cur)) for cur in columns)
                if day:
                    rates[on] = day
    except (OSError, csv.Error):
        return None
    return rates


def columns_of(rates):
    """The currencies a loaded cache actually carries.

    Memoised on the cache object it describes: `rate` asks on every lookup
    and the answer only changes when the cache is replaced.
    """
    global _columns, _columns_for
    with _lock:
        if _columns_for is not rates:
            _columns = {cur for day in rates.values() for cur in day}
            _columns_for = rates
        return _columns


def reset():
    """Forget the in-memory cache. For tests and after a refresh."""
    global _cache, _cache_path, _columns, _columns_for
    with _lock:
        _cache, _cache_path = None, None
        _columns, _columns_for = None, None


def available(directory=None):
    return load(directory) is not None


def rate(on, currency, directory=None):
    """(rate, date_the_rate_is_from) for converting EUR on `on`.

    Walks back to the most recent published business day, up to
    MAX_LOOKBACK_DAYS. The returned date is not decoration -- it is what lets
    the output file say which day's rate a weekend purchase was converted at.
    """
    if currency == money.BASE:
        return Decimal(1), on

    rates = load(directory)
    if rates is None:
        raise RateError("no rate cache; run a refresh first")

    # The honest question is "do I have rates for this", not "is it on a
    # list" -- the cache is what can answer, and a typo still gets a clear
    # refusal instead of ten days of fruitless walking back.
    if currency not in columns_of(rates):
        raise RateError(f"not a currency this app converts to: {currency}")

    if isinstance(on, dt.datetime):
        on = on.date()
    # A date past the newest rate is refused only if a rate for it could still
    # arrive -- which is to say, only on a weekday.
    #
    # Refusing is right when the real rate is merely late: converting a
    # purchase dated next Tuesday at last Friday's rate is a guess, and it
    # would be silently replaced once Tuesday publishes. But the same test
    # caught something whose rate is never coming. A purchase made on Sunday
    # is later than Friday's rate, so it was refused, and stayed refused until
    # Monday published -- waiting on a Sunday rate the ECB does not produce.
    # Anyone entering a purchase on the weekend it happened saw no CAD or USD
    # figure for it at all.
    #
    # Asking whether the date is a weekend, rather than whether it is in the
    # future, keeps both answers right and keeps this function free of the
    # wall clock. A conversion that consulted today's date would return
    # different figures depending on when it ran, which is a worse fault than
    # the one being fixed here: it makes every result unreproducible.
    newest_published = max(rates)
    if on > newest_published and on.weekday() < 5:
        raise RateError(f"{on} is later than the newest rate "
                        f"({newest_published}); refresh, or check the "
                        f"transaction date")

    for back in range(MAX_LOOKBACK_DAYS + 1):
        day = on - dt.timedelta(days=back)
        found = rates.get(day)
        if found and currency in found:
            return found[currency], day
    raise RateError(f"no {currency} rate within {MAX_LOOKBACK_DAYS} days "
                    f"before {on}")


def convert(cents, on, currency, directory=None):
    """(converted_cents, rate, rate_date). The one call the ledger needs."""
    value, used = rate(on, currency, directory)
    return money.convert(cents, value), value, used


def convert_all(cents, on, directory=None):
    """{currency: {"cents", "rate", "used", "lag_days", "why"}} for every target.

    One conversion attempt per currency, with the failure handling in one
    place. Both ledger and budgets had their own loop over TARGETS doing this,
    and the two had already drifted: one caught (RateError, MoneyError) and the
    other also caught ValueError, so the same bad date failed differently
    depending on which screen you were looking at.

    A currency that could not be converted comes back with cents None and a
    reason, never a zero. Zero in a money column is indistinguishable from a
    free purchase.
    """
    out = {}
    for currency in money.TARGETS:
        try:
            cents_out, value, used = convert(cents, on, currency, directory)
        except (RateError, money.MoneyError, ValueError) as problem:
            out[currency] = {"cents": None, "rate": None, "used": None,
                             "lag_days": None, "why": str(problem)}
            continue
        as_date = on.date() if isinstance(on, dt.datetime) else on
        out[currency] = {"cents": cents_out, "rate": value, "used": used,
                         "lag_days": (as_date - used).days, "why": ""}
    return out


def newest(directory=None):
    """The most recent date the cache holds a rate for, or None.

    Exists so a caller converting "now" rather than a dated transaction can
    clamp to what has actually been published. See budgets._converted_total.
    """
    rates = load(directory)
    return max(rates) if rates else None


def coverage(directory=None):
    """What the cache holds, for the page footer and for tests."""
    rates = load(directory)
    if rates is None:
        return {"available": False}
    days = sorted(rates)
    return {
        "available": True,
        "days": len(days),
        "first": days[0].isoformat(),
        "last": days[-1].isoformat(),
        "currencies": sorted(money.TARGETS),
    }
