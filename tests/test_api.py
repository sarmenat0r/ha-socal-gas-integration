"""Tests for the SoCal Gas API client."""
import asyncio
from datetime import datetime
from http.cookies import SimpleCookie
from unittest.mock import MagicMock, patch

import pytest
from yarl import URL


from custom_components.socalgas.api import (  # noqa: E402
    ACCOUNT_LIST_URL,
    TOKEN_HANDOFF_URL,
    AccountInfo,
    SessionState,
    SoCalGasAPI,
    SoCalGasAuthError,
    SoCalGasConnectionError,
    SoCalGasSessionExpired,
)


@pytest.fixture
def api():
    """Create a SoCalGasAPI instance."""
    return SoCalGasAPI(
        "test@email.com", "testpassword",
        browserless_url="http://browserless:3000",
    )


class TestSoCalGasAPI:
    """Tests for the SoCalGasAPI class."""

    def test_init(self, api):
        """Test API client initialization."""
        assert api._username == "test@email.com"
        assert api._password == "testpassword"
        assert api._browserless_url == "http://browserless:3000"
        assert api._access_token is None
        assert api._account_info is None

    def test_init_without_browserless_url(self):
        """Test API client initialization without browserless URL."""
        api = SoCalGasAPI("test@email.com", "testpassword")
        assert api._browserless_url is None

    def test_account_info_initially_none(self, api):
        """Test that account_info is None before authentication."""
        assert api.account_info is None

    def test_authenticate_without_browserless_url_raises(self):
        """Test that authenticate raises if no browserless URL configured."""
        api = SoCalGasAPI("test@email.com", "testpassword")
        with pytest.raises(SoCalGasAuthError, match="Browserless Chrome is not configured"):
            asyncio.run(api.authenticate())

    def test_download_without_auth_raises(self, api):
        """Test that download raises if not authenticated."""
        from datetime import datetime, timezone

        with pytest.raises(SoCalGasAuthError, match="Must authenticate"):
            asyncio.run(
                api.download_green_button(
                    datetime(2025, 1, 1, tzinfo=timezone.utc),
                    datetime(2025, 2, 1, tzinfo=timezone.utc),
                )
            )

    def test_close_without_session(self, api):
        """Test that close works even without a session."""
        asyncio.run(api.close())

    def test_close_with_external_session(self):
        """Test that close does not close an external session."""
        mock_session = MagicMock()
        mock_session.closed = False
        api = SoCalGasAPI(
            "test@email.com", "pass",
            session=mock_session,
            browserless_url="http://browserless:3000",
        )
        asyncio.run(api.close())
        mock_session.close.assert_not_called()


class TestAccountInfo:
    """Tests for the AccountInfo dataclass."""

    def test_account_info_fields(self):
        """Test AccountInfo dataclass fields."""
        info = AccountInfo(
            account_number="1408090780",
            meter_number="03894524",
            gnn_id="1408090700",
            service_location_id="1408090700",
        )
        assert info.account_number == "1408090780"
        assert info.meter_number == "03894524"
        assert info.gnn_id == "1408090700"
        assert info.service_location_id == "1408090700"


class TestExceptions:
    """Tests for custom exceptions."""

    def test_auth_error(self):
        """Test SoCalGasAuthError."""
        err = SoCalGasAuthError("bad credentials")
        assert str(err) == "bad credentials"

    def test_connection_error(self):
        """Test SoCalGasConnectionError."""
        err = SoCalGasConnectionError("timeout")
        assert str(err) == "timeout"


class FakeResponse:
    """One canned HTTP response."""

    def __init__(self, status, body, url="https://myaccount.socalgas.com/"):
        self.status = status
        self._body = body
        self.url = URL(url)
        self.history = ()
        self.cookies = SimpleCookie()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def text(self):
        if isinstance(self._body, Exception):
            raise self._body
        return str(self._body)


PRIVATE = {"BillAccount": "1408090780", "Name": "PAT EXAMPLE", "Address": "1 MAIN ST"}


@pytest.mark.parametrize(
    ("call", "status", "body"),
    [
        ("account", 200, [PRIVATE]),
        ("account", 200, []),
        ("meter", 200, {"GnnMeterMap": [PRIVATE]}),
        ("meter", 200, {"GnnMeterMap": [], **PRIVATE}),
        ("meter", 200, []),
        ("download", 500, PRIVATE),
    ],
)
def test_personal_details_stay_out_of_logs_and_errors(caplog, call, status, body):
    """Responses are described by their structure, never by their contents."""
    caplog.set_level("DEBUG")
    session = MagicMock(closed=False)
    session.post = MagicMock(return_value=FakeResponse(status, body))
    api = SoCalGasAPI("test@email.com", "pw", session=session)
    api._access_token = "token"
    api._account_info = AccountInfo("0", "0", "0", "0")
    now = datetime(2026, 1, 1)
    error = ""
    try:
        asyncio.run(
            {
                "account": lambda: api._get_account_number_smartcmobile(session),
                "meter": lambda: api._get_gnn_mapping(session, "0"),
                "download": lambda: api.download_green_button(now, now),
            }[call]()
        )
    except (SoCalGasAuthError, SoCalGasConnectionError) as err:
        error = str(err)
    shown = caplog.text + error
    assert shown
    for secret in PRIVATE.values():
        assert secret not in shown


@pytest.mark.parametrize(
    ("header", "status", "landed_on", "issued", "expected"),
    [
        ("Cookie: sid=a/b+c==; WTS_SSO=old", 200, "/api", "new/+==", "new/+=="),
        ("sid=a/b+c==; WTS_SSO=old", 401, "/api", None, SoCalGasSessionExpired),
        ("sid=a/b+c==", 200, "/ui/login", None, SoCalGasSessionExpired),
        # Not evidence that the session ended, so no new cookie is asked for.
        # Nor is the pasted token used, which would hide the failure.
        ("sid=a/b+c==; WTS_SSO=old", 200, "/api", None, SoCalGasConnectionError),
        ("sid=a/b+c==", 200, "/ui/error", None, SoCalGasConnectionError),
        ("sid=a/b+c==", 403, "/api", None, SoCalGasConnectionError),
        ("sid=a/b+c==", 429, "/api", None, SoCalGasConnectionError),
        ("sid=a/b+c==", 500, "/api", None, SoCalGasConnectionError),
        ("nothing useful", 200, "/api", None, SoCalGasAuthError),
    ],
)
def test_cookie_login_hands_over_the_token(header, status, landed_on, issued, expected):
    """Browser cookies are exchanged for a token, which is activated before use."""
    calls = []

    async def run():
        api = SoCalGasAPI("", "")
        session = await api._ensure_session()

        def request(url, *, headers, **kwargs):
            calls.append((url.rsplit("/", 1)[-1], headers.get("AccessToken")))
            if url == TOKEN_HANDOFF_URL:
                sent = session.cookie_jar.filter_cookies(URL(url))
                assert {k: c.value for k, c in sent.items()} == {"sid": "a/b+c=="}
                assert sent["sid"].coded_value == "a/b+c=="
                if issued:
                    session.cookie_jar.update_cookies({"WTS_SSO": issued}, URL(url))
                return FakeResponse(status, None, f"https://myaccount.socalgas.com{landed_on}")
            if url == ACCOUNT_LIST_URL:
                return FakeResponse(200, [{"Id": "1408090780"}])
            return FakeResponse(200, {"GnnMeterMap": [{"MeterNumber": "1"}]})

        try:
            with (
                patch.object(session, "post", request),
                patch.object(session, "get", request),
            ):
                return await api.authenticate_with_cookies(header)
        finally:
            await api.close()

    if not isinstance(expected, str):
        with pytest.raises(expected):
            asyncio.run(run())
        return
    assert asyncio.run(run()).account_number == "1408090780"
    assert calls == [
        ("initialize-ways-to-save", None),
        ("list", expected),
        ("verify", expected),
        ("gnnmapping", expected),
    ]


def test_cookie_header_skips_unusable_parts():
    """One cookie aiohttp can't store doesn't lose the others."""

    async def run():
        api = SoCalGasAPI("", "")
        session = await api._ensure_session()
        try:
            return api.import_cookie_header(session, "a=1; bad[x]=2; flag; b=3")
        finally:
            await api.close()

    assert asyncio.run(run()) == 2


@pytest.mark.parametrize("during_redirect", [False, True])
def test_updated_cookies_are_kept_for_the_next_login(during_redirect):
    """The site's new value wins even when it is set for all of socalgas.com."""

    async def run():
        api = SoCalGasAPI(cookie="sid=old; other=1; WTS_SSO=stale")
        session = await api._ensure_session()
        api.import_cookie_header(session, api.cookie)
        response = FakeResponse(200, None)
        response.cookies = SimpleCookie(
            "WTS_SSO=token; Path=/; sid=new/+==; Domain=socalgas.com; Path=/"
        )

        def post(url, **kwargs):
            # aiohttp does this with the cookies of every response
            session.cookie_jar.update_cookies(response.cookies, URL(url))
            if not during_redirect:
                return response
            final = FakeResponse(200, None)
            final.history = (response,)
            return final

        try:
            with patch.object(session, "post", post):
                return await api._get_access_token(session), api.cookie
        finally:
            await api.close()

    token, cookie = asyncio.run(run())
    assert token == "token"
    assert set(cookie.split("; ")) == {"sid=new/+==", "other=1"}


ACCOUNTS = FakeResponse(200, [{"Id": "1408090780"}])


@pytest.mark.parametrize(
    ("accounts", "meters", "expected"),
    [
        (TimeoutError(), None, "TimeoutError"),
        (FakeResponse(503, None), None, "503"),
        (FakeResponse(429, None), None, "429"),
        (FakeResponse(200, ValueError("not JSON")), None, "not JSON"),
        (ACCOUNTS, TimeoutError(), "TimeoutError"),
        (ACCOUNTS, FakeResponse(200, ValueError("not JSON")), "not JSON"),
        (ACCOUNTS, FakeResponse(200, ["text"]), "Unexpected"),
    ],
)
def test_site_trouble_is_not_blamed_on_the_login(accounts, meters, expected):
    """Outages, timeouts and garbled answers are connection errors with a reason."""
    session = MagicMock(closed=False)
    session.post = MagicMock(side_effect=[accounts, meters])
    api = SoCalGasAPI(session=session)
    api._access_token = "token"

    async def run():
        number = await api._get_account_number_smartcmobile(session)
        await api._get_gnn_mapping(session, number)

    with pytest.raises(SoCalGasConnectionError, match=expected):
        asyncio.run(run())


def test_download_timeout_has_a_reason():
    session = MagicMock(closed=False)
    session.post = MagicMock(side_effect=TimeoutError())
    api = SoCalGasAPI(session=session)
    api._access_token = "token"
    api._account_info = AccountInfo("0", "0", "0", "0")
    now = datetime(2026, 1, 1)
    with pytest.raises(SoCalGasConnectionError, match="TimeoutError"):
        asyncio.run(api.download_green_button(now, now))


def test_refused_token_is_a_login_problem():
    session = MagicMock(closed=False)
    session.post = MagicMock(return_value=FakeResponse(401, None))
    api = SoCalGasAPI(session=session)
    api._access_token = "token"
    with pytest.raises(SoCalGasAuthError):
        asyncio.run(api._get_account_number_smartcmobile(session))


@pytest.mark.parametrize(
    ("meter", "location"),
    [
        # The site drops the leading zero of a GNN ID, but not of a location ID
        ({"MeterNumber": "1", "GnnId": "123456700"}, "0123456700"),
        ({"MeterNumber": "1", "GnnId": 123456700}, "0123456700"),
        ({"MeterNumber": "1", "GnnId": "1234567800"}, "1234567800"),
        (
            {"MeterNumber": "1", "GnnId": "5", "ServiceLocationId": "0123456700"},
            "0123456700",
        ),
        ({"MeterNumber": "1"}, ""),
    ],
)
def test_download_sends_a_ten_digit_service_location(meter, location):
    session = MagicMock(closed=False)
    session.post = MagicMock(
        side_effect=[
            FakeResponse(200, {"GnnMeterMap": [meter]}),
            FakeResponse(500, None),
        ]
    )
    api = SoCalGasAPI(session=session)
    api._access_token = "token"
    now = datetime(2026, 1, 1)

    async def run():
        api._account_info = await api._get_gnn_mapping(session, "0123456701")
        await api.download_green_button(now, now)

    with pytest.raises(SoCalGasConnectionError, match="500"):
        asyncio.run(run())
    sent = session.post.call_args.kwargs["json"]["CustomAttribute"]
    assert sent["ServiceLocationId"] == location
    assert sent["GnnId"] == str(meter.get("GnnId", ""))


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (FakeResponse(200, '{"user": {"firstName": "PAT"}}'), SessionState.ALIVE),
        (FakeResponse(200, '{"code": "NO_SESSION"}'), SessionState.ENDED),
        (FakeResponse(401, "{}"), SessionState.ENDED),
        (
            FakeResponse(200, "<html>", "https://myaccount.socalgas.com/ui/login"),
            SessionState.ENDED,
        ),
        (
            FakeResponse(200, "<html>", "https://myaccount.socalgas.com/ui/error"),
            SessionState.UNKNOWN,
        ),
        (FakeResponse(403, "{}"), SessionState.UNKNOWN),
        (FakeResponse(429, ""), SessionState.UNKNOWN),
        (FakeResponse(503, ""), SessionState.UNKNOWN),
        (FakeResponse(200, TimeoutError()), SessionState.UNKNOWN),
    ],
)
def test_session_check(caplog, answer, state):
    """Cookies are only kept from a live session, and no details are logged."""
    caplog.set_level("DEBUG")
    answer.cookies = SimpleCookie("sid=new; Domain=socalgas.com; Path=/")

    async def run():
        api = SoCalGasAPI(cookie="sid=old; other=1")
        session = await api._ensure_session()

        def post(url, **kwargs):
            sent = session.cookie_jar.filter_cookies(URL(url))
            assert {k: c.value for k, c in sent.items()} == {"sid": "old", "other": "1"}
            session.cookie_jar.update_cookies(answer.cookies, URL(url))
            return answer

        try:
            with patch.object(session, "post", post):
                return await api.refresh_session(), api.cookie
        finally:
            await api.close()

    check, cookie = asyncio.run(run())
    assert check.state is state
    assert check.detail
    kept = {"sid=new", "other=1"} if state is SessionState.ALIVE else {"sid=old", "other=1"}
    assert set(cookie.split("; ")) == kept
    for secret in ("PAT", "sid=", "NO_SESSION"):
        assert secret not in caplog.text + check.detail
