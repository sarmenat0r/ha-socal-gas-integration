"""Tests for the SoCal Gas API client."""
import asyncio
from datetime import datetime
from unittest.mock import MagicMock

import pytest


from custom_components.socalgas.api import (  # noqa: E402
    AccountInfo,
    SoCalGasAPI,
    SoCalGasAuthError,
    SoCalGasConnectionError,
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

    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._body

    async def text(self):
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
