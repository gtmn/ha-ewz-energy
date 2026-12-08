from datetime import date, datetime, timezone

from custom_components.ewz_energy.api import format_portal_time, parse_mp_tree
from custom_components.ewz_energy.coordinator import start_date_from_options, tariff_from_options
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


# ---- history and import -------------------------------------------------------------------


def test_start_date_from_options():
    assert start_date_from_options({}) is None
    assert start_date_from_options({"start_date": "2026-11-04"}) == date(2026, 11, 4)


def test_prune_before():
    s = _series_local(date(2026, 11, 3), range(0, 24))
    s.merge(_series_local(date(2026, 11, 4), range(0, 24)).latest(96))
    assert s.prune_before(_midnight(date(2026, 11, 4)) + 900)
    assert min(s.data) == _midnight(date(2026, 11, 4)) + 900 and len(s.data) == 96
    assert not s.prune_before(_midnight(date(2026, 11, 4)) + 900)


def test_meter_export_format_is_read_too():
    text = (
        "\ufeffDate Time|Energy Value|Energy Unit|Power Value|Power Unit\n"
        "25.10.2026 02:45|0.5|kWh|2.0|kW\n"
        "25.10.2026 03:00|0.6|kWh|2.4|kW\n"   # last summer-time quarter
        "25.10.2026 02:15|0.7|kWh|2.8|kW\n"   # winter time begins
        "25.10.2026 02:30|0.8|kWh|3.2|kW\n"
    )
    name, rows = parse_portal_csv(text)
    assert name is None and [r[1] for r in rows] == [0.5, 0.6, 0.7, 0.8]
    ends = [r[0] for r in rows]
    assert all(b - a == 900 for a, b in zip(ends, ends[1:])) and all(r[2] == "W" for r in rows)


# ---- energy credit (e.g. ewz.solarzüri) ---------------------------------------------------

from custom_components.ewz_energy.const import QUARTER  # noqa: E402
from custom_components.ewz_energy.series import (  # noqa: E402
    credit_quarter_from_end,
    credited_shares,
    hourly_credit_statistics,
    hourly_credited_energy_statistics,
    hourly_net_statistics,
)

SOLAR = Tariff(0.30, 0.20, credit_kwh_year=365, credit_price_high=0.10, credit_price_low=0.05)


def test_credit_uses_high_tariff_first_then_low():
    # 365 kWh a year = 1 kWh a day; one Wednesday with 16 high + 8 low kWh: 1 high kWh is free
    s = _series_local(date(2026, 11, 11), range(0, 24))
    assert abs(hourly_credit_statistics(s, SOLAR)[-1]["sum"] - 1 * 0.10) < 1e-9
    assert abs(hourly_statistics(s, tariff=SOLAR)[-1]["sum"] - (16 * 0.30 + 8 * 0.20 - 0.10)) < 1e-9
    # a Sunday has no high-tariff kWh: the credit goes to low-tariff kWh
    sunday = _series_local(date(2026, 11, 15), range(0, 24))
    assert abs(hourly_credit_statistics(sunday, SOLAR)[-1]["sum"] - 1 * 0.05) < 1e-9


def test_credit_spills_to_low_tariff_when_high_kwh_run_out():
    s = _series_local(date(2026, 11, 11), range(10, 11))  # 1 high kWh only
    s.merge(_series_local(date(2026, 11, 11), range(23, 24)).latest(4))  # 1 low kWh
    big = Tariff(0.3, 0.2, credit_kwh_year=365 * 1.5, credit_price_high=0.1, credit_price_low=0.05)
    assert set(credited_shares(s, big).values()) == {1.0, 0.5}, "all high kWh free, half of the low kWh"
    assert abs(hourly_credit_statistics(s, big)[-1]["sum"] - (1 * 0.1 + 0.5 * 0.05)) < 1e-9


def test_credit_with_a_flat_price_uses_the_high_value():
    s = _series_local(date(2026, 11, 15), range(0, 24))  # Sunday: all low tariff hours, but the price is flat
    flat = Tariff(0.30, credit_kwh_year=365, credit_price_high=0.10, credit_price_low=0.05)
    assert abs(hourly_credit_statistics(s, flat)[-1]["sum"] - 1 * 0.10) < 1e-9


def test_credit_is_per_quarter_and_never_more_than_used():
    s = _series_local(date(2026, 12, 31), range(0, 24), kwh=0.0)  # nothing used in Q4
    s.merge(_series_local(date(2027, 1, 1), range(0, 24)).latest(96))  # Q1: 16 high + 8 low kWh (a Friday)
    t = Tariff(0.3, 0.2, credit_kwh_year=3650, credit_price_high=0.1, credit_price_low=0.05)
    # Q4's unused credit does not move to Q1; Q1's day of credit (10 kWh) covers 10 of 16 high kWh
    assert abs(hourly_credit_statistics(s, t)[-1]["sum"] - 10 * 0.1) < 1e-9


def test_credit_only_in_periods_that_have_it():
    s = _series_local(date(2026, 12, 31), range(0, 24))
    s.merge(_series_local(date(2027, 1, 1), range(0, 24)).latest(96))
    sched = TariffSchedule(((None, Tariff(0.3, 0.2)), (_midnight(date(2027, 1, 1)), SOLAR)))
    assert sched.has_credit
    assert abs(hourly_credit_statistics(s, sched)[-1]["sum"] - 1 * 0.10) < 1e-9, "only the 2027 day earns credit"


def test_credit_starting_mid_quarter_is_not_spread_over_the_part_before():
    # Q4: 31 Oct without credit, 1 Nov with credit (1 kWh a day); both days have high-tariff use
    s = _series_local(date(2025, 10, 31), range(0, 24))
    s.merge(_series_local(date(2025, 11, 1), range(0, 24)).latest(96))
    sched = TariffSchedule(((None, Tariff(0.3, 0.2)), (_midnight(date(2025, 11, 1)), SOLAR)))
    assert abs(hourly_credit_statistics(s, sched)[-1]["sum"] - 1 * 0.10) < 1e-9, "the whole day of credit is used"


def test_credit_fields_from_options():
    t = tariff_from_options({"price": 0.28, "credit_kwh_year": 800, "credit_price_high": 0.1005})
    assert (t.credit_kwh_year, t.credit_price_high, t.credit_price_low) == (800, 0.1005, 0.0)
    assert not schedule_from_options({"price": 0.28}).has_credit


def test_consumption_split_into_credited_and_net_kwh():
    s = _series_local(date(2026, 11, 11), range(0, 24))  # 16 high + 8 low kWh, 1 kWh a day of credit
    total = hourly_statistics(s)
    credited = hourly_credited_energy_statistics(s, SOLAR)
    net = hourly_net_statistics(s, SOLAR)
    assert abs(credited[-1]["sum"] - 1.0) < 1e-9 and abs(net[-1]["sum"] - 23.0) < 1e-9
    for t, c, n in zip(total, credited, net):
        assert abs(t["sum"] - (c["sum"] + n["sum"])) < 1e-9, "every hour adds up to the consumption"
    assert credited[1]["sum"] - credited[0]["sum"] == 0.0, "low kWh are not credited while high kWh cover the credit"


def test_credit_quarter_from_end_goes_back_to_the_quarter_start():
    q4 = _midnight(date(2026, 10, 1))
    assert credit_quarter_from_end(_midnight(date(2026, 11, 11)) + 10 * 3600) == q4 + QUARTER
    assert credit_quarter_from_end(q4 + QUARTER) == q4 + QUARTER
    # the value ending at midnight on 1 Jan belongs to the old quarter
    assert credit_quarter_from_end(_midnight(date(2027, 1, 1))) == q4 + QUARTER


def test_statistics_rows_builds_all_at_once_like_one_by_one():
    # Several months over a price-period change with the credit starting mid-quarter, built in
    # one pass (what the coordinator publishes) and one statistic at a time.
    from custom_components.ewz_energy.series import STATISTICS, statistics_rows

    import random

    rnd = random.Random(7)
    start, end = _midnight(date(2026, 8, 30)), _midnight(date(2026, 12, 3)) + 5 * 3600 + 1800
    s = Series({t: (round(rnd.random() * 0.3, 3), "W") for t in range(start + QUARTER, end + 1, QUARTER)})
    sched = TariffSchedule(
        (
            (None, Tariff(0.30, 0.20, monthly_fee=7.46)),
            (_midnight(date(2026, 11, 1)), Tariff(0.29, 0.18, 7.46, 800, 0.10, 0.05)),
        )
    )
    from_end = end - 3 * 86400
    credit_from = credit_quarter_from_end(from_end)
    wanted = {k: credit_from if k in ("cost", "credit", "credited", "net") else from_end for k in STATISTICS}
    rows = statistics_rows(s, sched, wanted)
    assert rows["energy"] == hourly_statistics(s, from_end)
    assert rows["cost"] == hourly_statistics(s, credit_from, sched)
    assert rows["credit"] == hourly_credit_statistics(s, sched, credit_from)
    assert rows["credited"] == hourly_credited_energy_statistics(s, sched, credit_from)
    assert rows["net"] == hourly_net_statistics(s, sched, credit_from)
    assert rows["day"] == hourly_statistics(s, from_end, sched, True)
    assert rows["night"] == hourly_statistics(s, from_end, sched, False)
    assert len(rows["energy"]) == 3 * 24, "from the hour of from_end on, without the unfinished last hour"
    assert rows["credit"][0]["start"] == datetime.fromtimestamp(credit_from - QUARTER, tz=timezone.utc)
    for e, d, n in zip(rows["energy"], rows["day"], rows["night"]):
        assert abs(e["sum"] - (d["sum"] + n["sum"])) < 1e-6
    assert statistics_rows(Series.empty(), sched, wanted) == {k: [] for k in STATISTICS}
