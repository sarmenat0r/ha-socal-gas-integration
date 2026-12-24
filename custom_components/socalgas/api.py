"""SoCal Gas API client for automated data fetching."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from http.cookies import CookieError
from typing import NamedTuple

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

SMARTCMOBILE_BASE = "https://socal.smartcmobile.com"

ACCOUNT_LIST_URL = f"{SMARTCMOBILE_BASE}/connectorsso/api/account/list"
GNN_MAPPING_URL = f"{SMARTCMOBILE_BASE}/connectorsso/api/usage/gnnmapping"
GREEN_BUTTON_URL = f"{SMARTCMOBILE_BASE}/greenbuttonservices/api/greenbutton/zipfile"

MODULE_VERIFY_URL = f"{SMARTCMOBILE_BASE}/connectorsso/api/module/verify"

MYACCOUNT_BASE = "https://myaccount.socalgas.com"
TOKEN_HANDOFF_URL = (
    f"{MYACCOUNT_BASE}/api/v1/web-user/authentication/initialize-ways-to-save"
)
SESSION_REFRESH_URL = (
    f"{MYACCOUNT_BASE}/api/v1/web-user/authentication/validate-and-refresh-session"
)
# Cookie whose value SmartCMobile accepts as the AccessToken
TOKEN_COOKIE = "WTS_SSO"

MYACCOUNT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": MYACCOUNT_BASE,
    "Referer": f"{MYACCOUNT_BASE}/ui/ways-to-save/analyze-usage",
}

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=120)
REFRESH_TIMEOUT = aiohttp.ClientTimeout(total=30)

SMARTCMOBILE_HEADERS = {
    "PortalType": "R",
    "Module": "",
    "X-SEW-CallerType": "socal",
}


def _outline(data: object) -> str:
    """Describe a response by its field names, leaving out personal details."""
    if isinstance(data, dict):
        return "{" + ", ".join(sorted(map(str, data))) + "}"
    if isinstance(data, list):
        return f"{len(data)} x {_outline(data[0])}" if data else "empty list"
    return type(data).__name__


def _reason(err: Exception) -> str:
    """Describe an error; a timeout has no message of its own."""
    return str(err) or type(err).__name__


class SoCalGasAuthError(Exception):
    """Raised when authentication fails."""


class SoCalGasSessionExpired(SoCalGasAuthError):
    """Raised when browser cookies no longer belong to a logged-in session."""


class SoCalGasConnectionError(Exception):
    """Raised when a connection error occurs."""


class SessionState(Enum):
    """What a session check found."""

    ALIVE = "alive"
    ENDED = "ended"
    UNKNOWN = "unknown"


class SessionCheck(NamedTuple):
    """The result of a session check, with a description that is safe to log."""

    state: SessionState
    detail: str


@dataclass
class AccountInfo:
    """Account and meter information discovered during login."""

    account_number: str  # 10-digit account number
    meter_number: str
    gnn_id: str
    service_location_id: str


class SoCalGasAPI:
    """Client for the SoCal Gas API.

    Authentication is handled by Browserless Chrome (browser
    automation via /function API) which captures the AccessToken,
    or by exchanging the cookies of a logged-in browser for one.
    Data downloads use plain HTTP with the captured token.
    """

    def __init__(
        self,
        username: str = "",
        password: str = "",
        session: aiohttp.ClientSession | None = None,
        browserless_url: str | None = None,
        cookie: str | None = None,
    ) -> None:
        """Initialize the API client."""
        self._username = username
        self._password = password
        self._external_session = session is not None
        self._session = session
        self._browserless_url = browserless_url
        # The Cookie header for the next login, as last updated by the site
        self.cookie = cookie
        self._access_token: str | None = None
        self._account_info: AccountInfo | None = None

    @property
    def account_info(self) -> AccountInfo | None:
        """Return discovered account info."""
        return self._account_info

    def import_cookie_header(self, session: aiohttp.ClientSession, header: str) -> int:
        """Load a browser 'Cookie:' header (name=v; name2=v2) for myaccount.socalgas.com.

        Returns the number of cookies loaded.
        """
        header = header.strip()
        if header.lower().startswith("cookie:"):
            header = header[7:]
        count = 0
        for part in header.split(";"):
            name, separator, value = part.strip().partition("=")
            if not separator:
                continue
            try:
                session.cookie_jar.update_cookies({name: value}, URL(MYACCOUNT_BASE))
            except CookieError:
                _LOGGER.debug("Skipped a cookie with an unsupported name")
                continue
            count += 1
        return count

    async def authenticate_with_cookies(self, cookie_header: str) -> AccountInfo:
        """Authenticate with a logged-in browser's cookies instead of a password."""
        session = await self._ensure_session()
        if not self.import_cookie_header(session, cookie_header):
            raise SoCalGasAuthError("No cookies found in the Cookie header")
        access_token = await self._get_access_token(session)
        self._access_token = access_token
        account_number = await self._get_account_number_smartcmobile(session)
        await self._activate_access_token(session, access_token, account_number)
        self._account_info = await self._get_gnn_mapping(session, account_number)
        return self._account_info

    @staticmethod
    def _token_cookie(session: aiohttp.ClientSession) -> str | None:
        """Return the token cookie's value, if the session holds one."""
        # Not filter_cookies(): it misses a token set for a path below the URL's
        for cookie in session.cookie_jar:
            if cookie.key == TOKEN_COOKIE and cookie.value:
                return cookie.value
        return None

    @staticmethod
    def _updated_cookies(resp: aiohttp.ClientResponse) -> dict[str, str]:
        """Return the cookies myaccount.socalgas.com set, including in redirects."""
        return {
            name: cookie.value
            for hop in (*resp.history, resp)
            if hop.url.host == URL(MYACCOUNT_BASE).host
            for name, cookie in hop.cookies.items()
            if cookie.value
        }

    def _keep_cookies(
        self, session: aiohttp.ClientSession, updated: dict[str, str]
    ) -> None:
        """Update the Cookie header for the next login."""
        # A cookie the site updates for all of socalgas.com would otherwise
        # lose to the pasted one, which was stored for this host only.
        session.cookie_jar.update_cookies(updated, URL(MYACCOUNT_BASE))
        self.cookie = "; ".join(
            f"{name}={cookie.value}"
            for name, cookie in session.cookie_jar.filter_cookies(
                URL(MYACCOUNT_BASE)
            ).items()
            if name != TOKEN_COOKIE
        )

    async def refresh_session(self) -> SessionCheck:
        """Tell the site that the browser session is still in use.

        The answer holds personal details, so only its outline may be logged.
        """
        session = await self._ensure_session()
        self.import_cookie_header(session, self.cookie or "")
        try:
            async with session.post(
                SESSION_REFRESH_URL, headers=MYACCOUNT_HEADERS, timeout=REFRESH_TIMEOUT
            ) as resp:
                status, path = resp.status, resp.url.path
                body = await resp.text()
                updated = self._updated_cookies(resp)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            return SessionCheck(SessionState.UNKNOWN, _reason(err))

        detail = f"status {status}, {path}"
        if status == 401 or "/login" in path:
            return SessionCheck(SessionState.ENDED, detail)
        if status != 200:
            return SessionCheck(SessionState.UNKNOWN, detail)
        if "firstName" in body:
            self._keep_cookies(session, updated)
            _LOGGER.debug("Session refreshed; updated cookies: %s", sorted(updated))
            return SessionCheck(SessionState.ALIVE, detail)
        try:
            outline = _outline(json.loads(body))
        except ValueError:
            # A page rather than data, such as an error page
            return SessionCheck(SessionState.UNKNOWN, f"{detail}, not JSON")
        return SessionCheck(SessionState.ENDED, f"{detail}, {outline}")

    async def _get_access_token(self, session: aiohttp.ClientSession) -> str:
        """Exchange the myaccount session for a SmartCMobile AccessToken."""
        # Remove any pasted token so the site issues a fresh one. There is no
        # falling back to it: it expires, and would hide that this has failed.
        session.cookie_jar.clear(lambda cookie: cookie.key == TOKEN_COOKIE)
        try:
            async with session.post(
                TOKEN_HANDOFF_URL, headers=MYACCOUNT_HEADERS
            ) as resp:
                status = resp.status
                landed_on = resp.url.path
                updated = self._updated_cookies(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SoCalGasConnectionError(
                f"Token handoff error: {_reason(err)}"
            ) from err

        if issued := self._token_cookie(session):
            self._keep_cookies(session, updated)
            return issued
        if status == 401 or "/login" in landed_on:
            raise SoCalGasSessionExpired(
                "The SoCal Gas browser session has expired. Enter a new cookie."
            )
        # Rate limiting leads to an error page, and blocked requests to a 403.
        # Neither says anything about the session.
        raise SoCalGasConnectionError(
            f"SoCal Gas did not issue an AccessToken (status {status}, {landed_on})"
        )

    async def _activate_access_token(
        self, session: aiohttp.ClientSession, access_token: str, account_number: str
    ) -> None:
        """Activate a new AccessToken; usage calls refuse it (code 701) otherwise."""
        try:
            async with session.get(
                MODULE_VERIFY_URL,
                params={"accountId": account_number},
                headers={
                    **SMARTCMOBILE_HEADERS,
                    "AccessToken": access_token,
                    "Origin": MYACCOUNT_BASE,
                    "Referer": f"{MYACCOUNT_BASE}/",
                },
            ) as resp:
                _LOGGER.debug("SmartCMobile module verify status: %s", resp.status)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SoCalGasConnectionError(
                f"Token activation error: {_reason(err)}"
            ) from err

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Get or create an aiohttp session with cookie jar."""
        if self._session is None or self._session.closed:
            # Browser cookies must be sent back exactly as they were copied
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(quote_cookie=False),
                timeout=REQUEST_TIMEOUT,
            )
        return self._session

    async def close(self) -> None:
        """Close the session if we own it."""
        if not self._external_session and self._session and not self._session.closed:
            await self._session.close()

    async def authenticate(self) -> AccountInfo:
        """Perform full authentication flow and return account info.

        Uses the browser cookie if there is one, otherwise Browserless
        Chrome to handle the socalgas.com login (which requires
        client-side JavaScript).
        """
        if self.cookie:
            return await self.authenticate_with_cookies(self.cookie)

        from .browser import browser_authenticate

        if not self._browserless_url:
            raise SoCalGasAuthError(
                "Browserless Chrome is not configured. "
                "Set the Browserless URL in the integration config "
                "(e.g. http://browserless:3000) and ensure the Browserless "
                "container or add-on is running."
            )

        access_token, account_number = await browser_authenticate(
            self._browserless_url, self._username, self._password
        )
        self._access_token = access_token

        # If browser didn't capture account number, get it via SmartCMobile API
        if not account_number:
            session = await self._ensure_session()
            account_number = await self._get_account_number_smartcmobile(session)

        # Use the captured token for GNN mapping via plain HTTP
        session = await self._ensure_session()
        account_info = await self._get_gnn_mapping(session, account_number)
        self._account_info = account_info
        return account_info

    async def _get_account_number_smartcmobile(
        self, session: aiohttp.ClientSession
    ) -> str:
        """Get the account number via SmartCMobile using the AccessToken."""
        if not self._access_token:
            raise SoCalGasAuthError(
                "Must authenticate before requesting account details"
            )

        try:
            async with session.post(
                ACCOUNT_LIST_URL,
                headers={
                    **SMARTCMOBILE_HEADERS,
                    "AccessToken": self._access_token,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            ) as resp:
                _LOGGER.debug("SmartCMobile account list status: %s", resp.status)
                if resp.status not in (200, 401, 403):
                    raise SoCalGasConnectionError(
                        f"Account list failed with status {resp.status}"
                    )
                if resp.status == 200:
                    data = await resp.json()
                    _LOGGER.debug(
                        "SmartCMobile account list response: %s", _outline(data)
                    )
                    # Response is a list of account objects
                    accounts = (
                        data
                        if isinstance(data, list)
                        else data.get("billAccounts", data.get("accounts", []))
                        if isinstance(data, dict)
                        else []
                    )
                    if isinstance(accounts, list) and accounts:
                        acct = accounts[0]
                        if isinstance(acct, dict):
                            number = str(
                                acct.get("Id", "")
                                or acct.get("BillAccount", "")
                                or acct.get("billAccountNumber", "")
                                or acct.get("accountNumber", "")
                            )
                            if len(number) == 11:
                                number = number[:10]
                            if number:
                                return number
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise SoCalGasConnectionError(
                f"Account list error: {_reason(err)}"
            ) from err

        raise SoCalGasAuthError(
            "Could not determine account number. "
            "Please provide it manually or use file upload."
        )

    async def _get_gnn_mapping(
        self, session: aiohttp.ClientSession, account_number: str
    ) -> AccountInfo:
        """Get GNN mapping to find meter number and GNN ID."""
        if not self._access_token:
            raise SoCalGasAuthError(
                "Must authenticate before requesting account details"
            )

        try:
            async with session.post(
                GNN_MAPPING_URL,
                json={"BillAccount": account_number},
                headers={
                    **SMARTCMOBILE_HEADERS,
                    "AccessToken": self._access_token,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            ) as resp:
                if resp.status != 200:
                    raise SoCalGasConnectionError(
                        f"GNN mapping failed with status {resp.status}"
                    )
                data = await resp.json()
                _LOGGER.debug("GNN mapping response: %s", _outline(data))

                # Parse the response - structure may vary
                if isinstance(data, dict) and "GnnMeterMap" in data:
                    # Wrapped format: {"GnnMeterMap": [{...}]}
                    meter_list = data["GnnMeterMap"]
                    if isinstance(meter_list, list) and meter_list:
                        mapping = meter_list[0]
                    else:
                        raise SoCalGasConnectionError(
                            f"Empty GnnMeterMap in response: {_outline(data)}"
                        )
                elif isinstance(data, list) and data:
                    mapping = data[0]
                elif isinstance(data, dict):
                    mapping = data
                else:
                    raise SoCalGasConnectionError(
                        f"Unexpected GNN mapping response: {_outline(data)}"
                    )

                if not isinstance(mapping, dict):
                    raise SoCalGasConnectionError(
                        f"Unexpected GNN mapping response: {_outline(data)}"
                    )

                _LOGGER.debug("GNN mapping meter: %s", _outline(mapping))
                gnn_id = str(mapping.get("GnnId", "") or mapping.get("gnnId", ""))
                location_id = str(
                    mapping.get("ServiceLocationId", "")
                    or mapping.get("serviceLocationId", "")
                    or gnn_id
                )
                return AccountInfo(
                    account_number=account_number,
                    meter_number=str(
                        mapping.get("MeterNumber", "") or mapping.get("meterNumber", "")
                    ),
                    gnn_id=gnn_id,
                    # GNN IDs lack the leading zero that a location ID needs;
                    # without it, downloads fail with status 500.
                    service_location_id=location_id.zfill(10) if location_id else "",
                )
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise SoCalGasConnectionError(f"GNN mapping error: {_reason(err)}") from err

    async def download_green_button(
        self,
        start_date: datetime,
        end_date: datetime,
    ) -> bytes:
        """Download Green Button ZIP data for the given date range.

        Args:
            start_date: Start of the data range.
            end_date: End of the data range.

        Returns:
            ZIP file content as bytes.
        """
        if not self._access_token or not self._account_info:
            raise SoCalGasAuthError("Must authenticate before downloading")

        session = await self._ensure_session()
        info = self._account_info

        request_body = {
            "MeterNumber": info.meter_number,
            "AccountNumber": info.account_number,
            "StartDate": start_date.strftime("%m/%d/%y"),
            "EndDate": end_date.strftime("%m/%d/%y"),
            "CustomAttribute": {
                "GnnId": info.gnn_id,
                "ServiceLocationId": info.service_location_id,
            },
            "ServiceType": "GAS",
            "Type": "HOURLY",
        }

        _LOGGER.info(
            "Green Button download: %s to %s",
            start_date.strftime("%m/%d/%y"),
            end_date.strftime("%m/%d/%y"),
        )

        try:
            async with session.post(
                GREEN_BUTTON_URL,
                json=request_body,
                headers={
                    **SMARTCMOBILE_HEADERS,
                    "AccessToken": self._access_token,
                    "Content-Type": "application/json",
                    "Accept": "application/zip, application/json",
                },
            ) as resp:
                if resp.status == 401:
                    raise SoCalGasAuthError("AccessToken expired")
                if resp.status != 200:
                    raise SoCalGasConnectionError(
                        f"Green Button download failed ({resp.status})"
                    )
                return await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SoCalGasConnectionError(
                f"Green Button download error: {_reason(err)}"
            ) from err
