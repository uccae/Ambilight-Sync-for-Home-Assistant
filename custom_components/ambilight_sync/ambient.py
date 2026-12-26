"""Bounded 3D ambient renderer. Pure computation; no polling or light services."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

from .color import decode_frame

SIDES = ("left", "top", "right", "bottom")
MAX_SEGMENTS = 400
MAX_LIGHTS = 64
BEHAVIORS = ("natural", "matte", "reflective", "atmospheric")
DEFAULT_TV = {"x": 0.0, "y": 1.2, "z": 0.0, "yaw": 0.0, "width": 1.4, "height": 0.8}
RGB = tuple[int, int, int]
Linear = tuple[float, float, float]
MATERIALS = {
    "natural": (0.08, 1.0, 1.0, 1.0),
    "matte": (0.55, 0.65, 0.85, 0.72),
    "reflective": (0.0, 2.2, 1.2, 1.0),
    "atmospheric": (0.55, 0.65, 0.85, 0.72),
}
AMBIENT_RANGES = {
    "ambient_diffusion": (0, 100),
    "ambient_locality": (0, 100),
    "ambient_distance": (0, 100),
}
AMBIENT_CHOICES = {"ambient_color_mode": ("average", "perceptual", "dominant")}
AMBIENT_BOOLEANS = {"ambient_material"}
OPTION_RANGES = {**AMBIENT_RANGES, "phosphor_strength": (0, 25), "phosphor_decay_ms": (80, 600)}
OPTION_CHOICES = {**AMBIENT_CHOICES, "ambient_black_mode": ("diffused", "local")}
OPTION_BOOLEANS = AMBIENT_BOOLEANS | {"ambient_direct", "phosphor_enabled"}


def normalize_ambient_options(raw, *, overrides=False, strict=False):
    """Keep only explicit settings so inheritance follows the selected behavior."""
    ranges = AMBIENT_RANGES if overrides else OPTION_RANGES
    choices = AMBIENT_CHOICES if overrides else OPTION_CHOICES
    flags = AMBIENT_BOOLEANS if overrides else OPTION_BOOLEANS
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("Invalid Ambient options")
        return {}
    result = {}
    for key, value in raw.items():
        if key in ranges and type(value) in (int, float):
            low, high = ranges[key]
            if low <= value <= high:
                result[key] = value
                continue
        elif key in choices and value in choices[key]:
            result[key] = value
            continue
        elif key in flags and type(value) is bool:
            result[key] = value
            continue
        if strict:
            raise ValueError(f"Invalid Ambient option: {key}")
    return result


def effective_ambient_overrides(config, overrides):
    """Resolve the settings that can be copied between light assignments."""
    defaults = {"ambient_diffusion": round(MATERIALS[config["behavior"]][0]*100),
                "ambient_locality": 50, "ambient_distance": 100,
                "ambient_material": True, "ambient_color_mode": "average"}
    defaults.update(normalize_ambient_options(config.get("options"), overrides=True))
    defaults.update(normalize_ambient_options(overrides, overrides=True))
    return defaults


def _number(value: Any, default: float, low: float, high: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number)) if math.isfinite(number) else default


def normalize_rendering(raw: Any, lights: dict[str, Any]) -> dict[str, Any]:
    """Versioned opt-in config. Never changes the retained Classic mappings."""
    raw = raw if isinstance(raw, dict) else {}
    if "version" in raw and (type(raw["version"]) is not int or raw["version"] != 1):
        raise ValueError("Unsupported rendering configuration version")
    mode = "ambient" if raw.get("mode") == "ambient" else "classic"
    if mode == "ambient" and len(lights) > MAX_LIGHTS:
        raise ValueError(f"Ambient supports at most {MAX_LIGHTS} light entities")
    behavior = raw.get("behavior", "natural")
    if not isinstance(behavior, str) or behavior not in BEHAVIORS:
        behavior = "natural"
    room = raw.get("room") if isinstance(raw.get("room"), dict) else {}
    tv_raw = room.get("tv") if isinstance(room.get("tv"), dict) else {}
    limits = {"x": (-15, 15), "y": (0, 6), "z": (-15, 15), "yaw": (-180, 180),
              "width": (0.3, 4), "height": (0.2, 3)}
    tv = {key: _number(tv_raw.get(key), default, *limits[key]) for key, default in DEFAULT_TV.items()}
    positions = room.get("lights") if isinstance(room.get("lights"), dict) else {}
    result = {}
    valid_ids = [key for key in lights if isinstance(key, str) and len(key) <= 255 and re.fullmatch(r"light\.[a-z0-9_]+", key)]
    if mode == "ambient" and len(valid_ids) != len(lights):
        raise ValueError("Ambient requires valid light entity IDs")
    ids = sorted(valid_ids)[:MAX_LIGHTS]
    for index, entity_id in enumerate(ids):
        classic = lights[entity_id] if isinstance(lights[entity_id], dict) else {}
        spatial = classic.get("position_mode") == "spatial"
        default_x = (_number(classic.get("position_x"), 0, -100, 100) / 100 * 2.5
                     if spatial else max(-3.5, min(3.5, (index - (len(ids)-1)/2)*0.8)))
        default_y = (max(0, 1.2 - _number(classic.get("position_y"), 0, -100, 100)/100*0.8)
                     if spatial else 1.2)
        point = positions.get(entity_id)
        point = point if isinstance(point, dict) else {}
        result[entity_id] = {
            "x": _number(point.get("x"), default_x, -15, 15),
            "y": _number(point.get("y"), default_y, 0, 6),
            "z": _number(point.get("z"), 1.5, -15, 15),
        }
    config = {"version": 1, "mode": mode, "behavior": behavior,
              "phosphor": raw.get("phosphor") is True,
              "room": {"tv": tv, "lights": result}}
    if options := normalize_ambient_options(raw.get("options")):
        config["options"] = options
    return config


def _decode(value: int) -> float:
    c = value/255
    return c/12.92 if c <= 0.04045 else ((c+0.055)/1.055)**2.4


LUT = tuple(_decode(i) for i in range(256))


def encode(rgb: Linear) -> RGB:
    def channel(value):
        c = max(0.0, min(1.0, value))
        return round(255*(12.92*c if c <= 0.0031308 else 1.055*c**(1/2.4)-0.055))
    return tuple(channel(c) for c in rgb)  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class AmbientFrame:
    counts: tuple[int, ...]
    samples: tuple[RGB, ...]

    @classmethod
    def from_payload(cls, payload: Any) -> AmbientFrame:
        frame = decode_frame(payload)
        if not frame.pixels:
            raise ValueError("No valid Ambilight samples")
        if len(frame.pixels) > MAX_SEGMENTS:
            raise ValueError(f"Ambient supports 1..{MAX_SEGMENTS} segments")
        return cls(
            tuple(len(frame.sides[side]) for side in SIDES),
            tuple(rgb for side in SIDES for rgb in frame.sides[side]),
        )


@dataclass(frozen=True, slots=True)
class AmbientResult:
    signal: dict[str, RGB]
    primary: dict[str, RGB]
    colors: dict[str, RGB]
    raw_luma: dict[str, float]
    spatial: dict[str, RGB] | None = None


def _weighted_color(linear, weights):
    return tuple(sum(rgb[c]*w for rgb, w in zip(linear, weights, strict=True)) for c in range(3))


def _color_salience(rgb, dominant):
    peak, minimum = max(rgb), min(rgb)
    if peak == 0:
        return rgb, ()
    chroma = (peak-minimum)/peak
    score = math.sqrt(peak)*(0.35+0.65*chroma)
    sample = tuple(c*score for c in rgb)
    if not dominant:
        return sample, ()
    # Six overlapping hue directions. Continuous memberships avoid a hard
    # switch at hue boundaries or when two groups have similar support.
    r, g, b = (c-minimum for c in rgb)
    groups = (max(0, r-max(g,b)), min(r,g), max(0, g-max(r,b)),
              min(g,b), max(0, b-max(r,g)), min(r,b))
    spread = sum(groups)
    memberships = [(i, chroma*n/spread) for i, n in enumerate(groups) if n]
    if chroma < 1:
        memberships.append((6, 1-chroma))
    return sample, tuple((i, m, m*score) for i, m in memberships)


def _select_color(weights, average, salience, mode):
    if mode == "perceptual":
        weighted_samples = ((rgb, w) for w, (rgb, _) in zip(weights, salience, strict=True))
    else:
        groups = [0.0]*7
        for weight, (_, memberships) in zip(weights, salience, strict=True):
            for i, _, vote in memberships:
                groups[i] += weight*vote

        def weighted_groups():
            for weight, (rgb, memberships) in zip(weights, salience, strict=True):
                support = 0.0
                for i, member, _ in memberships:
                    support += groups[i]*member
                yield rgb, weight*support

        weighted_samples = weighted_groups()
    r = g = b = 0.0
    for (red, green, blue), weight in weighted_samples:
        r += red*weight
        g += green*weight
        b += blue*weight
    mixed = r, g, b
    peak = max(mixed)
    if peak <= 0:
        return average
    # Keep the spatial average's peak energy even when most samples are black.
    # Color selection redistributes that energy among channels.
    scale = max(average)/peak
    return tuple(min(1.0, c*scale) for c in mixed)


class AmbientRenderer:
    """One renderer per active preset; time is supplied by the existing manager."""

    def __init__(self, config: dict[str, Any], lights=None) -> None:
        self._counts: tuple[int, ...] | None = None
        self._source: str | None = None
        self._weights = {}
        self._sources = []
        self._lamp_settings = {}
        self._gains = {}
        self._previous: dict[str, Linear] = {}
        self._residual: dict[str, Linear] = {}
        self._last_t: float | None = None
        self.rebuilds = 0
        self.rows_built = 0
        self.segments = 0
        self.configure(config, lights)

    def configure(self, config, lights=None):
        """Invalidate only rows whose geometry or effective weights changed."""
        lights = lights or {}
        tv, lamps = config["room"]["tv"], config["room"]["lights"]
        if len(lamps) > MAX_LIGHTS:
            raise ValueError("Too many Ambient lamps")
        old_tv, old_lamps = getattr(self, "tv", None), getattr(self, "lamps", {})
        self.tv, self.lamps = tv, lamps
        behavior = config["behavior"]
        diffusion, focus, gamma, chroma = MATERIALS[behavior]
        options = config.get("options", {})
        phosphor = options.get("phosphor_enabled", config["phosphor"] or behavior == "atmospheric")
        strength = options.get("phosphor_strength", 12)/100
        decay = options.get("phosphor_decay_ms", 250)/1000
        temporal = phosphor, strength, decay
        temporal_changed = temporal != getattr(self, "_temporal", None)
        if temporal_changed:
            self.reset_temporal()
        self._temporal = temporal
        direct = options.get("ambient_direct", False)
        local_black = options.get("ambient_black_mode") == "local"
        previous, current = self._lamp_settings, {}
        for entity in lamps:
            light = lights.get(entity)
            overrides = normalize_ambient_options(light.get("overrides"), overrides=True) if isinstance(light, dict) else {}
            settings = {**options, **overrides}
            d = 0.0 if direct else settings.get("ambient_diffusion", diffusion*100)/100
            a = 0.0 if direct else settings.get("ambient_distance", 100)/100
            locality = 100 if direct else settings.get("ambient_locality", 50)
            sharpness = 2**((locality-50)/12.5)
            response = (gamma, chroma) if not direct and settings.get("ambient_material", True) else None
            weights_key = (direct, d, focus*sharpness if not direct else 1.0,
                           sharpness if local_black and not direct else None, local_black)
            current[entity] = (weights_key, a, response, settings.get("ambient_color_mode", "average"))
        affected = set(lamps) if temporal_changed else set()
        for entity in set(previous) | set(current):
            before, after = previous.get(entity), current.get(entity)
            moved = old_tv != tv or old_lamps.get(entity) != lamps.get(entity)
            if moved or after is None or before is None or before[0] != after[0]:
                self._weights.pop(entity, None)
            if moved or after is None:
                self._gains.pop(entity, None)
            if moved or before != after:
                self.forget(entity)
                affected.add(entity)
        if old_tv != tv:
            self._counts = None
        self._lamp_settings = current
        self._uses_selection = any(settings[3] != "average" for settings in current.values())
        self._uses_dominant = any(settings[3] == "dominant" for settings in current.values())
        for entity, lamp in lamps.items():
            if entity in self._gains and previous[entity][1] == current[entity][1]:
                continue
            distance = math.sqrt(sum((lamp[key]-tv[key])**2 for key in ("x", "y", "z")))
            legacy = 1/(1+(distance/4)**2)
            amount = current[entity][1]
            self._gains[entity] = legacy if amount == 1 else 1-amount*(1-legacy)
        return affected

    def forget(self, entity_id: str) -> None:
        """Discard black/unavailable history without owning its output lifecycle."""
        self._previous.pop(entity_id, None)
        self._residual.pop(entity_id, None)

    def reset_temporal(self) -> None:
        self._previous.clear()
        self._residual.clear()
        self._last_t = None

    def _build_sources(self, counts: tuple[int, ...]) -> None:
        tv = self.tv
        angle = math.radians(tv["yaw"])
        cs, sn = math.cos(angle), math.sin(angle)
        sources = []
        for side, count in zip(SIDES, counts, strict=True):
            for index in range(count):
                t = (index+0.5)/count
                if side == "left":
                    x, y, nx, ny = -tv["width"]/2, tv["height"]*(t-0.5), -1, 0
                elif side == "top":
                    x, y, nx, ny = tv["width"]*(t-0.5), tv["height"]/2, 0, 1
                elif side == "right":
                    x, y, nx, ny = tv["width"]/2, tv["height"]*(0.5-t), 1, 0
                else:
                    x, y, nx, ny = tv["width"]*(0.5-t), -tv["height"]/2, 0, -1
                # Virtual edge-biased emission into the room (+Z at yaw=0).
                # Rotate positions and directions around the same vertical Y.
                ex, ey, ez = nx*0.85, ny*0.85, 0.65
                length = math.sqrt(ex*ex+ey*ey+ez*ez)
                sources.append((tv["x"]+x*cs, tv["y"]+y, tv["z"]-x*sn,
                                (ex*cs+ez*sn)/length, ey/length, (-ex*sn+ez*cs)/length))
        self._sources = sources
        self._weights.clear()
        self._counts = counts
        self.segments = sum(counts)

    def _build_weights(self) -> None:
        changed = False
        for entity_id, lamp in self.lamps.items():
            if entity_id in self._weights:
                continue
            direct, diffusion, focus, black_focus, local_black = self._lamp_settings[entity_id][0]
            weights, distances = [], []
            for x, y, z, nx, ny, nz in self._sources:
                dx, dy, dz = lamp["x"]-x, lamp["y"]-y, lamp["z"]-z
                if direct:
                    distances.append(dx*dx+dy*dy+dz*dz)
                    continue
                distance = math.sqrt(dx*dx+dy*dy+dz*dz)
                direction = max(0.0, (nx*dx+ny*dy+nz*dz)/distance) if distance > 1e-9 else 1.0
                weights.append((0.15+0.85*direction**2)/(1+(distance/1.5)**2))
            if direct:
                nearest = min(distances)
                width = max(self.tv["width"], self.tv["height"])*0.18
                color_weights = [math.exp(-(distance-nearest)/width**2) for distance in distances]
            else:
                color_weights = [w**focus for w in weights]
                if not any(color_weights):
                    peak = max(weights)
                    color_weights = [(w/peak)**focus for w in weights]
            total = sum(color_weights)
            mixed = tuple((1-diffusion)*w/total+diffusion/len(color_weights) for w in color_weights)
            black = mixed
            if local_black:
                peak = max(weights) if not direct else 1.0
                local = color_weights if direct else [(w/peak)**black_focus for w in weights]
                # Normalize the geometry-only row before applying any diffusion.
                local_total = sum(local)
                black = tuple(w/local_total for w in local)
            self._weights[entity_id] = mixed, black
            self.rows_built += 1
            changed = True
        self.rebuilds += changed

    def _response(self, rgb: Linear, response) -> Linear:
        if response is None:
            return rgb
        gamma, chroma = response
        y = 0.2126*rgb[0]+0.7152*rgb[1]+0.0722*rgb[2]
        if y <= 0:
            return (0.0, 0.0, 0.0)
        contrast = y**gamma/y
        return tuple(max(0.0, min(1.0, (y+(c-y)*chroma)*contrast)) for c in rgb)  # type: ignore[return-value]

    def render(self, payload: Any, now: float, source: str = "processed", *, trace=False) -> AmbientResult:
        if not math.isfinite(now) or (self._last_t is not None and now < self._last_t):
            raise ValueError("Invalid Ambient timestamp")
        frame = AmbientFrame.from_payload(payload)
        if frame.counts != self._counts:
            self._build_sources(frame.counts)
            self.reset_temporal()
        if len(self._weights) != len(self.lamps):
            self._build_weights()
        if source != self._source:
            self.reset_temporal()
            self._source = source
        dt = 0 if self._last_t is None else now-self._last_t
        phosphor, strength, tau = self._temporal
        decay = math.exp(-dt/tau)
        self._last_t = now
        linear = tuple(tuple(LUT[c] for c in rgb) for rgb in frame.samples)
        lumas = tuple((0.2126*r+0.7152*g+0.0722*b)/255*100 for r, g, b in frame.samples)
        signal, primary, colors, raw_luma = {}, {}, {}, {}
        spatial = {} if trace else None
        salience = tuple(_color_salience(rgb, self._uses_dominant) for rgb in linear) if self._uses_selection else ()
        for entity_id, (weights, black_weights) in self._weights.items():
            _, _, response, mode = self._lamp_settings[entity_id]
            mixed = _weighted_color(linear, weights)
            if spatial is not None:
                spatial[entity_id] = encode(mixed)
            if mode != "average":
                mixed = _select_color(weights, mixed, salience, mode)
            gain = self._gains[entity_id]
            p = tuple(c*gain for c in mixed)
            raw = sum(y*w for y, w in zip(lumas, black_weights, strict=True))
            signal[entity_id] = encode(mixed)
            primary[entity_id] = encode(self._response(p, response))
            raw_luma[entity_id] = raw
            if raw <= 0:
                self.forget(entity_id)
                colors[entity_id] = (0, 0, 0)
                continue
            decorated = p
            if phosphor:
                old = self._previous.get(entity_id, p)
                tail = self._residual.get(entity_id, (0.0, 0.0, 0.0))
                residual = tuple(max(tail[c]*decay, max(0.0, old[c]-p[c])) for c in range(3))
                residual = tuple(0.0 if dt > 1.5 or c < 1e-4 else min(1.0, c) for c in residual)
                self._residual[entity_id] = residual
                self._previous[entity_id] = p
                decorated = tuple(min(1.0, p[c]+strength*residual[c]) for c in range(3))
            colors[entity_id] = encode(self._response(decorated, response)) if phosphor else primary[entity_id]
        return AmbientResult(signal, primary, colors, raw_luma, spatial)
