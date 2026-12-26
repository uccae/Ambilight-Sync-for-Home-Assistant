"""Pure color helpers used by Ambilight Sync."""

from __future__ import annotations

import colorsys
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    COLOR_MODE_DOMINANT,
    COLOR_MODE_PERCEPTUAL,
    CORNER_SLICE_FRACTION,
    ZONE_ALL,
    ZONE_BOTTOM,
    ZONE_BOTTOM_CORNERS,
    ZONE_LEFT,
    ZONE_LEFT_CORNERS,
    ZONE_RIGHT,
    ZONE_RIGHT_CORNERS,
    ZONE_TOP,
    ZONE_TOP_CORNERS,
)

RGB = tuple[int, int, int]
WeightedSamples = list[tuple[RGB, float]]
PIXEL_SIDES = (ZONE_TOP, ZONE_RIGHT, ZONE_BOTTOM, ZONE_LEFT)


def _clamp_channel(value: float) -> int:
    return max(0, min(255, round(value)))


def _pixel_rgb(pixel: Any) -> RGB | None:
    if not isinstance(pixel, Mapping):
        return None
    try:
        return (
            _clamp_channel(float(pixel["r"])),
            _clamp_channel(float(pixel["g"])),
            _clamp_channel(float(pixel["b"])),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _pixel_sort_key(item: tuple[Any, Any]) -> tuple[int, int | str]:
    """Sort numeric jointSPACE pixel indexes naturally, with a safe fallback."""
    key = item[0]
    try:
        return (0, int(key))
    except (TypeError, ValueError):
        return (1, str(key))


def _pixels_from_side(side: Any) -> list[RGB]:
    if not isinstance(side, Mapping):
        return []
    result: list[RGB] = []
    for _, pixel in sorted(side.items(), key=_pixel_sort_key):
        rgb = _pixel_rgb(pixel)
        if rgb is not None:
            result.append(rgb)
    return result




def _layer_from_payload(payload: Any) -> Mapping[str, Any] | None:
    """Return the first Ambilight layer from a jointSPACE payload."""
    if not isinstance(payload, Mapping) or not payload:
        return None
    candidate = payload.get("layer1")
    if isinstance(candidate, Mapping):
        return candidate
    for value in payload.values():
        if isinstance(value, Mapping):
            return value
    return None


def payload_has_samples(payload: Any) -> bool:
    """Distinguish a missing/invalid frame from valid samples, including black."""
    layer = _layer_from_payload(payload)
    if layer is None:
        return False
    for name in (ZONE_TOP, ZONE_RIGHT, ZONE_BOTTOM, ZONE_LEFT):
        side = layer.get(name)
        if isinstance(side, Mapping):
            if any(_pixel_rgb(pixel) is not None for pixel in side.values()):
                return True
    return False


@dataclass(slots=True)
class ColorFrame:
    """One decoded jointSPACE layer shared by rendering and previews."""

    sides: dict[str, list[RGB]]
    counts: tuple[int, ...]
    pixels: tuple[RGB, ...]

    @property
    def all_zero(self) -> bool:
        return bool(self.pixels) and all(rgb == (0, 0, 0) for rgb in self.pixels)


def decode_frame(payload: Any) -> ColorFrame:
    if isinstance(payload, ColorFrame):
        return payload
    layer = _layer_from_payload(payload)
    sides = {name: _pixels_from_side(layer.get(name)) if layer is not None else []
             for name in PIXEL_SIDES}
    return ColorFrame(
        sides, tuple(map(len, sides.values())),
        tuple(rgb for side in sides.values() for rgb in side),
    )


def extract_tv_preview(payload: Any) -> dict[str, list[list[int]]] | None:
    """Expose the raw perimeter in clockwise jointSPACE index order."""
    frame = decode_frame(payload)
    if not frame.pixels:
        return None
    return {side: [list(rgb) for rgb in pixels] for side, pixels in frame.sides.items()}


def spatial_geometry(
    counts: tuple[int, ...], x: float, y: float, falloff_percent: float,
) -> list[dict[str, Any]]:
    """Build the color-independent part of a Spatial preview and sample map."""
    x = max(-100.0, min(100.0, float(x)))
    y = max(-100.0, min(100.0, float(y)))
    falloff = max(5.0, min(100.0, float(falloff_percent)))
    sigma = 18.0 + 1.20 * falloff
    cutoff_ratio = 0.01 if falloff >= 90.0 else 0.025

    geometry = []
    raw_weights = []
    for side, count in zip(PIXEL_SIDES, counts, strict=True):
        for index in range(count):
            t = (index + 0.5) / count
            if side == ZONE_TOP:
                px, py = -100.0 + 200.0 * t, -100.0
            elif side == ZONE_RIGHT:
                px, py = 100.0, -100.0 + 200.0 * t
            elif side == ZONE_BOTTOM:
                px, py = 100.0 - 200.0 * t, 100.0
            else:
                px, py = -100.0, 100.0 - 200.0 * t
            distance = math.hypot(px - x, py - y)
            raw_weights.append(math.exp(-0.5 * (distance / sigma) ** 2))
            geometry.append({
                "x": round(px, 4), "y": round(py, 4),
                "side": side, "index": index, "count": count,
            })

    max_weight = max(raw_weights, default=0.0)
    if max_weight <= 0:
        return []
    for segment, weight in zip(geometry, raw_weights, strict=True):
        relative = weight / max_weight
        segment["weight"] = round(relative, 6)
        segment["active"] = relative >= cutoff_ratio
    return geometry


@dataclass(slots=True)
class SpatialFrame:
    """Use cached geometry with the colors from one frame."""

    geometry: list[dict[str, Any]]
    pixels: tuple[RGB, ...]

    def preview(self) -> list[dict[str, Any]]:
        return [{"rgb": list(rgb), **segment}
                for rgb, segment in zip(self.pixels, self.geometry, strict=True)]


def extract_spatial_weight_map(
    payload: Any, x: float, y: float, falloff_percent: float
) -> list[dict[str, Any]]:
    frame = decode_frame(payload)
    return SpatialFrame(spatial_geometry(frame.counts, x, y, falloff_percent), frame.pixels).preview()


def extract_spatial_samples(
    payload: Any, x: float, y: float, falloff_percent: float
) -> WeightedSamples:
    """Weight individual Ambilight pixels by distance from a virtual light."""
    weight_map = extract_spatial_weight_map(payload, x, y, falloff_percent)
    return [
        (tuple(item["rgb"]), float(item["weight"]))  # type: ignore[arg-type]
        for item in weight_map
        if item["active"]
    ]


def _weighted_average(samples: WeightedSamples) -> RGB | None:
    if not samples:
        return None
    total = sum(max(0.0, weight) for _, weight in samples)
    if total <= 0:
        return None
    return tuple(
        _clamp_channel(
            sum(rgb[i] * max(0.0, weight) for rgb, weight in samples) / total
        )
        for i in range(3)
    )  # type: ignore[return-value]


def average_rgb(pixels: list[RGB]) -> RGB | None:
    """Legacy unweighted RGB average."""
    return _weighted_average([(pixel, 1.0) for pixel in pixels])


def _perceptual(samples: WeightedSamples) -> RGB | None:
    """Choose a natural ambient color without letting black muddy the hue.

    Hue and saturation are weighted toward visible, saturated samples. Overall
    value/brightness still includes the whole sampled area, so a tiny saturated
    pixel in a mostly dark scene does not turn the room into a lighthouse.
    """
    if not samples:
        return None

    spatial_total = sum(max(0.0, weight) for _, weight in samples)
    if spatial_total <= 0:
        return None

    hsv_samples: list[tuple[float, float, float, float]] = []
    sin_sum = 0.0
    cos_sum = 0.0
    sat_sum = 0.0
    hue_weight_total = 0.0
    chroma_total = 0.0

    for rgb, spatial_weight in samples:
        spatial_weight = max(0.0, spatial_weight)
        if spatial_weight <= 0:
            continue
        r, g, b = (channel / 255.0 for channel in rgb)
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        hsv_samples.append((h, s, v, spatial_weight))

        # Near-black pixels still affect scene brightness below, but contribute
        # very little to hue. Saturated visible colors therefore stay clean.
        visible = max(0.0, (v - 0.015) / 0.985)
        hue_weight = spatial_weight * (0.12 + 0.88 * s) * (visible**1.35)
        chroma_total += spatial_weight * s * visible
        if s > 0.035 and v > 0.015 and hue_weight > 0:
            angle = h * math.tau
            sin_sum += math.sin(angle) * hue_weight
            cos_sum += math.cos(angle) * hue_weight
            sat_sum += s * hue_weight
            hue_weight_total += hue_weight

    if not hsv_samples:
        return None

    # Grey/near-neutral scenes are more stable as a straight RGB average.
    if hue_weight_total <= 1e-8 or chroma_total / spatial_total < 0.02:
        return _weighted_average(samples)

    hue = (math.atan2(sin_sum, cos_sum) / math.tau) % 1.0
    saturation = min(1.0, (sat_sum / hue_weight_total) * 1.06)

    mean_value = sum(v * w for _, _, v, w in hsv_samples) / spatial_total
    rms_value = math.sqrt(
        sum((v * v) * w for _, _, v, w in hsv_samples) / spatial_total
    )
    # RMS keeps a visible object from disappearing; the mean prevents a tiny
    # bright object from making a mostly-dark edge too bright.
    value = min(1.0, 0.62 * rms_value + 0.38 * mean_value)

    r, g, b = colorsys.hsv_to_rgb(hue, saturation, value)
    # Opposing hue vectors have no reliable mean direction. Blend toward the
    # neutral RGB mean as vector confidence vanishes, rather than amplifying
    # floating-point residue into a fully saturated, arbitrary third color.
    coherence = min(1.0, math.hypot(sin_sum, cos_sum) / hue_weight_total)
    if coherence < 0.15:
        average = _weighted_average(samples)
        if average is not None:
            t = coherence / 0.15
            confidence = t * t * (3.0 - 2.0 * t)
            r = average[0] / 255.0 * (1.0 - confidence) + r * confidence
            g = average[1] / 255.0 * (1.0 - confidence) + g * confidence
            b = average[2] / 255.0 * (1.0 - confidence) + b * confidence
    return (
        _clamp_channel(r * 255),
        _clamp_channel(g * 255),
        _clamp_channel(b * 255),
    )


def _dominant(samples: WeightedSamples) -> RGB | None:
    """Select the strongest recurring hue cluster, not the brightest single pixel."""
    if not samples:
        return None

    bin_count = 12
    bins: list[list[tuple[float, float, float, float, float]]] = [
        [] for _ in range(bin_count)
    ]
    total_spatial = sum(max(0.0, weight) for _, weight in samples)
    neutral: WeightedSamples = []

    for rgb, spatial_weight in samples:
        spatial_weight = max(0.0, spatial_weight)
        if spatial_weight <= 0:
            continue
        r, g, b = (channel / 255.0 for channel in rgb)
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        if s < 0.07 or v < 0.018:
            neutral.append((rgb, spatial_weight))
            continue

        # Area matters directly through spatial_weight. Brightness/saturation
        # improve the vote but cannot replace having several matching samples.
        importance = spatial_weight * (0.35 + 0.65 * s) * (0.30 + 0.70 * v)
        idx = min(bin_count - 1, int(h * bin_count))
        bins[idx].append((h, s, v, spatial_weight, importance))

    if not any(bins):
        return _weighted_average(neutral or samples)

    def bucket_score(index: int) -> float:
        center = sum(item[4] for item in bins[index])
        previous = sum(item[4] for item in bins[(index - 1) % bin_count])
        following = sum(item[4] for item in bins[(index + 1) % bin_count])
        return center + 0.35 * (previous + following)

    winner_idx = max(range(bin_count), key=bucket_score)
    winner = list(bins[winner_idx])
    # Include adjacent hue bins at reduced weight so colors sitting on a bin
    # boundary still form one cluster.
    neighbours = [
        *((item[0], item[1], item[2], item[3] * 0.45, item[4] * 0.45) for item in bins[(winner_idx - 1) % bin_count]),
        *((item[0], item[1], item[2], item[3] * 0.45, item[4] * 0.45) for item in bins[(winner_idx + 1) % bin_count]),
    ]
    cluster = winner + neighbours

    cluster_area = sum(item[3] for item in cluster)
    # A single saturated speck should not own an entire side. Fall back to the
    # perceptual result if the winning family occupies too little area.
    if total_spatial > 0 and cluster_area / total_spatial < 0.16:
        return _perceptual(samples)

    importance_total = sum(item[4] for item in cluster)
    if importance_total <= 0:
        return _perceptual(samples)

    sin_sum = sum(math.sin(h * math.tau) * imp for h, _, _, _, imp in cluster)
    cos_sum = sum(math.cos(h * math.tau) * imp for h, _, _, _, imp in cluster)
    hue = (math.atan2(sin_sum, cos_sum) / math.tau) % 1.0
    saturation = min(
        1.0,
        sum(s * imp for _, s, _, _, imp in cluster) / importance_total * 1.08,
    )

    # Keep scene energy tied to the whole sampled area, not only the winning
    # cluster. This prevents dominant mode from becoming excessively bright.
    whole_hsv = []
    for rgb, weight in samples:
        r, g, b = (channel / 255.0 for channel in rgb)
        _, _, v = colorsys.rgb_to_hsv(r, g, b)
        whole_hsv.append((v, max(0.0, weight)))
    spatial_total = sum(weight for _, weight in whole_hsv) or 1.0
    mean_value = sum(v * weight for v, weight in whole_hsv) / spatial_total
    cluster_value = math.sqrt(
        sum((v * v) * imp for _, _, v, _, imp in cluster) / importance_total
    )
    value = min(1.0, 0.70 * cluster_value + 0.30 * mean_value)

    r, g, b = colorsys.hsv_to_rgb(hue, saturation, value)
    return (
        _clamp_channel(r * 255),
        _clamp_channel(g * 255),
        _clamp_channel(b * 255),
    )


def color_from_samples(samples: WeightedSamples, mode: str) -> RGB | None:
    if mode == COLOR_MODE_PERCEPTUAL:
        return _perceptual(samples)
    if mode == COLOR_MODE_DOMINANT:
        return _dominant(samples)
    return _weighted_average(samples)


def _weighted(pixels: list[RGB], weight: float = 1.0) -> WeightedSamples:
    if weight <= 0:
        return []
    return [(pixel, weight) for pixel in pixels]


def _corner_slice(pixels: list[RGB], *, start: bool) -> list[RGB]:
    if not pixels:
        return []
    count = max(1, math.ceil(len(pixels) * CORNER_SLICE_FRACTION))
    return pixels[:count] if start else pixels[-count:]


def extract_zone_samples(
    payload: Any, corner_influence_percent: float
) -> dict[str, WeightedSamples]:
    """Extract weighted pixel samples for simple and composite zones.

    jointSPACE numbers pixels clockwise from the viewer on each edge. Therefore:
    top starts at top-left, right starts at top-right, bottom starts at
    bottom-right, and left starts at bottom-left. Composite zones use the
    nearest quarter of adjacent edges, weighted by Corner influence.
    """
    frame = decode_frame(payload)
    # Preserve the established order for the all-zone aggregate.
    sides = {side: frame.sides[side] for side in (ZONE_LEFT, ZONE_RIGHT, ZONE_TOP, ZONE_BOTTOM)}

    result: dict[str, WeightedSamples] = {
        zone: _weighted(pixels) for zone, pixels in sides.items() if pixels
    }
    all_pixels = [pixel for pixels in sides.values() for pixel in pixels]
    if all_pixels:
        result[ZONE_ALL] = _weighted(all_pixels)

    corner_weight = max(0.0, min(1.0, corner_influence_percent / 100.0))

    def composite(main: str, neighbours: list[tuple[str, bool]]) -> WeightedSamples:
        samples = _weighted(sides[main])
        if corner_weight <= 0:
            return samples
        for neighbour, start in neighbours:
            samples.extend(
                _weighted(_corner_slice(sides[neighbour], start=start), corner_weight)
            )
        return samples

    # Clockwise side indexing, from the viewer perspective:
    # top: L->R, right: T->B, bottom: R->L, left: B->T.
    result[ZONE_LEFT_CORNERS] = composite(
        ZONE_LEFT, [(ZONE_TOP, True), (ZONE_BOTTOM, False)]
    )
    result[ZONE_RIGHT_CORNERS] = composite(
        ZONE_RIGHT, [(ZONE_TOP, False), (ZONE_BOTTOM, True)]
    )
    result[ZONE_TOP_CORNERS] = composite(
        ZONE_TOP, [(ZONE_LEFT, False), (ZONE_RIGHT, True)]
    )
    result[ZONE_BOTTOM_CORNERS] = composite(
        ZONE_BOTTOM, [(ZONE_LEFT, True), (ZONE_RIGHT, False)]
    )

    return {zone: samples for zone, samples in result.items() if samples}


def extract_zone_colors(payload: Any) -> dict[str, RGB]:
    """Compatibility helper: legacy average colors for the basic zones."""
    samples = extract_zone_samples(payload, 0.0)
    result: dict[str, RGB] = {}
    for zone in (ZONE_LEFT, ZONE_RIGHT, ZONE_TOP, ZONE_BOTTOM, ZONE_ALL):
        if zone_samples := samples.get(zone):
            color = _weighted_average(zone_samples)
            if color is not None:
                result[zone] = color
    return result


def smooth_rgb(
    previous: tuple[float, float, float] | None, current: RGB, smoothing_percent: float
) -> tuple[float, float, float]:
    """Apply exponential smoothing. 0% means raw input, 95% is very smooth."""
    if previous is None:
        return current
    old_weight = max(0.0, min(0.95, smoothing_percent / 100.0))
    new_weight = 1.0 - old_weight
    return tuple(
        max(0.0, min(255.0, previous[i] * old_weight + current[i] * new_weight))
        for i in range(3)
    )  # type: ignore[return-value]


def adjust_saturation(rgb: RGB, saturation_percent: float) -> RGB:
    """Scale HSV saturation without changing brightness."""
    r, g, b = (channel / 255.0 for channel in rgb)
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    s = max(0.0, min(1.0, s * saturation_percent / 100.0))
    nr, ng, nb = colorsys.hsv_to_rgb(h, s, v)
    return (
        _clamp_channel(nr * 255),
        _clamp_channel(ng * 255),
        _clamp_channel(nb * 255),
    )


def color_distance(a: RGB, b: RGB) -> float:
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def normalized_rgb(rgb: RGB) -> RGB:
    """Normalize hue/saturation; brightness is sent separately to the light."""
    peak = max(rgb)
    if peak <= 0:
        return (0, 0, 0)
    scale = 255.0 / peak
    return tuple(_clamp_channel(channel * scale) for channel in rgb)  # type: ignore[return-value]

def stabilized_color(rgb: RGB, strength_percent: float = 100.0, noise_floor: float = 3.0) -> RGB:
    """Suppress uncertain dark chroma before converting to full-scale light color.

    Use source value and absolute chroma as confidence; sufficiently bright or
    saturated signals remain unchanged. Round only after normalization so an
    8-bit rounding error cannot reintroduce tint into a corrected dark sample.
    """
    peak = max(rgb)
    if peak <= 0:
        return (0, 0, 0)
    strength = max(0.0, min(1.0, strength_percent / 100.0))
    floor = max(0.0, noise_floor)
    if strength <= 0 or floor <= 0:
        return normalized_rgb(rgb)

    def smoothstep(value: float) -> float:
        t = max(0.0, min(1.0, value))
        return t * t * (3.0 - 2.0 * t)

    chroma = peak - min(rgb)
    # A dark near-neutral sample such as (11, 11, 8) still amplifies a
    # three-unit channel difference into a strong yellow tint. Do not treat
    # value alone as trustworthy until it clears the quantization region.
    # Absolute chroma remains an independent escape for saturated colors.
    value_confidence = smoothstep((peak - 4.0 * floor) / (4.0 * floor))
    chroma_confidence = smoothstep((chroma - floor) / floor)
    confidence = max(value_confidence, chroma_confidence)
    chroma_scale = 1.0 - strength * (1.0 - confidence)
    return tuple(
        _clamp_channel(255.0 * (1.0 - (peak - channel) / peak * chroma_scale))
        for channel in rgb
    )  # type: ignore[return-value]


BRIGHTNESS_MODELS = ("perceptual", "balanced", "peak")


def output_luminance_percent(rgb: RGB, model: str) -> float:
    if model == "perceptual":
        return rec709_luminance_percent(rgb)
    peak = max(0.0, min(255.0, max(rgb)))/255.0*100.0
    return peak if model == "peak" else (peak+rec709_luminance_percent(rgb))/2


def output_brightness(rgb: RGB, intensity: float, maximum: float, minimum: float,
                      model: str = "perceptual") -> int:
    """Scale scene luma independently of chroma and clamp the physical output.

    Preserve the existing maximum setting's scaling for old presets. Intensity
    adds a multiplier; 100% keeps the legacy brightness curve.
    """
    maximum = max(10.0, min(100.0, maximum))
    minimum = max(0.0, min(maximum, minimum))
    value = 255.0 * output_luminance_percent(rgb, model) / 100.0
    value *= maximum / 100.0 * intensity / 100.0
    return max(1, min(round(255.0 * maximum / 100.0), max(
        round(value), round(255.0 * minimum / 100.0)
    )))


def rec709_luminance_percent(rgb: RGB) -> float:
    """Return Rec.709 luma for an 8-bit RGB color as 0..100 percent."""
    r, g, b = (max(0.0, min(255.0, float(channel))) / 255.0 for channel in rgb)
    return max(0.0, min(100.0, (0.2126 * r + 0.7152 * g + 0.0722 * b) * 100.0))


def payload_is_all_zero(payload: Any) -> bool:
    """Return True only when Ambilight payload contains samples and all are 0,0,0."""
    return decode_frame(payload).all_zero
