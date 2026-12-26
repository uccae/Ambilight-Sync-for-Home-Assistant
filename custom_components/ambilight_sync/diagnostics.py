"""Synthetic jointSPACE frames for on-demand color diagnostics."""

from .color import ColorFrame, PIXEL_SIDES

SOLID = {
    "white": (255, 255, 255), "gray": (128, 128, 128), "black": (0, 0, 0),
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255),
    "yellow": (255, 255, 0), "cyan": (0, 255, 255), "magenta": (255, 0, 255),
}
PATTERNS = (*SOLID, "split", "spot", "sides", "gradient")
COLOR_TEST_SECONDS = 10


def diagnostic_frame(pattern: str, counts=(16, 16, 16, 16)) -> ColorFrame:
    if pattern not in PATTERNS:
        raise ValueError("Unknown color test pattern")
    sides = {}
    red, blue, black = SOLID["red"], SOLID["blue"], SOLID["black"]
    spot_side = "left" if counts[PIXEL_SIDES.index("left")] else next(
        (side for side, count in zip(PIXEL_SIDES, counts, strict=True) if count), "left",
    )
    for side, count in zip(PIXEL_SIDES, counts, strict=True):
        samples = []
        for index in range(count):
            t = (index+.5)/count
            x = {"left": 0.0, "top": t, "right": 1.0, "bottom": 1-t}[side]
            if pattern in SOLID:
                rgb = SOLID[pattern]
            elif pattern == "split":
                rgb = red if x < .5 else blue
            elif pattern == "spot":
                rgb = SOLID["white"] if side == spot_side and index == count//2 else black
            elif pattern == "sides":
                rgb = SOLID[{"left": "red", "top": "green", "right": "blue", "bottom": "yellow"}[side]]
            else:
                rgb = (round(255*x),)*3
            samples.append(rgb)
        sides[side] = samples
    return ColorFrame(sides, counts, tuple(rgb for side in PIXEL_SIDES for rgb in sides[side]))
