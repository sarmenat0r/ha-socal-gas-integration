"""Test helpers: synthetic Green Button exports and a fake SoCal Gas API."""
from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timezone

from custom_components.socalgas.api import (
    AccountInfo,
    SessionCheck,
    SessionState,
    SoCalGasConnectionError,
)

ACCOUNT = AccountInfo(
    account_number="1234567890",
    meter_number="00000001",
    gnn_id="1234567800",
    service_location_id="1234567800",
)

# (local wall-clock hour, hundredths of a therm, cents)
Row = tuple[datetime, int, int]


def green_button_xml(rows: list[Row]) -> str:
    """Build an export the way SoCal Gas does: local wall-clock time stored as if UTC."""
    readings = "".join(
        f"<IntervalReading><cost>{cents}</cost><timePeriod><duration>3600</duration>"
        f"<start>{int(local.replace(tzinfo=timezone.utc).timestamp())}</start></timePeriod>"
        f"<value>{value}</value></IntervalReading>"
        for local, value, cents in rows
    )
    return (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
        '<entry><content><ReadingType xmlns="http://naesb.org/espi">'
        "<powerOfTenMultiplier>2</powerOfTenMultiplier><uom>169</uom></ReadingType></content></entry>"
        f'<entry><content><IntervalBlock xmlns="http://naesb.org/espi">{readings}'
        "</IntervalBlock></content></entry></feed>"
    )


def green_button_zip(rows: list[Row]) -> bytes:
    """Zip a synthetic export."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("export.xml", green_button_xml(rows))
    return buf.getvalue()


class FakeAPI:
    """Stands in for SoCalGasAPI so no test ever contacts SoCal Gas."""

    def __init__(self, rows=(), auth_error=None, download_error=None, gate=None, updated_cookie=None):
        self.rows = list(rows)
        self.auth_error = auth_error
        self.download_error = download_error
        self.gate = gate
        self.updated_cookie = updated_cookie
        self.cookie = None
        self.logins = 0
        self.closes = 0
        self.session_state = SessionState.ALIVE
        self.refreshed_with: list[str] = []
        self._was_refresh = False
        self.downloads: list[tuple[datetime, datetime]] = []
        self.account_info = ACCOUNT

    def __call__(self, *args, **kwargs):
        self.cookie = kwargs.get("cookie")
        return self

    async def authenticate(self):
        self.logins += 1
        if self.gate:
            await self.gate.wait()
        if self.auth_error:
            raise self.auth_error
        if self.cookie and self.updated_cookie:
            self.cookie = self.updated_cookie
        return ACCOUNT

    async def download_green_button(self, start_date, end_date):
        self.downloads.append((start_date, end_date))
        if self.download_error:
            raise self.download_error
        # Closing a client cuts off whatever it is downloading
        closes = self.closes
        await asyncio.sleep(0)
        if self.closes != closes:
            raise SoCalGasConnectionError("Server disconnected")
        return green_button_zip(self.rows)

    async def refresh_session(self):
        self.refreshed_with.append(self.cookie)
        self._was_refresh = True
        if self.session_state is SessionState.ALIVE and self.updated_cookie:
            self.cookie = self.updated_cookie
        return SessionCheck(self.session_state, "status 401, /api")

    async def close(self):
        # A refresh has its own client, though this fake stands in for them all
        if self._was_refresh:
            self._was_refresh = False
            return
        self.closes += 1
