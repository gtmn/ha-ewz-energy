"""Pure helpers: the stored 15 minute series, CSV import and hourly statistics.

Convention (verified against a portal CSV export and the portal JSON): every
timestamp is the END of its 15 minute interval, in UTC epoch seconds once parsed.
The interval a value belongs to is therefore ``[end - 900, end)``.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from .const import HIGH_TARIFF_DAYS, HIGH_TARIFF_HOURS, HOUR, QUARTER, VALID_STATES

PORTAL_TZ = ZoneInfo("Europe/Zurich")


@dataclass(slots=True)
class Series:
    """Sorted 15 minute values of one line: end-of-interval epoch -> (kWh, state)."""

    data: dict[int, tuple[float, str]]

    @classmethod
    def empty(cls) -> "Series":
        return cls({})

    @classmethod
    def from_json(cls, raw: dict | None) -> "Series":
        if not raw:
            return cls.empty()
        return cls({int(t): (float(v), s) for t, v, s in zip(raw["t"], raw["v"], raw["s"], strict=True)})

    def to_json(self) -> dict:
        ts = sorted(self.data)
        return {"t": ts, "v": [self.data[t][0] for t in ts], "s": "".join(self.data[t][1][:1] or "?" for t in ts)}

    @property
    def last_end(self) -> int | None:
        return max(self.data) if self.data else None

    def merge(self, items: Iterable[tuple[int, float, str]]) -> int | None:
        """Merge values; return the earliest interval END whose value changed (or None)."""
        earliest: int | None = None
        for end, value, state in items:
            if state not in VALID_STATES:
                continue  # F = placeholder for the future
            if self.data.get(end) != (value, state):
                self.data[end] = (value, state)
                if earliest is None or end < earliest:
                    earliest = end
        return earliest

    def latest(self, count: int) -> list[tuple[int, float, str]]:
        """Return the newest ``count`` values, newest last."""
        return [(t, *self.data[t]) for t in sorted(self.data)[-count:]]


@dataclass(frozen=True, slots=True)
class Tariff:
    """Price per kWh: one flat price, or the ewz high/low tariff by local time.

    ewz bills the smart-meter load profile (OBIS 1.29.0, no tariff registers) by the time of
    each interval: high tariff Monday to Saturday 06:00-22:00 Zurich time, low tariff otherwise.
    The window starts and ends on full hours, so pricing a whole hour at once is exact.
    """

    price: float  # the flat price, or the high-tariff price when ``low_price`` is set
    low_price: float | None = None
    monthly_fee: float = 0.0  # CHF per local calendar month, spread evenly over its hours
    # Optional energy credit (e.g. ewz.solarzüri): kWh per year, and what one credited kWh is worth
    # in the high and in the low tariff (the energy price only; grid fees and levies stay due).
    credit_kwh_year: float = 0.0
    credit_price_high: float = 0.0
    credit_price_low: float = 0.0

    @property
    def time_of_use(self) -> bool:
        """Return whether the high/low tariff applies (otherwise one flat price)."""
        return self.low_price is not None

    def is_high(self, start: int) -> bool:
        """Return whether the hour or quarter starting at ``start`` (UTC epoch) is high tariff."""
        local = datetime.fromtimestamp(start, PORTAL_TZ)
        return local.weekday() in HIGH_TARIFF_DAYS and local.hour in HIGH_TARIFF_HOURS

    def price_at(self, start: int) -> float:
        """Return the price (CHF/kWh) of energy used in the hour or quarter starting at ``start``."""
        if self.low_price is None or self.is_high(start):
            return self.price
        return self.low_price

    def fee_at(self, hour: int) -> float:
        """Return the share of the monthly fee for the hour starting at ``hour`` (UTC epoch)."""
        return self.monthly_fee / hours_in_month(hour) if self.monthly_fee else 0.0

    def counts_high(self, start: int) -> bool:
        """Return whether the energy credit counts this hour as high tariff (a flat price: always)."""
        return not self.time_of_use or self.is_high(start)

    def credit_price(self, start: int) -> float:
        """Return what one credited kWh of the hour starting at ``start`` is worth (CHF)."""
        return self.credit_price_high if self.counts_high(start) else self.credit_price_low

    @property
    def has_credit(self) -> bool:
        return self.credit_kwh_year > 0


@dataclass(frozen=True, slots=True)
class TariffSchedule:
    """Tariffs that change over time: each period applies from its local start date on.

    ``periods`` is sorted by start; the first may have start None (everything before the next
    period). Hours before the first dated period use the first period too. Each hour is priced
    by the period valid at its start, so earlier hours keep their prices when a new period is added.
    """

    periods: tuple[tuple[int | None, Tariff], ...]

    def at(self, t: int) -> Tariff:
        """Return the tariff valid at ``t`` (UTC epoch)."""
        chosen = self.periods[0][1]
        for start, tariff in self.periods:
            if start is None or start <= t:
                chosen = tariff
            else:
                break
        return chosen

    @property
    def time_of_use(self) -> bool:
        """Return whether any period uses the high/low tariff."""
        return any(t.time_of_use for _s, t in self.periods)

    def is_high(self, start: int) -> bool:
        return self.at(start).is_high(start)

    def price_at(self, start: int) -> float:
        return self.at(start).price_at(start)

    def fee_at(self, hour: int) -> float:
        return self.at(hour).fee_at(hour)

    def counts_high(self, start: int) -> bool:
        return self.at(start).counts_high(start)

    def credit_price(self, start: int) -> float:
        return self.at(start).credit_price(start)

    @property
    def has_credit(self) -> bool:
        return any(t.has_credit for _s, t in self.periods)


def local_midnight_epoch(day: date) -> int:
    """Return the UTC epoch of 00:00 Zurich time on ``day``."""
    return int(datetime(day.year, day.month, day.day, tzinfo=PORTAL_TZ).timestamp())


def hours_in_month(hour: int) -> int:
    """Return the number of hours in the local (Zurich) calendar month containing ``hour``."""
    local = datetime.fromtimestamp(hour, PORTAL_TZ)
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return round((nxt.timestamp() - first.timestamp()) / HOUR)


def hourly_statistics(
    series: Series,
    from_end: int | None = None,
    tariff: Tariff | TariffSchedule | None = None,
    high: bool | None = None,
) -> list[dict]:
    """Build cumulative hourly statistics rows (``start``, ``state``, ``sum``).

    The running sum always starts at the first stored value, so the result is
    identical whatever ``from_end`` is; ``from_end`` only limits what is returned
    (everything from the hour containing that value on).

    Without ``tariff`` the rows are energy (kWh); with it, each hour is priced by
    :meth:`Tariff.price_at` plus its share of the monthly fee, minus the energy credit,
    and the rows are cost (CHF). With ``tariff`` and ``high`` the rows are the kWh of
    only the high-tariff hours (``high=True``) or only the low-tariff hours (``high=False``).
    """
    if tariff is None:
        return _hourly(series, from_end, lambda _hour, kwh: kwh)
    if high is not None:
        return _hourly(series, from_end, lambda hour, kwh: kwh if tariff.is_high(hour) == high else 0.0)
    shares = credited_shares(series, tariff) if tariff.has_credit else {}
    return _hourly(
        series,
        from_end,
        lambda hour, kwh: kwh * tariff.price_at(hour)
        - kwh * shares.get(hour, 0.0) * tariff.credit_price(hour)
        + tariff.fee_at(hour),
    )


def credited_shares(series: Series, tariff: Tariff | TariffSchedule) -> dict[int, float]:
    """Return the fraction of each hour's kWh (by hour start) that the energy credit covers.

    Like the bill: per local calendar quarter the credit is ``kWh per year x days with data /
    days in the year`` (the running quarter gets the credit of its days so far). It is used
    against the quarter's high-tariff kWh first, then low-tariff kWh, never more than was used,
    and spread evenly over those kWh, so a finished quarter matches the bill while daily costs
    stay smooth. When a price period starts inside a quarter (e.g. the credit begins on
    1 November), each part of the quarter is credited on its own. Quarters, periods and the
    tariff window all change on full hours, so one share per hour is exact.
    """

    def group(hour: int) -> tuple[int, int, int]:
        local = datetime.fromtimestamp(hour, PORTAL_TZ)
        period = id(tariff.at(hour)) if isinstance(tariff, TariffSchedule) else 0
        return (local.year, (local.month - 1) // 3, period)

    hours = _hour_sums(series)
    quarters: dict[tuple[int, int, int], dict[str, Any]] = {}
    for hour, (kwh, _count) in hours.items():
        q = quarters.setdefault(group(hour), {"days": {}, "high": 0.0, "low": 0.0})
        q["days"].setdefault(datetime.fromtimestamp(hour, PORTAL_TZ).date(), hour)
        q["high" if tariff.counts_high(hour) else "low"] += kwh
    shares: dict[tuple[int, int, int], tuple[float, float]] = {}
    for key, q in quarters.items():
        credit = 0.0
        for day, any_hour in q["days"].items():
            year_days = 366 if (day.year % 4 == 0 and (day.year % 100 != 0 or day.year % 400 == 0)) else 365
            per = tariff.at(any_hour) if isinstance(tariff, TariffSchedule) else tariff
            credit += per.credit_kwh_year / year_days
        free_high = min(credit, q["high"])
        free_low = min(credit - free_high, q["low"])
        shares[key] = (free_high / q["high"] if q["high"] else 0.0, free_low / q["low"] if q["low"] else 0.0)
    return {
        hour: shares[group(hour)][0 if tariff.counts_high(hour) else 1]
        for hour in hours
    }


def hourly_credit_statistics(series: Series, tariff: Tariff | TariffSchedule, from_end: int | None = None) -> list[dict]:
    """Cumulative hourly CHF credited (positive), e.g. the ewz.solarzüri credit."""
    shares = credited_shares(series, tariff)
    return _hourly(series, from_end, lambda hour, kwh: kwh * shares.get(hour, 0.0) * tariff.credit_price(hour))


def hourly_credited_energy_statistics(series: Series, tariff: Tariff | TariffSchedule, from_end: int | None = None) -> list[dict]:
    """Cumulative hourly kWh covered by the energy credit.

    With :func:`hourly_net_statistics` it splits the consumption in two: the Energy dashboard can
    show the credited kWh as a solar source and the rest as the grid. The credit is an entry on the
    bill, not measured production, so these kWh follow the bill's rules (high tariff first, per quarter).
    """
    shares = credited_shares(series, tariff)
    return _hourly(series, from_end, lambda hour, kwh: kwh * shares.get(hour, 0.0))


def hourly_net_statistics(series: Series, tariff: Tariff | TariffSchedule, from_end: int | None = None) -> list[dict]:
    """Cumulative hourly kWh not covered by the energy credit (consumption minus credited kWh)."""
    shares = credited_shares(series, tariff)
    return _hourly(series, from_end, lambda hour, kwh: kwh * (1.0 - shares.get(hour, 0.0)))


def credit_quarter_from_end(from_end: int) -> int:
    """Move ``from_end`` back to the first value of its local calendar quarter.

    The running quarter's credit grows with every day of data, so new values change the credited
    share of the whole quarter; statistics that depend on it are rewritten from the quarter's start.
    """
    local = datetime.fromtimestamp(from_end - QUARTER, PORTAL_TZ)
    first = local.replace(month=(local.month - 1) // 3 * 3 + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(first.timestamp()) + QUARTER


def _hour_sums(series: Series) -> dict[int, tuple[float, int]]:
    """Return kWh and number of values per hour start (UTC epoch)."""
    hours: dict[int, tuple[float, int]] = {}
    for end, (value, _state) in series.data.items():
        start = end - QUARTER
        hour = start - start % HOUR
        kwh, count = hours.get(hour, (0.0, 0))
        hours[hour] = (kwh + value, count + 1)
    return hours


def _hourly(series: Series, from_end: int | None, value_of: Callable[[int, float], float]) -> list[dict]:
    """Shared cumulative hourly rows; ``value_of(hour start, kWh of that hour)`` maps each hour."""
    if not series.data:
        return []
    hours = _hour_sums(series)
    ordered = sorted(hours)
    last_hour = ordered[-1]
    rows: list[dict] = []
    total = 0.0
    first_wanted = None if from_end is None else (from_end - QUARTER) - (from_end - QUARTER) % HOUR
    for hour in ordered:
        amount, count = hours[hour]
        # An hour that is still filling up is not emitted yet; permanent gaps in older hours are.
        if count < 4 and hour == last_hour:
            continue
        total += value_of(hour, amount)
        if first_wanted is None or hour >= first_wanted:
            rows.append(
                {
                    "start": datetime.fromtimestamp(hour, tz=timezone.utc),
                    "state": round(total, 6),
                    "sum": round(total, 6),
                }
            )
    return rows


def _local_to_utc_epoch(naive: datetime, previous: int | None) -> int:
    """Convert a naive Zurich wall-clock label to a UTC epoch.

    Rows are 15 minutes apart, so the right answer is normally ``previous + 900``.
    That matters on the day clocks go back: the portal labels the end of the last
    summer-time quarter ``03:00`` (the summer clock keeps counting) and then repeats
    ``02:15``..``03:00`` on winter time. Taking the label literally would run backwards.
    So: accept either offset (+2h / +1h) if it equals ``previous + 900``; otherwise
    fall back to the normal local-time conversion (second occurrence if the first
    would not move forward).
    """
    as_utc = int(naive.replace(tzinfo=timezone.utc).timestamp())
    if previous is not None:
        for offset in (7200, 3600):
            if as_utc - offset == previous + QUARTER:
                return as_utc - offset
    first = int(naive.replace(tzinfo=PORTAL_TZ, fold=0).timestamp())
    if previous is None or first > previous:
        return first
    return int(naive.replace(tzinfo=PORTAL_TZ, fold=1).timestamp())


def parse_portal_csv(text: str) -> tuple[str | None, list[tuple[int, float, str]]]:
    """Parse a CSV exported from the portal.

    Returns ``(series_name, rows)``. ``series_name`` is the text after `` / `` in the
    header line (e.g. ``Wirk Abgabe``). Rows in state F (future placeholders) are kept
    here and dropped by :meth:`Series.merge`.
    """
    name: str | None = None
    rows: list[tuple[int, float, str]] = []
    previous: int | None = None
    for rec in csv.reader(StringIO(text.lstrip("\ufeff")), delimiter=";"):
        if not rec:
            continue
        first = rec[0].strip()
        if not first:
            if len(rec) > 1 and " / " in rec[1]:
                name = rec[1].rsplit(" / ", 1)[1].strip()
            continue
        if first == "Uhrzeit" or len(rec) < 4:
            continue
        try:
            local = datetime.strptime(first, "%d.%m.%Y %H:%M:%S")
            value = float(rec[1].replace(",", "."))
        except ValueError:
            continue
        end = _local_to_utc_epoch(local, previous)
        previous = end
        rows.append((end, value, rec[3].strip()))
    return name, rows


def day_bounds(now: datetime, days_back: int) -> tuple[datetime, datetime]:
    """Return (start, end) datetimes for a refresh: ``days_back`` days ago 00:00 to tomorrow 00:00 (Zurich)."""
    local = now.astimezone(PORTAL_TZ)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=days_back), midnight + timedelta(days=1)
