"""End-to-end tests: real Home Assistant core + fake ewz portal (made-up data)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import recorder as recorder_helper
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.ewz_energy.const import DOMAIN
from custom_components.ewz_energy.series import hours_in_month

from .fake_portal import FakePortal, _pad

@pytest.fixture
async def portal(socket_enabled, aiohttp_server):
    p = FakePortal()
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    # data up to midnight today (local), like the real portal (one day behind)
    midnight = dt_util.now(ZoneInfo("Europe/Zurich")).replace(hour=0, minute=0, second=0, microsecond=0)
    first = midnight - timedelta(days=5) + timedelta(minutes=15)
    p.fill(first.astimezone(timezone.utc), 5 * 96, value=0.1)
    server = await aiohttp_server(p.app())
    p.url = f"http://{server.host}:{server.port}"
    return p


@pytest.fixture
def patch_base(portal):
    with patch("custom_components.ewz_energy.BASE_URL", portal.url), patch(
        "custom_components.ewz_energy.config_flow.BASE_URL", portal.url
    ):
        yield


async def _setup(hass, portal) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={"email": portal.email, "password": portal.password}, unique_id="a@b.ch")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_sensors_and_statistics(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    assert entry.state is ConfigEntryState.LOADED
    assert portal.logins == 1

    st = hass.states.get("sensor.ewz_wirk_abgabe_last_15_minutes")
    assert st is not None and float(st.state) == 0.1
    attrs = st.attributes
    assert attrs["last_four_kwh"] == [0.1, 0.1, 0.1, 0.1]
    assert len(attrs["last_four_quarters"]) == 4
    assert float(hass.states.get("sensor.ewz_wirk_abgabe_last_hour").state) == 0.4
    total = float(hass.states.get("sensor.ewz_wirk_abgabe_total").state)
    assert total > 0

    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, dt_util.utcnow() - timedelta(days=30), None, {"ewz_energy:consumption"}, "hour", None, {"sum", "state"}
        )
    )
    rows = stats["ewz_energy:consumption"]
    assert rows, "hourly statistics were imported"
    sums = [r["sum"] for r in rows]
    assert sums == sorted(sums), "cumulative sum never decreases"
    assert abs(sums[-1] - total) < 0.5, "statistics sum matches the stored total (last partial hour excepted)"


async def test_bad_password_gives_auth_error_state(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    portal.password = "other"
    entry = MockConfigEntry(domain=DOMAIN, data={"email": portal.email, "password": "wrong"}, unique_id="a@b.ch")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_refresh_rereads_overlap_and_picks_up_corrections(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    coordinator = entry.runtime_data
    first_calls = len(portal.data_calls)
    # the portal corrects yesterday's last value and publishes one new day
    last_end = max(portal.values)
    portal.values[last_end] = (0.9, "W")
    newest = last_end + timedelta(minutes=15)
    portal.fill(newest, 96, value=0.2)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(portal.data_calls) > first_calls
    state = next(iter(coordinator.lines.values()))
    assert state.series.data[int(last_end.timestamp())] == (0.9, "W")
    assert state.series.last_end == int(max(portal.values).timestamp())


async def test_expired_session_logs_in_again(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    portal.expire_next = True
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert portal.logins == 2


async def test_future_placeholders_are_ignored(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    portal.fill(max(portal.values) + timedelta(minutes=15), 96, value=0.0, state="F")
    entry = await _setup(hass, portal)
    state = next(iter(entry.runtime_data.lines.values()))
    assert all(s in ("W", "E") for _v, s in state.series.data.values())
    assert state.series.last_end == int(max(t for t, (_v, s) in portal.values.items() if s == "W").timestamp())


async def test_import_csv_service(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base, tmp_path):
    entry = await _setup(hass, portal)
    csv_text = (
        "\ufeff;\"AZ_ZH_Test_8_CH1 / Wirk Abgabe\";;;\n\"Uhrzeit\";\"Wert\";\"Einheit\";\"Status\";\n"
        "\"01.01.2026 00:15:00\";\"0.500\";\"kWh\";\"W\"\n\"01.01.2026 00:30:00\";\"0.500\";\"kWh\";\"W\"\n"
        "\"01.01.2026 00:45:00\";\"0.500\";\"kWh\";\"W\"\n\"01.01.2026 01:00:00\";\"0.500\";\"kWh\";\"W\"\n"
        "\"01.01.2026 01:15:00\";\"0.000\";\"kWh\";\"F\"\n"
    )
    f = tmp_path / "x.csv"
    f.write_text(csv_text, encoding="utf-8")
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    res = await hass.services.async_call(
        DOMAIN, "import_csv", {"path": str(f)}, blocking=True, return_response=True
    )
    assert res["rows_in_file"] == 5 and res["values_added_or_changed"] == 4
    # importing the same file again changes nothing
    res = await hass.services.async_call(DOMAIN, "import_csv", {"path": str(f)}, blocking=True, return_response=True)
    assert res["values_added_or_changed"] == 0
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, datetime(2025, 12, 31, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc), {"ewz_energy:consumption"}, "hour", None, {"sum"}
        )
    )
    assert [round(r["sum"], 3) for r in stats["ewz_energy:consumption"]] == [2.0]


async def test_import_csv_outside_allowed_dir_is_refused(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base, tmp_path):
    from homeassistant.exceptions import ServiceValidationError

    await _setup(hass, portal)
    f = tmp_path / "x.csv"
    f.write_text("x")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "import_csv", {"path": str(f)}, blocking=True)


async def test_config_flow_ok_and_errors(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    bad = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "a@b.ch", "password": "nope"})
    assert bad["errors"] == {"base": "invalid_auth"}
    ok = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "a@b.ch", "password": "pw"})
    assert ok["type"] == "create_entry" and ok["title"] == "a@b.ch"
    await hass.async_block_till_done()
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    dup = await hass.config_entries.flow.async_configure(again["flow_id"], {"email": "A@b.ch", "password": "pw"})
    assert dup["type"] == "abort" and dup["reason"] == "already_configured"


async def test_options_interval(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert res["type"] == "menu" and "remove_period" not in res["menu_options"]
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"next_step_id": "general"})
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"refresh_hour": 3})
    await hass.async_block_till_done()
    assert entry.options["refresh_hour"] == 3
    assert entry.runtime_data.refresh_hour == 3 and entry.runtime_data.update_interval is None


async def _last_sums(hass) -> tuple[float, float]:
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, dt_util.utcnow() - timedelta(days=30), None,
            {"ewz_energy:consumption", "ewz_energy:consumption_cost"}, "hour", None, {"sum"},
        )
    )
    return stats["ewz_energy:consumption"][-1]["sum"], stats["ewz_energy:consumption_cost"][-1]["sum"]


async def test_cost_statistic(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    await _setup(hass, portal)
    e, c = await _last_sums(hass)
    assert e > 0 and abs(c - e * 0.3093) < 1e-6


async def _options(hass, entry, step: str, data: dict) -> dict:
    """Run one options menu step; ``period`` picks the period for edit_period / remove_period."""
    data = dict(data)
    res = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"next_step_id": step})
    if step in ("edit_period", "remove_period"):
        res = await hass.config_entries.options.async_configure(res["flow_id"], {"period": data.pop("period")})
    if res["type"] != "create_entry":
        res = await hass.config_entries.options.async_configure(res["flow_id"], data)
    await hass.async_block_till_done()
    return res


async def _set_options(hass, entry, prices: dict) -> dict:
    """Change the prices of the first (here: only) price period."""
    res = await _options(hass, entry, "edit_period", {"period": "0", **prices})
    assert res["type"] == "create_entry"
    return res


async def test_time_of_use_reprices_cost_and_back(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    await _set_options(hass, entry, {"price": 0.3, "time_of_use": True, "price_low": 0.2})
    assert entry.options == {"periods": [{"valid_from": None, "price": 0.3, "time_of_use": True, "price_low": 0.2, "monthly_fee": 0.0}]}
    energy, cost = await _last_sums(hass)
    # Independent of the code under test: price every stored quarter by its local start time.
    zurich = ZoneInfo("Europe/Zurich")
    expected = 0.0
    for end, (kwh, _state) in portal.values.items():
        local = (end - timedelta(minutes=15)).astimezone(zurich)
        expected += kwh * (0.3 if local.weekday() < 6 and 6 <= local.hour < 22 else 0.2)
    assert abs(energy - sum(v for v, _s in portal.values.values())) < 1e-6
    assert abs(cost - expected) < 1e-6

    # Switching back re-prices everything flat and keeps the low price for next time.
    await _set_options(hass, entry, {"price": 0.25, "time_of_use": False, "price_low": 0.2})
    period = entry.options["periods"][0]
    assert period["price_low"] == 0.2 and period["time_of_use"] is False
    energy, cost = await _last_sums(hass)
    assert abs(cost - energy * 0.25) < 1e-6


async def _stats(hass, ids):
    await async_wait_recording_done(hass)
    return await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, dt_util.utcnow() - timedelta(days=60), None, set(ids), "hour", None, {"sum"}
        )
    )


async def test_high_low_kwh_statistics_and_monthly_fee(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    await _set_options(hass, entry, {"price": 0.3, "time_of_use": True, "price_low": 0.2, "monthly_fee": 7.2})
    ids = ["ewz_energy:consumption", "ewz_energy:consumption_cost", "ewz_energy:consumption_day", "ewz_energy:consumption_night"]
    stats = await _stats(hass, ids)
    total, cost, high, low = (stats[i][-1]["sum"] for i in ids)
    assert high > 0 and low > 0 and abs(high + low - total) < 1e-6
    # the fee: each hour with data gets 7.20 divided by the hours of its local month
    fee = sum(7.2 / hours_in_month(int(r["start"])) for r in stats["ewz_energy:consumption"])
    assert fee > 0 and abs(cost - (high * 0.3 + low * 0.2 + fee)) < 1e-6

    # back to one flat price: the high/low statistics are cleared, the cost is repriced
    await _set_options(hass, entry, {"price": 0.25, "time_of_use": False, "price_low": 0.2, "monthly_fee": 0})
    stats = await _stats(hass, ids)
    assert "ewz_energy:consumption_day" not in stats and "ewz_energy:consumption_night" not in stats
    assert abs(stats["ewz_energy:consumption_cost"][-1]["sum"] - stats["ewz_energy:consumption"][-1]["sum"] * 0.25) < 1e-6


async def test_start_date_limits_fetch_and_statistics(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    zurich = ZoneInfo("Europe/Zurich")
    start = (dt_util.now(zurich) - timedelta(days=2)).date()
    first_kept = datetime(start.year, start.month, start.day, tzinfo=zurich)
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": portal.email, "password": portal.password}, unique_id="a@b.ch",
        options={"start_date": start.isoformat()},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = next(iter(entry.runtime_data.lines.values()))
    assert min(state.series.data) == int(first_kept.timestamp()) + 900
    stats = await _stats(hass, ["ewz_energy:consumption"])
    rows = stats["ewz_energy:consumption"]
    assert rows[0]["start"] >= first_kept.timestamp()

    # moving the start date later prunes the stored series and clears the older statistics
    later = start + timedelta(days=1)
    hass.config_entries.async_update_entry(entry, options={"start_date": later.isoformat()})
    await hass.async_block_till_done()
    later_kept = datetime(later.year, later.month, later.day, tzinfo=zurich)
    state = next(iter(entry.runtime_data.lines.values()))
    assert min(state.series.data) == int(later_kept.timestamp()) + 900
    stats = await _stats(hass, ["ewz_energy:consumption"])
    assert stats["ewz_energy:consumption"][0]["start"] >= later_kept.timestamp()


async def test_price_periods_through_the_options_menu(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": portal.email, "password": portal.password}, unique_id="a@b.ch",
        options={"price": 0.3, "refresh_hour": 1},  # saved before price periods: one tariff in the options
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    stats = await _stats(hass, ["ewz_energy:consumption", "ewz_energy:consumption_cost"])
    kwh = stats["ewz_energy:consumption"][-1]["sum"]
    assert abs(stats["ewz_energy:consumption_cost"][-1]["sum"] - kwh * 0.3) < 1e-6

    # a period from two days ago on: only the hours from then are repriced
    zurich = ZoneInfo("Europe/Zurich")
    frm = (dt_util.now(zurich) - timedelta(days=2)).date()
    res = await _options(hass, entry, "add_period", {"valid_from": frm.isoformat(), "price": 0.5})
    assert res["type"] == "create_entry"
    assert [p["valid_from"] for p in entry.options["periods"]] == [None, frm.isoformat()]
    assert "price" not in entry.options, "the tariff keys moved into the periods"
    cut = datetime(frm.year, frm.month, frm.day, tzinfo=zurich).timestamp()
    series = next(iter(entry.runtime_data.lines.values())).series
    before = sum(v for t, (v, _s) in series.data.items() if t - 900 < cut)
    after = kwh - before
    stats = await _stats(hass, ["ewz_energy:consumption_cost"])
    assert abs(stats["ewz_energy:consumption_cost"][-1]["sum"] - (before * 0.3 + after * 0.5)) < 1e-4

    # change the first period, then remove the second
    await _options(hass, entry, "edit_period", {"period": "0", "price": 0.2})
    assert entry.options["periods"][0]["price"] == 0.2 and entry.options["periods"][0]["valid_from"] is None
    await _options(hass, entry, "remove_period", {"period": "1"})
    assert [p["valid_from"] for p in entry.options["periods"]] == [None]
    stats = await _stats(hass, ["ewz_energy:consumption_cost"])
    assert abs(stats["ewz_energy:consumption_cost"][-1]["sum"] - kwh * 0.2) < 1e-4
    assert entry.options["refresh_hour"] == 1, "general options survive"



async def test_import_csv_content_in_meter_export_format(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    await _setup(hass, portal)
    text = "Date Time|Energy Value|Energy Unit|Power Value|Power Unit\n" + "".join(
        f"01.01.2026 {h:02d}:{m:02d}|0.250|kWh|1.0|kW\n" for h, m in ((0, 15), (0, 30), (0, 45), (1, 0))
    )
    res = await hass.services.async_call(DOMAIN, "import_csv", {"content": text}, blocking=True, return_response=True)
    assert res["rows_in_file"] == 4 and res["values_added_or_changed"] == 4
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(
            hass, datetime(2025, 12, 31, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc), {"ewz_energy:consumption"}, "hour", None, {"sum"}
        )
    )
    assert [round(r["sum"], 3) for r in stats["ewz_energy:consumption"]] == [1.0]


async def test_moving_the_start_date_earlier_fetches_older_days(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    zurich = ZoneInfo("Europe/Zurich")
    start = (dt_util.now(zurich) - timedelta(days=2)).date()
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": portal.email, "password": portal.password}, unique_id="a@b.ch",
        options={"start_date": start.isoformat()},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(next(iter(entry.runtime_data.lines.values())).series.data) == 2 * 96
    # earlier than any data (the fake portal has 5 days): every older day is fetched once
    earlier = start - timedelta(days=30)
    hass.config_entries.async_update_entry(entry, options={"start_date": earlier.isoformat()})
    await hass.async_block_till_done()
    state = next(iter(entry.runtime_data.lines.values()))
    assert len(state.series.data) == 5 * 96, "all older days fetched"
    stats = await _stats(hass, ["ewz_energy:consumption"])
    assert abs(stats["ewz_energy:consumption"][-1]["sum"] - 5 * 96 * 0.1) < 1e-6, "statistics rebuilt with them"
    # a later refresh does not ask for the (empty) older range again
    calls = len(portal.data_calls)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    oldest = dt_util.now(zurich) - timedelta(days=5)
    assert all(datetime.fromisoformat(_pad(a)) >= oldest for a, _b in portal.data_calls[calls:])


async def test_energy_credit_statistics_and_options_error(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    entry = await _setup(hass, portal)
    bad = await _options(hass, entry, "edit_period", {"period": "0", "price": 0.3, "credit_kwh_year": 800})
    assert bad["type"] == "form" and bad["errors"] == {"base": "credit_price_missing"}
    await _set_options(hass, entry, {"price": 0.3, "credit_kwh_year": 3650, "credit_price_high": 0.1})
    ids = ["ewz_energy:consumption", "ewz_energy:consumption_cost", "ewz_energy:consumption_credit",
           "ewz_energy:consumption_credited", "ewz_energy:consumption_net"]
    stats = await _stats(hass, ids)
    kwh, cost, credit, credited, net = (stats[i][-1]["sum"] for i in ids)
    assert credit > 0 and abs(cost - (kwh * 0.3 - credit)) < 1e-6
    # 10 kWh a day of credit is more than the 9.6 kWh a day used: everything is credited
    assert abs(credit - kwh * 0.1) < 1e-6
    assert abs(credited - kwh) < 1e-6 and abs(net) < 1e-6

    # without the credit its three statistics are cleared again
    await _set_options(hass, entry, {"price": 0.3, "credit_kwh_year": 0})
    stats = await _stats(hass, ids)
    assert not any(f"ewz_energy:consumption_{s}" in stats for s in ("credit", "credited", "net"))


async def test_pre_release_options_are_migrated(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, portal, patch_base):
    """Local only: an entry saved by the pre-release build (night price, window, day/night credit values)."""
    window = {"day_weekdays": ["mon", "tue", "wed", "thu", "fri", "sat"], "day_start": 6, "day_end": 22}
    entry = MockConfigEntry(
        domain=DOMAIN, data={"email": portal.email, "password": portal.password}, unique_id="a@b.ch",
        options={"refresh_hour": 1, "start_date": "2024-01-01", "periods": [
            {"valid_from": None, "price": 0.3, "price_night": 0.2, **window, "monthly_fee": 0.0},
            {"valid_from": "2026-01-01", "price": 0.28, "price_night": 0.17, **window, "monthly_fee": 7.46,
             "credit_kwh_year": 800, "credit_price_day": 0.1005, "credit_price_night": 0.053},
        ]},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.options["periods"][1] == {
        "valid_from": "2026-01-01", "price": 0.28, "time_of_use": True, "price_low": 0.17, "monthly_fee": 7.46,
        "credit_kwh_year": 800, "credit_price_high": 0.1005, "credit_price_low": 0.053,
    }
    assert entry.options["start_date"] == "2024-01-01" and entry.options["refresh_hour"] == 1
    ids = ["ewz_energy:consumption", "ewz_energy:consumption_day", "ewz_energy:consumption_night",
           "ewz_energy:consumption_credit", "ewz_energy:consumption_net"]
    stats = await _stats(hass, ids)
    assert all(i in stats for i in ids)
    assert abs(stats["ewz_energy:consumption_day"][-1]["sum"] + stats["ewz_energy:consumption_night"][-1]["sum"]
               - stats["ewz_energy:consumption"][-1]["sum"]) < 1e-6
