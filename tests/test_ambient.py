from copy import deepcopy

import pytest

from custom_components.ambilight_sync.ambient import AmbientRenderer, normalize_rendering
from custom_components.ambilight_sync.color import ColorFrame, PIXEL_SIDES, output_brightness
from custom_components.ambilight_sync.diagnostics import PATTERNS, diagnostic_frame

LEFT = "light.left"
FAR = "light.far"
RIGHT = "light.right"
LIGHTS = {entity: {} for entity in (LEFT, FAR, RIGHT)}
ROOM = {"lights": {
    LEFT: {"x": -1.5, "y": 1.2, "z": 0.3},
    FAR: {"x": -1.5, "y": 1.2, "z": 9},
    RIGHT: {"x": 1.5, "y": 1.2, "z": -1.5},
}}


def config(behavior="natural", **options):
    return normalize_rendering({"mode": "ambient", "behavior": behavior, "room": ROOM, "options": options}, LIGHTS)


@pytest.mark.parametrize("pattern", PATTERNS)
def test_synthetic_patterns_and_bounded_output(pattern):
    frame = diagnostic_frame(pattern)
    assert len(frame.pixels) == 64
    for mode in ("average", "perceptual", "dominant"):
        renderer = AmbientRenderer(config(ambient_color_mode=mode))
        result = renderer.render(frame, 0)
        assert result.colors.keys() == LIGHTS.keys()
        assert all(0 <= channel <= 255 for rgb in result.colors.values() for channel in rgb)
        if pattern == "black":
            assert not any(result.raw_luma.values())
            assert set(result.colors.values()) == {(0, 0, 0)}


def test_direct_geometry_diffusion_and_distance():
    white, split = diagnostic_frame("white"), diagnostic_frame("split")
    default = AmbientRenderer(config())
    assert default.render(white, 0).colors[LEFT][0] > default.render(white, 1).colors[FAR][0]
    without_distance = AmbientRenderer(config(ambient_distance=0))
    for pattern in ("white", "red", "green", "blue"):
        result = without_distance.render(diagnostic_frame(pattern), 2)
        assert result.colors[LEFT] == result.colors[RIGHT] == result.colors[FAR]
    wide = AmbientRenderer(config(ambient_diffusion=100)).render(split, 0)
    sharp = AmbientRenderer(config(ambient_diffusion=0, ambient_locality=100)).render(split, 0)
    assert wide.signal[LEFT] == wide.signal[RIGHT]
    assert sharp.signal[LEFT][2] < wide.signal[LEFT][2]
    direct_config = config("matte", ambient_direct=True)
    direct = AmbientRenderer(direct_config).render(split, 0)
    assert direct.signal[LEFT][0] > 4*direct.signal[LEFT][2]
    assert direct.signal[RIGHT][2] > 4*direct.signal[RIGHT][0]
    direct_config["room"]["tv"]["yaw"] = 180
    flipped = AmbientRenderer(direct_config).render(split, 0)
    assert flipped.signal[LEFT][2] > 4*flipped.signal[LEFT][0]


def test_local_black_and_selectors_are_independent():
    spot = diagnostic_frame("spot")
    common = dict(ambient_diffusion=100, ambient_locality=90)
    local_config = config(ambient_black_mode="local", **common)
    local = AmbientRenderer(local_config).render(spot, 0)
    diffused = AmbientRenderer(config(**common)).render(spot, 0)
    assert local.raw_luma[RIGHT] < diffused.raw_luma[RIGHT] < local.raw_luma[LEFT]
    changed = config("reflective", ambient_black_mode="local", ambient_diffusion=0,
                     ambient_locality=90, ambient_material=False, ambient_distance=0,
                     ambient_color_mode="dominant", phosphor_enabled=True)
    assert AmbientRenderer(changed).render(spot, 0).raw_luma == local.raw_luma
    for mode in ("perceptual", "dominant"):
        result = AmbientRenderer(config(ambient_color_mode=mode, **common)).render(spot, 0)
        assert max(result.signal[LEFT]) <= max(diffused.signal[LEFT])


def test_dominant_emphasizes_spatial_support_without_a_hard_switch():
    def frame(red_count):
        red, blue = (255, 0, 0), (0, 0, 255)
        sides = {side: [] for side in PIXEL_SIDES}
        sides["left"] = [red]*red_count + [blue]*(64-red_count)
        return ColorFrame(sides, (0, 0, 0, 64), tuple(sides["left"]))

    broad = config(ambient_diffusion=100)
    average = AmbientRenderer(broad).render(frame(40), 0).signal[LEFT]
    dominant = AmbientRenderer({**broad, "options": {**broad["options"], "ambient_color_mode": "dominant"}})
    more_red = dominant.render(frame(40), 0).signal[LEFT]
    assert more_red[0] == average[0] and more_red[2] < average[2]
    below_tie = dominant.render(frame(31), 1).signal[LEFT]
    above_tie = dominant.render(frame(33), 2).signal[LEFT]
    assert max(abs(a-b) for a,b in zip(below_tie, above_tie)) < 18


def test_material_and_phosphor_are_separate():
    gray, red, blue, black = map(diagnostic_frame, ("gray", "red", "blue", "black"))
    material = AmbientRenderer(config("matte", ambient_distance=0)).render(gray, 0)
    bypass = AmbientRenderer(config("matte", ambient_distance=0, ambient_material=False)).render(gray, 0)
    assert bypass.primary[LEFT] == (128,)*3
    assert material.primary[LEFT] != bypass.primary[LEFT]
    legacy = AmbientRenderer(config("atmospheric", ambient_direct=True))
    off = AmbientRenderer(config("atmospheric", ambient_direct=True, phosphor_enabled=False))
    plume = AmbientRenderer(config("matte", ambient_direct=True, phosphor_enabled=True,
                                   phosphor_strength=20, phosphor_decay_ms=400))
    for renderer in (legacy, off, plume):
        renderer.render(red, 0)
    assert off.render(blue, .1).colors[LEFT] == (0, 0, 255)
    assert plume.render(blue, .1).colors[LEFT][0] > legacy.render(blue, .1).colors[LEFT][0] > 0
    for renderer in (legacy, plume):
        assert renderer.render(black, .2).colors[LEFT] == (0, 0, 0)
        assert renderer.render(blue, .3).colors[LEFT] == (0, 0, 255)
        renderer.render(red, .4)
        assert renderer.render(blue, .5, "measured").colors[LEFT] == (0, 0, 255)


def test_cache_rebuilds_only_changed_weights():
    payload = diagnostic_frame("split")
    initial = config()
    renderer = AmbientRenderer(initial)
    initial_result = renderer.render(payload, 0)
    assert renderer.rows_built == 3
    renderer.configure(initial, {FAR: {"overrides": {"ambient_distance": 0, "ambient_color_mode": "dominant"}}})
    result = renderer.render(payload, 1)
    assert renderer.rows_built == 3 and result.colors[LEFT] == initial_result.colors[LEFT]
    renderer.configure(initial, {FAR: {"overrides": {"ambient_diffusion": 100}}})
    renderer.render(payload, 2)
    assert renderer.rows_built == 4
    moved = deepcopy(initial)
    moved["room"]["lights"][LEFT]["x"] -= 1
    renderer.configure(moved, {FAR: {"overrides": {"ambient_diffusion": 100}}})
    renderer.render(payload, 3)
    assert renderer.rows_built == 5
    renderer.render(diagnostic_frame("split", (8, 8, 8, 8)), 4)
    assert renderer.rows_built == 8


def test_rec709_balanced_and_peak_respect_floor_and_limit():
    red, green, blue = (255, 0, 0), (0, 255, 0), (0, 0, 255)
    assert output_brightness(blue, 100, 100, 0) < output_brightness(red, 100, 100, 0) < output_brightness(green, 100, 100, 0)
    for color in (red, green, blue):
        assert output_brightness(color, 100, 100, 0) < output_brightness(color, 100, 100, 0, "balanced") < 255
        assert output_brightness(color, 400, 60, 10, "peak") == 153
    assert output_brightness((1, 0, 0), 100, 50, 20, "peak") == 51
