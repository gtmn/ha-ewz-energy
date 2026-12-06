# ewz Energy for Home Assistant

Smart-meter data of **ewz (Stadt Zürich)** in Home Assistant. ewz has no public API, so this
integration logs in to the customer portal (`energie.ewz.ch`, Stadt Zürich single sign-on) the way a
browser does and reads the same JSON the portal's table view uses. No headless browser needed.

## What you get

For every load-profile line of your account (for example *Wirk Abgabe*, OBIS 1.29.0 = energy delivered
to you, i.e. your consumption; the integration classifies lines by their OBIS code):

| Entity | Meaning |
| --- | --- |
| `Last 15 minutes` | newest 15 minute value (kWh). Attributes: `last_four_quarters`, `last_four_kwh`, `interval_end`, `reading_state` |
| `Last hour` | sum of the newest four quarters |
| `Today` | energy since local midnight |
| `Total` | everything stored so far |
| `Latest reading` | timestamp of the newest value |

It also writes **long-term statistics** (`ewz_energy:return`, `ewz_energy:consumption`) with the real
hourly timestamps, so the **Energy dashboard** shows the right hours. Pick those statistics there.

## Important: the data is about a day old

The portal publishes a day's values after the day is over. Polling more often
brings nothing new, so the integration refreshes **once a day at 01:00** (local time, changeable in
the options) and every refresh re-reads the last 3 days and overwrites them (late or corrected
values replace old ones). The last four quarters sensor therefore shows the last
published quarters, not "right now".

## Install

HACS: add this repository as a custom repository (category *Integration*), install, restart.
Manual: copy `custom_components/ewz_energy` into your config folder, restart.

Then *Settings → Devices & services → Add integration → ewz Energy* and enter the e-mail address and
password you use on `energie.ewz.ch`. Accounts that only log in with **AGOV** or the Zürich Access App
are not supported (those need a phone approval each time).

The portal is slow: the first setup can take 10 to 30 seconds.

## Import old data

Export a CSV from the portal's table view (button *CSV*), put it in your Home Assistant config folder
and call the service:

```yaml
action: ewz_energy.import_csv
data:
  path: /config/ewz_usage.csv
```

Future placeholder rows (status `F`) are skipped, the clock-change day is handled, and importing the
same file twice changes nothing. To re-fetch recent days from the portal and rebuild the statistics:

```yaml
action: ewz_energy.backfill
data:
  days: 60
```

## Continuing after an earlier import

If the Energy dashboard already has your ewz data from somewhere else (for example statistics imported from
portal exports), set **First day to keep** in the options to the day after that data ends. The integration
then fetches from that day on and never stores or publishes anything before it, so no day is counted twice.
Moving the date later removes the older values and their statistics; moving it earlier fetches the missing
older days once.

`ewz_energy.import_csv` reads the portal's table export and also the meter export
(`Date Time|Energy Value|Energy Unit|…`), from a file (`path`) or as pasted text (`content`).
`ewz_energy.backfill` fetches up to 4,000 days back.

## Privacy

Your e-mail and password are stored in the config entry only. The meter number is never used for
entity ids or logs. Nothing leaves your Home Assistant except requests to `energie.ewz.ch` and
`login.stadt-zuerich.ch`.

## How it works (for contributors)

* `api.py`: login (OIDC form post with CSRF token), session reuse, automatic re-login, JSON endpoint.
* `series.py`: the stored 15 minute series, CSV parser, hourly cumulative statistics. A timestamp is the
  **end** of its interval (same as in the portal CSV).
* `coordinator.py`: refresh, local storage, statistics import.
* Tests run against a small fake portal with made-up data: `pip install -r requirements_test.txt && pytest`.

This is an unofficial project, not affiliated with ewz or the City of Zürich. It can break when the portal changes.
