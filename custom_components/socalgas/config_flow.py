"""Config flow for SoCal Gas integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    DateSelector,
    DateSelectorConfig,
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .api import (
    MYACCOUNT_BASE,
    SoCalGasAPI,
    SoCalGasAuthError,
    SoCalGasConnectionError,
)
from .const import (
    CONF_ACCOUNT_NAME,
    CONF_ACCOUNT_NUMBER,
    CONF_BROWSERLESS_URL,
    CONF_COOKIE,
    CONF_LOOKBACK_DAYS,
    CONF_METER_NUMBER,
    CONF_PASSWORD,
    CONF_REFRESH_INTERVAL_HOURS,
    CONF_SESSION_LAST_OK,
    CONF_SESSION_STARTED,
    CONF_UPLOADED_FILE,
    CONF_USERNAME,
    DEFAULT_BROWSERLESS_URL,
    DEFAULT_REFRESH_INTERVAL_HOURS,
    DOMAIN,
    LOGGED_IN_CLIENTS,
    MIN_REFRESH_INTERVAL_HOURS,
    redact,
    updates_automatically,
)
from .green_button_parser import parse_green_button_zip
from .statistics import account_slug, async_merge_and_import

_LOGGER = logging.getLogger(__name__)

STEP_CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(
            CONF_BROWSERLESS_URL, default=DEFAULT_BROWSERLESS_URL
        ): str,
    }
)

# Masked, because it gives access to the account just like a password.
STEP_COOKIE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_COOKIE): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)

STEP_UPLOAD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_UPLOADED_FILE): FileSelector(
            FileSelectorConfig(accept=".zip,application/zip")
        ),
    }
)


def _cookie_login(cookie: str) -> dict[str, str]:
    """Return the entry data for a cookie whose session was just used."""
    now = dt_util.utcnow().isoformat()
    return {
        CONF_COOKIE: cookie,
        CONF_SESSION_STARTED: now,
        CONF_SESSION_LAST_OK: now,
    }


class _WrongAccount(Exception):
    """The new credentials belong to a different account."""


class SoCalGasConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for SoCal Gas."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow handler."""
        return SoCalGasOptionsFlow(config_entry)

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._account_name: str = ""
        self._username: str = ""
        self._password: str = ""
        self._cookie: str | None = None
        self._browserless_url: str = DEFAULT_BROWSERLESS_URL
        self._account_number: str = ""
        self._meter_number: str = ""
        self._api: SoCalGasAPI | None = None
        self._lookback_days: int = 365
        self._accounts: list[dict] = []

    @callback
    def async_remove(self) -> None:
        """Close a logged-in client that was not handed over to an entry."""
        if self._api:
            self.hass.async_create_task(self._api.close())

    def _name_errors(self, account_name: str) -> dict[str, str]:
        """Reject names that would share statistics with another account."""
        slug = account_slug(account_name)
        # HA turns a name with nothing usable in it into "unknown".
        if not slug or (slug == "unknown" and slug not in account_name.lower()):
            return {CONF_ACCOUNT_NAME: "invalid_name"}
        if any(
            account_slug(entry.data.get(CONF_ACCOUNT_NAME, "home")) == slug
            for entry in self._async_current_entries()
        ):
            return {CONF_ACCOUNT_NAME: "name_in_use"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step — show menu to choose login or upload."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["credentials", "cookie", "upload"],
        )

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the credentials step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._browserless_url = user_input.get(
                CONF_BROWSERLESS_URL, DEFAULT_BROWSERLESS_URL
            )

            api = SoCalGasAPI(
                self._username,
                self._password,
                browserless_url=self._browserless_url,
            )
            try:
                account_info = await api.authenticate()
                self._account_number = account_info.account_number
                self._meter_number = account_info.meter_number
                self._api = api
            except SoCalGasAuthError as err:
                _LOGGER.warning("Authentication failed: %s", redact(err))
                errors["base"] = "invalid_auth"
                await api.close()
            except SoCalGasConnectionError as err:
                _LOGGER.warning("Connection error: %s", redact(err))
                errors["base"] = "cannot_connect"
                await api.close()
            else:
                if any(
                    entry.data.get(CONF_ACCOUNT_NUMBER) == self._account_number
                    for entry in self._async_current_entries()
                ):
                    await api.close()
                    return self.async_abort(reason="already_configured")
                return await self.async_step_account_name()

        return self.async_show_form(
            step_id="credentials",
            data_schema=STEP_CREDENTIALS_SCHEMA,
            errors=errors,
        )

    async def async_step_cookie(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the browser cookie step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            api = SoCalGasAPI(cookie=user_input[CONF_COOKIE])
            try:
                account_info = await api.authenticate()
                self._account_number = account_info.account_number
                self._meter_number = account_info.meter_number
                self._cookie = api.cookie
                self._api = api
            except SoCalGasAuthError as err:
                _LOGGER.warning("Authentication failed: %s", err)
                errors["base"] = "invalid_cookie"
                await api.close()
            except SoCalGasConnectionError as err:
                _LOGGER.warning("Connection error: %s", err)
                errors["base"] = "site_unavailable"
                await api.close()
            else:
                if any(
                    entry.data.get(CONF_ACCOUNT_NUMBER) == self._account_number
                    for entry in self._async_current_entries()
                ):
                    await api.close()
                    return self.async_abort(reason="already_configured")
                return await self.async_step_account_name()

        return self.async_show_form(
            step_id="cookie",
            data_schema=STEP_COOKIE_SCHEMA,
            errors=errors,
            description_placeholders={"login_url": MYACCOUNT_BASE},
        )

    async def async_step_account_name(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle account naming after successful login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._name_errors(user_input[CONF_ACCOUNT_NAME])
            if not errors:
                self._account_name = user_input[CONF_ACCOUNT_NAME]
                return await self.async_step_lookback()

        # Build a default name from the account number
        default_name = f"Gas {self._account_number[-4:]}" if self._account_number else "Home"

        return self.async_show_form(
            step_id="account_name",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_NAME, default=default_name): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "account_number": self._account_number,
                "meter_number": self._meter_number,
            },
        )

    async def async_step_lookback(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how far back to import historical data."""
        if user_input is not None:
            self._lookback_days = int(user_input[CONF_LOOKBACK_DAYS])
            return await self.async_step_finish()

        return self.async_show_form(
            step_id="lookback",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOOKBACK_DAYS, default=365): NumberSelector(
                        NumberSelectorConfig(
                            min=3,
                            max=730,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="days",
                        )
                    ),
                }
            ),
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show confirmation and create the entry."""
        if user_input is not None:
            # Stash the already-authenticated API so the coordinator can
            # reuse it for the first refresh instead of re-authenticating
            # (back-to-back logins trigger SoCal Gas rate limiting).
            if self._api:
                self.hass.data.setdefault(LOGGED_IN_CLIENTS, {})[
                    self._account_number
                ] = self._api
                self._api = None

            if self._cookie:
                login = _cookie_login(self._cookie)
            else:
                login = {
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                    CONF_BROWSERLESS_URL: self._browserless_url,
                }
            return self.async_create_entry(
                title=self._account_name,
                data={
                    CONF_ACCOUNT_NAME: self._account_name,
                    **login,
                    CONF_ACCOUNT_NUMBER: self._account_number,
                    CONF_METER_NUMBER: self._meter_number,
                    CONF_LOOKBACK_DAYS: self._lookback_days,
                },
            )

        return self.async_show_form(
            step_id="finish",
            data_schema=vol.Schema({}),
        )

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the file upload step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                file_id = user_input[CONF_UPLOADED_FILE]
                readings, summary = await self.hass.async_add_executor_job(
                    self._parse_upload, file_id
                )
                if not readings:
                    errors["base"] = "no_data"
                else:
                    return await self.async_step_upload_name(
                        reading_count=len(readings),
                        readings=readings,
                    )
            except Exception:
                _LOGGER.exception("Failed to parse uploaded file")
                errors["base"] = "invalid_file"

        return self.async_show_form(
            step_id="upload",
            data_schema=STEP_UPLOAD_SCHEMA,
            errors=errors,
        )

    async def async_step_upload_name(
        self,
        user_input: dict[str, Any] | None = None,
        reading_count: int = 0,
        readings: list | None = None,
    ) -> ConfigFlowResult:
        """Name the account after file upload."""
        if readings is not None:
            self._upload_readings = readings
            self._upload_reading_count = reading_count

        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._name_errors(user_input[CONF_ACCOUNT_NAME])

        if user_input is not None and not errors:
            self._account_name = user_input[CONF_ACCOUNT_NAME]
            await async_merge_and_import(
                self.hass, self._upload_readings, account_slug(self._account_name)
            )
            _LOGGER.info(
                "Imported %d readings for %s",
                self._upload_reading_count,
                self._account_name,
            )
            return self.async_create_entry(
                title=self._account_name,
                data={
                    CONF_ACCOUNT_NAME: self._account_name,
                    "reading_count": self._upload_reading_count,
                },
            )

        return self.async_show_form(
            step_id="upload_name",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_NAME, default="Home"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when credentials expire."""
        if entry_data.get(CONF_COOKIE):
            return await self.async_step_reauth_cookie()
        return await self.async_step_reauth_confirm()

    async def _finish_reauth(
        self, api: SoCalGasAPI, login: dict[str, Any]
    ) -> ConfigFlowResult:
        """Log in to check the new login details, then store them."""
        reauth_entry = self._get_reauth_entry()
        try:
            account_info = await api.authenticate()
            known_account = reauth_entry.data.get(CONF_ACCOUNT_NUMBER)
            if known_account and known_account != account_info.account_number:
                # Its data would be mixed into this account's history.
                raise _WrongAccount
        except BaseException:
            await api.close()
            raise

        if api.cookie:
            login = {**login, **_cookie_login(api.cookie)}
        # The reloaded entry picks this up instead of logging in again. It may
        # start downloading at once, so only the entry may close it from here on.
        self.hass.data.setdefault(LOGGED_IN_CLIENTS, {})[
            account_info.account_number
        ] = api
        return self.async_update_reload_and_abort(
            reauth_entry,
            data={
                **reauth_entry.data,
                **login,
                CONF_ACCOUNT_NUMBER: account_info.account_number,
                CONF_METER_NUMBER: account_info.meter_number,
            },
        )

    async def async_step_reauth_cookie(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new cookie when the browser session expires."""
        errors: dict[str, str] = {}

        if user_input is not None:
            api = SoCalGasAPI(cookie=user_input[CONF_COOKIE])
            try:
                return await self._finish_reauth(api, {})
            except _WrongAccount:
                errors["base"] = "wrong_account"
            except SoCalGasAuthError:
                errors["base"] = "invalid_cookie"
            except SoCalGasConnectionError:
                errors["base"] = "site_unavailable"

        return self.async_show_form(
            step_id="reauth_cookie",
            data_schema=STEP_COOKIE_SCHEMA,
            errors=errors,
            description_placeholders={"login_url": MYACCOUNT_BASE},
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle re-authentication confirmation."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            browserless_url = user_input.get(
                CONF_BROWSERLESS_URL,
                reauth_entry.data.get(CONF_BROWSERLESS_URL, DEFAULT_BROWSERLESS_URL),
            )
            api = SoCalGasAPI(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                browserless_url=browserless_url,
            )
            try:
                return await self._finish_reauth(
                    api,
                    {
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_BROWSERLESS_URL: browserless_url,
                    },
                )
            except _WrongAccount:
                errors["base"] = "wrong_account"
            except SoCalGasAuthError:
                errors["base"] = "invalid_auth"
            except SoCalGasConnectionError:
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME, default=reauth_entry.data[CONF_USERNAME]
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(
                        CONF_BROWSERLESS_URL,
                        default=reauth_entry.data.get(
                            CONF_BROWSERLESS_URL, DEFAULT_BROWSERLESS_URL
                        ),
                    ): str,
                }
            ),
            errors=errors,
        )

    def _parse_upload(self, file_id: str):
        """Parse an uploaded Green Button ZIP file."""
        with process_uploaded_file(self.hass, file_id) as file_path:
            return parse_green_button_zip(file_path)


class SoCalGasOptionsFlow(OptionsFlowWithReload):
    """Handle options for SoCal Gas."""

    def __init__(self, config_entry):
        """Initialize options flow."""
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show menu with available options."""
        menu_options = ["upload", "settings"]
        # Only show re-download for entries that can log in
        if updates_automatically(self._entry.data):
            menu_options.insert(0, "redownload")
        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
        )

    async def async_step_redownload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle re-download of a date range."""
        from datetime import date, datetime, timedelta, timezone

        errors: dict[str, str] = {}

        if user_input is not None:
            start_date = date.fromisoformat(user_input["start_date"])
            end_date = date.fromisoformat(user_input["end_date"])
            earliest = date.today() - timedelta(days=730)

            if start_date < earliest:
                errors["start_date"] = "date_too_old"
            elif end_date < start_date:
                errors["end_date"] = "end_before_start"
            else:
                start = datetime.combine(
                    start_date, datetime.min.time(), tzinfo=timezone.utc
                )
                end = datetime.combine(
                    end_date, datetime.min.time(), tzinfo=timezone.utc
                )
                if start == end:
                    # A range needs two dates to cover anything. Reach back
                    # rather than forward, which could ask for tomorrow.
                    start -= timedelta(days=1)
                coordinator = self.hass.data[DOMAIN].get(self._entry.entry_id)
                if coordinator:
                    self._entry.async_create_background_task(
                        self.hass,
                        coordinator.async_redownload_range(start, end),
                        f"{DOMAIN}_redownload_{self._entry.entry_id}",
                    )
                return self.async_abort(reason="redownload_started")

        today = date.today()
        earliest = today - timedelta(days=730)
        default_start = (today - timedelta(days=30)).isoformat()
        default_end = today.isoformat()

        return self.async_show_form(
            step_id="redownload",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "start_date", default=default_start
                    ): DateSelector(DateSelectorConfig()),
                    vol.Required(
                        "end_date", default=default_end
                    ): DateSelector(DateSelectorConfig()),
                }
            ),
            errors=errors,
            description_placeholders={
                "earliest_date": earliest.strftime("%B %-d, %Y"),
            },
        )

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle ZIP file upload."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                file_id = user_input[CONF_UPLOADED_FILE]
                readings, summary = await self.hass.async_add_executor_job(
                    self._parse_upload, file_id
                )
                if not readings:
                    errors["base"] = "no_data"
                else:
                    name_slug = account_slug(
                        self._entry.data.get(CONF_ACCOUNT_NAME, "home")
                    )
                    stats = await async_merge_and_import(
                        self.hass, readings, name_slug
                    )
                    _LOGGER.info(
                        "Imported %d readings (%d hours recalculated)",
                        len(readings), len(stats),
                    )
                    return self.async_create_entry(data=self._entry.options)
            except Exception as err:
                _LOGGER.error("Failed to parse uploaded file: %s", err)
                errors["base"] = "invalid_file"

        return self.async_show_form(
            step_id="upload",
            data_schema=STEP_UPLOAD_SCHEMA,
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle settings changes."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self._entry.options,
                    CONF_REFRESH_INTERVAL_HOURS: user_input[
                        CONF_REFRESH_INTERVAL_HOURS
                    ],
                }
            )

        current_interval = max(
            MIN_REFRESH_INTERVAL_HOURS,
            self._entry.options.get(
                CONF_REFRESH_INTERVAL_HOURS, DEFAULT_REFRESH_INTERVAL_HOURS
            ),
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_REFRESH_INTERVAL_HOURS,
                        default=current_interval,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_REFRESH_INTERVAL_HOURS,
                            max=168,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="hours",
                        )
                    ),
                }
            ),
        )

    def _parse_upload(self, file_id: str):
        """Parse an uploaded Green Button ZIP file."""
        with process_uploaded_file(self.hass, file_id) as file_path:
            return parse_green_button_zip(file_path)
