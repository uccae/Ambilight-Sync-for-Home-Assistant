"""Preset selector for Home Assistant cards and automations."""

from collections import Counter

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import ServiceValidationError

from .config_model import profile_config_from_entry
from .const import DOMAIN
from .entity import AmbilightSyncEntity
from .manager import LightOwnershipError
from .profile_store import profile_lock, store_profile_locked


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([AmbilightPresetSelect(entry, hass.data[DOMAIN][entry.entry_id])])


def _preset_options(names):
    counts = Counter(names.values())
    reserved = set(names.values())
    options = {}
    for preset_id, name in names.items():
        label = name
        if counts[name] > 1:
            label = f"{name} ({preset_id})"
            while label in reserved or label in options:
                label += " ·"
        options[label] = preset_id
    return options


class AmbilightPresetSelect(AmbilightSyncEntity, SelectEntity):
    _attr_translation_key = "control_preset"
    _attr_should_poll = False

    def __init__(self, entry, manager):
        super().__init__(entry, manager)
        self._attr_unique_id = f"{entry.entry_id}_control_preset"

    @property
    def options(self):
        return list(_preset_options(self.manager.preset_names))

    @property
    def current_option(self):
        return next((label for label, key in _preset_options(self.manager.preset_names).items()
                     if key == self.manager.active_preset_id), None)

    async def async_select_option(self, option):
        # Resolve against the presented list, then revalidate the identity while
        # holding the same lock as panel saves and NumberEntity writes.
        preset_id = _preset_options(self.manager.preset_names).get(option)
        async with profile_lock(self.hass, self.entry.entry_id):
            profile = profile_config_from_entry(self.entry)
            if preset_id not in profile["presets"]:
                raise ServiceValidationError("Preset no longer exists")
            if profile["active_preset"] == preset_id:
                return
            profile["active_preset"] = preset_id
            try:
                await store_profile_locked(self.hass, self.entry, profile)
            except LightOwnershipError as exc:
                raise ServiceValidationError(str(exc)) from exc
