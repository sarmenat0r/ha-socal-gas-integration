"""DataUpdateCoordinator for SoCal Gas integration."""
from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from datetime import datetime, timedelta, timezone

from homeassistant.components.persistent_notification import (
    async_create,
    async_dismiss,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import (
    AccountInfo,
    SessionCheck,
    SoCalGasAPI,
    SoCalGasAuthError,
    SoCalGasConnectionError,
    SoCalGasSessionExpired,
)
from .const import (
    CONF_ACCOUNT_NUMBER,
    CONF_BROWSERLESS_URL,
    CONF_COOKIE,
    CONF_LAST_UPDATE,
    CONF_LOOKBACK_DAYS,
    CONF_PASSWORD,
    CONF_REFRESH_INTERVAL_HOURS,
    CONF_USERNAME,
    DEFAULT_REFRESH_INTERVAL_HOURS,
    DOMAIN,
    LOGGED_IN_CLIENTS,
    MIN_REFRESH_INTERVAL_HOURS,
    PACIFIC,
    redact,
    updates_automatically,
)
from .green_button_parser import drop_unpublished_hours, parse_green_button_xml
from .statistics import account_slug, async_merge_and_import

_LOGGER = logging.getLogger(__name__)

# Green Button API returns at most ~31 days per request
CHUNK_DAYS = 30
CHUNK_PAUSE_SECONDS = 5  # rate-limit protection

CONF_INITIAL_IMPORT_DONE = "initial_import_done"
MAX_REFRESH_DAYS = 730  # as far back as SoCal Gas data can be requested

# Part of the message browser.py returns when the login form is rejected.
LOGIN_REJECTED = "check your username and password"


class SoCalGasCoordinator(DataUpdateCoordinator):
    """Coordinator that fetches SoCal Gas data daily."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        interval_hours = max(
            MIN_REFRESH_INTERVAL_HOURS,
            entry.options.get(
                CONF_REFRESH_INTERVAL_HOURS, DEFAULT_REFRESH_INTERVAL_HOURS
            ),
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(hours=interval_hours),
        )
        self.entry = entry
        self._api: SoCalGasAPI | None = None
        self._download_lock = asyncio.Lock()
        # Held while the site may be replacing the saved cookies. Taken inside
        # the download lock, never around it: a long download would otherwise
        # hold up the keep-alive.
        self._cookie_lock = asyncio.Lock()

    def _logged_in_clients(self) -> dict[str, SoCalGasAPI]:
        """Return the clients config flows have left for a first refresh."""
        return self.hass.data.setdefault(LOGGED_IN_CLIENTS, {})

    def time_until_due(self) -> timedelta | None:
        """Return how long the next refresh can wait, or None if it is due now."""
        last_update = dt_util.parse_datetime(
            self.entry.data.get(CONF_LAST_UPDATE, "")
        )
        if (
            last_update is None
            or not self.entry.data.get(CONF_INITIAL_IMPORT_DONE)
            or self.entry.data.get(CONF_ACCOUNT_NUMBER) in self._logged_in_clients()
        ):
            return None
        elapsed = dt_util.utcnow() - last_update
        if timedelta(0) <= elapsed < self.update_interval:
            return self.update_interval - elapsed
        return None

    def _new_client(self) -> SoCalGasAPI:
        """Create a client that logs in the way this entry was set up."""
        data = self.entry.data
        return SoCalGasAPI(
            data.get(CONF_USERNAME, ""),
            data.get(CONF_PASSWORD, ""),
            browserless_url=data.get(CONF_BROWSERLESS_URL),
            cookie=data.get(CONF_COOKIE),
        )

    async def _log_in(self, api: SoCalGasAPI) -> AccountInfo:
        """Log in, keeping any cookies the site updates for the next login."""
        async with self._cookie_lock:
            used = self.entry.data.get(CONF_COOKIE)
            if used:
                # They may have been updated since this client was created
                api.cookie = used
            try:
                return await api.authenticate()
            finally:
                self._save_cookie(api, used)

    async def async_refresh_session(self) -> SessionCheck:
        """Keep the browser session in use, and keep any cookies it updates."""
        async with self._cookie_lock:
            api = self._new_client()
            used = self.entry.data.get(CONF_COOKIE)
            try:
                return await api.refresh_session()
            finally:
                self._save_cookie(api, used)
                await api.close()

    def _save_cookie(self, api: SoCalGasAPI, used: str | None) -> None:
        """Save updated cookies, unless a new one was entered in the meantime."""
        if used and api.cookie and self.entry.data.get(CONF_COOKIE) == used:
            # Does nothing if they are unchanged
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_COOKIE: api.cookie}
            )

    async def _async_update_data(self) -> dict:
        """Fetch new data from SoCal Gas.

        On first run after setup, imports historical data based on
        lookback_days. On all subsequent runs (including after restarts),
        fetches from 20 days before the latest stored hour.
        """
        if not updates_automatically(self.entry.data):
            raise UpdateFailed("No credentials configured")

        async with self._download_lock:
            try:
                return await self._do_update()
            except Exception as err:
                # Later refreshes retry quietly, but someone is waiting for the
                # first import.
                if not self.entry.data.get(CONF_INITIAL_IMPORT_DONE):
                    self._notify_failure("Import", err)
                raise

    async def _do_update(self) -> dict:
        """Run the actual update (must be called under _download_lock)."""
        # Reuse the already-authenticated API from the config flow if
        # available, to avoid a second login that triggers rate limiting.
        pending_api = self._logged_in_clients().pop(
            self.entry.data.get(CONF_ACCOUNT_NUMBER), None
        )
        if pending_api:
            _LOGGER.info("Reusing authenticated API from config flow")
            api = pending_api
        else:
            _LOGGER.info("Creating new API session, will authenticate")
            api = self._new_client()
        try:
            if not pending_api:
                _LOGGER.info("Authenticating with SoCal Gas...")
                try:
                    await self._log_in(api)
                    _LOGGER.info("Authentication successful")
                except SoCalGasAuthError as err:
                    message = redact(err)
                    _LOGGER.error("Authentication failed: %s", message)
                    err_msg = message.lower()
                    if "interstitial" in err_msg or "confirm account" in err_msg:
                        async_create(
                            self.hass,
                            "SoCal Gas requires you to confirm account "
                            "information before data can be downloaded. "
                            "Please log in to socalgas.com in a browser, "
                            "address the popup, then restart the integration.",
                            title="SoCal Gas: Action Required",
                            notification_id="socalgas_interstitial",
                        )
                    # "from None": the original error may contain the
                    # Browserless token, and HA logs chained tracebacks.
                    if LOGIN_REJECTED in err_msg or isinstance(
                        err, SoCalGasSessionExpired
                    ):
                        # Prompts for a new login and stops retrying.
                        raise ConfigEntryAuthFailed(message) from None
                    raise UpdateFailed(message) from None
                except SoCalGasConnectionError as err:
                    message = redact(err)
                    _LOGGER.error("Connection error during auth: %s", message)
                    raise UpdateFailed(message) from None

            # The API takes calendar dates, so these must be Pacific: in UTC,
            # every evening would already be tomorrow.
            end_date = dt_util.now(PACIFIC)
            initial_import_done = self.entry.data.get(
                CONF_INITIAL_IMPORT_DONE, False
            )

            if not initial_import_done:
                lookback = self.entry.data.get(CONF_LOOKBACK_DAYS, 3)
                start_date = end_date - timedelta(days=lookback)
                _LOGGER.info(
                    "Initial import: %d day lookback (%s to %s)",
                    lookback, start_date.date(), end_date.date(),
                )
            else:
                # Dynamic refresh: fetch from the latest statistic in HA
                # (minus 20 day overlap to cover SoCal Gas cost backfill lag),
                # capped at MAX_REFRESH_DAYS
                last_stat = await self._get_latest_statistic_time()
                if last_stat:
                    start_date = last_stat.astimezone(PACIFIC) - timedelta(days=20)
                    earliest = end_date - timedelta(days=MAX_REFRESH_DAYS)
                    if start_date < earliest:
                        start_date = earliest
                    days_back = (end_date - start_date).days
                    _LOGGER.info(
                        "Refresh: %d days (%s to %s), "
                        "latest stat was %s",
                        days_back, start_date.date(), end_date.date(),
                        last_stat.date(),
                    )
                else:
                    start_date = end_date - timedelta(days=3)
                    _LOGGER.info(
                        "Refresh: no existing stats found, "
                        "fetching last 3 days",
                    )

            total_readings = await self._download_range(
                api, start_date, end_date
            )

            # If there was nothing to import yet, the full lookback is tried
            # again next time.
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={
                    **self.entry.data,
                    CONF_INITIAL_IMPORT_DONE: bool(
                        initial_import_done or total_readings
                    ),
                    CONF_LAST_UPDATE: dt_util.utcnow().isoformat(),
                },
            )

            return {
                "last_update": end_date.isoformat(),
                "readings_count": total_readings,
            }
        finally:
            await api.close()

    def _name_slug(self) -> str:
        """Return the name slug for this entry."""
        return account_slug(self.entry.data.get("account_name", "home"))

    def _notify_failure(self, label: str, err: Exception) -> None:
        """Tell the user that a download they are waiting for failed."""
        async_create(
            self.hass,
            f"{label} failed: {redact(err)}",
            title=f"SoCal Gas {label}",
            notification_id=self._notification_id(label),
        )

    def _notification_id(self, label: str) -> str:
        """Return the ID shared by progress and failure notifications."""
        label_slug = label.lower().replace(" ", "_")
        return f"{DOMAIN}_{label_slug}_{self._name_slug()}"

    async def _get_latest_statistic_time(self) -> datetime | None:
        """Query HA recorder for the latest statistic timestamp."""
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            get_last_statistics,
        )

        statistic_id = f"{DOMAIN}:gas_consumption_{self._name_slug()}"

        result = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, False, {"start"}
        )
        if result and statistic_id in result and result[statistic_id]:
            row = result[statistic_id][0]
            ts = row["start"]
            if isinstance(ts, (int, float)):
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            return ts
        return None

    async def async_redownload_range(
        self, start_date: datetime, end_date: datetime
    ) -> None:
        """Re-download a specific date range on demand."""
        _LOGGER.info(
            "Redownload requested: %s to %s",
            start_date.date(), end_date.date(),
        )
        if not updates_automatically(self.entry.data):
            _LOGGER.error("Cannot redownload: no credentials configured")
            return

        async with self._download_lock:
            api = self._new_client()
            try:
                await self._log_in(api)
                await self._download_range(
                    api, start_date, end_date, label="Re-download",
                )
            except (
                SoCalGasAuthError,
                SoCalGasConnectionError,
                UpdateFailed,
            ) as err:
                _LOGGER.error("Redownload failed: %s", redact(err))
                self._notify_failure("Re-download", err)
                if isinstance(err, SoCalGasSessionExpired):
                    self.entry.async_start_reauth(self.hass)
            except Exception as err:
                _LOGGER.exception("Unexpected error during redownload")
                self._notify_failure("Re-download", err)
            finally:
                await api.close()

    async def _download_range(
        self,
        api: SoCalGasAPI,
        start_date: datetime,
        end_date: datetime,
        label: str = "Import",
    ) -> int:
        """Download and import a range, then clear its progress notification.

        The notification goes away however this ends, including cancellation.
        """
        try:
            return await self._download_and_import(api, start_date, end_date, label)
        finally:
            async_dismiss(self.hass, self._notification_id(label))

    async def _download_and_import(
        self,
        api: SoCalGasAPI,
        start_date: datetime,
        end_date: datetime,
        label: str,
    ) -> int:
        """Download and import data in chunks. Returns total readings.

        Downloads all chunks first, deduplicates readings by hour,
        then computes cumulative sums once over the complete dataset.
        This prevents sum discontinuities caused by overlapping data
        between adjacent API chunks.
        """
        name_slug = self._name_slug()
        chunk_start = start_date

        # Calculate total chunks for progress notifications
        total_days = (end_date - start_date).days
        total_chunks = max(1, (total_days + CHUNK_DAYS - 1) // CHUNK_DAYS)
        chunk_num = 0
        notification_id = self._notification_id(label)

        # Phase 1: Download all chunks, collecting raw readings
        all_readings = []

        while chunk_start < end_date:
            chunk_num += 1
            chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS), end_date)

            _LOGGER.info(
                "Downloading chunk %d/%d: %s to %s",
                chunk_num, total_chunks, chunk_start.date(), chunk_end.date(),
            )

            async_create(
                self.hass,
                f"Downloading data: chunk {chunk_num} of {total_chunks}\n"
                f"({chunk_start.strftime('%b %d, %Y')} – "
                f"{chunk_end.strftime('%b %d, %Y')})",
                title=f"SoCal Gas {label}",
                notification_id=notification_id,
            )

            try:
                zip_bytes = await api.download_green_button(
                    chunk_start, chunk_end
                )
            except (SoCalGasAuthError, SoCalGasConnectionError) as err:
                # An auth error here means the token expired, not that the
                # password is wrong, so the next refresh simply logs in again.
                raise UpdateFailed(str(err)) from err

            try:
                xml_content = self._extract_xml_from_zip(zip_bytes)
                readings, summary = parse_green_button_xml(xml_content)
            except Exception as err:
                raise UpdateFailed(
                    f"Failed to parse downloaded data: {err}"
                ) from err

            if readings:
                _LOGGER.info(
                    "Chunk %d/%d: %d readings (%s to %s)",
                    chunk_num, total_chunks, len(readings),
                    readings[0].start.date(), readings[-1].start.date(),
                )
                all_readings.extend(readings)
            else:
                _LOGGER.info(
                    "Chunk %d/%d: no data returned for %s to %s",
                    chunk_num, total_chunks,
                    chunk_start.date(), chunk_end.date(),
                )

            chunk_start = chunk_end

            # Rate-limit protection: pause between chunks (not after last)
            if chunk_start < end_date:
                await asyncio.sleep(CHUNK_PAUSE_SECONDS)

        # Phase 2: Deduplicate downloaded readings by hour
        hour_map: dict[datetime, object] = {}
        for r in all_readings:
            key = r.start.replace(minute=0, second=0, microsecond=0)
            hour_map[key] = r
        unique_readings = drop_unpublished_hours(
            sorted(hour_map.values(), key=lambda r: r.start)
        )
        if not unique_readings:
            _LOGGER.info("No readings in downloaded data")
            return 0

        dupes = len(all_readings) - len(hour_map)
        if dupes > 0:
            _LOGGER.info(
                "Deduplicated %d overlapping readings (kept %d unique)",
                dupes, len(hour_map),
            )

        # Phase 3: Merge with existing data, recompute sums and import
        async_create(
            self.hass,
            f"Importing {len(unique_readings)} readings...",
            title=f"SoCal Gas {label}",
            notification_id=notification_id,
        )
        stats = await async_merge_and_import(self.hass, unique_readings, name_slug)

        _LOGGER.info(
            "Final sums: usage=%.2f ft³, cost=$%.4f",
            stats[-1].usage_sum, stats[-1].cost_sum,
        )

        _LOGGER.info(
            "%s complete: %d new readings + %d existing merged (%s to %s)",
            label, len(unique_readings),
            len(stats) - len(unique_readings),
            stats[0].start.date(),
            stats[-1].start.date(),
        )

        return len(unique_readings)

    @staticmethod
    def _extract_xml_from_zip(zip_bytes: bytes) -> str:
        """Extract the first XML file from ZIP bytes."""
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            xml_files = [n for n in zf.namelist() if n.endswith(".xml")]
            if not xml_files:
                raise ValueError("No XML file found in downloaded ZIP")
            with zf.open(xml_files[0]) as f:
                return f.read().decode("utf-8")
