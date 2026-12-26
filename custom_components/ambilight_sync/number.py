"""Compatibility controls for the active preset's color settings."""

import math

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.exceptions import ServiceValidationError

from .config_model import profile_config_from_entry
from .const import CONF_BRIGHTNESS, CONF_INTENSITY, CONF_SATURATION, DOMAIN
from .entity import AmbilightSyncEntity
from .profile_store import profile_lock, store_profile_locked

CONTROLS = {
    CONF_BRIGHTNESS: (10, 100, 5, PERCENTAGE, "mdi:brightness-6"),
    "gamma": (0.5, 3, 0.05, None, None),
    CONF_INTENSITY: (50, 400, 1, PERCENTAGE, None),
    CONF_SATURATION: (0, 150, 5, PERCENTAGE, "mdi:invert-colors"),
}


async def async_setup_entry(hass, entry, async_add_entities):
    manager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([AmbilightControlNumber(entry, manager, key) for key in CONTROLS])


class AmbilightControlNumber(AmbilightSyncEntity, NumberEntity):
    _attr_should_poll = False
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry, manager, key):
        super().__init__(entry, manager)
        self._key = key
        self._attr_translation_key = f"control_{key}"
        self._attr_unique_id = f"{entry.entry_id}_{self._attr_translation_key}"
        (self._attr_native_min_value, self._attr_native_max_value, self._attr_native_step,
         self._attr_native_unit_of_measurement, self._attr_icon) = CONTROLS[key]

    @property
    def native_value(self):
        settings = self.manager.global_settings
        if self._key == "gamma":
            return settings["lab"]["calibration_settings"]["gamma"]
        return settings[self._key]

    async def async_set_native_value(self, value):
        if not math.isfinite(value) or not self.native_min_value <= value <= self.native_max_value:
            raise ServiceValidationError("Value is outside the Ambilight Sync slider range")
        async with profile_lock(self.hass, self.entry.entry_id):
            profile = profile_config_from_entry(self.entry)
            settings = profile["presets"][profile["active_preset"]]["global"]
            values = settings
            enabled = False
            if self._key == "gamma":
                lab = settings["lab"]
                values = lab["calibration_settings"]
                enabled = value != 1 and not lab["calibration_enabled"]
                if enabled:
                    lab["calibration_enabled"] = True
            if values[self._key] == value and not enabled:
                return
            values[self._key] = value
            await store_profile_locked(self.hass, self.entry, profile)
