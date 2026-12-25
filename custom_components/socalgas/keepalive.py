"""Keeps the browser session behind a cookie login from going idle."""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import SessionCheck, SessionState
from .const import CONF_SESSION_LAST_OK, CONF_SESSION_STARTED, DOMAIN

if TYPE_CHECKING:
    from .coordinator import SoCalGasCoordinator

_LOGGER = logging.getLogger(__name__)

FIRST_CHECK = timedelta(seconds=45)
# The site seems to end a session after 10 minutes without contact (its own pages
# refresh every 9), so this leaves time to retry a failed check.
INTERVAL = timedelta(minutes=5)
JITTER_SECONDS = 30
# A session that seems to have ended gets one more chance
RECHECK = timedelta(minutes=2)
# While the site is down or limiting requests: 1, 2, 4 and so on to 60 minutes
FIRST_RETRY = timedelta(minutes=1)
MAX_BACKOFF = timedelta(minutes=60)
WARN_AFTER_FAILURES = 6
# How often the time of the last good check is written to disk
SAVE_LAST_OK_EVERY = timedelta(hours=1)


class SessionKeepAlive:
    """Contacts SoCal Gas regularly so that the session stays in use.

    It never asks for a new cookie. The next update does that, so that nobody
    is asked before a cookie is needed, or because a check was misread.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, coordinator: SoCalGasCoordinator
    ) -> None:
        """Initialize the keep-alive."""
        self.hass = hass
        self.entry = entry
        self._coordinator = coordinator
        self._last_ok = self._saved_time(CONF_SESSION_LAST_OK)
        self._longest_gap = timedelta(0)
        self._failures = 0
        self._seems_ended = False
        self._cancel_timer: CALLBACK_TYPE | None = None

    @callback
    def start(self) -> None:
        """Start checking, until the entry unloads."""
        self.entry.async_on_unload(self._stop)
        self._schedule(FIRST_CHECK)

    @callback
    def _stop(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    def _schedule(self, delay: timedelta) -> None:
        self._cancel_timer = async_call_later(
            self.hass, delay, HassJob(self._tick, cancel_on_shutdown=True)
        )

    @callback
    def _tick(self, _now: datetime) -> None:
        self._cancel_timer = None
        # Cancelled if the entry unloads
        self.entry.async_create_background_task(
            self.hass, self._run(), f"{DOMAIN}_keep_alive"
        )

    async def _run(self) -> None:
        try:
            delay = self._handle(await self._coordinator.async_refresh_session())
        except Exception:
            _LOGGER.exception("Unexpected error while keeping the session alive")
            delay = INTERVAL
        if delay:
            self._schedule(delay)

    def _handle(self, check: SessionCheck) -> timedelta | None:
        """Record a check. Returns when to do the next, or None to stop."""
        if check.state is SessionState.ALIVE:
            self._record_success()
            return INTERVAL + timedelta(
                seconds=random.uniform(-JITTER_SECONDS, JITTER_SECONDS)
            )

        if check.state is SessionState.ENDED:
            if not self._seems_ended:
                self._seems_ended = True
                return RECHECK
            self._report_end(check)
            return None

        self._failures += 1
        if self._failures == WARN_AFTER_FAILURES:
            _LOGGER.warning(
                "Could not keep the SoCal Gas session alive %d times in a row (%s)",
                self._failures,
                check.detail,
            )
        return min(FIRST_RETRY * 2 ** min(self._failures - 1, 6), MAX_BACKOFF)

    def _record_success(self) -> None:
        now = dt_util.utcnow()
        if self._last_ok:
            self._longest_gap = max(self._longest_gap, now - self._last_ok)
        self._last_ok = now
        self._failures = 0
        self._seems_ended = False
        saved = self._saved_time(CONF_SESSION_LAST_OK)
        if saved is None or now - saved >= SAVE_LAST_OK_EVERY:
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, CONF_SESSION_LAST_OK: now.isoformat()},
            )

    def _report_end(self, check: SessionCheck) -> None:
        """Log what is needed to tell an idle timeout from a fixed limit."""
        now = dt_util.utcnow()
        started = self._saved_time(CONF_SESSION_STARTED)
        _LOGGER.warning(
            "The SoCal Gas session has ended. Age: %s. Last confirmed: %s ago. "
            "Longest time between checks: %s. Failed checks before this: %d. "
            "Answer: %s. The next update will ask for a new cookie",
            _duration(now - started) if started else "unknown",
            _duration(now - self._last_ok) if self._last_ok else "unknown",
            _duration(self._longest_gap),
            self._failures,
            check.detail,
        )

    def _saved_time(self, key: str) -> datetime | None:
        return dt_util.parse_datetime(self.entry.data.get(key, ""))


def _duration(value: timedelta) -> str:
    minutes = int(value.total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"
