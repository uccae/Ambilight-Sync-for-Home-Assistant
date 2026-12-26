"""Runtime synchronization engine for Ambilight Sync."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
from random import uniform
from time import monotonic, perf_counter
from typing import Any
from weakref import WeakValueDictionary

from haphilipsjs import AutenticationFailure, ConnectionFailure, GeneralFailure, PhilipsTV
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_TRANSITION,
    DOMAIN as LIGHT_DOMAIN,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, Context, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .color import (
    RGB,
    ColorFrame,
    SpatialFrame,
    WeightedSamples,
    adjust_saturation,
    color_distance,
    color_from_samples,
    decode_frame,
    extract_tv_preview,
    extract_zone_samples,
    stabilized_color,
    output_brightness,
    output_luminance_percent,
    payload_is_all_zero,
    rec709_luminance_percent,
    smooth_rgb,
    spatial_geometry,
)
from .config_model import (
    active_preset,
    effective_settings,
    normalize_profile_config,
)
from .ambient import (AMBIENT_BOOLEANS, AMBIENT_CHOICES, AMBIENT_RANGES,
                      AmbientRenderer, AmbientResult, normalize_rendering)
from .diagnostics import COLOR_TEST_SECONDS, diagnostic_frame
from .capabilities import command_data, light_capabilities, snapshot_data
from .room_store import complete_transaction, get_room_store
from .inactivity import InactivityState
from .lab import LabRuntime
from .dynamics import SceneDynamics, AutoResponse
from .effects import EffectRuntime
from .lab_colors import snapshot_light
from .external import changed as light_changed, matches as report_matches
from .connection import COLOR_TRANSPORT, close_client, recover_connection
from .const import (
    BLACK_HYSTERESIS_PERCENT,
    CONF_BLACK_HOLD,
    CONF_BLACK_THRESHOLD,
    CONF_BRIGHTNESS,
    CONF_INTENSITY,
    CONF_NEUTRAL_STRENGTH,
    CONF_NEUTRAL_NOISE_FLOOR,
    CONF_COLOR_MODE,
    CONF_CORNER_INFLUENCE,
    CONF_FADE_TO_BLACK,
    CONF_MINIMUM_BRIGHTNESS,
    CONF_OFF_DELAY,
    CONF_POLL_RATE,
    CONF_POSITION_MODE,
    CONF_POSITION_X,
    CONF_POSITION_Y,
    CONF_POSITION_FALLOFF,
    CONF_RESTORE_ON_STOP,
    CONF_INACTIVITY_MODE, CONF_INACTIVITY_TIMEOUT, CONF_INACTIVE_POLL_RATE,
    CONF_RESTORE_ON_INACTIVITY, CONF_RESTORE_TRANSITION,
    CONF_SCENE_CUT_THRESHOLD,
    CONF_SCENE_CUT_TRANSITION,
    CONF_SATURATION,
    CONF_SMOOTHING,
    CONF_SOURCE,
    CONF_THRESHOLD,
    CONF_TRANSITION,
    CONF_UPDATE_RATE,
    MAX_UPDATE_RATE,
    MIN_UPDATE_RATE,
    POSITION_MODE_SPATIAL,
    RATE_WINDOW_SECONDS,
    SOURCE_MEASURED,
    SOURCE_PROCESSED,
    STUCK_PROCESSED_SECONDS,
    ZONE_ALL,
)

_LOGGER = logging.getLogger(__name__)
_IDENTIFY_LEASE_SECONDS = 15.0
_TV_RECOVER_AFTER_FAILURES = 3
_TV_RECOVER_INTERVAL = 15.0
_TV_CLOSE_TIMEOUT = 1.0
_TV_REQUEST_TIMEOUT = 8.0
_LIGHT_CALL_TIMEOUT = 8.0
_LIGHT_LOCK_TIMEOUT = 10.0
_STUCK_DIAGNOSTIC_RETRY_SECONDS = 30.0


@dataclass(slots=True)
class LightSnapshot:
    state: str
    attributes: dict[str, Any]


@dataclass(slots=True, frozen=True)
class LightCommand:
    """Latest desired state for one light."""

    on: bool
    rgb: RGB | None = (0, 0, 0)
    brightness: int = 0
    transition: float = 0.0
    adaptive_transition: bool = False
    scene_transition: bool = False


@dataclass(slots=True)
class QueuedLightCommand:
    command: LightCommand
    queued_at: float
    received_at: float | None


@dataclass(slots=True)
class ZoneSamples:
    samples: dict[str, WeightedSamples]
    colors: dict[tuple[str, str], RGB | None]
    luminance: dict[str, float]


class LightOwnershipError(ValueError):
    """The selected lights already belong to another active Sync session."""


class AmbilightSyncManager:
    """Synchronize Ambilight to configured lights using latest-wins workers."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry: ConfigEntry,
        host: str,
        api_version: int,
        system: dict[str, Any],
        username: str | None,
        password: str | None,
        profile_config: dict[str, Any],
        diagnostic: bool = False,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self.host = host
        self.system = system
        self._diagnostic = diagnostic

        secured_transport = (
            system.get("featuring", {})
            .get("systemfeatures", {})
            .get("secured_transport")
            in (True, "true")
        )
        # Retain constructor settings for a fresh connection after repeated
        # failures. No broad PhilipsTV.update() sweep or private cache mutation.
        self._tv_client_options = {
            "host": host,
            "api_version": api_version,
            "secured_transport": secured_transport,
            "username": username,
            "password": password,
            "system": system,
        }
        self._read_transport = entry.data.get(COLOR_TRANSPORT)
        self._tv_failures = 0
        self._tv_reconnects = 0
        self._tv_reconnect_at = 0.0
        self._connection_state = "idle"
        self._last_tv_success: str | None = None
        self._recovery_task: asyncio.Task | None = None
        self._discovery_next_at = 0.0
        self._connection_epoch = 0
        self._recovery_ready = asyncio.Event()
        self._inactivity = InactivityState()
        self._last_stop_reason: str | None = None
        self._black_processing_skipped = 0

        self._profile_config = normalize_profile_config(profile_config)
        self.active_preset_id = ""
        self.active_preset_name = ""
        self.global_settings: dict[str, Any] = {}
        self.light_configs: dict[str, dict[str, Any]] = {}
        self.rendering_config: dict[str, Any] = {}
        self._load_active_preset()
        self._lab = LabRuntime(self.global_settings.get("lab"))
        self._scene = SceneDynamics(self._lab.config)
        self._response = AutoResponse(self._lab.config)
        self._effects = EffectRuntime(self._lab.config["imports"])
        self._extension_holds: set[str] = set()
        self._external_holds: dict[str, float | None] = {}
        self._external_off: set[str] = set()
        self._external_listeners = []
        self._own_contexts = deque(maxlen=4096)
        self._own_context_ids: set[str] = set()
        self._own_reports = {}
        self._resume_transition = {}
        self._ambient_renderer: AmbientRenderer | None = None
        self._ambient_preview_renderer: AmbientRenderer | None = None
        self._debug_output = None
        self._debug_task: asyncio.Task | None = None
        self._debug_renderer: AmbientRenderer | None = None
        self._renderer_error: str | None = None
        self._render_fallback_active = False
        self._render_costs: deque[float] = deque(maxlen=30)

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._worker_tasks: dict[str, asyncio.Task[None]] = {}
        self._light_events: dict[str, asyncio.Event] = {}
        # Result events are separate from pending-command events. Software fades
        # use them to pace visible brightness steps by actual service-call
        # completion instead of flooding a slow light and letting latest-wins
        # collapse the entire fade into a final OFF command.
        self._light_result_events: dict[str, asyncio.Event] = {}
        self._pending: dict[str, QueuedLightCommand] = {}
        self._snapshot: dict[str, LightSnapshot] = {}
        self._touched_lights: set[str] = set()
        self._claimed_lights: set[str] = set()
        self._restoring = False
        self._retiring_lights: set[str] = set()

        self._smoothed: dict[str, tuple[float, float, float]] = {}
        self._last_queued: dict[str, LightCommand] = {}
        self._last_successful: dict[str, LightCommand] = {}
        self._last_normal_queued_at: dict[str, float] = {}
        self._last_nonblack_rgb: dict[str, RGB] = {}
        self._last_selected_raw: dict[str, RGB] = {}
        self._scene_cut_count: dict[str, int] = defaultdict(int)
        self._last_scene_cut_score: dict[str, float] = {}

        # Black state is driven only by normal TV polling. Fade is a separate,
        # cancellable output task and never performs its own TV request.
        self._black_state: dict[str, bool] = {}
        self._black_since: dict[str, float] = {}
        self._black_faded: set[str] = set()
        self._fade_tasks: dict[str, asyncio.Task[None]] = {}

        self._previews: dict[str, dict[str, Any]] = {}
        self._tv_preview_payload: Any = None
        self._spatial_maps: dict[str, SpatialFrame] = {}
        self._spatial_geometry: dict[str, tuple[tuple, list[dict[str, Any]]]] = {}
        self._tv_preview: dict[str, list[list[int]]] | None = None

        # Error domains are intentionally separate so one bad bulb cannot mute
        # TV diagnostics or another light's warning.
        self._tv_last_error: str | None = None
        self._light_last_errors: dict[str, str] = {}
        self._last_restore_error: str | None = None
        self._tv_last_error_log_at = 0.0
        self._light_last_error_log_at: dict[str, float] = {}
        self._light_error_count: dict[str, int] = defaultdict(int)

        # Rolling metrics. These are diagnostic only and never drive transport.
        self._tv_poll_times: deque[float] = deque()
        self._queued_times: dict[str, deque[float]] = defaultdict(deque)
        self._successful_times: dict[str, deque[float]] = defaultdict(deque)
        self._latency_samples: dict[str, deque[float]] = defaultdict(deque)
        self._last_latency_ms: dict[str, float] = {}
        self._last_timing: dict[str, dict[str, float]] = {}
        self._frame_received_at: float | None = None
        self._replaced_frames: dict[str, int] = defaultdict(int)

        # Philips occasionally reports processed=all zero while Follow Video is
        # still active. Detect and warn, but never substitute guessed/cached data.
        self._stuck_processed_black_since: float | None = None
        self._stuck_processed_warned = False
        self._stuck_diag_task: asyncio.Task[None] | None = None
        self._stuck_diag_retry_at = 0.0

        self._tv_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._closed = False
        self._light_available: dict[str, bool] = {}
        self._excluded: set[str] = set()
        self._handoff: set[str] = set()
        self._handoff_until: dict[str, float] = {}
        self._color_handoff: dict[str, tuple[float, int, RGB | None]] = {}
        self._command_epoch: dict[str, int] = defaultdict(int)
        self._identify_task: asyncio.Task | None = None
        self._identify_entity: str | None = None
        self._identify_owner: str | None = None
        self._identify_hold_until: float | None = None
        self.tv = None if diagnostic else self._create_tv_client()

    def _load_active_preset(self) -> None:
        if not self._diagnostic and (room_store := get_room_store(self.hass)):
            self._profile_config = room_store.attach(self.entry_id, self._profile_config)
        preset_id, preset = active_preset(self._profile_config)
        self.active_preset_id = preset_id
        self.active_preset_name = str(preset.get("name") or preset_id)
        self.global_settings = dict(preset.get("global", {}))
        self.rendering_config = dict(preset["rendering"])
        self.light_configs = {
            entity_id: {
                CONF_POSITION_MODE: config.get(CONF_POSITION_MODE, "manual"),
                CONF_POSITION_X: float(config.get(CONF_POSITION_X, 0.0)),
                CONF_POSITION_Y: float(config.get(CONF_POSITION_Y, 0.0)),
                CONF_POSITION_FALLOFF: float(config.get(CONF_POSITION_FALLOFF, 45.0)),
                "sources": [dict(source) for source in config.get("sources", [])],
                "overrides": dict(config.get("overrides", {})),
            }
            for entity_id, config in dict(preset.get("lights", {})).items()
        }
        self._light_ids = sorted(self.light_configs)
        self._light_settings = {
            entity_id: effective_settings(self.global_settings, config["overrides"])
            for entity_id, config in self.light_configs.items()
        }

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def last_error(self) -> str | None:
        if not self._running and self._last_restore_error:
            return self._last_restore_error
        if self._tv_last_error:
            return self._tv_last_error
        if self._renderer_error:
            return self._renderer_error
        if self._last_restore_error:
            return self._last_restore_error
        if self._light_last_errors:
            entity_id = next(iter(self._light_last_errors))
            return f"{entity_id}: {self._light_last_errors[entity_id]}"
        return None

    @property
    def light_count(self) -> int:
        return len(self.light_configs)

    @property
    def source(self) -> str:
        return str(self.global_settings.get(CONF_SOURCE, "processed"))

    @property
    def poll_rate(self) -> float:
        return float(
            self.global_settings.get(
                CONF_POLL_RATE, self.global_settings.get(CONF_UPDATE_RATE, 1.0)
            )
        )

    @property
    def update_rate(self) -> float:
        return float(self.global_settings.get(CONF_UPDATE_RATE, 1.0))

    @property
    def restore_on_stop(self) -> bool:
        return bool(self.global_settings.get(CONF_RESTORE_ON_STOP, True))

    @property
    def effective_poll_rate(self) -> float:
        if self._inactivity.inactive and self.global_settings.get(CONF_INACTIVITY_MODE) == "reduce_polling":
            return min(self.poll_rate, float(self.global_settings.get(CONF_INACTIVE_POLL_RATE, 1.0)))
        return self.poll_rate

    @property
    def previews(self) -> dict[str, dict[str, Any]]:
        previews = {entity_id: dict(value) for entity_id, value in self._previews.items()}
        for preview in previews.values():
            if isinstance(spatial := preview.get("spatial_map"), SpatialFrame):
                preview["spatial_map"] = spatial.preview()
        return previews

    @property
    def tv_preview(self) -> dict[str, list[list[int]]] | None:
        # Serialize only when the panel requests it, outside the TV polling work.
        if self._tv_preview is None and self._tv_preview_payload is not None:
            self._tv_preview = extract_tv_preview(self._tv_preview_payload)
        return self._tv_preview

    @property
    def diagnostics(self) -> dict[str, Any]:
        now = monotonic()
        lights: dict[str, Any] = {}
        for entity_id in self._all_lights():
            settings = self._settings_for_light(entity_id)
            latencies = self._latency_samples[entity_id]
            self._prune_values(latencies, now, value_is_timestamp=False)
            avg_latency = (
                sum(latencies) / len(latencies) if latencies else 0.0
            )
            scene_rate = self._scene.rates.get(entity_id)
            lights[entity_id] = {
                "scene_rate_hz": round(scene_rate, 2) if scene_rate is not None else None,
                "scene_transition_s": self._scene.transition(scene_rate) if scene_rate is not None else None,
                "auto_rate_hz": round(self._response.effective_rates.get(entity_id, float(settings[CONF_UPDATE_RATE])),2),
                "auto_transition_s": self._response.transitions.get(entity_id),
                "external_control": entity_id in self._external_holds,
                "external_until": self._external_holds.get(entity_id),
                "effects": self._previews.get(entity_id, {}).get("effects", []),
                "target_rate_hz": round(float(settings[CONF_UPDATE_RATE]), 2),
                "queued_rate_hz": round(self._rolling_rate(self._queued_times[entity_id], now), 2),
                "actual_rate_hz": round(self._rolling_rate(self._successful_times[entity_id], now), 2),
                "replaced_frames": int(self._replaced_frames.get(entity_id, 0)),
                "last_latency_ms": round(self._last_latency_ms.get(entity_id, 0.0), 1),
                "avg_latency_ms": round(avg_latency, 1),
                **self._last_timing.get(entity_id, {}),
                "errors": int(self._light_error_count.get(entity_id, 0)),
                "scene_cuts": int(self._scene_cut_count.get(entity_id, 0)),
                "scene_cut_score": round(self._last_scene_cut_score.get(entity_id, 0.0), 1),
            }
        common_scene_rate = (
            self._scene.requested_rate()
            if self._lab.config["dynamics_enabled"] and self._scene.previous_time is not None else None
        )
        return {
            "tv": {
                "target_poll_rate_hz": round(self.poll_rate, 2),
                "actual_poll_rate_hz": round(self._rolling_rate(self._tv_poll_times, now), 2),
                "processed_all_zero_seconds": round(
                    max(0.0, now - self._stuck_processed_black_since)
                    if self._stuck_processed_black_since is not None
                    else 0.0,
                    1,
                ),
                "processed_stuck_warning": bool(self._stuck_processed_warned),
                "consecutive_poll_failures": self._tv_failures,
                "client_reconnects": self._tv_reconnects,
                "connection_state": self._connection_state,
                "recovery_in_progress": self._recovery_task is not None and not self._recovery_task.done(),
                "last_successful_response": self._last_tv_success,
                "host": self.host,
                "color_transport": self._read_transport or ("https" if self._tv_client_options["secured_transport"] else "http"),
                "effective_poll_rate_hz": self.effective_poll_rate,
                "inactive": self._inactivity.inactive,
                "inactivity_seconds": max(0.0, now - self._inactivity.black_since) if self._inactivity.black_since is not None else 0.0,
                "last_stop_reason": self._last_stop_reason,
                "completed_black_frames_skipped": self._black_processing_skipped,
            },
            "lights": lights,
            "extensions": {"errors": dict(self._effects.errors), "active": [i["definition"]["id"] for i in self._effects.imports if i["enabled"]]},
            "scene_dynamics": {
                "activity": round(self._scene.activity, 3),
                "mean_change_per_s": round(self._scene.mean_change, 3),
                "changed_zones": round(self._scene.changed_zones, 3),
                "samples": len(self._scene.window),
                "common_rate_hz": round(common_scene_rate, 2) if common_scene_rate is not None else None,
                "common_transition_s": self._scene.transition(common_scene_rate) if common_scene_rate is not None else None,
            },
            "lab": {"media_state": self._lab.media_state, "pause": self._lab.pause_mix, "static": self._lab.static_mix, "history_samples": sum(len(h) for h in self._lab.history.values())},
            "rendering": {
                "mode": self.rendering_config["mode"],
                "active_mode": "classic_fallback" if self._render_fallback_active else self.rendering_config["mode"],
                "behavior": self.rendering_config["behavior"],
                "last_processing_ms": round(self._render_costs[-1], 3) if self._render_costs else 0.0,
                "avg_processing_ms": round(sum(self._render_costs)/len(self._render_costs), 3) if self._render_costs else 0.0,
                "matrix_rebuilds": self._ambient_renderer.rebuilds if self._ambient_renderer else 0,
                "segments": self._ambient_renderer.segments if self._ambient_renderer else 0,
                "last_error": self._renderer_error,
            },
        }

    def _settings_for_light(self, entity_id: str) -> dict[str, Any]:
        return self._light_settings[entity_id]

    async def async_start(self) -> None:
        async with self._lifecycle_lock:
            await complete_transaction(self._async_start_locked())

    async def _async_start_locked(self) -> None:
        if self._closed:
            self._tv_last_error = "Integration is unloaded"
            return
        if self._running:
            return
        if not self._all_lights():
            self._tv_last_error = "No lights configured. Open the Ambilight Sync sidebar panel."
            return

        conflicts = self.light_configs.keys() & self._peer_claims()
        if conflicts:
            self._tv_last_error = self._conflict_message(conflicts)
            raise ServiceValidationError(self._tv_last_error)

        await self._cancel_identify()
        # Claim only after the await, so another Start cannot slip in.
        conflicts = self.light_configs.keys() & self._peer_claims()
        if conflicts:
            self._tv_last_error = self._conflict_message(conflicts)
            raise ServiceValidationError(self._tv_last_error)
        self._claimed_lights.update(self.light_configs)
        self._reset_runtime_state()
        self._snapshot_lights()
        self._tv_last_error = None
        self._light_last_errors.clear()
        self._last_restore_error = None
        self._running = True
        self._last_stop_reason = None
        self._listen_external()

        for entity_id in self._all_lights():
            self._start_light_worker(entity_id)

        self._task = self.entry.async_create_background_task(
            self.hass, self._run_loop(), f"{self.entry_id} Ambilight sync"
        )

    async def async_stop(self, *, restore: bool | None = None) -> None:
        async with self._lifecycle_lock:
            await complete_transaction(self._async_stop_locked(restore=restore))
            self._last_stop_reason = "manual"

    async def _async_stop_locked(self, *, restore: bool | None = None) -> None:
        await self._cancel_identify()
        if (
            not self._running
            and self._task is None
            and not self._worker_tasks
            and not self._fade_tasks
        ):
            return
        self._running = False
        self._restoring = self.restore_on_stop if restore is None else restore
        if self._restoring and not self._external_listeners:
            self._listen_external()
        self._connection_epoch += 1
        self._connection_state = "idle"

        tasks: list[asyncio.Task[None]] = []
        if self._task is not None:
            tasks.append(self._task)
            self._task = None
        tasks.extend(self._worker_tasks.values())
        tasks.extend(self._fade_tasks.values())
        if self._debug_task is not None:
            tasks.append(self._debug_task)
            self.stop_color_test(replay=False)
        if self._stuck_diag_task is not None:
            tasks.append(self._stuck_diag_task)
            self._stuck_diag_task = None
        if self._recovery_task is not None:
            tasks.append(self._recovery_task)
            self._recovery_task = None
        self._worker_tasks.clear()
        self._fade_tasks.clear()

        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._light_events.clear()
        self._light_result_events.clear()
        self._pending.clear()
        self._black_faded.clear()

        try:
            if self._restoring:
                await self._restore_lights()
        finally:
            self._restoring = False
            self._stop_external_listeners()
            self._snapshot.clear()
            self._touched_lights.clear()
            self._claimed_lights.clear()
            self._reset_runtime_state(clear_previews=False)

    async def async_shutdown(self) -> None:
        async with self._lifecycle_lock:
            if self._closed:
                return
            async def close() -> None:
                try:
                    await self._async_stop_locked(restore=False)
                finally:
                    self._closed = True
                    await self._close_tv_client(self.tv)

            await complete_transaction(close())

    async def async_apply_profile_config(self, profile_config: dict[str, Any]) -> None:
        async with self._lifecycle_lock:
            await complete_transaction(self._async_apply_profile_config_locked(profile_config))
            if isinstance(self.hass, HomeAssistant):
                async_dispatcher_send(self.hass, f"ambilight_sync_{self.entry_id}_state")

    @property
    def preset_names(self) -> dict[str, str]:
        return {key: preset["name"] for key, preset in self._profile_config["presets"].items()}

    async def _async_apply_profile_config_locked(self, profile_config: dict[str, Any]) -> None:
        """Apply profile configuration without changing the latest-wins transport."""
        normalized = normalize_profile_config(profile_config)
        if room_store := get_room_store(self.hass):
            normalized = room_store.attach(self.entry_id, normalized)
        old_preset_id, old_preset = active_preset(self._profile_config)
        new_preset_id, new_preset = active_preset(normalized)

        if (
            old_preset_id == new_preset_id
            and old_preset.get("global") == new_preset.get("global")
            and old_preset.get("lights") == new_preset.get("lights")
            and (old_preset.get("rendering") == new_preset.get("rendering")
                 or old_preset["rendering"]["mode"] == new_preset["rendering"]["mode"] == "classic")
        ):
            self._profile_config = normalized
            self._load_active_preset()
            return

        old_lights = set(self.light_configs)
        new_lights = set(dict(new_preset.get("lights", {})))
        was_running = self._running
        if was_running:
            conflicts = new_lights & self._peer_claims()
            if conflicts:
                raise LightOwnershipError(self._conflict_message(conflicts))
            self._claimed_lights.update(new_lights)
            self._retiring_lights.update(old_lights - new_lights)

        self.stop_color_test(replay=False)
        self._profile_config = normalized
        self._load_active_preset()
        if self._lab.config != self.global_settings.get("lab"):
            old_lab = self._lab.config
            self._lab.configure(self.global_settings["lab"])
            if any(old_lab[k] != self._lab.config[k] for k in ("dynamics_enabled", "dynamics_settings", "dynamics_light_settings")):
                self._scene.reset()
            self._scene.config = self._lab.config
            if any(old_lab[k] != self._lab.config[k] for k in ("auto_enabled", "auto_settings", "auto_lights", "auto_light_settings")):
                self._response.reset()
            self._response.config = self._lab.config
            if old_lab["imports"] != self._lab.config["imports"]:
                self._effects = EffectRuntime(self._lab.config["imports"])
                self._handoff.update(self._extension_holds)
                self._extension_holds.clear()
        if was_running:
            self._update_external_policy(old_preset["global"])
        if any(old_preset["global"].get(key) != self.global_settings.get(key) for key in (CONF_INACTIVITY_MODE, CONF_INACTIVITY_TIMEOUT, CONF_INACTIVE_POLL_RATE)):
            self._inactivity.reset()

        color_keys = {"brightness_model", CONF_BRIGHTNESS, CONF_MINIMUM_BRIGHTNESS, CONF_INTENSITY, CONF_SATURATION}
        render_keys = color_keys | AMBIENT_RANGES.keys() | AMBIENT_CHOICES.keys() | AMBIENT_BOOLEANS
        old_lab, new_lab = old_preset["global"]["lab"], new_preset["global"]["lab"]
        calibration_keys = {"calibration_enabled", "calibration_settings"}
        calibration_changed = any(old_lab[key] != new_lab[key] for key in calibration_keys)
        def without_render_overrides(lights):
            return {entity: {**light, "overrides": {k: v for k, v in light["overrides"].items()
                                                    if k not in render_keys}}
                    for entity, light in lights.items()}
        rendering_only = (
            old_preset_id == new_preset_id
            and old_lights == new_lights
            and all(value == new_preset["global"][key] for key, value in old_preset["global"].items()
                    if key not in color_keys and key != "lab")
            and all(value == new_lab[key] for key, value in old_lab.items() if key not in calibration_keys)
            and without_render_overrides(old_preset["lights"]) == without_render_overrides(new_preset["lights"])
        )
        if rendering_only:
            # A mode/room edit owns neither the original snapshot nor black
            # timers. Keep the same producer/workers and normal rate timestamp.
            affected = new_lights.copy()
            level_changes = set()
            if old_preset["rendering"]["mode"] == self.rendering_config["mode"]:
                affected.clear()
                if self._ambient_renderer is not None:
                    affected.update(self._ambient_renderer.configure(self.rendering_config, self.light_configs))
                for entity in new_lights:
                    overrides = old_preset["lights"][entity]["overrides"]
                    if calibration_changed or any(
                        overrides.get(key, old_preset["global"][key]) != self._light_settings[entity][key]
                        for key in color_keys
                    ):
                        affected.add(entity)
                        level_changes.add(entity)
            else:
                self._reset_renderer()
            self._invalidate_renderer_targets(affected, preserve_smoothed=True)
            self._handoff.update(affected)
            if was_running:
                now = monotonic()
                for entity in level_changes:
                    state = self.hass.states.get(entity)
                    if state is None or state.state != STATE_ON or self._black_state.get(entity):
                        continue
                    caps = light_capabilities(state)
                    if caps["brightness"] and not caps["transition"]:
                        previous = self._last_successful.get(entity)
                        if previous and previous.on:
                            level, rgb = previous.brightness, previous.rgb
                        else:
                            level, rgb = state.attributes.get(ATTR_BRIGHTNESS), state.attributes.get("rgb_color")
                        if level is not None:
                            self._color_handoff[entity] = now, level, rgb
            return

        # A live preset change changes ownership only for the set difference.
        # Shared lamps keep their original snapshot, worker, and rate timestamp.
        # There is no stop/start cycle and no intermediate restore of shared lamps.
        if was_running:
            removed = old_lights - new_lights
            added = new_lights - old_lights
            fades = list(self._fade_tasks.values())
            for entity_id in old_lights | new_lights:
                self._cancel_black_flow(entity_id, reason="preset change")
                self._command_epoch[entity_id] += 1
                self._pending.pop(entity_id, None)
                self._last_queued.pop(entity_id, None)
                self._last_selected_raw.pop(entity_id, None)
                self._black_state.pop(entity_id, None)
                self._color_handoff.pop(entity_id, None)

            removed_workers = [
                task for entity_id in removed
                if (task := self._worker_tasks.pop(entity_id, None)) is not None
            ]
            for task in removed_workers:
                task.cancel()

            # Switch render state before waiting for removed lamps to restore.
            # Common and added lamps can render the new preset as soon as the
            # next frame arrives, even if a removed adapter is still busy.
            self._handoff.update(new_lights)
            if self._ambient_renderer is not None and self.rendering_config["mode"] == "ambient":
                self._ambient_renderer.configure(self.rendering_config, self.light_configs)
                self._ambient_renderer.reset_temporal()
            else:
                self._reset_renderer()
            self._previews = {e: p for e, p in self._previews.items() if e in new_lights}
            for entity_id in added:
                if not self._output_blocked(entity_id):
                    self._capture_light(entity_id)
                self._start_light_worker(entity_id)

            if self._identify_entity in removed:
                await self._cancel_identify()
            if fades or removed_workers:
                await asyncio.gather(*fades, *removed_workers, return_exceptions=True)
            if old_preset["global"].get(CONF_RESTORE_ON_STOP):
                await self._restore_entities(removed, transition=.4)
            for entity_id in removed:
                self._snapshot.pop(entity_id, None)
                self._touched_lights.discard(entity_id)
                self._light_events.pop(entity_id, None)
                self._light_result_events.pop(entity_id, None)
                self._forget_light_target(entity_id)
                self._forget_removed_light(entity_id)
            self._retiring_lights.difference_update(removed)
            self._claimed_lights.difference_update(removed)
            if self.global_settings["external_control"] == "continue":
                self._stop_external_listeners()
            return

        self._reset_renderer()

        for task in list(self._fade_tasks.values()):
            task.cancel()
        self._fade_tasks.clear()
        self._pending.clear()
        self._smoothed.clear()
        self._last_queued.clear()
        self._last_successful.clear()
        self._last_normal_queued_at.clear()
        self._last_nonblack_rgb.clear()
        self._last_selected_raw.clear()
        self._scene_cut_count.clear()
        self._last_scene_cut_score.clear()
        self._black_state.clear()
        self._black_since.clear()
        self._black_faded.clear()
        self._previews = {
            entity_id: preview
            for entity_id, preview in self._previews.items()
            if entity_id in self.light_configs
        }

        _LOGGER.debug(
            "Applied preset %s (%s), lights=%d",
            new_preset_id,
            self.active_preset_name,
            len(new_lights),
        )

    def _reset_runtime_state(self, *, clear_previews: bool = True) -> None:
        self.stop_color_test(replay=False)
        self._lab.reset()
        self._scene.reset()
        self._response.reset()
        self._effects.reset()
        self._extension_holds.clear()
        self._external_holds.clear()
        self._external_off.clear()
        self._own_contexts.clear()
        self._own_context_ids.clear()
        self._own_reports.clear()
        self._resume_transition.clear()
        self._command_epoch.clear()
        self._handoff.clear()
        self._handoff_until.clear()
        self._color_handoff.clear()
        self._reset_renderer()
        self._smoothed.clear()
        self._last_queued.clear()
        self._last_successful.clear()
        self._last_normal_queued_at.clear()
        self._last_nonblack_rgb.clear()
        self._last_selected_raw.clear()
        self._scene_cut_count.clear()
        self._last_scene_cut_score.clear()
        self._pending.clear()
        self._black_state.clear()
        self._black_since.clear()
        self._black_faded.clear()
        self._tv_poll_times.clear()
        self._queued_times.clear()
        self._successful_times.clear()
        self._latency_samples.clear()
        self._last_latency_ms.clear()
        self._last_timing.clear()
        self._frame_received_at = None
        self._replaced_frames.clear()
        self._light_error_count.clear()
        self._spatial_maps.clear()
        self._spatial_geometry.clear()
        self._light_available.clear()
        self._light_last_error_log_at.clear()
        self._retiring_lights.clear()
        self._tv_failures = 0
        self._tv_reconnect_at = 0
        self._discovery_next_at = 0
        self._recovery_ready.clear()
        self._stuck_processed_black_since = None
        self._stuck_processed_warned = False
        self._stuck_diag_retry_at = 0.0
        self._inactivity.reset()
        if clear_previews:
            self._previews.clear()
            self._tv_preview_payload = None
            self._tv_preview = None

    def _all_lights(self) -> list[str]:
        return self._light_ids

    def _coordination(self) -> dict:
        data = getattr(self.hass, "data", None)
        if data is None:
            return {}
        return data.setdefault("ambilight_sync", {})

    def _output_lock(self, entity_id):
        domain_data = self._coordination()
        locks = domain_data.get("_output_locks")
        if locks is None:
            locks = domain_data["_output_locks"] = WeakValueDictionary()
        lock = locks.get(entity_id)
        if lock is None:
            lock = locks[entity_id] = asyncio.Lock()
        return lock

    def _peer_claims(self) -> set[str]:
        return set().union(*(m._claimed_lights for m in self._related_managers() if m is not self))

    @staticmethod
    def _conflict_message(entities: set[str]) -> str:
        return "Another active Ambilight Sync TV controls: " + ", ".join(sorted(entities))

    def _forget_removed_light(self, entity_id: str) -> None:
        for values in (
            self._command_epoch, self._external_holds, self._own_reports, self._resume_transition,
            self._light_available, self._light_last_errors, self._light_last_error_log_at,
            self._light_error_count, self._queued_times, self._successful_times,
            self._latency_samples, self._last_latency_ms, self._last_timing, self._replaced_frames,
            self._scene_cut_count, self._last_scene_cut_score, self._spatial_maps, self._spatial_geometry,
        ):
            values.pop(entity_id, None)
        self._handoff.discard(entity_id)
        self._external_off.discard(entity_id)

    def _is_excluded(self, entity_id):
        store = get_room_store(self.hass)
        return entity_id in self._excluded or (store is not None and entity_id in store.data["excluded"])

    def _output_blocked(self, entity_id):
        data = self._coordination()
        return entity_id in self._external_holds or self._is_excluded(entity_id) or entity_id in data.get("_identifying", {}) or entity_id in data.get("_participation_pending", ()) or entity_id == self._identify_entity

    def _related_managers(self):
        others = [m for m in self._coordination().values() if isinstance(m, AmbilightSyncManager)]
        return others if self in others else [self, *others]

    def _capture_light(self, entity_id):
        state = self.hass.states.get(entity_id)
        if state is not None and state.state in (STATE_ON, STATE_OFF):
            self._snapshot[entity_id] = LightSnapshot(state.state, dict(state.attributes))

    def _start_light_worker(self, entity_id):
        event = self._light_events[entity_id] = asyncio.Event()
        self._light_result_events[entity_id] = asyncio.Event()
        self._worker_tasks[entity_id] = self.entry.async_create_background_task(
            self.hass, self._light_worker(entity_id, event), f"{self.entry_id} Ambilight light {entity_id}")

    def _forget_light_target(self, entity_id):
        self._lab.forget(entity_id)
        self._scene.forget(entity_id)
        self._response.forget(entity_id)
        self._effects.forget(entity_id)
        self._extension_holds.discard(entity_id)
        self._command_epoch[entity_id] += 1
        for values in (self._pending, self._last_queued, self._last_successful,
                       self._last_normal_queued_at, self._smoothed, self._last_selected_raw, self._last_nonblack_rgb, self._handoff_until, self._color_handoff,
                       self._black_state, self._black_since):
            values.pop(entity_id, None)
        self._black_faded.discard(entity_id)
        if self._ambient_renderer is not None:
            self._ambient_renderer.forget(entity_id)

    async def async_set_participating(self, entity_id: str, participating: bool):
        """Drain this light before handing it to HA/manual control."""
        async with self._lifecycle_lock:
            # Repeated requests from another panel must preserve the baseline.
            if (participating and entity_id in self._snapshot
                    and entity_id not in self._excluded and entity_id not in self._external_holds):
                return
            if self._identify_entity == entity_id:
                await self._cancel_identify()
            task = self._fade_tasks.get(entity_id)
            self._cancel_black_flow(entity_id, reason="manual control")
            if task:
                await asyncio.gather(task, return_exceptions=True)
            if participating:
                self._external_holds.pop(entity_id, None)
                self._external_off.discard(entity_id)
                if self._running and entity_id in self.light_configs:
                    self._resume_transition[entity_id] = float(self.global_settings.get("external_transition", 2))
                self._excluded.discard(entity_id)
            else:
                self._excluded.add(entity_id)
            if self._running and entity_id in self.light_configs:
                self._forget_light_target(entity_id)
                if not participating:
                    self._snapshot.pop(entity_id, None)
                    self._touched_lights.discard(entity_id)
                async with asyncio.timeout(_LIGHT_LOCK_TIMEOUT), self._output_lock(entity_id):
                    if participating:
                        self._capture_light(entity_id)
                        self._handoff.add(entity_id)
            if participating and self._running and self._tv_preview_payload is not None:
                self._queue_colors(self._tv_preview_payload)

    def under_manual_control(self, entity_id: str) -> bool:
        return any(entity_id in peer._external_holds for peer in self._related_managers())

    async def async_identify(self, entity_id: str | None, owner: str, *, hold: bool = False, renew: bool = False):
        async with self._lifecycle_lock:
            if entity_id is None:
                await self._cancel_identify(owner)
                return
            if self._closed:
                raise ValueError("Integration is unloaded")
            if (hold and self._identify_entity == entity_id and self._identify_owner == owner
                    and self._identify_hold_until is not None and self._identify_task is not None
                    and not self._identify_task.done()):
                # Renew the editor lease without a new snapshot or light command.
                self._identify_hold_until = monotonic() + _IDENTIFY_LEASE_SECONDS
                return
            if renew:
                return
            await self._cancel_identify()
            if self.under_manual_control(entity_id):
                # The editor may still select the lamp without taking manual control.
                return
            state = self.hass.states.get(entity_id)
            if state is None or state.state not in (STATE_ON, STATE_OFF):
                raise ValueError("Light entity is unavailable")
            registry = self._coordination().setdefault("_identifying", {})
            if entity_id in registry:
                raise ValueError("Light identification is already in progress")
            self._identify_entity, self._identify_owner = entity_id, owner
            self._identify_hold_until = monotonic() + _IDENTIFY_LEASE_SECONDS if hold else None
            registry[entity_id] = (self.entry_id, owner)
            fades = []
            for m in self._related_managers():
                if task := m._fade_tasks.get(entity_id):
                    fades.append(task)
                m._cancel_black_flow(entity_id, reason="identify")
                m._forget_light_target(entity_id)
            if fades:
                try:
                    await asyncio.gather(*fades, return_exceptions=True)
                except BaseException:
                    self._finish_identify_registry()
                    raise
            self._identify_task = self.entry.async_create_background_task(
                self.hass, self._identify_light(entity_id, owner, hold=hold), f"{self.entry_id} Identify {entity_id}")

    async def _cancel_identify(self, owner=None):
        task = self._identify_task
        if task is not None and (owner is None or owner == self._identify_owner):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # Also clean up a task cancelled before its coroutine first ran.
            if self._identify_task is task:
                self._finish_identify_registry()
        elif task is None and (owner is None or owner == self._identify_owner):
            self._finish_identify_registry()

    def _finish_identify_registry(self):
        registry = self._coordination().get("_identifying", {})
        if registry.get(self._identify_entity) == (self.entry_id, self._identify_owner):
            registry.pop(self._identify_entity, None)
        self._identify_entity = self._identify_owner = self._identify_task = None
        self._identify_hold_until = None

    async def _identify_light(self, entity_id, owner, *, hold=False):
        snapshot = None
        try:
            async with asyncio.timeout(_LIGHT_LOCK_TIMEOUT), self._output_lock(entity_id):
                if self.under_manual_control(entity_id):
                    return
                state = self.hass.states.get(entity_id)
                if state is None or state.state not in (STATE_ON, STATE_OFF):
                    return
                snapshot = LightSnapshot(state.state, dict(state.attributes))
                caps = light_capabilities(state)
                async with asyncio.timeout(3):
                    if hold:
                        data = command_data(entity_id, state, (0, 136, 255), 180, .25)
                        await self._call_light("turn_on", data)
                    elif caps["brightness"]:
                        base = max(80, min(180, snapshot.attributes.get("brightness", 140)))
                        for level in (min(220, round(base*1.3)), round(base*.45), min(220, round(base*1.3))):
                            data = {"entity_id": entity_id, "brightness": level}
                            if caps["transition"]:
                                data["transition"] = .25
                            await self._call_light("turn_on", data)
                            await asyncio.sleep(.35)
                    elif caps["flash"]:
                        await self._call_light("turn_on", {"entity_id": entity_id, "flash": "short"})
                        await asyncio.sleep(.8)
                    else:
                        service = "turn_off" if snapshot.state == STATE_ON else "turn_on"
                        await self._call_light(service, {"entity_id": entity_id})
                        await asyncio.sleep(.45)
            if hold:
                # The UI renews this lease while the light remains selected.
                # No repeated lamp commands, and no permanent hold on disconnect.
                while self._identify_entity == entity_id and self._identify_owner == owner:
                    remaining = (self._identify_hold_until or 0) - monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(remaining)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._light_last_errors[entity_id] = f"Identify failed: {exc}"
        finally:
            try:
                resumable = [m for m in self._related_managers() if m._running and entity_id in m.light_configs
                             and not m._is_excluded(entity_id) and m._tv_preview_payload is not None]
                if snapshot is not None and not resumable and not self.under_manual_control(entity_id):
                    async with asyncio.timeout(_LIGHT_LOCK_TIMEOUT), self._output_lock(entity_id):
                        data = snapshot_data(entity_id, self.hass.states.get(entity_id), snapshot, .25)
                        async with asyncio.timeout(3):
                            await self._call_light("turn_on" if snapshot.state == STATE_ON else "turn_off",
                                data if snapshot.state == STATE_ON else {"entity_id": entity_id})
            except Exception as exc:
                self._light_last_errors[entity_id] = f"Identify restore failed: {exc}"
            finally:
                self._finish_identify_registry()
                for m in self._related_managers():
                    m._forget_light_target(entity_id)
                    if m._running and entity_id in m.light_configs and not m._is_excluded(entity_id) and m._tv_preview_payload is not None:
                        m._handoff.add(entity_id)
                        m._queue_colors(m._tv_preview_payload)

    def _can_send(self, entity_id, epoch):
        return (
            self._running and entity_id in self._claimed_lights
            and epoch == self._command_epoch.get(entity_id)
            and entity_id in self.light_configs and entity_id not in self._extension_holds
            and not self._output_blocked(entity_id)
        )

    async def _send_sync_command(self, entity_id, command, epoch):
        async with asyncio.timeout(_LIGHT_LOCK_TIMEOUT), self._output_lock(entity_id):
            if not self._can_send(entity_id, epoch):
                return None
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                raise RuntimeError("Light entity is unavailable")
            data = self._light_command_data(entity_id, state, command)
            timing = await self._call_light(
                SERVICE_TURN_ON if command.on else SERVICE_TURN_OFF, data,
                sync_epoch=epoch,
            )
            if timing is None:
                return None
            started, finished = timing
            if epoch == self._command_epoch[entity_id]:
                if ATTR_TRANSITION in data and self._response.selected(entity_id):
                    self._response.transitions[entity_id] = data[ATTR_TRANSITION]
                self._response.record(entity_id, finished - started, finished)
            return started, finished

    def _light_command_data(self, entity_id, state, command):
        if not command.on:
            return {ATTR_ENTITY_ID: entity_id}
        data = command_data(entity_id, state, command.rgb, command.brightness, command.transition)
        if command.adaptive_transition and ATTR_BRIGHTNESS in data and ATTR_TRANSITION in data:
            previous = self._last_successful.get(entity_id)
            if previous is not None:
                previous_level = previous.brightness if previous.on else 0
            else:
                previous_level = 0 if state.state == STATE_OFF else state.attributes.get(ATTR_BRIGHTNESS)
            data[ATTR_TRANSITION] = self._response.brightness_transition(
                entity_id, command.transition, previous_level, command.brightness,
                scene_transition=command.scene_transition,
            )
        return data

    async def _call_light(self, service, data, *, sync_epoch=None, restore=False):
        entity = data[ATTR_ENTITY_ID]
        in_flight = self._coordination().setdefault("_light_calls", {})
        if (previous := in_flight.get(entity)) is not None and not previous.done():
            # A service handler can suppress cancellation. Do not send further
            # commands to this light until that handler has actually returned.
            raise TimeoutError("Previous light command is still finishing")

        async def invoke():
            # Recheck at dispatch, after the task has actually been scheduled.
            if sync_epoch is not None:
                if not self._can_send(entity, sync_epoch):
                    return None
            elif restore and (entity not in self._claimed_lights or self._output_blocked(entity)):
                return None
            if sync_epoch is not None or restore:
                state = self.hass.states.get(entity)
                if state is None or state.state not in (STATE_ON, STATE_OFF):
                    raise RuntimeError("Light entity is unavailable at dispatch")
            if sync_epoch is not None:
                if entity not in self._snapshot:
                    self._capture_light(entity)
                self._touched_lights.add(entity)

            log_context = self._remember_light_call(entity, service, data)
            started = monotonic()
            await self.hass.services.async_call(
                LIGHT_DOMAIN, service, data, blocking=True, context=log_context,
            )
            return started, monotonic()

        task = asyncio.create_task(invoke(), name=f"Ambilight light service {entity}")
        in_flight[entity] = task

        def finished(completed):
            if in_flight.get(entity) is completed:
                in_flight.pop(entity)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
        try:
            await asyncio.wait({task}, timeout=_LIGHT_CALL_TIMEOUT)
            if task.cancelled():
                raise RuntimeError("Light adapter cancelled the service call")
            if task.done():
                return task.result()
            raise TimeoutError("Light service did not finish in time")
        finally:
            if not task.done():
                task.cancel()

    def _remember_light_call(self, entity, service, data):
        context = None
        for peer in self._related_managers():
            if not peer._external_listeners:
                continue
            if context is None:
                context = Context()
            if len(peer._own_contexts) == peer._own_contexts.maxlen:
                peer._own_context_ids.discard(peer._own_contexts[0])
            peer._own_contexts.append(context.id)
            peer._own_context_ids.add(context.id)
            if entity not in peer.light_configs and entity not in peer._retiring_lights:
                continue
            expires = monotonic() + float(data.get("transition", 0)) + 1
            reports = peer._own_reports.setdefault(entity, deque(maxlen=64))
            if not reports and (state := self.hass.states.get(entity)) is not None:
                previous_service = "turn_on" if state.state == STATE_ON else "turn_off"
                reports.append((previous_service, dict(state.attributes), expires))
            reports.append((service, dict(data), expires))
        return context

    def _is_own_context(self, context_id):
        return any(context_id in m._own_context_ids for m in self._related_managers())

    def _stop_external_listeners(self):
        for unsubscribe in self._external_listeners:
            unsubscribe()
        self._external_listeners.clear()

    def _update_external_policy(self, previous_settings):
        policy = self.global_settings.get("external_control", "continue")
        if policy == "continue":
            held = tuple(self._external_holds)
            self._external_holds.clear()
            self._external_off.clear()
            for entity in held:
                if entity in self.light_configs and not self._is_excluded(entity):
                    self._handoff.add(entity)
                    self._resume_transition[entity] = float(self.global_settings["external_transition"])
        elif policy == "release" and previous_settings.get("external_control") == "temporary":
            self._external_holds = dict.fromkeys(self._external_holds)
        elif policy == "temporary" and previous_settings.get("external_control") == "release":
            resume_at = monotonic() + float(self.global_settings["external_timeout"])
            for entity in self._external_holds.keys() - self._external_off:
                self._external_holds[entity] = resume_at
        self._listen_external()

    def _listen_external(self):
        self._stop_external_listeners()
        policy = self.global_settings.get("external_control", "continue")
        if policy == "continue" and not (self._restoring or self._retiring_lights):
            return

        @callback
        def command(event):
            if self._is_own_context(event.context.id) or event.data.get("domain") != "light":
                return
            service = event.data.get("service")
            if service not in ("turn_on", "turn_off", "toggle"):
                return
            data = event.data.get("service_data", {})
            entities = data.get("entity_id", [])
            if isinstance(entities, str):
                entities = entities.split(",")
            if "all" in entities:
                entities = self.light_configs.keys() | self._retiring_lights
            elif any(key in data for key in ("area_id", "device_id", "floor_id", "label_id")) or any(e.startswith("group.") for e in entities):
                try:
                    from homeassistant.helpers import target as target_helpers
                    selected = target_helpers.async_extract_referenced_entity_ids(self.hass, target_helpers.TargetSelection(data), True)
                    entities = selected.referenced | selected.indirectly_referenced
                except (ImportError, AttributeError, KeyError, ValueError):
                    return  # state reports still provide the fallback
            for entity in entities:
                if (entity in self.light_configs or entity in self._retiring_lights) and not self._is_excluded(entity):
                    self._release_external(entity, force_hold=service in ("turn_off", "toggle"))

        @callback
        def report(event):
            entity = event.data.get("entity_id")
            if (entity not in self.light_configs and entity not in self._retiring_lights) or self._is_own_context(event.context.id) or self._is_excluded(entity) or entity == self._identify_entity:
                return
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if not light_changed(old, new):
                return
            expected = [item for m in self._related_managers() for item in m._own_reports.get(entity, ())]
            if expected and not (event.context.user_id or event.context.parent_id):
                recent = [(service,data,until) for service,data,until in expected if until+2 >= monotonic()]
                if any(report_matches(new, service, data) for service,data,_ in recent):
                    return
                # Native transition reports may be untagged. Accept values
                # inside the recent target envelope, not every report within a
                # perpetually extended grace period. Stable-scene overrides
                # outside the envelope remain detectable.
                attrs = new.attributes
                settling = [data for service,data,until in recent if service == "turn_on" and until >= monotonic()]
                if new.state == STATE_ON and settling:
                    colors = [d["rgb_color"] for d in settling if d.get("rgb_color") is not None]
                    levels = [d["brightness"] for d in settling if d.get("brightness") is not None]
                    color_ok = not colors or attrs.get("rgb_color") is None or all(min(c[i] for c in colors)-15 <= attrs["rgb_color"][i] <= max(c[i] for c in colors)+15 for i in range(3))
                    level_ok = not levels or min(levels)-8 <= attrs.get("brightness", levels[-1]) <= max(levels)+8
                    if color_ok and level_ok:
                        return
            self._release_external(entity, force_hold=new.state == "off")

        self._external_listeners.extend((self.hass.bus.async_listen("call_service", command), self.hass.bus.async_listen("state_changed", report)))

    def _release_external(self, entity, *, force_hold=False):
        if not self._running and not self._restoring:
            return
        policy = self.global_settings.get("external_control", "continue")
        if policy == "continue" and not (self._restoring or entity in self._retiring_lights):
            return
        if force_hold:
            self._external_off.add(entity)
        if entity in self._external_holds:
            if force_hold:
                self._external_holds[entity] = None
            elif self._external_holds[entity] is not None:
                self._external_holds[entity] = monotonic()+float(self.global_settings.get("external_timeout", 60))
            return
        until = monotonic()+float(self.global_settings.get("external_timeout", 60)) if policy == "temporary" and not force_hold else None
        self._external_holds[entity] = until
        for peer in self._related_managers():
            if peer._identify_entity == entity and peer._identify_task is not None:
                peer._identify_task.cancel()
        self._cancel_black_flow(entity, reason="external control")
        self._forget_light_target(entity)
        self._snapshot.pop(entity, None)  # a later Stop must respect the new owner
        self._touched_lights.discard(entity)
        self._previews[entity] = {"state": "external", "effects": ["external"], "output_rgb": [0,0,0], "brightness": 0}

    def _expire_external(self, now):
        for entity, until in list(self._external_holds.items()):
            if until is None or now < until:
                continue
            self._external_holds.pop(entity)
            state = self.hass.states.get(entity)
            if state is None or state.state != STATE_ON:
                self._external_holds[entity] = None
                self._external_off.add(entity)
                continue
            if self._is_excluded(entity):
                continue
            self._capture_light(entity)
            self._handoff.add(entity)
            self._resume_transition[entity] = float(self.global_settings.get("external_transition", 2))

    def _reset_renderer(self) -> None:
        self._ambient_renderer = None
        self._renderer_error = None
        self._render_fallback_active = False
        self._render_costs.clear()

    def _invalidate_renderer_targets(self, entities=None, *, preserve_smoothed=False) -> None:
        for entity_id in self._all_lights() if entities is None else entities:
            # The black-flow task may already be waiting for its worker acknowledgement.
            if not self._black_state.get(entity_id, False):
                self._command_epoch[entity_id] += 1
                self._pending.pop(entity_id, None)
                self._last_queued.pop(entity_id, None)
            self._last_selected_raw.pop(entity_id, None)
            if not preserve_smoothed:
                self._smoothed.pop(entity_id, None)

    def _render_ambient(self, payload: Any, now: float, source=None) -> AmbientResult | None:
        if self.rendering_config["mode"] != "ambient":
            return None
        if source == "debug" and not self._diagnostic:
            return self._debug_renderer.render(payload, now, source) if self._debug_renderer else None
        started = perf_counter()
        was_fallback = self._render_fallback_active
        try:
            if self._ambient_renderer is None:
                self._ambient_renderer = AmbientRenderer(self.rendering_config, self.light_configs)
            result = self._ambient_renderer.render(payload, now, source or self.source, trace=self._diagnostic)
            self._render_fallback_active = False
            self._renderer_error = None
        except Exception as exc:  # Fail to the established Classic path for this frame.
            message = f"Ambient renderer failed; Classic is active: {exc}"
            if message != self._renderer_error:
                _LOGGER.warning("%s", message)
            self._renderer_error = message
            self._render_fallback_active = True
            self._ambient_renderer = None
            result = None
        finally:
            self._render_costs.append((perf_counter()-started)*1000)
        if was_fallback != self._render_fallback_active:
            self._invalidate_renderer_targets()
        return result

    def preview_ambient(self, rendering: dict[str, Any], lights: dict[str, Any]) -> dict[str, Any]:
        """Stateless draft preview from the cached TV frame; never sends output."""
        config = normalize_rendering({**rendering, "mode": "ambient"}, lights)
        if self._tv_preview_payload is None:
            return {"available": False, "colors": {}, "running": self._running}
        if self._ambient_preview_renderer is None:
            self._ambient_preview_renderer = AmbientRenderer(config, lights)
        else:
            self._ambient_preview_renderer.configure(config, lights)
        self._ambient_preview_renderer.reset_temporal()
        result = self._ambient_preview_renderer.render(self._tv_preview_payload, monotonic(), self.source)
        return {"available": True, "running": self._running,
                "colors": {entity_id: list(rgb) for entity_id, rgb in result.colors.items()},
                "primary": {entity_id: list(rgb) for entity_id, rgb in result.primary.items()},
                "raw_luma": result.raw_luma}

    async def color_diagnostics(self, preset, entity, pattern):
        """Run the real pipeline on an isolated manager with no TV or workers."""
        if entity not in preset.get("lights", {}):
            raise ValueError("Select a light in the draft preset")
        draft = {**preset, "lights": {entity: preset["lights"][entity]},
                 "rendering": normalize_rendering(preset.get("rendering"), preset["lights"])}
        probe = AmbilightSyncManager(
            self.hass, entry=self.entry, host=self.host,
            api_version=self._tv_client_options["api_version"], system=self.system,
            username=None, password=None, diagnostic=True,
            profile_config={"active_preset": "debug", "presets": {"debug": draft}},
        )
        probe._capture_light(entity)
        state = self.hass.states.get(entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or entity not in probe.light_configs:
            raise ValueError("The test light is unavailable")
        def trace(frame, source):
            # Each source starts with fresh black, smoothing and scene history.
            probe._reset_diagnostic_frame()
            probe._queue_colors(frame, now=monotonic(), source=source)
            result = dict(probe._previews.get(entity, {}))
            result["samples"] = extract_tv_preview(frame)
            if queued := probe._pending.get(entity):
                command = queued.command
                result["command"] = {
                    "service": "light.turn_on" if command.on else "light.turn_off",
                    "data": probe._light_command_data(entity, state, command),
                }
            return result
        if pattern != "compare":
            counts = self._tv_preview_payload.counts if self._tv_preview_payload is not None else ()
            return {"test": trace(diagnostic_frame(pattern, counts if 0 < sum(counts) <= 400 else (16,)*4), "debug")}
        frames, results = {}, {}
        # A single on-demand pair, serialized with the existing TV reader.
        async with asyncio.timeout(_TV_REQUEST_TIMEOUT*3), self._tv_lock:
            for source, read in ((SOURCE_PROCESSED, self.tv.getAmbilightProcessed),
                                 (SOURCE_MEASURED, self.tv.getAmbilightMeasured)):
                try:
                    async with asyncio.timeout(_TV_REQUEST_TIMEOUT):
                        frame = decode_frame(await read())
                    frames[source] = frame
                except (GeneralFailure, RuntimeError, OSError, ValueError, TimeoutError) as exc:
                    results[source] = {"error": str(exc) or "No response from TV"}
        for source, frame in frames.items():
            results[source] = trace(frame, source) if frame.pixels else {"error": "No samples"}
        return {source: results[source] for source in (SOURCE_PROCESSED, SOURCE_MEASURED)}

    def _reset_diagnostic_frame(self):
        """Use a fresh pipeline for each still image without touching live state."""
        self._reset_runtime_state()
        self._lab.configure(self.global_settings["lab"])
        self._scene.reset()
        self._response.reset()
        self._effects.reset()

    def start_color_test(self, entity, pattern, owner):
        if not self._running or entity not in self.light_configs or self._output_blocked(entity):
            raise ValueError("The test requires a participating light in the running preset")
        if self._debug_output is not None and self._debug_output[0] != owner:
            raise ValueError("Another panel is testing a light")
        counts = self._tv_preview_payload.counts if self._tv_preview_payload is not None else ()
        frame = diagnostic_frame(pattern, counts if 0 < sum(counts) <= 400 else (16,)*4)
        self.stop_color_test(owner, replay=False)
        if self.rendering_config["mode"] == "ambient":
            room = self.rendering_config["room"]
            rendering = {**self.rendering_config, "room": {"tv": room["tv"], "lights": {entity: room["lights"][entity]}}}
            self._debug_renderer = AmbientRenderer(rendering, self.light_configs)
        self._handoff.add(entity)
        self._debug_output = owner, entity
        self._debug_task = self.entry.async_create_background_task(
            self.hass, self._play_color_test(frame, entity), f"{self.entry_id} Ambilight color test",
        )

    async def _play_color_test(self, frame, entity):
        expires = monotonic()+COLOR_TEST_SECONDS
        try:
            while self._running and not self._output_blocked(entity) and (now := monotonic()) < expires:
                self._queue_colors(frame, now, source="debug", only=entity)
                await asyncio.sleep(min(1/self.poll_rate, max(0, expires-monotonic())))
        finally:
            if self._debug_task is asyncio.current_task():
                self.stop_color_test()

    def stop_color_test(self, owner=None, *, replay=True):
        if self._debug_output is None or (owner is not None and self._debug_output[0] != owner):
            return
        _, entity = self._debug_output
        self._debug_output = None
        task, self._debug_task = self._debug_task, None
        self._debug_renderer = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._cancel_black_flow(entity, reason="end color test")
        self._black_state.pop(entity, None)
        self._invalidate_renderer_targets({entity}, preserve_smoothed=True)
        self._handoff.add(entity)
        if replay and self._running and self._tv_preview_payload is not None:
            self._queue_colors(self._tv_preview_payload, only=entity)

    def _snapshot_lights(self) -> None:
        self._snapshot = {}
        for entity_id in self._all_lights():
            if self._output_blocked(entity_id):
                continue
            self._capture_light(entity_id)

    async def _restore_lights(self) -> None:
        await self._restore_entities(set(self._snapshot), transition=float(self.global_settings.get(CONF_RESTORE_TRANSITION, 1.5)))

    async def _stop_for_inactivity(self) -> None:
        async with self._lifecycle_lock:
            if not self._running:
                return
            if self._task is asyncio.current_task():
                self._task = None  # the producer must not cancel/await itself
            await self._async_stop_locked(restore=bool(self.global_settings.get(CONF_RESTORE_ON_INACTIVITY, True)))
            self._last_stop_reason = "inactivity"
            if isinstance(self.hass, HomeAssistant):
                async_dispatcher_send(self.hass, f"ambilight_sync_{self.entry_id}_state")

    async def _restore_entities(self, selected: set[str], transition: float = 0) -> None:
        calls = []
        entities: list[str] = []
        for entity_id, snapshot in self._snapshot.items():
            if entity_id not in selected or entity_id not in self._touched_lights or self._output_blocked(entity_id):
                continue
            if snapshot.state not in (STATE_ON, STATE_OFF):
                continue
            entities.append(entity_id)
            calls.append(self._restore_snapshot(entity_id, snapshot, transition))

        if calls:
            results = await asyncio.gather(*calls, return_exceptions=True)
            self._last_restore_error = None
            for entity_id, result in zip(entities, results, strict=True):
                if isinstance(result, BaseException):
                    error = str(result) or type(result).__name__
                    self._last_restore_error = f"{entity_id}: Restore failed: {error}"
                    _LOGGER.warning("Light restore failed for %s: %s", entity_id, error)

    async def _restore_snapshot(self, entity_id, snapshot, transition):
        async with asyncio.timeout(_LIGHT_LOCK_TIMEOUT), self._output_lock(entity_id):
            if entity_id not in self._claimed_lights or self._output_blocked(entity_id):
                return
            state = self.hass.states.get(entity_id)
            if state is None or state.state not in (STATE_ON, STATE_OFF):
                raise RuntimeError("Light is unavailable during restore")
            data = snapshot_data(entity_id, state, snapshot, transition) if snapshot.state == STATE_ON else {ATTR_ENTITY_ID: entity_id}
            if transition > 0 and light_capabilities(state)["transition"]:
                data[ATTR_TRANSITION] = transition
            timing = await self._call_light(
                SERVICE_TURN_ON if snapshot.state == STATE_ON else SERVICE_TURN_OFF, data, restore=True,
            )
            state = self.hass.states.get(entity_id)
            if timing is not None and (state is None or state.state not in (STATE_ON, STATE_OFF)):
                raise RuntimeError("Light became unavailable during restore")

    async def _run_loop(self) -> None:
        while self._running:
            started = monotonic()
            try:
                payload, now = await self._fetch_payload()
                self._record_timestamp(self._tv_poll_times, now)
                all_zero = payload.all_zero
                self._update_stuck_processed_watch(payload, now, all_zero)
                action = self._inactivity.observe(
                    all_zero, now,
                    str(self.global_settings.get(CONF_INACTIVITY_MODE, "none")),
                    float(self.global_settings.get(CONF_INACTIVITY_TIMEOUT, 60)),
                )
                if action == "stop":
                    await self._stop_for_inactivity()
                    return
                self._queue_colors(payload, now, all_zero)
                self._tv_last_error = None
            except asyncio.CancelledError:
                raise
            except (GeneralFailure, RuntimeError, OSError, ValueError) as exc:
                self._inactivity.reset()
                self._lab.interrupt()
                self._scene.reset()
                self._response.reset()
                self._effects.reset()
                self._tv_last_error = str(exc) or type(exc).__name__
                self._log_tv_error(exc)
            except Exception as exc:  # Defensive: keep long-running sync alive.
                self._inactivity.reset()
                self._lab.interrupt()
                self._scene.reset()
                self._response.reset()
                self._effects.reset()
                self._tv_last_error = str(exc) or type(exc).__name__
                self._log_tv_error(exc, unexpected=True)

            poll_rate = max(MIN_UPDATE_RATE, min(MAX_UPDATE_RATE, self.effective_poll_rate))
            period = 1.0 / poll_rate
            elapsed = monotonic() - started
            delay = self._poll_delay(period, elapsed)
            if self._tv_failures >= _TV_RECOVER_AFTER_FAILURES and delay > 0:
                try:
                    async with asyncio.timeout(delay):
                        await self._recovery_ready.wait()
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(delay)
            self._recovery_ready.clear()

    def _poll_delay(self, period: float, elapsed: float) -> float:
        normal = max(0.0, period - elapsed)
        if self._tv_failures < _TV_RECOVER_AFTER_FAILURES:
            return normal
        # Retry promptly through short interruptions, then use a capped delay.
        # Jitter keeps several disconnected TVs from polling in lockstep.
        if self._recovery_ready.is_set():
            return 0.0
        delay = min(8.0, 0.5 * 2 ** min(5, self._tv_failures - _TV_RECOVER_AFTER_FAILURES))
        return max(normal, delay * uniform(0.85, 1.0))

    def _log_tv_error(self, exc: Exception, *, unexpected: bool = False) -> None:
        now = monotonic()
        if now - self._tv_last_error_log_at < 30:
            return
        if unexpected:
            _LOGGER.exception("Unexpected Ambilight TV/polling error")
        else:
            _LOGGER.warning("Ambilight TV/polling error: %s", exc)
        self._tv_last_error_log_at = now

    def _create_tv_client(self) -> PhilipsTV:
        """Use the same library, credentials and transport as the original client."""
        options = dict(self._tv_client_options)
        if getattr(self, "_read_transport", None) == "http":
            options.update(username=None, password=None)
        tv = PhilipsTV(**options)
        if getattr(self, "_read_transport", None) in ("http", "https"):
            tv.protocol = self._read_transport
            if self._read_transport == "http":
                tv.session.auth = None
        return tv

    def _schedule_connection_recovery(self) -> None:
        if not self._running or self._tv_failures < _TV_RECOVER_AFTER_FAILURES or monotonic() < self._discovery_next_at:
            return
        if self._recovery_task is not None and not self._recovery_task.done():
            return
        self._discovery_next_at = monotonic() + 30.0
        self._recovery_task = self.entry.async_create_background_task(self.hass, self._recover_connection(), f"{self.entry_id} TV recovery")

    async def _recover_connection(self) -> None:
        if not self._running or not self._tv_failures:
            return
        epoch = self._connection_epoch
        recovered = None
        self._connection_state = "searching"
        try:
            async with asyncio.timeout(20):
                recovered = await recover_connection(self.hass, dict(self._tv_client_options), getattr(self.entry, "unique_id", None), self.source)
            if recovered is None:
                if self._tv_failures:
                    self._connection_state = "unavailable"
                return
            async with self._tv_lock:
                if epoch != self._connection_epoch or not self._running or not self._tv_failures:
                    return
                # Persist only after identity and a real color response match.
                # Read current data so unrelated config edits are preserved.
                data = {**self.entry.data, "host": recovered.host, COLOR_TRANSPORT: recovered.transport}
                self.hass.config_entries.async_update_entry(self.entry, data=data)
                previous = self.tv
                self.tv = recovered.tv
                self.host = recovered.host
                self._read_transport = recovered.transport
                self._tv_client_options["host"] = recovered.host
                self._tv_reconnects += 1
                self._tv_reconnect_at = monotonic() + _TV_RECOVER_INTERVAL
                self._connection_state = "reconnecting"
                self._recovery_ready.set()
                recovered = None
                await complete_transaction(self._close_tv_client(previous))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._tv_failures:
                self._connection_state = "unavailable"
            _LOGGER.debug("TV rediscovery unavailable: %s", exc)
        finally:
            if recovered is not None:
                await close_client(recovered.tv)

    async def _close_tv_client(self, tv: PhilipsTV) -> None:
        """Bound cleanup so a failed old connection cannot stall recovery."""
        try:
            async with asyncio.timeout(_TV_CLOSE_TIMEOUT):
                await tv.session.aclose()
        except Exception as exc:
            _LOGGER.debug("Philips client cleanup failed: %s", exc)

    async def _fetch_payload(self) -> tuple[ColorFrame, float]:
        async with self._tv_lock:
            try:
                if (
                    self._tv_failures >= _TV_RECOVER_AFTER_FAILURES
                    and monotonic() >= self._tv_reconnect_at
                ):
                    previous = self.tv
                    self._tv_reconnect_at = monotonic() + _TV_RECOVER_INTERVAL
                    # Swap before cleanup: cancellation still leaves a live
                    # current client for Stop/Shutdown to own and close.
                    self.tv = self._create_tv_client()
                    self._tv_reconnects += 1
                    await complete_transaction(self._close_tv_client(previous))
                async with asyncio.timeout(_TV_REQUEST_TIMEOUT):
                    if self.source == SOURCE_MEASURED:
                        payload = await self.tv.getAmbilightMeasured()
                    else:
                        payload = await self.tv.getAmbilightProcessed()
                received_at = monotonic()
                frame = decode_frame(payload)
                if not frame.pixels:
                    raise GeneralFailure(
                        f"Philips Ambilight {self.source} returned no valid color samples"
                    )
            except Exception as exc:
                self._tv_failures += 1
                self._connection_state = ("auth_required" if isinstance(exc, AutenticationFailure) else
                                          "disconnected" if isinstance(exc, (ConnectionFailure, OSError)) else "api_unavailable")
                self._schedule_connection_recovery()
                raise
            self._tv_failures = 0
            self._last_tv_success = datetime.now(timezone.utc).isoformat()
            self._connection_state = "connected"
            return frame, received_at

    def _update_stuck_processed_watch(self, payload: Any, now: float, all_zero: bool | None = None) -> None:
        if self.source != SOURCE_PROCESSED or not (payload_is_all_zero(payload) if all_zero is None else all_zero):
            self._stuck_processed_black_since = None
            self._stuck_processed_warned = False
            self._stuck_diag_retry_at = 0.0
            return

        if self._stuck_processed_black_since is None:
            self._stuck_processed_black_since = now
            return

        if (
            not self._stuck_processed_warned
            and now - self._stuck_processed_black_since >= STUCK_PROCESSED_SECONDS
            and now >= self._stuck_diag_retry_at
            and (self._stuck_diag_task is None or self._stuck_diag_task.done())
        ):
            self._stuck_diag_retry_at = now + _STUCK_DIAGNOSTIC_RETRY_SECONDS
            self._stuck_diag_task = self.entry.async_create_background_task(
                self.hass,
                self._diagnose_stuck_processed(),
                f"{self.entry_id} Ambilight processed diagnostic",
            )

    async def _diagnose_stuck_processed(self) -> None:
        """Confirm the known Philips all-zero processed state without changing output."""
        diagnostic_tv = None
        black_since = self._stuck_processed_black_since
        try:
            # A short-lived read client lets diagnostics finish without taking
            # the normal poll lock or poisoning its dead-endpoint cache.
            diagnostic_tv = self._create_tv_client()
            async with asyncio.timeout(2.0):
                get_req = diagnostic_tv.getReq
                power = await get_req("ambilight/power")
                current = await get_req("ambilight/currentconfiguration")
                tv_active: bool | None = None
                for path in ("powerstate", "screenstate"):
                    try:
                        state = await get_req(path)
                    except Exception:
                        continue
                    value = str(state.get(path, "")).lower() if isinstance(state, dict) else ""
                    if value in ("on", "off", "standby"):
                        tv_active = value == "on"
                        break

            if self.source != SOURCE_PROCESSED or self._stuck_processed_black_since != black_since:
                return

            ambilight_on = isinstance(power, dict) and str(power.get("power", "")).lower() == "on"
            follow_video = isinstance(current, dict) and str(current.get("styleName", "")).upper() == "FOLLOW_VIDEO"
            if ambilight_on and follow_video and tv_active is True:
                self._stuck_processed_warned = True
                _LOGGER.warning(
                    "Philips Ambilight processed API has returned only 0,0,0 for %.0fs "
                    "while Ambilight is On and FOLLOW_VIDEO is active. The TV API may be "
                    "stuck; Ambilight Sync will not substitute cached colors.",
                    STUCK_PROCESSED_SECONDS,
                )
            else:
                _LOGGER.debug(
                    "Long all-zero processed frame: Ambilight on=%s Follow Video=%s TV active=%s; stuck state unconfirmed",
                    ambilight_on,
                    follow_video,
                    tv_active,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Philips stuck-processed diagnostic failed: %s", exc)
        finally:
            if diagnostic_tv is not None:
                await self._close_tv_client(diagnostic_tv)

    @staticmethod
    def _mix_rgb(colors: list[tuple[RGB, float]]) -> RGB | None:
        total = sum(max(0.0, weight) for _, weight in colors)
        if total <= 0:
            return None
        return tuple(
            max(
                0,
                min(
                    255,
                    round(
                        sum(rgb[index] * max(0.0, weight) for rgb, weight in colors)
                        / total
                    ),
                ),
            )
            for index in range(3)
        )  # type: ignore[return-value]

    def _mapping_sources(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        """Return configured manual zone sources. Spatial mode uses raw pixels."""
        return list(config.get("sources", []))

    def _spatial_samples(
        self,
        entity_id: str,
        payload: Any,
        frame_cache: dict[str, WeightedSamples] | None = None,
    ) -> WeightedSamples:
        if frame_cache is not None and entity_id in frame_cache:
            return frame_cache[entity_id]
        config = self.light_configs.get(entity_id, {})
        x = float(config.get(CONF_POSITION_X, 0.0))
        y = float(config.get(CONF_POSITION_Y, 0.0))
        falloff = float(config.get(CONF_POSITION_FALLOFF, 45.0))
        frame = decode_frame(payload)
        key = (frame.counts, x, y, falloff)
        cached = self._spatial_geometry.get(entity_id)
        if cached is None or cached[0] != key:
            cached = self._spatial_geometry[entity_id] = (
                key, spatial_geometry(frame.counts, x, y, falloff),
            )
        geometry = cached[1]
        self._spatial_maps[entity_id] = SpatialFrame(geometry, frame.pixels)
        samples = [(rgb, segment["weight"])
                   for rgb, segment in zip(frame.pixels, geometry, strict=True)
                   if segment["active"]]
        if frame_cache is not None:
            frame_cache[entity_id] = samples
        return samples

    @staticmethod
    def _scene_cut_score(previous: RGB | None, current: RGB) -> float:
        """Return a 0..100-ish visual discontinuity score for one light region."""
        if previous is None:
            return 0.0
        max_rgb_distance = (3.0 * 255.0 * 255.0) ** 0.5
        rgb_delta = color_distance(previous, current) / max_rgb_distance * 100.0
        luma_delta = abs(
            rec709_luminance_percent(previous) - rec709_luminance_percent(current)
        )
        return max(0.0, min(100.0, max(rgb_delta, luma_delta)))

    @staticmethod
    def _zone_samples(payload, settings, cache: dict[float, ZoneSamples]) -> ZoneSamples:
        corner = float(settings.get(CONF_CORNER_INFLUENCE, 0.0))
        zones = cache.get(corner)
        if zones is None:
            zones = cache[corner] = ZoneSamples(extract_zone_samples(payload, corner), {}, {})
        return zones

    def _selected_color(
        self,
        entity_id: str,
        payload: Any,
        settings: dict[str, Any],
        samples_cache: dict[float, ZoneSamples],
        spatial_cache: dict[str, WeightedSamples] | None = None,
    ) -> RGB | None:
        config = self.light_configs.get(entity_id)
        if not config:
            return None

        mode = str(settings[CONF_COLOR_MODE])
        if str(config.get(CONF_POSITION_MODE, "manual")) == POSITION_MODE_SPATIAL:
            spatial = self._spatial_samples(entity_id, payload, spatial_cache)
            if not spatial:
                return None
            selected = color_from_samples(spatial, mode)
            if selected is not None:
                _LOGGER.debug(
                    "Light %s color mode=%s position=spatial x=%.0f y=%.0f falloff=%.0f%% segments=%d selected=%s",
                    entity_id,
                    mode,
                    float(config.get(CONF_POSITION_X, 0.0)),
                    float(config.get(CONF_POSITION_Y, 0.0)),
                    float(config.get(CONF_POSITION_FALLOFF, 45.0)),
                    len(spatial),
                    selected,
                )
            return selected

        zones = self._zone_samples(payload, settings, samples_cache)
        samples_by_zone = zones.samples
        if not samples_by_zone:
            raise RuntimeError("TV returned no Ambilight color data")

        source_colors: list[tuple[RGB, float]] = []
        debug_sources: list[str] | None = [] if _LOGGER.isEnabledFor(logging.DEBUG) else None
        for source in self._mapping_sources(config):
            zone = str(source.get("zone", ZONE_ALL))
            weight = float(source.get("weight", 0.0))
            if weight <= 0:
                continue
            sample_zone = zone if zone in samples_by_zone else ZONE_ALL
            key = (sample_zone, mode)
            if key not in zones.colors:
                zones.colors[key] = color_from_samples(samples_by_zone.get(sample_zone, []), mode)
            color = zones.colors[key]
            if color is None:
                continue
            source_colors.append((color, weight))
            if debug_sources is not None:
                debug_sources.append(f"{zone}:{weight:g}%={color}")

        selected = self._mix_rgb(source_colors)
        if selected is not None and debug_sources is not None:
            _LOGGER.debug(
                "Light %s color mode=%s position=%s mixer=[%s] selected=%s",
                entity_id,
                mode,
                config.get(CONF_POSITION_MODE, "manual"),
                ", ".join(debug_sources),
                selected,
            )
        return selected

    def _light_output_rate(self, entity_id: str, settings: dict[str, Any], *, scene_selected: bool, recovering: bool) -> float:
        rate = max(
            MIN_UPDATE_RATE,
            min(MAX_UPDATE_RATE, float(settings.get(CONF_UPDATE_RATE, self.update_rate))),
        )
        if scene_selected or self._response.selected(entity_id):
            rate = min(rate, self.effective_poll_rate)
        if scene_selected:
            rate = self._scene.rate(entity_id, rate, recovering=recovering)
        rate = self._response.rate(entity_id, rate)
        if scene_selected:
            self._scene.rates[entity_id] = rate
        return rate

    def _light_update_due(self, entity_id: str, rate: float, now: float) -> bool:
        last = self._last_normal_queued_at.get(entity_id)
        return last is None or now - last + 1e-9 >= (1.0 / rate)

    def _raw_source_luminance(
        self,
        entity_id: str,
        payload: Any,
        settings: dict[str, Any],
        samples_cache: dict[float, ZoneSamples],
        spatial_cache: dict[str, WeightedSamples] | None = None,
    ) -> float | None:
        """Return weighted Rec.709 luminance from raw Ambilight samples.

        Black detection deliberately happens before Average/Perceptual/Dominant
        processing. Color algorithms decide what hue to display; they must not
        decide whether the TV content is black.
        """
        config = self.light_configs.get(entity_id)
        if not config:
            return None

        if str(config.get(CONF_POSITION_MODE, "manual")) == POSITION_MODE_SPATIAL:
            spatial = self._spatial_samples(entity_id, payload, spatial_cache)
            if not spatial:
                return None
            weighted_luma = sum(
                rec709_luminance_percent(rgb) * max(0.0, float(weight))
                for rgb, weight in spatial
            )
            total_weight = sum(max(0.0, float(weight)) for _, weight in spatial)
            return weighted_luma / total_weight if total_weight > 0 else None

        zones = self._zone_samples(payload, settings, samples_cache)
        samples_by_zone = zones.samples
        if not samples_by_zone:
            return None

        weighted_luma = 0.0
        total_weight = 0.0
        for source in self._mapping_sources(config):
            zone = str(source.get("zone", ZONE_ALL))
            source_weight = max(0.0, float(source.get("weight", 0.0)))
            if source_weight <= 0:
                continue
            sample_zone = zone if zone in samples_by_zone else ZONE_ALL
            if sample_zone not in zones.luminance:
                samples = samples_by_zone.get(sample_zone, [])
                sample_total = sum(max(0.0, float(weight)) for _, weight in samples)
                if sample_total <= 0:
                    continue
                zones.luminance[sample_zone] = sum(
                    rec709_luminance_percent(rgb) * max(0.0, float(weight))
                    for rgb, weight in samples
                ) / sample_total
            weighted_luma += zones.luminance[sample_zone] * source_weight
            total_weight += source_weight

        if total_weight <= 0:
            return None
        return weighted_luma / total_weight

    def _classify_black(
        self, entity_id: str, luminance: float, threshold: float
    ) -> tuple[bool, float, float]:
        """Classify black with zero meaning exact black and gentle hysteresis.

        At 0% there is intentionally no hysteresis: only true zero luminance is
        black. Above zero, hysteresis grows with the configured threshold and is
        capped at the historical 2 percentage points.
        """
        threshold = max(0.0, float(threshold))
        was_black = self._black_state.get(entity_id, False)
        hysteresis = 0.0 if threshold <= 0 else min(
            BLACK_HYSTERESIS_PERCENT, threshold * 0.25
        )
        effective_threshold = threshold + hysteresis if was_black else threshold
        black = luminance <= effective_threshold
        self._black_state[entity_id] = black
        return black, luminance, effective_threshold

    def _queue_colors(self, payload: Any, now: float | None = None, all_zero: bool | None = None,
                      *, source=None, only=None) -> None:
        payload = decode_frame(payload)
        now = monotonic() if now is None else now
        if source is None and payload is not self._tv_preview_payload:
            self._tv_preview_payload = payload
            self._tv_preview = None
            self._frame_received_at = now
        self._expire_external(now)
        lab_config = self._lab.config
        monitor = lab_config["dynamics_enabled"] or any(i["enabled"] for i in self._effects.imports)
        if (source != "debug" or self._diagnostic) and (self._lab.enabled or monitor):
            raw_samples = payload.pixels
            samples = raw_samples if len(raw_samples)<=400 else tuple(raw_samples[i*len(raw_samples)//400] for i in range(400))
            source = lab_config["pause_entity"]
            media = self.hass.states.get(source) if source else None
            media_state = media.state if media is not None else "unknown"
            if source.startswith("media_player.") and media_state == "on":
                media_state = "unknown"
            self._lab.observe(samples, now, media_state)
            if monitor:self._scene.observe(samples, now, payload.counts)
        if self._effects.imports:self._effects.begin(now, self.hass.states.get)
        # Once every black flow has completed, no timer, pending command or
        # renderer tail may be skipped. A nonzero frame always takes the full path.
        active = [e for e in self._all_lights() if not self._output_blocked(e)]
        phosphor = self.rendering_config.get("options", {}).get("phosphor_enabled", self.rendering_config.get("phosphor"))
        if (active and not phosphor and not self._handoff
                and not self._fade_tasks and not self._pending
                and all(e in self._black_faded and self._light_available.get(e) is True
                        and (state := self.hass.states.get(e)) is not None
                        and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN) for e in active)
                and (payload_is_all_zero(payload) if all_zero is None else all_zero)):
            self._black_processing_skipped += 1
            return
        samples_cache: dict[float, ZoneSamples] = {}
        # Color and black detection must use the same samples for this frame.
        # Keeping the cache local also handles profile/topology changes naturally.
        spatial_cache: dict[str, WeightedSamples] = {}
        now = monotonic() if now is None else now
        ambient = self._render_ambient(payload, now, source)

        for entity_id in self._all_lights():
            if only is not None and entity_id != only:
                continue
            if only is None and self._debug_output is not None and entity_id == self._debug_output[1]:
                continue
            if self._output_blocked(entity_id):
                continue
            state = self.hass.states.get(entity_id)
            available = state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            was_available = self._light_available.get(entity_id)
            self._light_available[entity_id] = available
            if was_available is True and not available:
                self._cancel_black_flow(entity_id, reason="light unavailable")
                self._black_state.pop(entity_id, None)
                self._last_nonblack_rgb.pop(entity_id, None)
            if available and was_available is False:
                self._light_last_errors.pop(entity_id, None)
            if not available or was_available is False:
                self._command_epoch[entity_id] += 1
                self._last_queued.pop(entity_id, None)
                self._last_successful.pop(entity_id, None)
                self._last_normal_queued_at.pop(entity_id, None)
                self._pending.pop(entity_id, None)
            if not available:
                if entity_id not in self._touched_lights:
                    self._snapshot.pop(entity_id, None)
                self._scene.forget(entity_id)
                self._response.forget(entity_id)
                self._effects.forget(entity_id)
                self._lab.forget(entity_id)
                self._extension_holds.discard(entity_id)
                if monitor or self._lab.enabled:self._smoothed.pop(entity_id,None)
                renderer = self._debug_renderer if source == "debug" and only is not None else self._ambient_renderer
                if renderer is not None:
                    renderer.forget(entity_id)
                self._light_last_errors[entity_id] = "Light entity is unavailable"
                continue
            settings = self._settings_for_light(entity_id)
            selected = (ambient.signal.get(entity_id) if ambient is not None else self._selected_color(
                entity_id, payload, settings, samples_cache, spatial_cache
            ))
            if selected is None:
                continue
            target = ambient.colors[entity_id] if ambient is not None else selected
            trace = None
            if self._diagnostic:
                spatial_rgb = (
                    ambient.spatial[entity_id] if ambient is not None else
                    self._selected_color(entity_id, payload, {**settings, CONF_COLOR_MODE: "average"},
                                         samples_cache, spatial_cache)
                )
                trace = {"spatial_rgb": spatial_rgb, "input_rgb": list(target)}
                if ambient is not None:
                    trace.update(source_rgb=list(selected), primary_rgb=list(ambient.primary[entity_id]))

            handoff = entity_id in self._handoff
            soft_handoff = self._handoff_until.get(entity_id, 0) > now
            previous_raw = self._last_selected_raw.get(entity_id)
            scene_cut_score = self._scene_cut_score(previous_raw, selected)
            self._last_selected_raw[entity_id] = selected
            self._last_scene_cut_score[entity_id] = scene_cut_score
            scene_cut_threshold = float(settings.get(CONF_SCENE_CUT_THRESHOLD, 0.0))
            scene_cut = bool(
                not (handoff or soft_handoff)
                and
                scene_cut_threshold > 0.0
                and previous_raw is not None
                and scene_cut_score >= scene_cut_threshold
            )

            input_luminance = (ambient.raw_luma[entity_id] if ambient is not None else self._raw_source_luminance(
                entity_id, payload, settings, samples_cache, spatial_cache
            ))
            if input_luminance is None:
                input_luminance = rec709_luminance_percent(selected)
            black, input_luminance, black_limit = self._classify_black(
                entity_id, input_luminance, float(settings[CONF_BLACK_THRESHOLD])
            )
            if black:
                self._color_handoff.pop(entity_id, None)
                self._extension_holds.discard(entity_id)
                self._scene.forget(entity_id)
                self._response.forget(entity_id)
                self._effects.forget(entity_id)
                self._lab.forget(entity_id)
                renderer = self._debug_renderer if source == "debug" and only is not None else self._ambient_renderer
                if renderer is not None:
                    renderer.forget(entity_id)
                self._handle_black_frame(
                    entity_id, settings, selected, input_luminance, black_limit, now
                )
                if trace is not None:
                    self._previews[entity_id].update(trace)
                continue

            returning_from_black = (
                entity_id in self._black_since
                or entity_id in self._black_faded
                or entity_id in self._fade_tasks
            )
            if scene_cut:
                self._scene_cut_count[entity_id] += 1
                _LOGGER.debug(
                    "Light %s scene cut score=%.1f threshold=%.1f",
                    entity_id,
                    scene_cut_score,
                    scene_cut_threshold,
                )
            scene_selected = self._scene.selected(entity_id)
            if scene_selected:
                if returning_from_black:
                    self._scene.pending_cuts[entity_id] = True
                elif scene_cut:
                    self._scene.pending_cuts.setdefault(entity_id, False)
                scene_cut = entity_id in self._scene.pending_cuts
            priority_frame = (returning_from_black or scene_cut) and not (handoff or soft_handoff)
            self._cancel_black_flow(
                entity_id,
                reason="scene cut/non-black priority" if priority_frame else "non-black frame",
            )

            policy = {"plans": [], "rate": None, "transition": None, "hold": False}
            if self._effects.imports:
                source_brightness = output_brightness(target, float(settings[CONF_INTENSITY]), float(settings[CONF_BRIGHTNESS]), float(settings[CONF_MINIMUM_BRIGHTNESS]), settings["brightness_model"])
                original_rgb, original_level = snapshot_light(self._snapshot.get(entity_id))
                point = self.rendering_config.get("room",{}).get("lights",{}).get(entity_id,{})
                tv_point = self.rendering_config.get("room",{}).get("tv",{})
                spatial = {k:float(point.get(k,0)) for k in ("x","y","z")}
                spatial["distance"] = math.sqrt(sum((spatial[k]-float(tv_point.get(k,0)))**2 for k in ("x","y","z")))
                policy = self._effects.prepare(entity_id, target, source_brightness, now, {"activity":self._scene.activity,"mean_change":self._scene.mean_change,"changed_zones":self._scene.changed_zones,"paused":float(self._lab.media_state in ("paused","on")),**dict(zip(("original_r","original_g","original_b"),original_rgb)),"original_brightness":original_level/255*100,**spatial})
                if policy["hold"]:
                    if entity_id not in self._extension_holds:
                        self._command_epoch[entity_id] += 1
                        for values in (self._pending,self._last_queued,self._last_successful,self._last_normal_queued_at,self._smoothed):values.pop(entity_id,None)
                        self._lab.forget(entity_id)
                        self._scene.forget(entity_id)
                        self._response.forget(entity_id)
                        self._extension_holds.add(entity_id)
                    self._previews[entity_id] = {"state":"effect_hold","effects":["custom:"+i for i,_ in policy["plans"]]}
                    continue
                if entity_id in self._extension_holds:
                    self._extension_holds.discard(entity_id)
                    self._handoff.add(entity_id)
                    handoff = True
                if policy["rate"] is not None or (policy["transition"] is not None and not priority_frame):
                    settings = dict(settings)
                if policy["rate"] is not None:
                    settings[CONF_UPDATE_RATE] = min(float(settings[CONF_UPDATE_RATE]), policy["rate"])
                if policy["transition"] is not None and not priority_frame:
                    settings[CONF_TRANSITION] = policy["transition"]
            output_rate = self._light_output_rate(
                entity_id, settings, scene_selected=scene_selected,
                recovering=priority_frame and self._scene.pending_cuts.get(entity_id, False),
            )
            if (scene_selected or not priority_frame) and not self._light_update_due(entity_id, output_rate, now):
                continue
            self._scene.pending_cuts.pop(entity_id, None)

            # Reuse existing frame smoothing only for the short handoff when a
            # light has no native transition. No timer, extra frame or transport.
            if handoff and not light_capabilities(state)["transition"]:
                self._handoff_until[entity_id] = now + .4
                soft_handoff = True
                if entity_id not in self._smoothed:
                    attrs = state.attributes
                    self._smoothed[entity_id] = ((0, 0, 0) if state.state == STATE_OFF else
                        tuple(attrs.get("rgb_color") or (attrs.get("brightness", 128),)*3))

            if priority_frame:
                # A cut should visually catch up immediately. Carrying the old
                # smoothing accumulator across a cut would recreate the lag we
                # are explicitly trying to remove.
                smoothed = self._scene.smooth(entity_id, self._smoothed.get(entity_id), target, now, 0, float(settings[CONF_UPDATE_RATE]), snap=True) if scene_selected else target
            elif scene_selected:
                smoothed = self._scene.smooth(entity_id,self._smoothed.get(entity_id),target,now,max(50.0 if soft_handoff else 0.0,float(settings[CONF_SMOOTHING])),min(float(settings[CONF_UPDATE_RATE]),self.poll_rate))
            else:
                smoothed = smooth_rgb(
                    self._smoothed.get(entity_id), target, max(50.0 if soft_handoff else 0.0, float(settings[CONF_SMOOTHING]))
                )
            self._smoothed[entity_id] = smoothed
            neutral_rgb = stabilized_color(
                smoothed, float(settings[CONF_NEUTRAL_STRENGTH]),
                float(settings[CONF_NEUTRAL_NOISE_FLOOR]),
            )
            # Raw samples already proved this frame is non-black. Averaging or
            # smoothing can nevertheless round sub-unit RGB to zero; that has
            # no reliable hue and must not send black RGB at the brightness floor.
            if max(smoothed) == 0 and input_luminance > 0:
                neutral_rgb = (255, 255, 255)
            rgb = adjust_saturation(neutral_rgb, float(settings[CONF_SATURATION]))
            corrected_rgb = rgb

            # Output luma controls light output; Minimum brightness is applied
            # afterwards and therefore never changes black classification.
            brightness_model = settings["brightness_model"]
            output_luminance = output_luminance_percent(smoothed, brightness_model)
            brightness_pct = float(settings[CONF_BRIGHTNESS])
            raw_brightness = round(255.0 * (output_luminance / 100.0) * (brightness_pct / 100.0) * float(settings[CONF_INTENSITY]) / 100.0)
            floor_percent = min(float(settings[CONF_MINIMUM_BRIGHTNESS]), brightness_pct)
            brightness = output_brightness(smoothed, float(settings[CONF_INTENSITY]), brightness_pct, floor_percent, brightness_model)
            reasons = []
            calibration_enabled = lab_config["calibration_enabled"]
            auto_selected = self._response.selected(entity_id)
            capabilities = light_capabilities(state) if calibration_enabled or auto_selected else {}
            if self._lab.enabled or calibration_enabled:
                brightness_range = None
                if calibration_enabled and capabilities["brightness"]:
                    brightness_range = (round(255 * floor_percent / 100), round(255 * brightness_pct / 100))
                rgb, brightness, reasons = self._lab.decorate(
                    entity_id, rgb, brightness, self._snapshot.get(entity_id), now,
                    brightness_range=brightness_range, color_supported=capabilities.get("color", False),
                )
            if policy["plans"]:
                rgb, brightness, custom_reasons = self._effects.decorate(policy, rgb, brightness)
                reasons.extend(custom_reasons)
            if ramp := self._color_handoff.get(entity_id):
                started, level, original_rgb = ramp
                progress = max(0.0, min(1.0, (now-started)/.4))
                if brightness > 0 and progress < 1:
                    brightness = max(1, round(level+(brightness-level)*progress))
                    if original_rgb is not None:
                        rgb = tuple(round(a+(b-a)*progress) for a, b in zip(original_rgb, rgb, strict=True))
                else:
                    self._color_handoff.pop(entity_id, None)
            adaptive_transition = False
            if auto_selected:
                adaptive_transition = not handoff and capabilities["brightness"] and capabilities["transition"]
                reasons.append("auto")
            if scene_selected:
                reasons.append("dynamics")
            self._last_nonblack_rgb[entity_id] = rgb
            self._previews[entity_id] = {
                "effects": reasons,
                "input_rgb": list(target),
                "smoothed_rgb": [round(channel, 3) for channel in smoothed],
                "neutral_rgb": list(neutral_rgb),
                "source_luminance": round(output_luminance, 3),
                "intensity": float(settings[CONF_INTENSITY]),
                "output_rgb": list(rgb),
                "brightness": brightness,
                "luminance": round(input_luminance, 2),
                "state": "active",
                "scene_cut": bool(scene_cut),
                "scene_cut_score": round(scene_cut_score, 1),
                "spatial_map": (
                    self._spatial_maps.get(entity_id, [])
                    if str(self.light_configs.get(entity_id, {}).get(CONF_POSITION_MODE, "manual")) == POSITION_MODE_SPATIAL
                    else []
                ),
            }
            if ambient is not None:
                self._previews[entity_id].update({
                    "rendering_mode": "ambient", "source_rgb": list(selected),
                    "primary_rgb": list(ambient.primary[entity_id]),
                    "position_3d": dict(self.rendering_config["room"]["lights"][entity_id]),
                    "spatial_map": [],
                })
            if trace is not None:
                self._previews[entity_id].update(trace, corrected_rgb=corrected_rgb)

            _LOGGER.debug(
                "Light %s luminance=%.2f%% output_luma=%.2f%% black_threshold=%.2f%% "
                "brightness raw=%d minimum=%.1f%% final=%d rgb=%s",
                entity_id,
                input_luminance,
                output_luminance,
                float(settings[CONF_BLACK_THRESHOLD]),
                raw_brightness,
                floor_percent,
                brightness,
                rgb,
            )

            previous = self._last_queued.get(entity_id) or self._last_successful.get(entity_id)
            threshold = float(settings[CONF_THRESHOLD])
            if brightness == 0 and previous is not None and not previous.on:
                continue  # a full blend to an originally-off light needs one OFF
            if (not handoff and not priority_frame and previous is not None
                    and previous.on and previous.rgb is not None):
                if (
                    color_distance(previous.rgb, rgb) < threshold
                    and abs(previous.brightness - brightness) < max(2.0, threshold / 2.0)
                ):
                    continue

            transition = (
                float(settings[CONF_SCENE_CUT_TRANSITION])
                if priority_frame
                else float(settings[CONF_TRANSITION])
            )
            scene_transition = scene_selected and not (handoff or soft_handoff)
            if scene_transition:
                transition = self._scene.transition(output_rate)
                if policy["transition"] is not None and not priority_frame:
                    transition = min(transition, policy["transition"])
            if handoff:
                resume = self._resume_transition.pop(entity_id, .4)
                transition = max(resume, transition)
                self._handoff.discard(entity_id)
            self._queue_command(
                entity_id,
                LightCommand(
                    on=brightness > 0,
                    rgb=rgb,
                    brightness=brightness,
                    transition=transition,
                    adaptive_transition=adaptive_transition,
                    scene_transition=scene_transition,
                ),
                normal=True,
                queued_at=now,
            )

    def _handle_black_frame(
        self,
        entity_id: str,
        settings: dict[str, Any],
        selected: RGB,
        luminance: float,
        effective_threshold: float,
        now: float,
    ) -> None:
        first = self._black_since.setdefault(entity_id, now)
        hold_seconds = max(0.0, float(settings[CONF_BLACK_HOLD]) / 1000.0)
        elapsed = now - first

        current = self._previews.get(entity_id, {})
        current.update(
            {
                "input_rgb": list(selected),
                "luminance": round(luminance, 2),
                "black_limit": round(effective_threshold, 2),
                "state": "holding" if elapsed < hold_seconds else "black",
                "spatial_map": (
                    self._spatial_maps.get(entity_id, [])
                    if str(self.light_configs.get(entity_id, {}).get(CONF_POSITION_MODE, "manual")) == POSITION_MODE_SPATIAL
                    else []
                ),
            }
        )
        self._previews[entity_id] = current

        if entity_id in self._black_faded or entity_id in self._fade_tasks:
            return
        if elapsed < hold_seconds:
            _LOGGER.debug(
                "Light %s black hold %.0f/%.0f ms (luma %.2f%% <= %.2f%%)",
                entity_id,
                elapsed * 1000.0,
                hold_seconds * 1000.0,
                luminance,
                effective_threshold,
            )
            return

        _LOGGER.debug(
            "Light %s black confirmed by polling after %.0f ms; starting device transition fade",
            entity_id,
            elapsed * 1000.0,
        )
        self._start_black_fade(entity_id, settings)

    def _start_black_fade(self, entity_id: str, settings: dict[str, Any]) -> None:
        if self._diagnostic:
            return
        if entity_id in self._fade_tasks or entity_id in self._black_faded:
            return
        task = self.entry.async_create_background_task(
            self.hass,
            self._software_fade_to_black(entity_id, dict(settings)),
            f"{self.entry_id} Ambilight black fade {entity_id}",
        )
        self._fade_tasks[entity_id] = task
        task.add_done_callback(
            lambda completed, light=entity_id: self._fade_task_done(light, completed)
        )

    def _fade_task_done(self, entity_id: str, task: asyncio.Task[None]) -> None:
        if self._fade_tasks.get(entity_id) is task:
            self._fade_tasks.pop(entity_id, None)

    def _cancel_black_flow(self, entity_id: str, *, reason: str) -> None:
        self._black_since.pop(entity_id, None)
        self._black_faded.discard(entity_id)
        task = self._fade_tasks.pop(entity_id, None)
        if task is not None:
            task.cancel()
            _LOGGER.debug("Light %s black fade cancelled: %s", entity_id, reason)

    def _fade_start_state(self, entity_id: str) -> tuple[RGB | None, int]:
        command = self._last_successful.get(entity_id)
        if command is None or not command.on:
            command = self._last_queued.get(entity_id)
        rgb = self._last_nonblack_rgb.get(entity_id)
        brightness = 0
        if command is not None and command.on:
            rgb = rgb or command.rgb
            brightness = command.brightness

        state = self.hass.states.get(entity_id)
        if state is not None and state.state == STATE_ON:
            if brightness <= 0:
                try:
                    brightness = int(state.attributes.get(ATTR_BRIGHTNESS) or 0)
                except (TypeError, ValueError):
                    brightness = 0
            if rgb is None and state.attributes.get("rgb_color") is not None:
                try:
                    rgb = tuple(int(v) for v in state.attributes["rgb_color"][:3])  # type: ignore[assignment]
                except (TypeError, ValueError):
                    rgb = None
        return rgb, max(0, min(255, brightness))

    async def _await_fade_command(
        self, entity_id: str, command: LightCommand
    ) -> bool:
        """Wait until a fade command is actually applied by the light worker.

        Normal Ambilight output remains latest-wins. The black-flow task waits
        only for its single transition target (and optional final OFF), so a new
        non-black frame can safely cancel the flow without building a queue.
        """
        event = self._light_result_events.get(entity_id)
        if event is None:
            return False

        deadline = monotonic() + 10.0
        while self._running and self._black_state.get(entity_id, False):
            if self._last_successful.get(entity_id) == command:
                return True
            # A failed worker call removes the latest queued marker. Do not sit
            # on a broken fade step for the full timeout.
            if (
                entity_id not in self._pending
                and self._last_queued.get(entity_id) != command
                and self._last_successful.get(entity_id) != command
            ):
                return False
            remaining = deadline - monotonic()
            if remaining <= 0:
                _LOGGER.debug(
                    "Light %s timed out waiting for black fade command %s",
                    entity_id,
                    command,
                )
                return False
            event.clear()
            # Close the clear/set race if the worker completed between the
            # checks above and event.clear().
            if self._last_successful.get(entity_id) == command:
                return True
            try:
                await asyncio.wait_for(event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False
        return False

    async def _software_fade_to_black(
        self, entity_id: str, settings: dict[str, Any]
    ) -> None:
        """Fade to black with one device transition, then optionally turn off.

        There is deliberately no hidden high-frequency fade loop here. The light
        receives exactly one brightness target using Fade to Black as its native
        transition duration. If Minimum brightness is 0%, the target is 1%,
        then Off delay is observed before the final OFF command. A non-black
        frame cancels this task and immediately lets normal Ambilight output take
        ownership of the light.
        """
        try:
            if not self._running or not self._black_state.get(entity_id, False):
                return

            floor_percent = min(
                float(settings[CONF_MINIMUM_BRIGHTNESS]), float(settings[CONF_BRIGHTNESS])
            )
            duration = max(0.0, float(settings[CONF_FADE_TO_BLACK]))
            off_delay = max(0.0, float(settings.get(CONF_OFF_DELAY, 0.0)))
            rgb, _start_brightness = self._fade_start_state(entity_id)

            # A dimmer already on can reach the floor without a color command.
            state = self.hass.states.get(entity_id)
            can_dim = state is not None and state.state == STATE_ON and light_capabilities(state)["brightness"]
            if rgb is None and not can_dim:
                if floor_percent > 0:
                    self._black_faded.add(entity_id)
                    return
                if duration > 0:
                    await asyncio.sleep(duration)
                if off_delay > 0:
                    self._previews[entity_id] = {
                        **self._previews.get(entity_id, {}),
                        "state": "waiting_off",
                    }
                    await asyncio.sleep(off_delay)
                if not self._running or not self._black_state.get(entity_id, False):
                    return
                off = LightCommand(False)
                self._queue_command(entity_id, off, normal=False)
                if await self._await_fade_command(entity_id, off):
                    self._black_faded.add(entity_id)
                return

            if floor_percent > 0:
                target_brightness = max(1, round(255 * floor_percent / 100.0))
            else:
                # Do not ask the device to transition directly to 0. Many light
                # integrations interpret that as OFF and skip the visible fade.
                # 1% keeps it on while its own transition engine dims smoothly.
                target_brightness = max(1, round(255 * 0.01))

            target = LightCommand(
                True,
                rgb=rgb,
                brightness=target_brightness,
                transition=duration,
            )
            self._previews[entity_id] = {
                **self._previews.get(entity_id, {}),
                "output_rgb": list(rgb or (0, 0, 0)),
                "brightness": target_brightness,
                "state": "fading",
            }
            _LOGGER.debug(
                "Light %s black fade target=%d (%.1f%% floor) transition=%.2fs rgb=%s",
                entity_id,
                target_brightness,
                floor_percent,
                duration,
                rgb,
            )
            self._queue_command(entity_id, target, normal=False)
            if not await self._await_fade_command(entity_id, target):
                return

            # async_call(blocking=True) confirms that the command was accepted,
            # not that the physical transition has finished. Keep this task alive
            # for the configured duration so a new non-black frame can cancel the
            # pending OFF cleanly.
            if duration > 0:
                await asyncio.sleep(duration)
            if not self._running or not self._black_state.get(entity_id, False):
                return

            if floor_percent > 0:
                self._previews[entity_id] = {
                    **self._previews.get(entity_id, {}),
                    "output_rgb": list(rgb or (0, 0, 0)),
                    "brightness": target_brightness,
                    "state": "floor",
                }
                _LOGGER.debug(
                    "Light %s black fade completed at minimum %.1f%% (%d)",
                    entity_id,
                    floor_percent,
                    target_brightness,
                )
            else:
                if off_delay > 0:
                    self._previews[entity_id] = {
                        **self._previews.get(entity_id, {}),
                        "output_rgb": list(rgb or (0, 0, 0)),
                        "brightness": target_brightness,
                        "state": "waiting_off",
                    }
                    _LOGGER.debug(
                        "Light %s reached 1%%; waiting %.2fs before OFF",
                        entity_id,
                        off_delay,
                    )
                    await asyncio.sleep(off_delay)
                    if not self._running or not self._black_state.get(entity_id, False):
                        return
                off = LightCommand(False)
                self._queue_command(entity_id, off, normal=False)
                if not await self._await_fade_command(entity_id, off):
                    return
                self._previews[entity_id] = {
                    **self._previews.get(entity_id, {}),
                    "output_rgb": [0, 0, 0],
                    "brightness": 0,
                    "state": "off",
                }
                _LOGGER.debug("Light %s black fade completed -> OFF", entity_id)

            self._black_faded.add(entity_id)
        except asyncio.CancelledError:
            raise

    def _queue_command(
        self, entity_id: str, command: LightCommand, *, normal: bool,
        queued_at: float | None = None,
    ) -> None:
        """Replace a stale pending command; only the newest command survives."""
        if self._output_blocked(entity_id):
            return
        now = monotonic()
        if entity_id in self._pending:
            self._replaced_frames[entity_id] += 1
        # A fade's OFF can intentionally wait for seconds. Exclude fade commands
        # and replays of a cached frame from frame latency statistics.
        received_at = queued_at if queued_at == self._frame_received_at else None
        self._pending[entity_id] = QueuedLightCommand(command, now, received_at)
        self._last_queued[entity_id] = command
        self._record_timestamp(self._queued_times[entity_id], now)
        if normal:
            self._last_normal_queued_at[entity_id] = now if queued_at is None else queued_at
        if event := self._light_events.get(entity_id):
            event.set()

    async def _light_worker(self, entity_id: str, event: asyncio.Event) -> None:
        while self._running:
            await event.wait()
            event.clear()
            queued = self._pending.pop(entity_id, None)
            if queued is None:
                continue
            command = queued.command
            epoch = self._command_epoch[entity_id]

            try:
                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    raise RuntimeError("Light entity is unavailable")
                if (timing := await self._send_sync_command(entity_id, command, epoch)) is None:
                    continue
                if epoch != self._command_epoch[entity_id]:
                    continue

                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    raise RuntimeError("Light entity became unavailable")
                started, finished = timing
                self._last_successful[entity_id] = command
                self._record_timestamp(self._successful_times[entity_id], finished)
                if queued.received_at is not None:
                    latency_ms = (finished - queued.received_at) * 1000.0
                    self._last_latency_ms[entity_id] = latency_ms
                    self._record_latency(self._latency_samples[entity_id], latency_ms)
                    self._last_timing[entity_id] = {
                        "last_frame_processing_ms": round((queued.queued_at - queued.received_at) * 1000, 1),
                        "last_queue_wait_ms": round((started - queued.queued_at) * 1000, 1),
                        "last_service_ms": round((finished - started) * 1000, 1),
                    }
                self._light_last_errors.pop(entity_id, None)
                if result_event := self._light_result_events.get(entity_id):
                    result_event.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Keep one bad light from killing sync.
                if epoch != self._command_epoch.get(entity_id):
                    continue
                self._light_last_errors[entity_id] = str(exc) or type(exc).__name__
                self._light_error_count[entity_id] += 1
                # If this was still the latest desired command, clear it so an
                # unchanged future frame can retry instead of being suppressed.
                if self._last_queued.get(entity_id) == command:
                    self._last_queued.pop(entity_id, None)
                now = monotonic()
                last_log = self._light_last_error_log_at.get(entity_id, 0.0)
                if result_event := self._light_result_events.get(entity_id):
                    result_event.set()
                if now - last_log >= 30:
                    _LOGGER.warning("Light update failed for %s: %s", entity_id, exc)
                    self._light_last_error_log_at[entity_id] = now

    @staticmethod
    def _record_timestamp(bucket: deque[float], now: float) -> None:
        bucket.append(now)
        cutoff = now - RATE_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    @staticmethod
    def _record_latency(bucket: deque[float], latency_ms: float) -> None:
        bucket.append(latency_ms)
        while len(bucket) > 30:
            bucket.popleft()

    @staticmethod
    def _prune_values(bucket: deque[float], now: float, *, value_is_timestamp: bool) -> None:
        if not value_is_timestamp:
            while len(bucket) > 30:
                bucket.popleft()
            return
        cutoff = now - RATE_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    @staticmethod
    def _rolling_rate(bucket: deque[float], now: float) -> float:
        cutoff = now - RATE_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) < 2:
            return 0.0
        span = bucket[-1] - bucket[0]
        if span <= 0:
            return 0.0
        return (len(bucket) - 1) / span
