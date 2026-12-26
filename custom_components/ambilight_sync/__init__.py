"""Ambilight Sync integration."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_VERSION, CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .config_model import CONF_PROFILE_CONFIG, profile_config_from_entry
from .const import CONF_SYSTEM, DOMAIN
from .frontend import async_register_frontend
from .manager import AmbilightSyncManager
from .room_store import async_room_store, complete_transaction
from .services import async_register_services
from .websocket import async_register_websocket

PLATFORMS = [Platform.SWITCH, Platform.NUMBER, Platform.SELECT]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up global sidebar, websocket and service pieces once."""
    hass.data.setdefault(DOMAIN, {})
    async_register_websocket(hass)
    await async_register_frontend(hass)
    await async_register_services(hass)

    async def close_managers() -> None:
        managers = tuple(hass.data[DOMAIN].values())
        await asyncio.gather(*(
            manager.async_shutdown() for manager in managers
            if isinstance(manager, AmbilightSyncManager)
        ))

    hass.async_add_shutdown_job(HassJob(close_managers))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Ambilight Sync from a config entry."""
    data: dict[str, Any] = dict(entry.data)
    system = dict(data.get(CONF_SYSTEM, {}))
    await async_room_store(hass)

    # First load after upgrading from the flat configuration automatically
    # creates one Default preset. TV credentials remain in entry.data untouched.
    profile_config = profile_config_from_entry(entry)
    saved_profile = deepcopy(profile_config)
    for preset in saved_profile["presets"].values():
        preset["rendering"].pop("room", None)
    if entry.options.get(CONF_PROFILE_CONFIG) != saved_profile:
        options = dict(entry.options)
        options[CONF_PROFILE_CONFIG] = saved_profile
        hass.config_entries.async_update_entry(entry, options=options)

    manager = AmbilightSyncManager(
        hass,
        entry=entry,
        host=data[CONF_HOST],
        api_version=int(data[CONF_API_VERSION]),
        system=system,
        username=data.get(CONF_USERNAME),
        password=data.get(CONF_PASSWORD),
        profile_config=profile_config,
    )

    managers = hass.data.setdefault(DOMAIN, {})
    managers[entry.entry_id] = manager
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await _close_entry_manager(hass, entry)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Ambilight Sync."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await _close_entry_manager(hass, entry)
    return unloaded


async def _close_entry_manager(hass: HomeAssistant, entry: ConfigEntry) -> None:
    managers = hass.data.get(DOMAIN, {})
    if (manager := managers.get(entry.entry_id)) is not None:
        # Other entries still need to see the light claims until teardown ends.
        try:
            await manager.async_shutdown()
        finally:
            if managers.get(entry.entry_id) is manager and manager._closed:
                managers.pop(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove geometry owned by this entry and retain shared lamp positions."""
    await _close_entry_manager(hass, entry)
    domain_data = hass.data.get(DOMAIN, {})
    domain_data.get("_profile_locks", {}).pop(entry.entry_id, None)
    domain_data.get("_profile_revisions", {}).pop(entry.entry_id, None)
    store = await async_room_store(hass)
    async with store.lock:
        data = deepcopy(store.data)
        data["tvs"].pop(entry.entry_id, None)
        data["migration"] = [item for item in data["migration"] if item["entry_id"] != entry.entry_id]
        if data != store.data:
            await complete_transaction(store.commit(data))
