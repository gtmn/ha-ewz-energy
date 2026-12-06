"""«Mein ewz» source: client against a fake www.ewz.ch, and the integration set up with it (made-up data)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.ewz_energy.api import EwzPortalRefused, MeinEwzClient, make_client, EwzClient
from custom_components.ewz_energy.const import DOMAIN

from .fake_mein_ewz import INSTALLATION, PARTNER, FakeMeinEwz
from .fake_portal import FakePortal

ZURICH = ZoneInfo("Europe/Zurich")


@pytest.fixture
async def mein(socket_enabled, aiohttp_server):
    m = FakeMeinEwz()
    midnight = dt_util.now(ZURICH).replace(hour=0, minute=0, second=0, microsecond=0)
    m.fill((midnight - timedelta(days=10) + timedelta(minutes=15)).astimezone(timezone.utc), 10 * 96, value=0.25)
    server = await aiohttp_server(m.app())
    m.url = f"http://{server.host}:{server.port}"
    return m


@pytest.fixture
async def energie(socket_enabled, aiohttp_server):
    p = FakePortal()
    server = await aiohttp_server(p.app())
    p.url = f"http://{server.host}:{server.port}"
    return p


async def test_client_lines_intervals_and_ticket_reuse(mein):
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        client = MeinEwzClient(s, "a@b.ch", "pw", mein.url)
        lines = await client.get_lines()
        assert [(ln.mp_id, ln.line_id, ln.kind) for ln in lines] == [(PARTNER, INSTALLATION, "consumption")]
        end = dt_util.now(ZURICH).replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=10)
        values = await client.get_intervals(lines[0], start, end)
        assert len(values) == 10 * 96
        ends = [v.end for v in values]
        assert ends == sorted(ends) and all(b - a == 900 for a, b in zip(ends, ends[1:]))
        assert ends[0] == int(start.timestamp()) + 900 and ends[-1] == int(end.timestamp())
        assert all(v.value == 0.25 and v.state == "W" for v in values)
        assert len(mein.data_ranges) == 2, "10 days are fetched in two calls of at most 7 days"
        assert mein.tickets == 1 and mein.logins == 1, "ticket and session are reused"


async def test_client_logs_in_again_when_session_expired(mein):
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        client = MeinEwzClient(s, "a@b.ch", "pw", mein.url)
        line = (await client.get_lines())[0]
        mein.expire_next = True
        end = dt_util.now(ZURICH).replace(hour=0, minute=0, second=0, microsecond=0)
        values = await client.get_intervals(line, end - timedelta(days=1), end)
        assert len(values) == 96 and mein.logins == 2


async def test_make_client_picks_the_portal():
    async with aiohttp.ClientSession() as s:
        assert type(make_client(s, "a", "b", "mein_ewz")) is MeinEwzClient
        assert type(make_client(s, "a", "b", "energie")) is EwzClient


async def test_energie_refusal_is_reported_as_such(energie):
    energie.refuse_after_login = True
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        with pytest.raises(EwzPortalRefused):
            await EwzClient(s, "a@b.ch", "pw", energie.url).login()


@pytest.fixture
def patch_urls(mein, energie):
    with patch("custom_components.ewz_energy.MEIN_EWZ_URL", mein.url), patch(
        "custom_components.ewz_energy.config_flow.MEIN_EWZ_URL", mein.url
    ), patch("custom_components.ewz_energy.BASE_URL", energie.url), patch(
        "custom_components.ewz_energy.config_flow.BASE_URL", energie.url
    ):
        yield


async def test_setup_with_mein_ewz_writes_statistics(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, mein, energie, patch_urls):
    start = (dt_util.now(ZURICH) - timedelta(days=5)).date()
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="a@b.ch",
        data={"email": "a@b.ch", "password": "pw", "source": "mein_ewz"},
        options={"price": 0.3, "time_of_use": True, "price_low": 0.2, "start_date": start.isoformat()},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    state = next(iter(entry.runtime_data.lines.values()))
    first = datetime(start.year, start.month, start.day, tzinfo=ZURICH)
    assert min(state.series.data) == int(first.timestamp()) + 900
    assert len(state.series.data) == 5 * 96
    await async_wait_recording_done(hass)
    ids = {"ewz_energy:consumption", "ewz_energy:consumption_day", "ewz_energy:consumption_night", "ewz_energy:consumption_cost"}
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(hass, dt_util.utcnow() - timedelta(days=30), None, ids, "hour", None, {"sum"})
    )
    total = stats["ewz_energy:consumption"][-1]["sum"]
    assert abs(total - 5 * 24) < 1e-6  # 1 kWh an hour
    assert abs(stats["ewz_energy:consumption_day"][-1]["sum"] + stats["ewz_energy:consumption_night"][-1]["sum"] - total) < 1e-6
    assert hass.states.get("sensor.ewz_verbrauch_last_15_minutes") is not None


async def test_range_past_the_available_data_is_cut_off(mein):
    """HA's first fetch runs to tomorrow; www.ewz.ch errors on a chunk entirely after yesterday."""
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        client = MeinEwzClient(s, "a@b.ch", "pw", mein.url)
        line = (await client.get_lines())[0]
        today = dt_util.now(ZURICH).replace(hour=0, minute=0, second=0, microsecond=0)
        # 14 days back to tomorrow: 7-day chunks would leave "today only" as the last chunk
        values = await client.get_intervals(line, today - timedelta(days=14), today + timedelta(days=1))
        assert len(values) == 10 * 96 and max(v.end for v in values) == int(today.timestamp())
        assert all(datetime.fromisoformat(a) < today for a, _b in mein.data_ranges), "no chunk after the data"
        # nothing new at all: no error either
        assert await client.get_intervals(line, today, today + timedelta(days=1)) == []


async def test_logged_out_json_answer_triggers_login(mein):
    """getAffiliationsAndMkUser answers a dead session with JSON (loggedIn false), not a redirect."""
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        client = MeinEwzClient(s, "a@b.ch", "pw", mein.url)
        await client.get_lines()
        mein.sessions.clear()
        client._ticket = None  # force a new partner lookup
        lines = await client.get_lines()
        assert lines and mein.logins == 2


async def test_range_before_the_available_data_is_cut_off(mein):
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        client = MeinEwzClient(s, "a@b.ch", "pw", mein.url)
        line = (await client.get_lines())[0]
        today = dt_util.now(ZURICH).replace(hour=0, minute=0, second=0, microsecond=0)
        values = await client.get_intervals(line, today - timedelta(days=40), today)
        assert len(values) == 10 * 96
        first_data = min(mein.values) - timedelta(minutes=15)
        assert all(datetime.fromisoformat(a) >= first_data for a, _b in mein.data_ranges), "no chunk before the data"


async def test_moving_the_start_date_earlier_fetches_older_days(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, mein, energie, patch_urls):
    start = (dt_util.now(ZURICH) - timedelta(days=3)).date()
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="a@b.ch",
        data={"email": "a@b.ch", "password": "pw", "source": "mein_ewz"},
        options={"price": 0.3, "start_date": start.isoformat()},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(next(iter(entry.runtime_data.lines.values())).series.data) == 3 * 96
    # move it 7 days earlier (and earlier than any data: the fake has 10 days)
    earlier = start - timedelta(days=30)
    hass.config_entries.async_update_entry(entry, options={"price": 0.3, "start_date": earlier.isoformat()})
    await hass.async_block_till_done()
    state = next(iter(entry.runtime_data.lines.values()))
    assert len(state.series.data) == 10 * 96, "all older days fetched"
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        lambda: statistics_during_period(hass, dt_util.utcnow() - timedelta(days=60), None, {"ewz_energy:consumption"}, "hour", None, {"sum"})
    )
    assert abs(stats["ewz_energy:consumption"][-1]["sum"] - 10 * 24) < 1e-6, "statistics rebuilt with the older days"
    # a later refresh does not try the (empty) older range again
    calls = len(mein.data_ranges)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert all(datetime.fromisoformat(a) >= dt_util.now(ZURICH) - timedelta(days=5) for a, _b in mein.data_ranges[calls:])


async def test_config_flow_switches_to_mein_ewz_when_refused(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, mein, energie, patch_urls):
    """energie.ewz.ch refuses the account: setup tries Mein ewz itself and says so."""
    energie.refuse_after_login = True
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    switched = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "a@b.ch", "password": "pw", "source": "energie"}
    )
    assert switched["type"] == "form" and switched["step_id"] == "portal_switched"
    ok = await hass.config_entries.flow.async_configure(switched["flow_id"], {})
    assert ok["type"] == "create_entry" and ok["data"]["source"] == "mein_ewz"


async def test_config_flow_refused_and_mein_ewz_fails_too(recorder_mock: Recorder, hass: HomeAssistant, enable_custom_integrations, mein, energie, patch_urls):
    energie.refuse_after_login = True
    mein.password = "other"  # Mein ewz does not accept this login
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    refused = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "a@b.ch", "password": "pw", "source": "energie"}
    )
    assert refused["step_id"] == "user" and refused["errors"] == {"base": "portal_refused"}
