# ewz Energy for Home Assistant

Smart-meter data of **ewz (Stadt Zürich)** in Home Assistant. ewz has no public API, so this
integration logs in to a customer portal (Stadt Zürich single sign-on) the way a browser does and reads
the same JSON the portal's pages use. No headless browser needed.

Two portals are supported; you pick one during setup:

| Portal | Notes |
| --- | --- |
| **Netz-Privat** (`energie.ewz.ch`) | The original source and the default. Consumption **and feed-in** (solar). Values carry a state (measured or estimated) |
| **Mein ewz** (`www.ewz.ch`) | **Consumption only**. Serves accounts that `energie.ewz.ch` refuses, such as an account added to a contract in Mein ewz. Same 15 minute consumption values, from 2024 to the end of yesterday. No measured/estimated state |

**Which one?** Keep the default. If you can see your data on `energie.ewz.ch` in a browser, that is the
right portal. Some accounts are sent to an error page right after logging in there; this was seen with an
account added to a contract with the *user* role (other roles are not tested yet). In that case setup tries
**Mein ewz** with the same login by itself, says so, and continues with it. You can also choose Mein ewz
directly.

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
password of your Stadt Zürich account (the one you use on `energie.ewz.ch` or «Mein ewz»), and the
portal. Accounts that only log in with **AGOV** or the Zürich Access App
are not supported (those need a phone approval each time).

**Tip: use a separate account.** In «Mein ewz» the contract owner can add other Stadt Zürich accounts to
the contract, as admin or as user. Create a separate account with the **user** role for this integration,
so your own login is never stored in Home Assistant. Such an account works with the **Mein ewz** portal
(setup switches to it by itself, because `energie.ewz.ch` refuses it); feed-in is then not available.
Note that a user-role account can still see the invoices, the address and the contract details, so it is
not limited to energy data.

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

## Privacy

Your e-mail and password are stored in the config entry only, in plain text like every Home Assistant
config entry (and therefore also in Home Assistant backups). See the tip on a separate account above.
The meter number is never used for entity ids or logs. Nothing leaves your Home Assistant except requests
to the chosen portal (`energie.ewz.ch` or `www.ewz.ch`) and `login.stadt-zuerich.ch`.

## How it works (for contributors)

* `api.py`: login (OIDC form post with CSRF token), session reuse, automatic re-login, JSON endpoint.
  `MeinEwzClient` reads «Mein ewz» instead: remote functions on `/services/magellan/function.json`
  (`getAffiliationsAndMkUser` → business partner, `getSignedPayloadForSmartMeterData` → signed ticket with
  the installations, `getSmartMeterData` → 15 minute values, at most 7 days per call).
* `series.py`: the stored 15 minute series, CSV parser, hourly cumulative statistics. A timestamp is the
  **end** of its interval (same as in the portal CSV).
* `coordinator.py`: refresh, local storage, statistics import.
* Tests run against a small fake portal with made-up data: `pip install -r requirements_test.txt && pytest`.

This is an unofficial project, not affiliated with ewz or the City of Zürich. It can break when the portal changes.
