"""A tiny fake of «Mein ewz» (www.ewz.ch): Stadt Zürich login + magellan remote functions. Made-up data only."""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone

from aiohttp import web

from .fake_portal import FAIL_HTML, LOGIN_HTML

PARTNER = "10000001"
INSTALLATION = "50000001"


def _b64(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def make_ticket(lifetime: int = 86400) -> str:
    now = int(time.time())
    claims = {
        "iss": "fake",
        "iat": now,
        "exp": now + lifetime,
        "data": [
            {
                "smartMeterDataEnabled": True,
                "withInstallationList": [
                    {
                        "businessPartnerId": PARTNER,
                        "dataOwnerId": PARTNER,
                        "installationsWithType": [
                            {"installationNumber": INSTALLATION, "installationType": "ELECTRICITY"},
                            {"installationNumber": "60000001", "installationType": "WATER"},
                        ],
                    }
                ],
            }
        ],
    }
    return f"{_b64({'typ': 'JWT', 'alg': 'none'})}.{_b64(claims)}.sig"


def _z(dt: datetime) -> dict:
    return {"__type__": "date", "value": dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}


class FakeMeinEwz:
    def __init__(self, email="a@b.ch", password="pw") -> None:
        self.email, self.password = email, password
        self.logins = 0
        self.sessions: set[str] = set()
        self.calls: list[str] = []
        self.data_ranges: list[tuple[str, str]] = []
        self.values: dict[datetime, float] = {}  # interval END (UTC) -> kWh
        self.expire_next = False
        self.tickets = 0
        self.available_until: datetime | None = None  # end of the last available day (UTC); None: last value

    def fill(self, first_end: datetime, count: int, value=0.1) -> None:
        for i in range(count):
            self.values[first_end + timedelta(minutes=15 * i)] = value

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/de/mein-ewz-uebersicht.html", self.overview)
        app.router.add_get("/login/op/auth", self.login_page)
        app.router.add_post("/login/op/auth", self.login_post)
        app.router.add_get("/services/csrf/token.json", self.csrf)
        app.router.add_post("/services/magellan/function.json", self.function)
        return app

    def _authed(self, request) -> bool:
        return request.cookies.get("sid") in self.sessions

    async def overview(self, request):
        if self._authed(request):
            return web.Response(text="<title>Mein ewz</title>", content_type="text/html")
        raise web.HTTPFound("/login/op/auth")

    async def login_page(self, request):
        return web.Response(text=LOGIN_HTML, content_type="text/html")

    async def login_post(self, request):
        form = await request.post()
        if form.get("csrftoken") != "tok123" or form.get("userid") != self.email or form.get("password") != self.password:
            return web.Response(text=FAIL_HTML, content_type="text/html")
        self.logins += 1
        sid = f"m{self.logins}"
        self.sessions.add(sid)
        resp = web.HTTPFound("/de/mein-ewz-uebersicht.html")
        resp.set_cookie("sid", sid)
        raise resp

    async def csrf(self, request):
        return web.json_response({"token": f"csrf-{request.cookies.get('sid', 'anon')}"})

    def _until(self) -> datetime:
        return self.available_until or max(self.values)

    async def function(self, request):
        if self.expire_next:
            self.expire_next = False
            self.sessions.clear()
        form = await request.post()
        name = form["name"]
        if not self._authed(request):
            if name == "getAffiliationsAndMkUser":
                # like www.ewz.ch: this function answers a logged-out session with JSON, not the login page
                return web.json_response({"data": {"loggedIn": False, "affiliations": []}, "metadata": {}})
            raise web.HTTPFound("/login/op/auth")
        if request.headers.get("x-ewz-csrf") != f"csrf-{request.cookies.get('sid')}":
            return web.Response(status=403, text="<html>forbidden</html>", content_type="text/html")
        payload = json.loads(form["data"]).get("input") or {}
        self.calls.append(name)
        if name == "getAffiliationsAndMkUser":
            return web.json_response({"data": {"loggedIn": True, "affiliations": [
                {"businessPartnerId": {"value": PARTNER}, "businessPartnerName": "Test Person"}]}, "metadata": {}})
        if name == "getSignedPayloadForSmartMeterData":
            assert payload["businessPartnerId"] == PARTNER
            self.tickets += 1
            return web.json_response({"data": {"businessPartnerId": PARTNER, "smartMeterDataEnabled": True,
                                               "signedPayload": make_ticket()}, "metadata": {}})
        if name == "getSmartMeterDataMaxDateTimeRange":
            return web.json_response({"data": {"maxPossibleDateRangeInterval": {
                "from": _z(min(self.values) - timedelta(minutes=15)), "to": _z(self._until())}}, "metadata": {}})
        if name == "getSmartMeterData":
            assert payload["installationNumber"] == INSTALLATION and payload["segmentation"] == "FIFTEEN_MIN"
            assert payload["signedPayload"].count(".") == 2
            a = datetime.fromisoformat(payload["dateRange"]["from"]["value"].replace("Z", "+00:00"))
            b = datetime.fromisoformat(payload["dateRange"]["to"]["value"].replace("Z", "+00:00"))
            assert b - a <= timedelta(days=7), "the client must ask for at most 7 days at once"
            self.data_ranges.append((a.isoformat(), b.isoformat()))
            if a >= self._until():
                # like www.ewz.ch: a range entirely after the available data is an error, not an empty list
                return web.json_response({"data": {"error": True, "successResponse": None, "errorResponse": {
                    "errorCode": "OTHER", "errorReason": "Failed to fetch smart meter data"}}, "metadata": None})
            b = min(b, self._until())
            values = [
                {"dateRange": {"from": _z(t - timedelta(minutes=15)), "to": _z(t)}, "value": v}
                for t, v in sorted(self.values.items()) if a < t <= b
            ]
            return web.json_response({"data": {"error": False, "successResponse": {
                "effectiveDateRangeInterval": {"from": _z(a), "to": _z(b)},
                "data": {"segmentation": "FIFTEEN_MIN", "isProducer": False, "tariffType": "AZ2-PR",
                         "timeseriesIds": ["1"], "values": values}}}, "metadata": None})
        return web.json_response({"data": None, "metadata": {}})
