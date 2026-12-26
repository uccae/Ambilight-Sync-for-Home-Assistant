import asyncio
import base64
import json
from copy import deepcopy
from importlib.metadata import version
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import homeassistant  # Initialize HA HTTP aliases before importing httpx.
import httpx
import pytest
from haphilipsjs import ConnectionFailure, GeneralFailure, PhilipsTV
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from packaging.requirements import Requirement

from custom_components.ambilight_sync import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.ambilight_sync import manager as runtime
from custom_components.ambilight_sync.backup import (
    apply_import,
    export_backup,
    prepare_import,
    validate_profile,
    strip_geometry,
)
from custom_components.ambilight_sync.config_model import normalize_profile_config
from custom_components.ambilight_sync.diagnostics import diagnostic_frame
from custom_components.ambilight_sync.color import (
    decode_frame,
    extract_spatial_weight_map,
)
from custom_components.ambilight_sync.effects import parse_import
from custom_components.ambilight_sync.manager import AmbilightSyncManager, LightCommand
from custom_components.ambilight_sync.profile_store import ProfileConflictError, entry_profile_revision, store_profile
from custom_components.ambilight_sync.number import async_setup_entry as setup_numbers
from custom_components.ambilight_sync.select import async_setup_entry as setup_selector
from custom_components.ambilight_sync.room_store import KEY, RoomStore
from custom_components.ambilight_sync.websocket import _status

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "ambilight_sync"
LAMP = "light.audit"
FRAME = {"layer1": {"left": {"0": {"r": 250, "g": 0, "b": 0}}}}
BLACK = {"layer1": {"left": {"0": {"r": 0, "g": 0, "b": 0}}}}
ATTR = {
    "brightness": 80,
    "supported_color_modes": ["rgb"],
    "color_mode": "rgb",
    "rgb_color": (0, 0, 255),
}


def preset(lights=(LAMP,), **settings):
    return {
        "lights": {e: {"sources": [{"zone": "all", "weight": 100}]} for e in lights},
        "global": settings,
    }


def profile(presets=None):
    return {"active_preset": "a", "presets": presets or {"a": preset()}}


def entry(key="tv_a", stored=None):
    return ConfigEntry(
        domain=DOMAIN,
        title=key,
        data={"host": "audit.invalid", "api_version": 6},
        version=1,
        minor_version=1,
        entry_id=key,
        unique_id=key,
        options={"profile_config": stored or profile()},
        source="user",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


def manager(hass, config=None, key="tv_a"):
    e = entry(key, config)
    m = AmbilightSyncManager(
        hass,
        entry=e,
        host="audit.invalid",
        api_version=6,
        system={},
        username=None,
        password=None,
        profile_config=config or profile(),
    )
    hass.data.setdefault(DOMAIN, {})[key] = m
    return m


async def until(condition, timeout=1):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.002)


@pytest.mark.asyncio
async def test_latest_wins_and_isolates_slow_light(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    fast = "light.fast"
    for lamp in (LAMP, fast):
        hass.states.async_set(lamp, "on", ATTR)
    m = manager(hass, profile({"a": preset((LAMP, fast))}))
    release = asyncio.Event()
    entered = asyncio.Event()
    sent = []

    async def turn_on(call):
        e = call.data["entity_id"]
        sent.append((e, call.data["brightness"]))
        if e == LAMP and not entered.is_set():
            entered.set()
            await release.wait()

    hass.services.async_register("light", "turn_on", turn_on)
    m.tv.getAmbilightProcessed = AsyncMock(
        side_effect=ConnectionFailure("fake offline")
    )
    try:
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 30), normal=True)
        await asyncio.wait_for(entered.wait(), 1)
        for level in range(31, 131):
            m._queue_command(LAMP, LightCommand(True, (255, 0, 0), level), normal=True)
        m._queue_command(fast, LightCommand(True, (255, 0, 0), 90), normal=True)
        await until(lambda: (fast, 90) in sent)
        assert len(m._pending) == 1
        release.set()
        await until(lambda: (LAMP, 130) in sent)
        assert [x for e, x in sent if e == LAMP] == [30, 130]
        assert m._replaced_frames[LAMP] == 99
    finally:
        release.set()
        await m.async_shutdown()
    assert not m._worker_tasks and not m._pending


@pytest.mark.asyncio
async def test_restart_style_unload_does_not_restore_and_next_manager_is_off(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    seen = []

    async def turn_on(call):
        seen.append(call.data["rgb_color"])

    hass.services.async_register("light", "turn_on", turn_on)
    await m.async_start()
    await until(lambda: bool(seen))
    calls = len(seen)
    await m.async_shutdown()
    assert len(seen) == calls
    assert m.tv.session.is_closed
    second = manager(hass)
    assert not second.is_running
    await second.async_shutdown()


@pytest.mark.asyncio
async def test_confirmed_black_fade_completes_through_poll_failure(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass, profile({"a": preset(off_delay=0.25)}))
    m._schedule_connection_recovery = lambda: None
    offline = asyncio.Event()
    off = asyncio.Event()
    on = asyncio.Event()

    async def read():
        if on.is_set():
            offline.set()
            raise ConnectionFailure("fake offline")
        return BLACK

    async def turn_on(call):
        on.set()

    async def turn_off(call):
        off.set()

    m.tv.getAmbilightProcessed = read
    hass.services.async_register("light", "turn_on", turn_on)
    hass.services.async_register("light", "turn_off", turn_off)
    try:
        await m.async_start()
        await asyncio.wait_for(offline.wait(), 1)
        assert m._tv_failures >= 1
        await asyncio.wait_for(off.wait(), 1)
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_source_switch_keeps_handoff_when_previous_request_is_inflight(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    entered, release = asyncio.Event(), asyncio.Event()
    new_frame = asyncio.Event()
    seen = []

    async def turn_on(call):
        seen.append(tuple(call.data["rgb_color"]))

    async def read_old():
        entered.set()
        await release.wait()
        return FRAME

    async def read_new():
        await new_frame.wait()
        return BLACK

    m.tv.getAmbilightProcessed = read_old
    m.tv.getAmbilightMeasured = read_new
    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await asyncio.wait_for(entered.wait(), 1)
        await m.async_apply_profile_config(profile({"a": preset(source="measured")}))
        assert m.source == "measured"
        release.set()
        await until(lambda: bool(seen))
        assert len(seen) == 1 and seen[0][0] > 0 and not new_frame.is_set()
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_repeated_start_stop_and_network_recovery(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(
        hass, profile({"a": preset(external_control="temporary", poll_rate=30.0)})
    )
    m._schedule_connection_recovery = lambda: None
    read = m.tv.getAmbilightProcessed = AsyncMock(
        side_effect=[ConnectionFailure("fake offline"), FRAME]
    )

    async def turn_on(call):
        pass

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await until(
            lambda: read.await_count >= 2 and m._connection_state == "connected"
        )
        assert m._tv_failures == 0
        await m.async_stop(restore=False)
        m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
        for _ in range(50):
            await m.async_start()
            await asyncio.sleep(0)
            await m.async_stop(restore=False)
            assert not (
                m._task
                or m._worker_tasks
                or m._fade_tasks
                or m._external_listeners
                or m._pending
            )
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_entry_setup_and_unload_with_platform_boundary_stub(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    e = entry()
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [e],
        async_update_entry=lambda *args, **kwargs: None,
        async_forward_entry_setups=AsyncMock(),
        async_unload_platforms=AsyncMock(return_value=True),
    )
    store = RoomStore(hass)
    store.data["tvs"][e.entry_id] = {
        "x": 0.0,
        "y": 1.2,
        "z": 0.0,
        "yaw": 0.0,
        "width": 1.4,
        "height": 0.8,
    }
    hass.data[DOMAIN] = {KEY: store}
    assert await asyncio.wait_for(async_setup_entry(hass, e), 2)
    m = hass.data[DOMAIN][e.entry_id]
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
    assert await async_unload_entry(hass, e)
    assert e.entry_id not in hass.data[DOMAIN]
    assert m.tv.session.is_closed


@pytest.mark.asyncio
async def test_recovered_connection_applies_and_closes_previous_client(
    tmp_path, monkeypatch
):
    from custom_components.ambilight_sync.connection import RecoveredConnection

    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = SimpleNamespace(async_update_entry=lambda *a, **k: None)
    m = manager(hass)
    previous = m.tv
    recovered = PhilipsTV("new-audit.invalid", api_version=6, secured_transport=False)
    recovery = AsyncMock(
        return_value=RecoveredConnection(recovered, "new-audit.invalid", "http", {})
    )
    monkeypatch.setattr(runtime, "recover_connection", recovery)
    try:
        m._running = True
        m._tv_failures = 3
        await m._recover_connection()
        assert previous.session.is_closed and not recovered.session.is_closed
        assert m.host == "new-audit.invalid" and m.tv is recovered
    finally:
        await m.async_shutdown()


@pytest.mark.parametrize(
    "filename",
    [
        "ambient_effects.zip",
        "motion_hold.json",
        "pause_reading.json",
        "soft_breath.json",
    ],
)
def test_example_packages(filename):
    filepath = (ROOT / "lab" / "examples") / filename
    results = parse_import(filename, base64.b64encode(filepath.read_bytes()).decode())
    assert len(results) == (4 if filename.endswith(".zip") else 1)


@pytest.mark.asyncio
async def test_stop_bounds_restore_and_restart_can_proceed(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_LIGHT_CALL_TIMEOUT", 0.05)
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    sent = []
    cancelled = asyncio.Event()

    async def turn_on(call):
        rgb = tuple(call.data["rgb_color"])
        sent.append(rgb)
        if rgb == (0, 0, 255):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 30), normal=True)
        await until(lambda: LAMP in m._last_successful)
        await asyncio.wait_for(m.async_stop(), 0.7)
        assert cancelled.is_set()
        assert "Restore failed" in m.last_error
        assert sent == [(255, 0, 0), (0, 0, 255)]
        await asyncio.wait_for(m.async_start(), 0.7)
        assert m.is_running
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_cancelled_stop_finishes_and_does_not_repeat_restore(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_LIGHT_CALL_TIMEOUT", 0.05)
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    restoring = asyncio.Event()

    async def turn_on(call):
        if tuple(call.data["rgb_color"]) == ATTR["rgb_color"]:
            restoring.set()
            await asyncio.Future()

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 30), normal=True)
        await until(lambda: LAMP in m._last_successful)
        stop = asyncio.create_task(m.async_stop())
        await asyncio.wait_for(restoring.wait(), 1)
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop, 0.7)
        assert not m.is_running
        assert not (m._claimed_lights or m._worker_tasks or m._pending or m._snapshot)
        await m.async_stop()
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_late_service_handler_does_not_hold_stop_or_allow_new_commands(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_LIGHT_CALL_TIMEOUT", 0.05)
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    dispatched, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def turn_on(call):
        color = tuple(call.data["rgb_color"])
        calls.append(color)
        if color == (255, 0, 0):
            dispatched.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 40), normal=True)
        await asyncio.wait_for(dispatched.wait(), 1)
        m._queue_command(LAMP, LightCommand(True, (255, 255, 0), 50), normal=True)
        await asyncio.wait_for(m.async_stop(), 0.7)
        assert cancelled.is_set()
        assert calls == [(255, 0, 0)]
        assert "Restore failed" in m.last_error
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (0, 255, 0), 60), normal=True)
        await until(lambda: m._light_error_count[LAMP] > 0)
        assert calls == [(255, 0, 0)]
        release.set()
        await until(lambda: not m._coordination()["_light_calls"])
        assert calls == [(255, 0, 0)]
        m._queue_command(LAMP, LightCommand(True, (0, 255, 0), 60), normal=True)
        await until(lambda: calls[-1] == (0, 255, 0))
    finally:
        release.set()
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_restore_captures_first_available_state_before_first_command(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "unavailable")
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    sent = []

    async def turn_on(call):
        sent.append(dict(call.data))

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await until(lambda: m._light_available.get(LAMP) is False)
        assert LAMP not in m._snapshot
        hass.states.async_set(LAMP, "on", ATTR)
        await until(lambda: bool(sent))
        await m.async_stop()
        assert len(sent) == 2
        assert sent[0]["rgb_color"] == (255, 0, 0)
        assert sent[1]["rgb_color"] == ATTR["rgb_color"]
        assert sent[1]["brightness"] == ATTR["brightness"]
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_unavailable_restore_is_reported_without_delayed_retry(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    turn_on = AsyncMock()
    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await until(lambda: LAMP in m._last_successful)
        hass.states.async_set(LAMP, "unavailable")
        await m.async_stop()
        assert "unavailable during restore" in m.last_error
        hass.states.async_set(LAMP, "on", ATTR)
        await asyncio.sleep(0.02)
        assert turn_on.await_count == 1
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_conflicting_active_presets_are_rejected_and_claim_is_released(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    m1 = manager(hass, key="tv_a")
    m2 = manager(
        hass, profile({"a": preset(("light.other",)), "b": preset()}), key="tv_b"
    )
    m3 = manager(hass, key="tv_c")
    for m in (m1, m2, m3):
        m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    try:
        await m1.async_start()
        await m2.async_start()
        with pytest.raises(ValueError, match=LAMP):
            await m2.async_apply_profile_config(
                {
                    "active_preset": "b",
                    "presets": {"a": preset(("light.other",)), "b": preset()},
                }
            )
        assert m2.active_preset_id == "a"
        with pytest.raises(ServiceValidationError, match=LAMP):
            await m3.async_start()
        assert not m3.is_running
        await m1.async_stop()
        await m3.async_start()
        assert m3.is_running
    finally:
        for m in (m1, m2, m3):
            await m.async_shutdown()


@pytest.mark.asyncio
async def test_preset_switch_retains_shared_snapshot_and_cleans_removed_light(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    removed = "light.removed"
    extra = "light.added"
    for lamp in (LAMP, removed, extra):
        hass.states.async_set(lamp, "on", ATTR)
    presets = {"a": preset((LAMP, removed)), "b": preset((LAMP, extra))}
    m = manager(hass, profile(presets))
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    sent = []

    async def turn_on(call):
        sent.append((call.data["entity_id"], tuple(call.data["rgb_color"])))

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await until(lambda: {LAMP, removed} <= m._last_successful.keys())
        snapshot = m._snapshot[LAMP]
        worker = m._worker_tasks[LAMP]
        await m.async_apply_profile_config({"active_preset": "b", "presets": presets})
        assert m._snapshot[LAMP] is snapshot
        assert m._worker_tasks[LAMP] is worker
        assert (removed, ATTR["rgb_color"]) in sent
        assert (LAMP, ATTR["rgb_color"]) not in sent
        for mapping in (
            m._snapshot,
            m._worker_tasks,
            m._command_epoch,
            m._latency_samples,
            m._queued_times,
            m._last_latency_ms,
            m._light_available,
        ):
            assert removed not in mapping
        await m.async_stop()
        assert (LAMP, ATTR["rgb_color"]) in sent
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_external_policy_transitions_preserve_manual_off_and_explicit_exclusion(
    tmp_path,
):
    hass = HomeAssistant(str(tmp_path))
    other = "light.externally_off"
    excluded = "light.excluded"
    lamps = (LAMP, other, excluded)
    m = manager(hass, profile({"a": preset(lamps, external_control="release")}))
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    try:
        await m.async_start()
        m._release_external(LAMP)
        m._release_external(other, force_hold=True)
        m._excluded.add(excluded)
        await m.async_apply_profile_config(
            profile({"a": preset(lamps, external_control="temporary")})
        )
        assert m._external_holds[LAMP] is not None
        assert m._external_holds[other] is None
        await m.async_apply_profile_config(
            profile({"a": preset(lamps, external_control="release")})
        )
        assert m._external_holds[LAMP] is None
        await m.async_apply_profile_config(
            profile({"a": preset(lamps, external_control="continue")})
        )
        assert not m._output_blocked(LAMP)
        assert not m._output_blocked(other)
        assert m._output_blocked(excluded)
        assert not m._external_listeners
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_backoff_is_bounded_and_first_read_timeouts_recover(
    tmp_path, monkeypatch
):
    hass = HomeAssistant(str(tmp_path))
    m = manager(hass, profile({"a": preset(poll_rate=30.0)}))
    m._schedule_connection_recovery = lambda: None
    monkeypatch.setattr(runtime, "_TV_REQUEST_TIMEOUT", 0.04)
    monkeypatch.setattr(runtime, "uniform", lambda start, end: end)
    for count, delay in enumerate((0.05, 0.05, 0.05, 0.5, 1, 2, 4, 8, 8)):
        m._tv_failures = count
        assert m._poll_delay(0.05, 0) == delay
    m._recovery_ready.set()
    assert m._poll_delay(0.05, 0) == 0
    m._recovery_ready.clear()
    m._tv_failures = 0

    async def stalled():
        await asyncio.Future()

    m.tv.getAmbilightProcessed = stalled
    try:
        with pytest.raises(TimeoutError):
            await m._fetch_payload()
        m.tv.getAmbilightProcessed = AsyncMock(return_value={"layer1": {}})
        with pytest.raises(GeneralFailure):
            await m._fetch_payload()
        m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
        frame, received_at = await m._fetch_payload()
        assert frame.pixels and received_at > 0
        assert m._tv_failures == 0 and m._connection_state == "connected"
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_older_backup_and_large_current_backup_round_trip(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    saved = profile({f"preset{i}": preset() for i in range(65)})
    saved["presets"]["preset0"]["rendering"] = {
        "mode": "ambient", "behavior": "reflective", "options": {"ambient_diffusion": 20, "phosphor_enabled": True},
    }
    saved["presets"]["preset0"]["lights"][LAMP]["overrides"] = {"ambient_material": False, "brightness_model": "peak"}
    e = entry(stored=saved)
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [e],
        async_update_entry=lambda *args, **kwargs: None,
    )

    def update_entry(target, *, options):
        object.__setattr__(target, "options", MappingProxyType(options))

    hass.config_entries.async_update_entry = update_entry
    hass.data[DOMAIN] = {
        KEY: RoomStore(hass, storage=SimpleNamespace(async_save=AsyncMock()))
    }
    original = export_backup(hass)
    update_entry(e, options={"profile_config": profile()})
    plan = prepare_import(hass, original, {}, {})
    assert plan["ready"] and plan["changes"][0]["presets"] == 65
    result = await apply_import(hass, original, {}, {}, plan["token"])
    assert result["ready"] and export_backup(hass) == original
    legacy = deepcopy(original)
    legacy["profiles"][0]["config"]["schema_version"] = 7
    for settings in legacy["profiles"][0]["config"]["presets"].values():
        settings["global"].pop("brightness_model")
        settings["rendering"].pop("options", None)
        settings["lights"][LAMP]["overrides"] = {}
    plan = prepare_import(hass, legacy, {}, {})
    assert plan["ready"] and plan["changes"][0]["presets"] == 65


@pytest.mark.asyncio
async def test_propagation_draft_live_cache_backup_and_diagnostics(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    right = "light.right"
    for light in (LAMP, right):
        hass.states.async_set(light, "on", ATTR)
    a = preset((LAMP, right), poll_rate=24, update_rate=24, black_threshold=0)
    a["rendering"] = {"mode": "ambient", "behavior": "atmospheric",
                      "options": {"ambient_black_mode": "local", "phosphor_enabled": False}}
    m = manager(hass, profile({"a": a, "b": preset((LAMP, right))}))
    sent = []

    async def turn_on(call):
        sent.append(dict(call.data))

    hass.services.async_register("light", "turn_on", turn_on)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    m.tv.getAmbilightMeasured = AsyncMock(return_value=BLACK)
    try:
        await m.async_start()
        await until(lambda: m._ambient_renderer is not None and len(sent) >= 2)
        task, tv, renderer, snapshots = m._task, m.tv, m._ambient_renderer, dict(m._snapshot)
        work = deepcopy(m._profile_config)
        draft = work["presets"]["a"]
        draft["lights"][right]["overrides"] = {"ambient_diffusion": 100, "ambient_color_mode": "dominant",
                                                "ambient_material": False, "brightness_model": "peak"}
        draft["global"]["brightness_model"] = "balanced"
        preview = m.preview_ambient(draft["rendering"], draft["lights"])
        await m.async_apply_profile_config(work)
        await until(lambda: renderer.rows_built == 3)
        assert m._task is task and m.tv is tv and m._ambient_renderer is renderer
        assert m._snapshot == snapshots
        assert renderer.rows_built == 3
        assert preview["colors"] == {e: list(rgb) for e, rgb in renderer.render(FRAME, runtime.monotonic()).colors.items()}
        assert m._settings_for_light(LAMP)["brightness_model"] == "balanced"
        assert m._settings_for_light(right)["brightness_model"] == "peak"
        saved = strip_geometry(normalize_profile_config(work))
        assert strip_geometry(validate_profile(saved)) == saved
        bad = deepcopy(saved)
        bad["presets"]["a"]["rendering"]["options"]["ambient_diffusion"] = 101
        with pytest.raises(ValueError, match="Invalid Ambient option"):
            validate_profile(bad)
        sent_before = len(sent)
        trace = (await m.color_diagnostics(draft, right, "blue"))["test"]
        assert trace["source_rgb"] == [0, 0, 255]
        assert trace["command"]["data"]["rgb_color"] == tuple(trace["output_rgb"])
        assert m._debug_output is None and len(sent) == sent_before
        comparison = await m.color_diagnostics(draft, right, "compare")
        assert comparison["processed"]["output_rgb"][0] > 0
        assert comparison["measured"]["state"] in ("black", "holding")
        assert m.tv.getAmbilightMeasured.await_count == 1
        m.start_color_test(right, "blue", "ui")
        await until(lambda: any(call["entity_id"] == right and call["rgb_color"][2] > call["rgb_color"][0] for call in sent[sent_before:]))
        m.stop_color_test("another-panel")
        assert m._debug_output is not None
        m.stop_color_test("ui")
        await until(lambda: sent[-1]["entity_id"] == right and sent[-1]["rgb_color"][0] > sent[-1]["rgb_color"][2])
        assert m._task is task and m.tv is tv and m._snapshot == snapshots
        work["active_preset"] = "b"
        classic = (await m.color_diagnostics(work["presets"]["b"], right, "green"))["test"]
        assert classic["command"]["data"]["rgb_color"] == (0, 255, 0)
        assert "primary_rgb" not in classic
        await m.async_apply_profile_config(work)
        assert m.rendering_config["mode"] == "classic" and m._ambient_renderer is None
        work["active_preset"] = "a"
        await m.async_apply_profile_config(work)
        await until(lambda: m._ambient_renderer is not None)
        assert m._task is task and m.tv is tv and m._snapshot == snapshots
    finally:
        await m.async_shutdown()


def test_legacy_rendering_without_options_remains_importable():
    a = preset()
    a["rendering"] = {"mode":"ambient", "behavior":"atmospheric", "phosphor":False}
    old = strip_geometry(normalize_profile_config(profile({"a": a})))
    del old["presets"]["a"]["global"]["brightness_model"]
    new = validate_profile(old)
    assert new["presets"]["a"]["global"]["brightness_model"] == "perceptual"
    assert "options" not in new["presets"]["a"]["rendering"]


@pytest.mark.asyncio
async def test_external_controls_reuse_ids_and_share_active_preset(tmp_path, monkeypatch):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    hass = HomeAssistant(str(tmp_path))
    a = preset(brightness=80, intensity=105)
    a["rendering"] = {"mode": "ambient", "options": {"ambient_diffusion": 20}}
    b = {**preset(brightness=45, intensity=150, saturation=70), "name": "Evening"}
    m = manager(hass, profile({"a": {**a, "name": "Default"}, "b": b}))
    e = m.entry
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda key: e if key == e.entry_id else None,
        async_wait_initialized=AsyncMock(),
        async_update_entry=lambda target, *, options: object.__setattr__(target, "options", MappingProxyType(options)),
    )
    hass.states.async_set(LAMP, "on", ATTR)
    registered = []
    await setup_numbers(hass, e, registered.extend)
    await setup_selector(hass, e, registered.extend)
    assert len(registered) == 5
    brightness, gamma, intensity, saturation, selector = registered
    ids = ("number.philips_iarkost", "number.philips_gamma_iarkosti", "number.philips_intensivnost",
           "number.philips_nasyshchennost", "select.philips_preset")
    keys = ("brightness", "gamma", "intensity", "saturation", "preset")
    registry = er.async_get(hass)
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await registry.async_load()
    updates = []
    for entity, entity_id, key in zip(registered, ids, keys, strict=True):
        domain, object_id = entity_id.split(".")
        previous = registry.async_get_or_create(domain, DOMAIN, f"{e.entry_id}_control_{key}", suggested_object_id=object_id)
        assert registry.async_get_or_create(domain, DOMAIN, entity.unique_id) is previous
        assert previous.entity_id == entity_id
        entity.hass = hass
        monkeypatch.setattr(entity, "async_write_ha_state", lambda: updates.append(True))
        await entity.async_added_to_hass()
    assert [(n.native_min_value, n.native_max_value, n.native_step, n.mode) for n in registered[:4]] == [
        (10, 100, 5, "slider"), (.5, 3, .05, "slider"), (50, 400, 1, "slider"), (0, 150, 5, "slider"),
    ]
    try:
        stale = deepcopy(m._profile_config)
        revision = entry_profile_revision(hass, e)
        await asyncio.gather(brightness.async_set_native_value(65), saturation.async_set_native_value(90))
        await gamma.async_set_native_value(1.5)
        assert not m.is_running
        assert (brightness.native_value, saturation.native_value, gamma.native_value) == (65, 90, 1.5)
        assert m.global_settings["lab"]["calibration_enabled"]
        await until(lambda: len(updates) >= 5)
        with pytest.raises(ProfileConflictError):
            await store_profile(hass, e, stale, revision)
        await selector.async_select_option("Evening")
        assert selector.current_option == "Evening"
        assert (brightness.native_value, intensity.native_value, gamma.native_value) == (45, 150, 1)
        changed = deepcopy(m._profile_config)
        changed["presets"]["b"]["global"]["intensity"] = 200
        await store_profile(hass, e, changed, entry_profile_revision(hass, e))
        assert intensity.native_value == 200
        await selector.async_select_option("Default")
        assert brightness.native_value == 65 and m.rendering_config["options"]["ambient_diffusion"] == 20
        with pytest.raises(ServiceValidationError):
            await brightness.async_set_native_value(5)

        observed = []
        async def turn_on(call):
            observed.append(call.data["brightness"])
        hass.services.async_register("light", "turn_on", turn_on)
        m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
        await m.async_start()
        await until(lambda: bool(observed))
        tv, loop, worker, snap = m.tv, m._task, m._worker_tasks[LAMP], dict(m._snapshot)
        await brightness.async_set_native_value(20)
        assert LAMP in m._color_handoff
        await until(lambda: LAMP not in m._color_handoff)
        assert m.tv is tv and m._task is loop and m._worker_tasks[LAMP] is worker
        assert m._snapshot == snap and observed[-1] < observed[0]
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_setup_failure_closes_client_and_delete_keeps_shared_geometry(
    tmp_path, monkeypatch
):
    hass = HomeAssistant(str(tmp_path))
    e = entry()
    store = RoomStore(hass, storage=SimpleNamespace(async_save=AsyncMock()))
    tv = {"x": 0.0, "y": 1.2, "z": 0.0, "yaw": 0.0, "width": 1.4, "height": 0.8}
    store.data["tvs"][e.entry_id] = tv
    store.data["lights"][LAMP] = {"x": 1.0, "y": 1.0, "z": 1.0}
    hass.data[DOMAIN] = {KEY: store}
    client = PhilipsTV("audit.invalid")
    monkeypatch.setattr(
        runtime.AmbilightSyncManager, "_create_tv_client", lambda _: client
    )
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [e],
        async_update_entry=lambda *args, **kwargs: None,
        async_forward_entry_setups=AsyncMock(
            side_effect=RuntimeError("test platform setup failure")
        ),
    )
    with pytest.raises(RuntimeError, match="platform setup failure"):
        await async_setup_entry(hass, e)
    assert e.entry_id not in hass.data[DOMAIN] and client.session.is_closed
    await async_remove_entry(hass, e)
    assert store.data["tvs"] == {} and LAMP in store.data["lights"]


@pytest.mark.asyncio
async def test_spatial_cache_rebuilds_for_geometry_and_topology_only(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    configured = preset()
    configured["lights"][LAMP].update(
        position_mode="spatial", position_x=-25, position_y=12
    )
    m = manager(hass, profile({"a": configured}))
    first_geometry = None
    try:
        for index, rgb in enumerate(
            ({"r": 250, "g": 0, "b": 0}, {"r": 0, "g": 200, "b": 0})
        ):
            frame = {"layer1": {"left": {"0": rgb}}}
            m._queue_colors(frame, 1.0 + index)
            geometry = m._spatial_geometry[LAMP][1]
            if index:
                assert geometry is first_geometry
            else:
                first_geometry = geometry
            assert m.previews[LAMP]["spatial_map"] == extract_spatial_weight_map(
                frame, -25, 12, 45
            )
        frame["layer1"]["top"] = {"0": {"r": 30, "g": 50, "b": 90}}
        m._queue_colors(frame, 3.0)
        assert m._spatial_geometry[LAMP][1] is not first_geometry
        assert len(m.previews[LAMP]["spatial_map"]) == 2
        key = m._spatial_geometry[LAMP][0]
        configured["lights"][LAMP]["position_x"] = 90
        await m.async_apply_profile_config(profile({"a": configured}))
        m._queue_colors(frame, 4.0)
        assert m._spatial_geometry[LAMP][0] != key
        assert m.previews[LAMP]["spatial_map"] == extract_spatial_weight_map(
            frame, 90, 12, 45
        )
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_status_uses_cached_revisions_and_can_omit_tv_preview(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    m = manager(hass)
    try:
        m._queue_colors(FRAME)
        first = _status(hass, m.entry_id, include_tv_preview=False)
        assert first["tv_preview"] is None and m._tv_preview is None
        assert first["profile_revision"] == entry_profile_revision(hass, m.entry)
        assert _status(hass, m.entry_id)["tv_preview"]["left"] == [[250, 0, 0]]
        assert _status(hass, m.entry_id)["tv_preview"] is m.tv_preview
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_frame_latency_includes_pending_queue_delay(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    release, entered = asyncio.Event(), asyncio.Event()

    async def turn_on(call):
        if call.data["rgb_color"] == (255, 0, 0):
            entered.set()
            await release.wait()

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 100), normal=False)
        await asyncio.wait_for(entered.wait(), 1)
        m._queue_colors({"layer1": {"top": {"0": {"r": 0, "g": 250, "b": 0}}}})
        await asyncio.sleep(0.025)
        release.set()
        await until(lambda: LAMP in m._last_timing)
        diag = m.diagnostics["lights"][LAMP]
        assert diag["last_queue_wait_ms"] >= 20
        assert diag["last_latency_ms"] >= diag["last_queue_wait_ms"]
    finally:
        release.set()
        await m.async_shutdown()


def test_requirement_accepts_the_home_assistant_philips_version():
    native_manifest = (
        Path(homeassistant.__file__).parent
        / "components"
        / "philips_js"
        / "manifest.json"
    )
    upstream = json.loads(native_manifest.read_text())
    own = json.loads(
        (ROOT / "custom_components" / DOMAIN / "manifest.json").read_text()
    )
    installed = version("ha-philipsjs")
    assert installed in Requirement(upstream["requirements"][0]).specifier
    assert installed in Requirement(own["requirements"][0]).specifier


@pytest.mark.asyncio
async def test_philips_tv_api_contract_used_by_both_integrations():
    requested = []

    async def respond(request):
        requested.append(request.url.path)
        if "/pair/" in request.url.path:
            return httpx.Response(
                200,
                json={"error_id": "SUCCESS", "timestamp": 1, "auth_key": "synthetic"},
            )
        if request.url.path.endswith("/system"):
            return httpx.Response(
                200, json={"name": "Test TV", "serialnumber": "ABC123"}
            )
        return httpx.Response(200, json=FRAME)

    client = PhilipsTV("audit.invalid", api_version=6, secured_transport=False)
    await client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        client.session = session
        await client.getSystem()
        assert client.system["serialnumber"] == "ABC123"
        assert decode_frame(await client.getAmbilightProcessed()).pixels
        assert decode_frame(await client.getAmbilightMeasured()).pixels
        await client.setTransport(True)
        assert client.protocol == "https"
        state = await client.pairRequest("audit", "Audit", "Mock", "Linux", "native")
        assert (await client.pairGrant(state, "0000"))[1] == "synthetic"
    assert requested == [
        "/6/system",
        "/6/ambilight/processed",
        "/6/ambilight/measured",
        "/6/pair/request",
        "/6/pair/grant",
    ]


@pytest.mark.asyncio
async def test_stop_cancels_worker_waiting_for_output_lock(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    turn_on = AsyncMock()
    hass.services.async_register("light", "turn_on", turn_on)
    try:
        async with m._output_lock(LAMP):
            await m.async_start()
            m._queue_command(LAMP, LightCommand(True, (255, 0, 0), 30), normal=True)
            await until(lambda: not m._pending)
            await asyncio.wait_for(m.async_stop(), 0.7)
            assert not m._worker_tasks
        assert turn_on.await_count == 0
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_recovery_wakes_polling_during_backoff(tmp_path, monkeypatch):
    from custom_components.ambilight_sync.connection import RecoveredConnection

    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = SimpleNamespace(
        async_update_entry=lambda *args, **kwargs: None
    )
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("old address"))
    recovered = PhilipsTV("new-audit.invalid", api_version=6, secured_transport=False)
    recovered.getAmbilightProcessed = AsyncMock(return_value=FRAME)

    async def recover(*args):
        await asyncio.sleep(0.035)
        return RecoveredConnection(recovered, "new-audit.invalid", "http", {})

    monkeypatch.setattr(runtime, "_TV_RECOVER_AFTER_FAILURES", 1)
    monkeypatch.setattr(runtime, "recover_connection", recover)
    monkeypatch.setattr(m, "_poll_delay", lambda period, elapsed: 3)
    try:
        await m.async_start()
        await until(lambda: recovered.getAmbilightProcessed.await_count > 0)
        assert m._connection_state == "connected" and m._tv_failures == 0
    finally:
        await m.async_shutdown()
        await recovered.aclose()


@pytest.mark.asyncio
async def test_running_preset_changes_do_not_retain_removed_targets(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    m = manager(hass, profile({"a": preset(restore_on_stop=False)}))
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    turn_on = AsyncMock()
    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        for index in range(24):
            lamp = f"light.churn_{index}"
            hass.states.async_set(lamp, "on", ATTR)
            await m.async_apply_profile_config(
                profile({"a": preset((lamp,), restore_on_stop=False)})
            )
            m._queue_colors(FRAME)
            await until(lambda: lamp in m._last_successful)
            assert set(m._worker_tasks) == set(m._snapshot) == {lamp}
            assert set(m._light_available) == set(m._queued_times) == {lamp}
            assert not m._pending and not m._coordination()["_light_calls"]
        assert turn_on.await_count == 24
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_home_assistant_shutdown_closes_active_manager(tmp_path, monkeypatch):
    import custom_components.ambilight_sync as integration

    hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(integration, "async_register_websocket", lambda hass: None)
    monkeypatch.setattr(integration, "async_register_frontend", AsyncMock())
    await integration.async_setup(hass, {})
    m = manager(hass, profile({"a": preset(external_control="release")}))
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    await m.async_start()
    await asyncio.wait_for(hass.async_stop(force=True), 2)
    assert m.tv.session.is_closed
    assert not (m._claimed_lights or m._worker_tasks or m._external_listeners)


@pytest.mark.asyncio
async def test_manual_light_command_supersedes_restore_waiting_for_lock(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    turn_on, turn_off = AsyncMock(), AsyncMock()
    hass.services.async_register("light", "turn_on", turn_on)
    hass.services.async_register("light", "turn_off", turn_off)
    try:
        await m.async_start()
        await until(lambda: LAMP in m._last_successful)
        async with m._output_lock(LAMP):
            stopping = asyncio.create_task(m.async_stop())
            await until(lambda: m._restoring)
            await hass.services.async_call(
                "light", "turn_off", {"entity_id": LAMP}, blocking=True
            )
            await until(lambda: LAMP in m._external_holds)
        await asyncio.wait_for(stopping, 0.7)
        assert turn_on.await_count == 1 and turn_off.await_count == 1
        assert not m._external_listeners
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_service_cancelling_itself_does_not_stop_light_worker(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    turn_on = AsyncMock(side_effect=[asyncio.CancelledError, None])
    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        command = LightCommand(True, (255, 0, 0), 30)
        m._queue_command(LAMP, command, normal=True)
        await until(lambda: "cancelled" in m._light_last_errors.get(LAMP, ""))
        m._queue_command(LAMP, command, normal=True)
        await until(lambda: LAMP in m._last_successful)
        assert turn_on.await_count == 2
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_unload_retains_light_claim_until_manager_has_closed(
    tmp_path, monkeypatch
):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = SimpleNamespace(
        async_unload_platforms=AsyncMock(return_value=True)
    )
    active = manager(hass, key="active")
    other = manager(hass, key="other")
    active.tv.getAmbilightProcessed = AsyncMock(
        side_effect=ConnectionFailure("offline")
    )
    other.tv.getAmbilightProcessed = AsyncMock(side_effect=ConnectionFailure("offline"))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def cancel_identify():
        entered.set()
        await finish.wait()

    await active.async_start()
    monkeypatch.setattr(active, "_cancel_identify", cancel_identify)
    unloading = asyncio.create_task(async_unload_entry(hass, active.entry))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(ServiceValidationError, match=LAMP):
            await other.async_start()
    finally:
        finish.set()
        assert await asyncio.wait_for(unloading, 1)
    try:
        await other.async_start()
        assert other.is_running
    finally:
        await other.async_shutdown()


@pytest.mark.asyncio
async def test_cached_revisions_change_when_saved_values_change(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    e = entry()
    store = RoomStore(hass, storage=SimpleNamespace(async_save=AsyncMock()))
    first_profile = entry_profile_revision(hass, e)
    first_room = store.revision
    object.__setattr__(
        e,
        "options",
        MappingProxyType({"profile_config": profile({"a": preset(saturation=80)})}),
    )
    assert entry_profile_revision(hass, e) != first_profile
    data = deepcopy(store.data)
    data["excluded"].append(LAMP)
    await store.commit(data)
    assert store.revision == first_room
    data = deepcopy(store.data)
    data["lights"][LAMP] = {"x": 1.0, "y": 2.0, "z": 3.0}
    await store.commit(data)
    assert store.revision != first_room


@pytest.mark.asyncio
async def test_new_preset_sends_frames_while_removed_lamp_restores(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_LIGHT_CALL_TIMEOUT", 0.25)
    hass = HomeAssistant(str(tmp_path))
    added = "light.added"
    for lamp in (LAMP, added):
        hass.states.async_set(lamp, "on", ATTR)
    profiles = {"a": preset(), "b": preset((added,))}
    m = manager(hass, profile(profiles))
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    restoring, added_received, release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def turn_on(call):
        if call.data["entity_id"] == added:
            added_received.set()
        elif tuple(call.data["rgb_color"]) == ATTR["rgb_color"]:
            restoring.set()
            await release.wait()

    hass.services.async_register("light", "turn_on", turn_on)
    try:
        await m.async_start()
        await until(lambda: LAMP in m._last_successful)
        changing = asyncio.create_task(
            m.async_apply_profile_config({"active_preset": "b", "presets": profiles})
        )
        try:
            await asyncio.wait_for(restoring.wait(), 1)
            await asyncio.wait_for(added_received.wait(), 1)
            assert not changing.done()
        finally:
            release.set()
            await changing
        assert m._claimed_lights == {added}
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_failed_pin_request_returns_to_connection_form(tmp_path):
    from custom_components.ambilight_sync.config_flow import AmbilightSyncConfigFlow

    flow = AmbilightSyncConfigFlow()
    flow.hass = HomeAssistant(str(tmp_path))
    flow.flow_id = "audit"
    flow.handler = DOMAIN
    hub = SimpleNamespace(
        pairRequest=AsyncMock(side_effect=ConnectionFailure("offline")),
        pairGrant=AsyncMock(),
        session=SimpleNamespace(aclose=AsyncMock()),
    )
    flow._hub = hub
    result = await flow.async_step_pair()
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}
    hub.session.aclose.assert_awaited_once()
    assert flow._hub is None
    hub.pairGrant.assert_not_awaited()

    flow._hub = hub
    hub.pairRequest = AsyncMock(return_value={"device": {}})
    result = await flow.async_step_pair()
    assert result["step_id"] == "pair"
    assert flow._pair_state == {"device": {}}


@pytest.mark.asyncio
async def test_identify_respects_manual_off_across_tvs(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass, profile({"a": preset(external_control="temporary")}))
    peer = manager(hass, key="tv_b")
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    sent = []

    async def record(call):
        sent.append(call.service)

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("light", service, record)
    try:
        await m.async_start()
        await until(lambda: LAMP in m._last_successful)
        await hass.services.async_call("light", "turn_off", {"entity_id": LAMP}, blocking=True)
        await until(lambda: LAMP in m._external_holds)
        hass.states.async_set(LAMP, "off", ATTR)
        sent.clear()
        for editor in (m, peer):
            await editor.async_identify(LAMP, "panel", hold=True)
            assert editor._identify_entity is None
            await editor.async_identify(None, "panel")
        await m.async_stop()
        assert sent == []
    finally:
        await m.async_shutdown()
        await peer.async_shutdown()


@pytest.mark.asyncio
async def test_participating_twice_preserves_original_off(tmp_path):
    from custom_components.ambilight_sync.websocket import _set_participating

    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "off", ATTR)
    store = RoomStore(hass, storage=SimpleNamespace(async_save=AsyncMock()))
    store.data["excluded"] = [LAMP]
    hass.data[DOMAIN] = {KEY: store}
    m = manager(hass)
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    sent = []

    async def record(call):
        sent.append(call.service)

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("light", service, record)
    try:
        await m.async_start()
        await _set_participating(hass, m, LAMP, True)
        await until(lambda: LAMP in m._last_successful)
        hass.states.async_set(LAMP, "on", ATTR)
        await _set_participating(hass, m, LAMP, True)
        assert m._snapshot[LAMP].state == "off"
        await m.async_stop()
        assert sent[-1] == "turn_off"
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["brightness", "color_temp", "rgb"])
@pytest.mark.parametrize("floor", [0, 10])
async def test_black_reapplies_target_after_reconnect(tmp_path, mode, floor):
    hass = HomeAssistant(str(tmp_path))
    attrs = {"supported_color_modes": [mode], "brightness": 200}
    if mode == "rgb":
        attrs.update(ATTR)
    hass.states.async_set(LAMP, "on", attrs)
    m = manager(hass, profile({"a": preset(minimum_brightness=floor, poll_rate=20)}))
    m.tv.getAmbilightProcessed = AsyncMock(return_value=BLACK)
    sent = []

    async def record(call):
        sent.append((call.service, dict(call.data)))

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("light", service, record)
    try:
        await m.async_start()
        for attempt in range(2):
            if attempt:
                hass.states.async_set(LAMP, "unavailable")
                await until(lambda: m._light_available.get(LAMP) is False)
                sent.clear()
                hass.states.async_set(LAMP, "on", attrs)
            await until(lambda: LAMP in m._black_faded)
            assert m.last_error is None
            if floor:
                assert len(sent) == 1
                assert sent[0][0] == "turn_on"
                assert sent[0][1]["brightness"] == 26
            else:
                assert sent[-1][0] == "turn_off"
            if mode != "rgb":
                assert all("rgb_color" not in data for _, data in sent)
            count = len(sent)
            m._queue_colors(BLACK)
            assert len(sent) == count and not m._pending
    finally:
        await m.async_shutdown()


@pytest.mark.asyncio
async def test_backup_preview_shows_changes_in_participation(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    other = "light.other"
    for entity in (LAMP, other):
        hass.states.async_set(entity, "on", ATTR)
    saved = entry()
    hass.config_entries = SimpleNamespace(async_entries=lambda _: [saved])
    store = RoomStore(hass, storage=SimpleNamespace())
    hass.data[DOMAIN] = {KEY: store}
    store.data["excluded"] = [other]
    backup = export_backup(hass)
    store.data["excluded"] = [LAMP]
    plan = prepare_import(hass, backup, {}, {})
    assert plan["newly_included"] == [LAMP]
    assert plan["newly_excluded"] == [other]
    assert store.data["excluded"] == [LAMP]


@pytest.mark.asyncio
async def test_reconnect_off_does_not_replay_color_on_black(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(LAMP, "on", ATTR)
    m = manager(hass, profile({"a": preset(minimum_brightness=10, poll_rate=20)}))
    m.tv.getAmbilightProcessed = AsyncMock(return_value=FRAME)
    sent = []

    async def record(call):
        sent.append(call.service)

    hass.services.async_register("light", "turn_on", record)
    try:
        await m.async_start()
        await until(lambda: LAMP in m._last_successful)
        hass.states.async_set(LAMP, "unavailable")
        await until(lambda: m._light_available.get(LAMP) is False)
        sent.clear()
        m.tv.getAmbilightProcessed.return_value = BLACK
        hass.states.async_set(LAMP, "off", ATTR)
        await until(lambda: LAMP in m._black_faded)
        assert not sent
    finally:
        await m.async_shutdown()
