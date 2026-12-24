"""The SoCal Gas integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import (
    CONF_BROWSERLESS_URL,
    CONF_COOKIE,
    CONF_USERNAME,
    DEFAULT_BROWSERLESS_URL,
    DOMAIN,
    updates_automatically,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = []


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entry to a new version."""
    if entry.version == 1:
        _LOGGER.debug("Migrating config entry from version 1 to 2")
        new_data = {**entry.data}
        if entry.data.get(CONF_USERNAME):
            new_data[CONF_BROWSERLESS_URL] = DEFAULT_BROWSERLESS_URL
        hass.config_entries.async_update_entry(entry, data=new_data, version=2)
        _LOGGER.info("Migration to version 2 successful")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SoCal Gas from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Only set up coordinator if a login is configured
    if updates_automatically(entry.data):
        from .coordinator import SoCalGasCoordinator

        coordinator = SoCalGasCoordinator(hass, entry)
        hass.data[DOMAIN][entry.entry_id] = coordinator

        # The coordinator needs at least one listener to schedule recurring
        # updates. Since this integration has no entity platforms (data goes
        # straight to long-term statistics), we add a no-op listener.
        entry.async_on_unload(coordinator.async_add_listener(lambda: None))

        if entry.data.get(CONF_COOKIE):
            from .keepalive import SessionKeepAlive

            SessionKeepAlive(hass, entry, coordinator).start()

        # A login plus a long import can take minutes, so neither the config
        # flow nor HA startup may wait for it. Cancelled if the entry unloads.
        def start_refresh(_now=None) -> None:
            entry.async_create_background_task(
                hass, coordinator.async_refresh(), f"{DOMAIN}_first_refresh"
            )

        # Restarting HA is no reason to log in again before the next refresh
        # is due.
        if wait := coordinator.time_until_due():
            entry.async_on_unload(
                async_call_later(hass, wait, callback(start_refresh))
            )
        else:
            start_refresh()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True
