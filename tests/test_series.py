from datetime import date, datetime, timezone

from custom_components.ewz_energy.api import format_portal_time, parse_mp_tree
from custom_components.ewz_energy.coordinator import tariff_from_options
from custom_components.ewz_energy.series import PORTAL_TZ, Series, Tariff, hourly_statistics, hours_in_month, parse_portal_csv

CSV = (
    "\ufeff;\"AZ_ZH_Test_8_CH1 / Wirk Abgabe\";;;\n"
    "\"Uhrzeit\";\"Wert\";\"Einheit\";\"Status\";\n"
    "\"25.10.2026 01:45:00\";\"0.100\";\"kWh\";\"W\"\n"
    "\"25.10.2026 02:00:00\";\"0.200\";\"kWh\";\"W\"\n"
    "\"25.10.2026 02:15:00\";\"0.300\";\"kWh\";\"W\"\n"
    "\"25.10.2026 02:30:00\";\"0.400\";\"kWh\";\"W\"\n"
    "\"25.10.2026 02:45:00\";\"0.500\";\"kWh\";\"W\"\n"
    "\"25.10.2026 03:00:00\";\"0.600\";\"kWh\";\"E\"\n"   # end of last summer quarter, labelled on the summer clock
    "\"25.10.2026 02:15:00\";\"0.700\";\"kWh\";\"W\"\n"   # winter time begins
    "\"25.10.2026 02:30:00\";\"0.800\";\"kWh\";\"W\"\n"
    "\"25.10.2026 02:45:00\";\"0.900\";\"kWh\";\"W\"\n"
    "\"25.10.2026 03:00:00\";\"1.000\";\"kWh\";\"W\"\n"
    "\"25.10.2026 03:15:00\";\"0.000\";\"kWh\";\"F\"\n"
)


def test_csv_name_and_dst():
    name, rows = parse_portal_csv(CSV)
    assert name == "Wirk Abgabe"
    ends = [r[0] for r in rows]
    assert all(b - a == 900 for a, b in zip(ends, ends[1:])), "every step must be exactly 15 minutes"
    assert len(set(ends)) == len(ends)


def test_merge_skips_future_and_reports_change():
    s = Series.empty()
    _, rows = parse_portal_csv(CSV)
    first = s.merge(rows)
    assert first == min(r[0] for r in rows)
    assert all(st in ("W", "E") for _v, st in s.data.values())
    assert s.merge(rows) is None, "same data again changes nothing"
    end, val, st = rows[0]
    assert s.merge([(end, val + 1, st)]) == end, "a corrected value is reported"


def test_hourly_sum_is_cumulative_and_skips_partial_last_hour():
    s = Series.empty()
    base = int(datetime(2026, 11, 1, 10, 15, tzinfo=timezone.utc).timestamp())
    s.merge([(base + 900 * i, 0.25, "W") for i in range(6)])  # 10:15..11:30 ends -> hour 10 complete, hour 11 partial
    rows = hourly_statistics(s)
    assert [r["start"].hour for r in rows] == [10]
    assert rows[0]["sum"] == 1.0
    s.merge([(base + 900 * i, 0.25, "W") for i in range(6, 8)])
    rows = hourly_statistics(s)
    assert [r["start"].hour for r in rows] == [10, 11]
    assert rows[1]["sum"] == 2.0 and rows[1]["state"] == 2.0


def test_hourly_from_end_keeps_running_sum_consistent():
    s = Series.empty()
    base = int(datetime(2026, 11, 1, 0, 15, tzinfo=timezone.utc).timestamp())
    s.merge([(base + 900 * i, 0.1, "W") for i in range(40)])
    full = hourly_statistics(s)
    part = hourly_statistics(s, from_end=base + 900 * 20)
    assert part == full[len(full) - len(part):]


def test_gap_in_old_hour_is_emitted_not_dropped():
    s = Series.empty()
    base = int(datetime(2026, 11, 1, 0, 15, tzinfo=timezone.utc).timestamp())
    vals = [(base + 900 * i, 0.1, "W") for i in range(12) if i != 2]
    s.merge(vals)
    rows = hourly_statistics(s)
    assert len(rows) == 3 and abs(rows[0]["sum"] - 0.3) < 1e-9, rows


def test_portal_time_format_has_local_offset():
    assert format_portal_time(datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc)) == "2026-11-02T01:00:00+01:00"
    assert format_portal_time(datetime(2026, 7, 2, 0, 0, tzinfo=timezone.utc)) == "2026-07-02T02:00:00+02:00"


def test_parse_mp_tree():
    from tests.fake_portal import SIDEBAR

    lines = parse_mp_tree(SIDEBAR)
    assert len(lines) == 1 and lines[0].kind == "consumption" and lines[0].line_id == "42"
    assert parse_mp_tree({"weird": 1}) == []


def test_kind_from_name_when_obis_missing():
    from custom_components.ewz_energy.api import MeasuringLine

    assert MeasuringLine("m", "1", "Wirk Abgabe", None).kind == "unknown"  # ambiguous word
    assert MeasuringLine("m", "1", "Wirk Einspeisung", None).kind == "return"
    assert MeasuringLine("m", "1", "Wirk Abgabe", "OBIS 1-1:1.29.0*255 (kWh)").kind == "consumption"
    assert MeasuringLine("m", "1", "x", "OBIS 1-1:2.29.0*255 (kWh)").kind == "return"
    assert MeasuringLine("m", "1", "Wirk Bezug", None).kind == "consumption"
    assert MeasuringLine("m", "1", "Blindenergie", None).kind == "unknown"


def _start(y, m, d, h, mi=0) -> int:
    """UTC epoch of a Zurich wall-clock time."""
    return int(datetime(y, m, d, h, mi, tzinfo=PORTAL_TZ).timestamp())


def test_tariff_window_edges_and_sunday():
    t = Tariff(0.30, 0.20)  # ewz: high tariff Monday to Saturday 06:00-22:00
    assert t.price_at(_start(2026, 11, 14, 5, 45)) == 0.20  # Saturday before 06:00
    assert t.price_at(_start(2026, 11, 14, 6)) == 0.30
    assert t.price_at(_start(2026, 11, 14, 21, 45)) == 0.30
    assert t.price_at(_start(2026, 11, 14, 22)) == 0.20
    assert t.price_at(_start(2026, 11, 9, 6)) == 0.30  # Monday
    assert t.price_at(_start(2026, 11, 15, 12)) == 0.20  # Sunday
    assert Tariff(0.30).price_at(_start(2026, 11, 15, 12)) == 0.30  # flat price ignores the window


def _utc(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp())


def test_tariff_uses_zurich_time_in_winter_and_summer():
    t = Tariff(0.30, 0.20)
    # Saturday 06:00 local is 05:00 UTC in winter (2026-03-28) and 04:00 UTC in summer (2026-10-24)
    assert t.price_at(_utc(2026, 3, 28, 5)) == 0.30 and t.price_at(_utc(2026, 3, 28, 4)) == 0.20
    assert t.price_at(_utc(2026, 10, 24, 4)) == 0.30 and t.price_at(_utc(2026, 10, 24, 3)) == 0.20
    # No-crash check: the clock changes on a Sunday night (both 02:00 hours on 2026-10-25), all low tariff
    assert {t.price_at(_utc(2026, 10, 25, h)) for h in range(0, 4)} == {0.20}


def test_tariff_from_options():
    assert tariff_from_options({}) == Tariff(0.3093)  # entries from before time of use stay flat
    assert tariff_from_options({"price": 0.25, "time_of_use": False, "price_low": 0.1}) == Tariff(0.25)
    assert tariff_from_options({"price": 0.25, "time_of_use": True, "price_low": 0.1}) == Tariff(0.25, 0.1)
    assert tariff_from_options({"time_of_use": True}) == Tariff(0.3093, 0.1719)


def test_hourly_cost_prices_each_hour_and_stays_cumulative():
    s = Series.empty()
    first_end = _start(2026, 11, 14, 4) + 900  # Saturday 04:00-08:00 local: 2 low hours, then 2 high hours
    s.merge([(first_end + 900 * i, 0.25, "W") for i in range(16)])
    t = Tariff(0.30, 0.20)
    cost = hourly_statistics(s, tariff=t)
    assert [round(r["sum"], 6) for r in cost] == [0.2, 0.4, 0.7, 1.0]
    # an incremental push from 05:xx (low) on continues the same running sum across the 06:00 change
    part = hourly_statistics(s, from_end=first_end + 900 * 5, tariff=t)
    assert part == cost[1:]


def _midnight(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=PORTAL_TZ).timestamp())


def _series_local(day: date, hours: range, kwh: float = 0.25) -> Series:
    """Quarters of 0.25 kWh (1 kWh an hour) for the given local hours of ``day``."""
    s = Series.empty()
    midnight = _midnight(day)
    s.merge([(midnight + h * 3600 + 900 * (q + 1), kwh, "W") for h in hours for q in range(4)])
    return s


def test_high_and_low_kwh_add_up_to_the_consumption():
    s = _series_local(date(2026, 11, 11), range(0, 24))  # a Wednesday: 16 high hours, 8 low hours
    t = Tariff(0.30, 0.20)
    high = hourly_statistics(s, tariff=t, high=True)
    low = hourly_statistics(s, tariff=t, high=False)
    total = hourly_statistics(s)
    assert abs(high[-1]["sum"] - 16) < 1e-9 and abs(low[-1]["sum"] - 8) < 1e-9
    assert all(abs(h["sum"] + lo["sum"] - x["sum"]) < 1e-9 for h, lo, x in zip(high, low, total))
    assert abs(hourly_statistics(s, tariff=t)[-1]["sum"] - (16 * 0.30 + 8 * 0.20)) < 1e-9


def test_monthly_fee_is_spread_over_the_hours_of_the_month():
    assert hours_in_month(_midnight(date(2026, 11, 11))) == 720
    assert hours_in_month(_midnight(date(2026, 10, 11))) == 745  # clocks go back
    assert hours_in_month(_midnight(date(2026, 3, 11))) == 743  # clocks go forward
    # a whole month of data adds exactly one fee
    s = Series.empty()
    first = _midnight(date(2026, 11, 1))
    s.merge([(first + 900 * (i + 1), 0.0, "W") for i in range(720 * 4)])
    s.merge([(_midnight(date(2026, 12, 1)) + 900 * (i + 1), 0.0, "W") for i in range(4)])
    rows = hourly_statistics(s, tariff=Tariff(0.3, monthly_fee=6.90))
    november = [r for r in rows if r["start"].timestamp() < _midnight(date(2026, 12, 1))]
    assert abs(november[-1]["sum"] - 6.90) < 1e-6
    # without a fee the cost is the plain kWh price, as before
    assert hourly_statistics(s, tariff=Tariff(0.3))[-1]["sum"] == 0.0


def test_tariff_from_options_with_monthly_fee():
    assert tariff_from_options({"monthly_fee": 7.46}) == Tariff(0.3093, monthly_fee=7.46)
    assert tariff_from_options({"time_of_use": True, "monthly_fee": 7.46}) == Tariff(0.3093, 0.1719, 7.46)


# ---- price periods ------------------------------------------------------------------------

from custom_components.ewz_energy.coordinator import schedule_from_options  # noqa: E402
from custom_components.ewz_energy.series import TariffSchedule  # noqa: E402


def test_schedule_prices_each_hour_by_its_period():
    s = _series_local(date(2026, 12, 31), range(0, 24))  # Thursday, 16 high + 8 low hours
    s.merge(_series_local(date(2027, 1, 1), range(0, 24)).latest(96))  # Friday (holidays are not modelled)
    sched = TariffSchedule((
        (None, Tariff(0.2838, 0.1719)),
        (_midnight(date(2027, 1, 1)), Tariff(0.2816, 0.1659)),
    ))
    cost = hourly_statistics(s, tariff=sched)
    assert abs(cost[-1]["sum"] - (16 * 0.2838 + 8 * 0.1719 + 16 * 0.2816 + 8 * 0.1659)) < 1e-6
    # the 2026 day is not repriced by the 2027 period
    first_day = [r for r in cost if r["start"].timestamp() < _midnight(date(2027, 1, 1))]
    assert abs(first_day[-1]["sum"] - (16 * 0.2838 + 8 * 0.1719)) < 1e-6
    high = hourly_statistics(s, tariff=sched, high=True)
    assert abs(high[-1]["sum"] - 32) < 1e-9


def test_schedule_monthly_fee_per_period():
    s = Series.empty()
    first = _midnight(date(2026, 12, 1))
    s.merge([(first + 900 * (i + 1), 0.0, "W") for i in range((744 + 744) * 4)])  # December and January
    s.merge([(_midnight(date(2027, 2, 1)) + 900 * (i + 1), 0.0, "W") for i in range(4)])
    sched = schedule_from_options({"periods": [
        {"valid_from": None, "price": 0.3, "monthly_fee": 7.46},
        {"valid_from": "2027-01-01", "price": 0.3, "monthly_fee": 8.22},
    ]})
    rows = hourly_statistics(s, tariff=sched)
    jan_end = [r for r in rows if r["start"].timestamp() < _midnight(date(2027, 2, 1))]
    assert abs(jan_end[-1]["sum"] - (7.46 + 8.22)) < 1e-6


def test_schedule_from_options_layouts():
    single = schedule_from_options({"price": 0.25, "time_of_use": True, "price_low": 0.15})
    assert single.periods == ((None, Tariff(0.25, 0.15)),) and single.time_of_use
    sched = schedule_from_options({"periods": [
        {"valid_from": "2027-01-01", "price": 0.28},
        {"valid_from": None, "price": 0.30},
    ]})
    assert [p[0] for p in sched.periods] == [None, _midnight(date(2027, 1, 1))], "sorted, open start first"
    assert sched.at(_midnight(date(2026, 12, 31))).price == 0.30
    assert sched.at(_midnight(date(2027, 1, 1))).price == 0.28
    assert not sched.time_of_use
    # with only dated periods, earlier hours use the first one
    dated = schedule_from_options({"periods": [{"valid_from": "2026-11-05", "price": 0.2}]})
    assert dated.at(0).price == 0.2
