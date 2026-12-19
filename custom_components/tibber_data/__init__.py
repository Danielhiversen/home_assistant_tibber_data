"""Tibber data."""
from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from typing import cast

import tibber
import voluptuous as vol
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, PLATFORMS
from .data_coordinator import TibberDataCoordinator

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.Schema(
            {
                vol.Optional(CONF_EMAIL): cv.string,
                vol.Optional(CONF_PASSWORD): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


@dataclass(slots=True)
class TibberDataRuntimeData:
    """Runtime data stored on the tibber_data config entry."""

    client: tibber.Tibber
    coordinators: dict[str, TibberDataCoordinator]


async def _async_get_tibber_connection(hass: HomeAssistant):
    """Return the pyTibber connection owned by the core Tibber integration.

    Up to HA 2025.12 the connection was published as ``hass.data["tibber"]``.
    Since the OAuth migration (core PR #156690, released in 2026.1) the client
    lives on the loaded core config entry's ``runtime_data``. Support all
    known shapes so this integration survives further core changes.
    """
    connection = hass.data.get("tibber")
    if connection is not None:
        return connection

    entries = [
        entry
        for entry in hass.config_entries.async_entries("tibber")
        if entry.state is ConfigEntryState.LOADED
    ]
    if not entries:
        return None

    runtime = entries[0].runtime_data
    if runtime is None:
        return None

    if hasattr(runtime, "async_get_client"):
        connection = runtime.async_get_client(hass)
        if inspect.isawaitable(connection):
            connection = await connection
        if connection is not None:
            return connection

    return getattr(runtime, "tibber_connection", None) or getattr(
        runtime, "_client", None
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Import an existing YAML configuration into a config entry.

    This function never fails: Core only creates the "Invalid config"
    notification when a component's YAML setup returns False or raises.
    """
    if domain_config := config.get(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data=dict(domain_config),
            )
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up tibber_data from a config entry."""
    client = await _async_get_tibber_connection(hass)
    if client is None:
        # Config entries retry automatically with backoff. No "Invalid
        # config" notification and no manual restart/reload needed.
        raise ConfigEntryNotReady("Core Tibber integration is not ready yet")

    coordinators: dict[str, TibberDataCoordinator] = {}
    for home in client.get_homes(only_active=True):
        home = cast(tibber.TibberHome, home)
        if not home.info:
            for attempt in range(20):
                try:
                    await home.update_info()
                except Exception:  # pylint: disable=broad-exception-caught
                    _LOGGER.exception("Error fetching Tibber home info")
                    if attempt == 19:
                        raise ConfigEntryNotReady("Tibber home info unavailable")
                    await asyncio.sleep(min(60, 2**attempt))
                else:
                    break

        coordinator = TibberDataCoordinator(
            hass,
            home,
            client,
            entry.data.get(CONF_EMAIL),
            entry.data.get(CONF_PASSWORD),
        )
        await coordinator.async_config_entry_first_refresh()
        coordinators[home.home_id] = coordinator

    entry.runtime_data = TibberDataRuntimeData(client=client, coordinators=coordinators)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a tibber_data config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    entry.runtime_data = None
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry after an option change."""
    await hass.config_entries.async_reload(entry.entry_id)
