"""Constants for the SoCal Gas integration."""
import re
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo

DOMAIN = "socalgas"
CONF_UPLOADED_FILE = "uploaded_file"
CONF_ACCOUNT_NAME = "account_name"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_COOKIE = "cookie"
# When the cookie was entered, and when its session was last known to work
CONF_SESSION_STARTED = "session_started"
CONF_SESSION_LAST_OK = "session_last_ok"
CONF_ACCOUNT_NUMBER = "account_number"
CONF_METER_NUMBER = "meter_number"
CONF_LOOKBACK_DAYS = "lookback_days"
CONF_REFRESH_INTERVAL_HOURS = "refresh_interval_hours"
DEFAULT_REFRESH_INTERVAL_HOURS = 24
# Every refresh is a full login, and SoCal Gas publishes data about once a day.
MIN_REFRESH_INTERVAL_HOURS = 12
CONF_LAST_UPDATE = "last_update"
# hass.data key: logged-in API clients from a config flow, by account number,
# waiting for that account's first refresh so it need not log in again.
LOGGED_IN_CLIENTS = "socalgas_logged_in_clients"
PACIFIC = ZoneInfo("America/Los_Angeles")
CONF_BROWSERLESS_URL = "browserless_url"
DEFAULT_BROWSERLESS_URL = "http://browserless:3000"


def updates_automatically(data: Mapping[str, Any]) -> bool:
    """Return whether an entry can log in, rather than relying on uploads."""
    return bool(
        data.get(CONF_COOKIE) or (data.get(CONF_USERNAME) and data.get(CONF_PASSWORD))
    )


def redact(message: object) -> str:
    """Remove the Browserless token from a message before it is shown or logged."""
    return re.sub(r"([?&]token=)[^&\s]+", r"\1REDACTED", str(message))
