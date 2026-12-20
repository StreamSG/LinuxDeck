"""High-contrast anti-aliased tile and dial-strip renderer for LinuxDeck (480x270)."""

from __future__ import annotations

import math
import os
from functools import lru_cache
from typing import Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

FONT_BOLD_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
FONT_REG_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
FONT_MONO_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
]


@lru_cache(maxsize=64)
def get_font(kind: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    paths = (
        FONT_BOLD_PATHS
        if kind == "bold"
        else FONT_MONO_PATHS
        if kind == "mono"
        else FONT_REG_PATHS
    )
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def hex_to_rgb(color: str | Sequence[int], default: tuple[int, int, int] = (0, 255, 102)) -> tuple[int, int, int]:
    if isinstance(color, (tuple, list)) and len(color) >= 3:
        return (int(color[0]) & 0xFF, int(color[1]) & 0xFF, int(color[2]) & 0xFF)
    if isinstance(color, str):
        s = color.strip().lstrip("#")
        if len(s) == 6:
            try:
                return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
            except ValueError:
                pass
    return default


def blend_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def _draw_vector_icon(
    draw: ImageDraw.ImageDraw,
    icon: str,
    cx: int,
    cy: int,
    color: tuple[int, int, int],
    active: bool = False,
) -> None:
    """Draw crisp vector icons centered at (cx, cy) within roughly a 28x28 box."""
    ic = icon.lower().strip()

    if ic in ("mic", "mic_mute"):
        draw.rounded_rectangle([cx - 5, cy - 11, cx + 5, cy + 2], radius=5, outline=color, width=2)
        draw.arc([cx - 9, cy - 6, cx + 9, cy + 6], start=0, end=180, fill=color, width=2)
        draw.line([cx, cy + 6, cx, cy + 11], fill=color, width=2)
        draw.line([cx - 5, cy + 11, cx + 5, cy + 11], fill=color, width=2)
        if ic == "mic_mute" or active:
            draw.line([cx - 11, cy - 10, cx + 11, cy + 10], fill=(255, 65, 85), width=3)

    elif ic in ("speaker", "headset", "audio", "mute"):
        pts = [
            (cx - 10, cy - 4),
            (cx - 5, cy - 4),
            (cx + 1, cy - 10),
            (cx + 1, cy + 10),
            (cx - 5, cy + 4),
            (cx - 10, cy + 4),
        ]
        draw.polygon(pts, fill=color)
        if ic == "mute":
            draw.line([cx + 4, cy - 5, cx + 11, cy + 5], fill=(255, 65, 85), width=2)
            draw.line([cx + 11, cy - 5, cx + 4, cy + 5], fill=(255, 65, 85), width=2)
        else:
            draw.arc([cx - 1, cy - 6, cx + 7, cy + 6], start=-55, end=55, fill=color, width=2)
            draw.arc([cx - 3, cy - 10, cx + 11, cy + 10], start=-55, end=55, fill=color, width=2)

    elif ic in ("obs", "scene", "camera"):
        draw.rounded_rectangle([cx - 12, cy - 8, cx + 5, cy + 8], radius=3, outline=color, width=2)
        draw.polygon([(cx + 6, cy - 4), (cx + 12, cy - 8), (cx + 12, cy + 8), (cx + 6, cy + 4)], fill=color)
        if active:
            draw.ellipse([cx - 6, cy - 3, cx, cy + 3], fill=color)

    elif ic in ("record", "rec"):
        draw.ellipse([cx - 11, cy - 11, cx + 11, cy + 11], outline=color, width=2)
        r = 7 if active else 5
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 50, 70) if active else color)

    elif ic in ("stream", "broadcast", "live"):
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=color)
        draw.arc([cx - 8, cy - 8, cx + 8, cy + 8], start=135, end=225, fill=color, width=2)
        draw.arc([cx - 8, cy - 8, cx + 8, cy + 8], start=-45, end=45, fill=color, width=2)
        draw.arc([cx - 13, cy - 13, cx + 13, cy + 13], start=135, end=225, fill=color, width=2)
        draw.arc([cx - 13, cy - 13, cx + 13, cy + 13], start=-45, end=45, fill=color, width=2)

    elif ic in ("play", "play_pause"):
        draw.polygon([(cx - 9, cy - 9), (cx - 9, cy + 9), (cx + 3, cy)], fill=color)
        draw.rectangle([cx + 5, cy - 8, cx + 7, cy + 8], fill=color)
        draw.rectangle([cx + 10, cy - 8, cx + 12, cy + 8], fill=color)

    elif ic in ("next", "skip_next"):
        draw.polygon([(cx - 9, cy - 8), (cx - 9, cy + 8), (cx + 3, cy)], fill=color)
        draw.polygon([(cx - 1, cy - 8), (cx - 1, cy + 8), (cx + 9, cy)], fill=color)
        draw.rectangle([cx + 9, cy - 8, cx + 11, cy + 8], fill=color)

    elif ic in ("prev", "skip_prev"):
        draw.rectangle([cx - 11, cy - 8, cx - 9, cy + 8], fill=color)
        draw.polygon([(cx + 1, cy - 8), (cx + 1, cy + 8), (cx - 9, cy)], fill=color)
        draw.polygon([(cx + 9, cy - 8), (cx + 9, cy + 8), (cx - 1, cy)], fill=color)

    elif ic in ("eq", "easyeffects", "mixer"):
        for dx, knob_y in [(-8, cy - 4), (0, cy + 3), (8, cy - 2)]:
            draw.line([cx + dx, cy - 10, cx + dx, cy + 10], fill=color, width=2)
            draw.ellipse([cx + dx - 3, knob_y - 3, cx + dx + 3, knob_y + 3], fill=color)

    elif ic == "cpu":
        draw.rounded_rectangle([cx - 8, cy - 8, cx + 8, cy + 8], radius=2, outline=color, width=2)
        draw.rectangle([cx - 4, cy - 4, cx + 4, cy + 4], fill=color)
        for d in (-5, 0, 5):
            draw.line([cx + d, cy - 12, cx + d, cy - 9], fill=color, width=2)
            draw.line([cx + d, cy + 9, cx + d, cy + 12], fill=color, width=2)
            draw.line([cx - 12, cy + d, cx - 9, cy + d], fill=color, width=2)
            draw.line([cx + 9, cy + d, cx + 12, cy + d], fill=color, width=2)

    elif ic == "gpu":
        draw.rounded_rectangle([cx - 12, cy - 7, cx + 12, cy + 7], radius=2, outline=color, width=2)
        draw.ellipse([cx - 8, cy - 4, cx, cy + 4], outline=color, width=2)
        draw.ellipse([cx + 2, cy - 4, cx + 10, cy + 4], outline=color, width=2)

    elif ic == "ram":
        draw.rounded_rectangle([cx - 12, cy - 6, cx + 12, cy + 6], radius=2, outline=color, width=2)
        for dx in (-7, -1, 5):
            draw.rectangle([cx + dx, cy - 3, cx + dx + 3, cy + 3], fill=color)

    elif ic in ("net", "network"):
        draw.line([cx - 5, cy - 9, cx - 5, cy + 9], fill=color, width=2)
        draw.polygon([(cx - 9, cy - 4), (cx - 1, cy - 4), (cx - 5, cy - 10)], fill=color)
        draw.line([cx + 5, cy - 9, cx + 5, cy + 9], fill=color, width=2)
        draw.polygon([(cx + 1, cy + 4), (cx + 9, cy + 4), (cx + 5, cy + 10)], fill=color)

    elif ic in ("temp", "thermometer", "psu", "battery"):
        draw.rounded_rectangle([cx - 3, cy - 11, cx + 3, cy + 5], radius=3, outline=color, width=2)
        draw.ellipse([cx - 6, cy + 2, cx + 6, cy + 12], fill=color)

    elif ic in ("terminal", "cmd", "script"):
        draw.rounded_rectangle([cx - 12, cy - 9, cx + 12, cy + 9], radius=3, outline=color, width=2)
        draw.line([cx - 8, cy - 4, cx - 3, cy], fill=color, width=2)
        draw.line([cx - 3, cy, cx - 8, cy + 4], fill=color, width=2)
        draw.line([cx - 1, cy + 4, cx + 6, cy + 4], fill=color, width=2)

    elif ic in ("discord", "chat", "vesktop"):
        draw.rounded_rectangle([cx - 11, cy - 8, cx + 11, cy + 6], radius=5, outline=color, width=2)
        draw.ellipse([cx - 6, cy - 3, cx - 3, cy], fill=color)
        draw.ellipse([cx + 3, cy - 3, cx + 6, cy], fill=color)

    elif ic in ("steam", "game"):
        draw.rounded_rectangle([cx - 12, cy - 6, cx + 12, cy + 7], radius=5, outline=color, width=2)
        draw.line([cx - 8, cy, cx - 2, cy], fill=color, width=2)
        draw.line([cx - 5, cy - 3, cx - 5, cy + 3], fill=color, width=2)
        draw.ellipse([cx + 4, cy - 3, cx + 8, cy + 1], fill=color)

    elif ic in ("browser", "web", "chrome"):
        draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], outline=color, width=2)
        draw.ellipse([cx - 4, cy - 10, cx + 4, cy + 10], outline=color, width=1)
        draw.line([cx - 10, cy, cx + 10, cy], fill=color, width=1)

    elif ic in ("brightness", "sun"):
        draw.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=color, width=2)
        for angle in range(0, 360, 45):
            rad = math.radians(angle)
            x1 = cx + int(math.cos(rad) * 7)
            y1 = cy + int(math.sin(rad) * 7)
            x2 = cx + int(math.cos(rad) * 11)
            y2 = cy + int(math.sin(rad) * 11)
            draw.line([x1, y1, x2, y2], fill=color, width=2)

    elif ic in ("clock", "time"):
        draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], outline=color, width=2)
        draw.line([cx, cy, cx, cy - 6], fill=color, width=2)
        draw.line([cx, cy, cx + 5, cy + 2], fill=color, width=2)

    elif ic in ("lock", "power"):
        draw.rounded_rectangle([cx - 8, cy - 2, cx + 8, cy + 10], radius=2, outline=color, width=2)
        draw.arc([cx - 5, cy - 10, cx + 5, cy], start=180, end=360, fill=color, width=2)

    elif ic in ("ship", "rocket", "starcitizen"):
        # Delta-wing spacecraft silhouette
        pts = [
            (cx, cy - 12),
            (cx + 12, cy + 8),
            (cx + 4, cy + 5),
            (cx, cy + 11),
            (cx - 4, cy + 5),
            (cx - 12, cy + 8),
        ]
        draw.polygon(pts, outline=color, width=2)
        draw.line([cx, cy - 6, cx, cy + 5], fill=color, width=2)

    elif ic in ("starmap", "planet", "orbit"):
        # Orbital ring + planet + crosshair
        draw.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=color)
        draw.ellipse([cx - 12, cy - 6, cx + 12, cy + 6], outline=color, width=2)
        draw.line([cx, cy - 11, cx, cy - 8], fill=color, width=2)
        draw.line([cx, cy + 8, cx, cy + 11], fill=color, width=2)

    elif ic in ("mobiglas", "wrist", "hud"):
        # Futuristic HUD display frame with data bars
        draw.rounded_rectangle([cx - 12, cy - 9, cx + 12, cy + 9], radius=3, outline=color, width=2)
        draw.line([cx - 8, cy - 4, cx + 2, cy - 4], fill=color, width=2)
        draw.line([cx - 8, cy, cx + 7, cy], fill=color, width=2)
        draw.line([cx - 8, cy + 4, cx - 1, cy + 4], fill=color, width=2)
        draw.ellipse([cx + 4, cy - 5, cx + 8, cy - 1], fill=color)

    elif ic in ("comms", "atc", "radio"):
        # Satellite / comms dish + signal waves
        draw.arc([cx - 11, cy - 5, cx + 3, cy + 9], start=45, end=225, fill=color, width=2)
        draw.line([cx - 4, cy + 2, cx + 2, cy - 4], fill=color, width=2)
        draw.ellipse([cx + 1, cy - 6, cx + 4, cy - 3], fill=color)
        draw.arc([cx - 2, cy - 11, cx + 10, cy + 1], start=-65, end=25, fill=color, width=2)
        draw.arc([cx - 5, cy - 14, cx + 13, cy + 4], start=-65, end=25, fill=color, width=2)

    elif ic in ("visor", "helmet", "shield"):
        # Astronaut helmet visor shield
        draw.rounded_rectangle([cx - 11, cy - 10, cx + 11, cy + 10], radius=6, outline=color, width=2)
        draw.polygon(
            [(cx - 7, cy - 4), (cx + 7, cy - 4), (cx + 5, cy + 3), (cx, cy + 5), (cx - 5, cy + 3)],
            outline=color,
            width=2,
        )

    elif ic in ("wallet", "coins", "credits", "money", "auec", "transfer"):
        # Credit coin / wallet badge with currency bar
        draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], outline=color, width=2)
        draw.line([cx - 6, cy - 4, cx + 6, cy - 4], fill=color, width=2)
        draw.line([cx, cy - 4, cx, cy + 5], fill=color, width=2)
        draw.line([cx - 4, cy + 5, cx + 4, cy + 5], fill=color, width=2)

    elif ic in ("party", "squad", "users", "group"):
        # Dual helmet / squad silhouettes
        draw.ellipse([cx - 6, cy - 9, cx - 2, cy - 5], fill=color)
        draw.ellipse([cx + 2, cy - 9, cx + 6, cy - 5], fill=color)
        draw.arc([cx - 10, cy - 4, cx + 1, cy + 7], start=180, end=360, fill=color, width=2)
        draw.arc([cx - 1, cy - 4, cx + 10, cy + 7], start=180, end=360, fill=color, width=2)

    elif ic in ("check", "accept", "yes"):
        draw.rounded_rectangle([cx - 11, cy - 9, cx + 11, cy + 9], radius=3, outline=color, width=2)
        draw.line([cx - 6, cy, cx - 1, cy + 5], fill=color, width=2)
        draw.line([cx - 1, cy + 5, cx + 6, cy - 4], fill=color, width=2)

    elif ic in ("close", "decline", "no"):
        draw.rounded_rectangle([cx - 11, cy - 9, cx + 11, cy + 9], radius=3, outline=color, width=2)
        draw.line([cx - 5, cy - 5, cx + 5, cy + 5], fill=color, width=2)
        draw.line([cx + 5, cy - 5, cx - 5, cy + 5], fill=color, width=2)

    elif ic in ("star", "salute", "emote"):
        # 4-point Star Citizen / UEE compass star
        pts = [
            (cx, cy - 11),
            (cx + 3, cy - 3),
            (cx + 11, cy),
            (cx + 3, cy + 3),
            (cx, cy + 11),
            (cx - 3, cy + 3),
            (cx - 11, cy),
            (cx - 3, cy - 3),
        ]
        draw.polygon(pts, outline=color, width=2)

    elif ic in ("keybind", "keyboard", "inspect"):
        draw.rounded_rectangle([cx - 11, cy - 8, cx + 11, cy + 8], radius=3, outline=color, width=2)
        for kx in (-6, -1, 4):
            draw.rectangle([cx + kx, cy - 4, cx + kx + 2, cy - 2], fill=color)
        draw.line([cx - 5, cy + 3, cx + 5, cy + 3], fill=color, width=2)

    elif ic in ("warning", "hazard", "alert"):
        pts = [(cx, cy - 11), (cx + 12, cy + 9), (cx - 12, cy + 9)]
        draw.polygon(pts, outline=color, width=2)
        draw.line([cx, cy - 4, cx, cy + 2], fill=color, width=2)
        draw.ellipse([cx - 1, cy + 5, cx + 1, cy + 7], fill=color)

    elif ic in ("skull", "kia", "death"):
        draw.arc([cx - 9, cy - 11, cx + 9, cy + 5], start=180, end=360, fill=color, width=2)
        draw.line([cx - 9, cy - 3, cx - 6, cy + 4], fill=color, width=2)
        draw.line([cx + 9, cy - 3, cx + 6, cy + 4], fill=color, width=2)
        draw.rectangle([cx - 5, cy + 4, cx + 5, cy + 9], outline=color, width=2)
        draw.ellipse([cx - 5, cy - 5, cx - 2, cy - 2], fill=color)
        draw.ellipse([cx + 2, cy - 5, cx + 5, cy - 2], fill=color)

    elif ic in ("flatline", "ecg"):
        pts = [
            (cx - 12, cy),
            (cx - 5, cy),
            (cx - 2, cy - 9),
            (cx + 2, cy + 9),
            (cx + 5, cy - 3),
            (cx + 8, cy),
            (cx + 12, cy),
        ]
        draw.line(pts, fill=color, width=2)

    elif ic in ("medcross", "medical", "beacon", "med"):
        draw.rounded_rectangle([cx - 11, cy - 11, cx + 11, cy + 11], radius=4, outline=color, width=2)
        draw.rectangle([cx - 2, cy - 7, cx + 2, cy + 7], fill=color)
        draw.rectangle([cx - 7, cy - 2, cx + 7, cy + 2], fill=color)

    elif ic in ("flame", "heat"):
        # Stylized Peak Pro flame / vapor cone silhouette
        outer = [
            (cx, cy - 12),
            (cx + 8, cy - 2),
            (cx + 9, cy + 5),
            (cx + 5, cy + 10),
            (cx, cy + 11),
            (cx - 5, cy + 10),
            (cx - 9, cy + 5),
            (cx - 8, cy - 2),
        ]
        draw.polygon(outer, outline=color, width=2)
        inner = [(cx, cy - 3), (cx + 4, cy + 4), (cx, cy + 8), (cx - 4, cy + 4)]
        draw.polygon(inner, fill=color)

    elif ic in ("boost", "bolt", "zap"):
        pts = [
            (cx + 2, cy - 12),
            (cx - 8, cy + 1),
            (cx - 1, cy + 1),
            (cx - 3, cy + 12),
            (cx + 8, cy - 1),
            (cx + 1, cy - 1),
        ]
        draw.polygon(pts, fill=color)

    elif ic in ("stealth", "eye_off"):
        draw.arc([cx - 12, cy - 7, cx + 12, cy + 7], start=180, end=360, fill=color, width=2)
        draw.arc([cx - 12, cy - 7, cx + 12, cy + 7], start=0, end=180, fill=color, width=2)
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=color)
        if active:
            draw.line([cx - 11, cy - 9, cx + 11, cy + 9], fill=(255, 82, 82), width=3)

    elif ic in ("bulb", "mood"):
        draw.ellipse([cx - 7, cy - 10, cx + 7, cy + 4], outline=color, width=2)
        if active:
            draw.ellipse([cx - 4, cy - 7, cx + 4, cy + 1], fill=color)
        draw.line([cx - 4, cy + 6, cx + 4, cy + 6], fill=color, width=2)
        draw.line([cx - 3, cy + 9, cx + 3, cy + 9], fill=color, width=2)
        for angle in (-45, 0, 45, 135, 180, 225):
            rad = math.radians(angle)
            x1 = cx + int(math.cos(rad) * 9)
            y1 = (cy - 3) + int(math.sin(rad) * 9)
            x2 = cx + int(math.cos(rad) * 12)
            y2 = (cy - 3) + int(math.sin(rad) * 12)
            draw.line([x1, y1, x2, y2], fill=color, width=2)

    elif ic in ("chart", "stats", "counter"):
        draw.rectangle([cx - 10, cy + 1, cx - 5, cy + 10], fill=color)
        draw.rectangle([cx - 2, cy - 5, cx + 3, cy + 10], fill=color)
        draw.rectangle([cx + 6, cy - 10, cx + 11, cy + 10], fill=color)

    elif ic in ("batt", "power_batt"):
        draw.rounded_rectangle([cx - 12, cy - 6, cx + 9, cy + 6], radius=2, outline=color, width=2)
        draw.rectangle([cx + 10, cy - 3, cx + 13, cy + 3], fill=color)
        draw.rectangle([cx - 9, cy - 3, cx + 5, cy + 3], fill=color)

    elif ic in ("shift", "modifier", "layer"):
        pts = [
            (cx, cy - 11),
            (cx + 11, cy),
            (cx + 5, cy),
            (cx + 5, cy + 10),
            (cx - 5, cy + 10),
            (cx - 5, cy),
            (cx - 11, cy),
        ]
        draw.polygon(pts, outline=color, width=2)
        if active:
            draw.polygon(pts, fill=color)

    elif ic in ("palette", "color_picker", "hue"):
        # Vivid RGB studio color-wheel ring with spectrum dots
        draw.ellipse([cx - 11, cy - 11, cx + 11, cy + 11], outline=color, width=2)
        dot_specs = (
            (cx, cy - 6, (255, 40, 65)),
            (cx + 6, cy, (0, 255, 110)),
            (cx, cy + 6, (0, 220, 255)),
            (cx - 6, cy, (255, 190, 0)),
        )
        for dx, dy, dcol in dot_specs:
            draw.ellipse([dx - 2, dy - 2, dx + 2, dy + 2], fill=dcol)
        if active:
            draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=color)

    elif ic in ("swatch", "orb"):
        # Glowing vivid color orb for Color Picker quick swatches
        draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], fill=color)
        ring = (255, 255, 255) if active else blend_rgb(color, (255, 255, 255), 0.35)
        draw.ellipse([cx - 11, cy - 11, cx + 11, cy + 11], outline=ring, width=2 if active else 1)
        draw.ellipse([cx - 5, cy - 6, cx - 1, cy - 2], fill=blend_rgb(color, (255, 255, 255), 0.65))

    elif ic in ("dice", "random", "shuffle"):
        draw.rounded_rectangle([cx - 10, cy - 10, cx + 10, cy + 10], radius=3, outline=color, width=2)
        for px, py in ((-5, -5), (5, -5), (0, 0), (-5, 5), (5, 5)):
            draw.ellipse([cx + px - 1, cy + py - 1, cx + px + 1, cy + py + 1], fill=color)

    elif ic in ("layers", "palette_count"):
        # Stacked multi-color layer planes
        draw.polygon([(cx, cy - 11), (cx + 11, cy - 5), (cx, cy + 1), (cx - 11, cy - 5)], outline=color, width=2)
        draw.line([(cx - 10, cy), (cx, cy + 5), (cx + 10, cy)], fill=color, width=2)
        draw.line([(cx - 10, cy + 5), (cx, cy + 10), (cx + 10, cy + 5)], fill=color, width=2)

    elif ic in ("wave", "blend"):
        if active:
            # Crisp step/square wave for SHARP mode
            pts = [
                (cx - 11, cy + 5),
                (cx - 5, cy + 5),
                (cx - 5, cy - 5),
                (cx + 1, cy - 5),
                (cx + 1, cy + 5),
                (cx + 7, cy + 5),
                (cx + 7, cy - 5),
                (cx + 11, cy - 5),
            ]
            draw.line(pts, fill=color, width=2)
        else:
            # Silky sine curve for SMOOTH mode
            pts = [
                (cx + dx, cy - int(round(math.sin(dx * math.pi / 10.0) * 6.0)))
                for dx in range(-11, 12, 2)
            ]
            draw.line(pts, fill=color, width=2)

    elif ic in ("viewers", "eye", "twitch"):
        draw.arc([cx - 12, cy - 7, cx + 12, cy + 7], start=180, end=360, fill=color, width=2)
        draw.arc([cx - 12, cy - 7, cx + 12, cy + 7], start=0, end=180, fill=color, width=2)
        draw.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=color, width=2)
        draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=color)
        if active:
            draw.point((cx - 1, cy - 1), fill=(255, 255, 255))

    else:
        draw.polygon([(cx, cy - 10), (cx + 10, cy), (cx, cy + 10), (cx - 10, cy)], outline=color, width=2)
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=color)


def _draw_scrolling_text(
    base_img: Image.Image,
    draw: ImageDraw.ImageDraw,
    text: str,
    cx: int,
    cy: int,
    max_width: int,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
    ticker_offset: Optional[float] = None,
    box_height: int = 18,
) -> bool:
    """Draw centered text if it fits within max_width, or smooth horizontal marquee ticker if it overflows.

    Returns True if the text overflowed max_width (would be cut off without scrolling).
    """
    if not text:
        return False
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    if tw <= max_width:
        draw.text((cx, cy), text, fill=fill, font=font, anchor="mm")
        return False

    if ticker_offset is None:
        # Static fallback when no animation clock is supplied: clip cleanly inside the box
        x0 = max(0, cx - max_width // 2)
        y0 = max(0, cy - box_height // 2)
        clip_w = min(max_width, base_img.width - x0)
        clip_h = min(box_height, base_img.height - y0)
        if clip_w > 0 and clip_h > 0:
            sub = base_img.crop((x0, y0, x0 + clip_w, y0 + clip_h))
            sub_draw = ImageDraw.Draw(sub)
            sub_draw.text((2, clip_h // 2), text, fill=fill, font=font, anchor="lm")
            base_img.paste(sub, (x0, y0))
        return True

    # Continuous marquee loop: scroll at ~26 px/sec with a separator gap
    gap_str = "   •   "
    gap_bbox = draw.textbbox((0, 0), gap_str, font=font)
    cycle_w = max(1, tw + (gap_bbox[2] - gap_bbox[0]))
    shift = int(ticker_offset * 26.0) % cycle_w

    x0 = max(0, cx - max_width // 2)
    y0 = max(0, cy - box_height // 2)
    clip_w = min(max_width, base_img.width - x0)
    clip_h = min(box_height, base_img.height - y0)
    if clip_w <= 0 or clip_h <= 0:
        return True

    sub = base_img.crop((x0, y0, x0 + clip_w, y0 + clip_h))
    sub_draw = ImageDraw.Draw(sub)
    loop_text = f"{text}{gap_str}{text}"
    sub_draw.text((2 - shift, clip_h // 2), loop_text, fill=fill, font=font, anchor="lm")
    base_img.paste(sub, (x0, y0))
    return True


def is_tile_text_overflowing(
    title: str,
    subtitle: str = "",
) -> bool:
    """Return True if either title or subtitle exceeds the single-line tile width and needs ticker animation."""
    dummy = Image.new("RGB", (1, 1))
    draw = ImageDraw.Draw(dummy)
    if subtitle:
        f_sub = get_font("bold", 13 if len(subtitle) <= 9 else 11)
        sb = draw.textbbox((0, 0), subtitle, font=f_sub)
        if (sb[2] - sb[0]) > 74:
            return True
    if title:
        f_title = get_font("bold", 11 if len(title) <= 10 else 10)
        tb = draw.textbbox((0, 0), title, font=f_title)
        if (tb[2] - tb[0]) > 74:
            return True
    return False


def is_strip_text_overflowing(
    label: str,
    value_text: str = "",
    has_level: bool = True,
) -> bool:
    """Return True if a dial strip label or value text overflows its slot width."""
    dummy = Image.new("RGB", (1, 1))
    draw = ImageDraw.Draw(dummy)
    if label:
        f_lbl = get_font("bold", 10)
        lb = draw.textbbox((0, 0), label.upper(), font=f_lbl)
        if (lb[2] - lb[0]) > 48:
            return True
    if value_text and not has_level:
        f_val = get_font("bold", 12)
        vb = draw.textbbox((0, 0), value_text, font=f_val)
        if (vb[2] - vb[0]) > 48:
            return True
    return False


def render_key_tile(
    title: str,
    subtitle: str = "",
    icon: str = "default",
    accent_color: str | tuple[int, int, int] = "#00FF66",
    active: bool = False,
    pressed: bool = False,
    progress: Optional[float] = None,
    sparkline: Optional[Sequence[float]] = None,
    badge: str = "",
    passive_glow: Optional[tuple[int, int, int]] = None,
    ticker_offset: Optional[float] = None,
    palette_dots: Optional[Sequence[str | tuple[int, int, int]]] = None,
    selected_dot: int = -1,
) -> Image.Image:
    """Render a 90x90 touch tile for one of the 12 center keys."""
    accent = hex_to_rgb(accent_color)
    is_black = (max(accent) < 18) or (
        isinstance(accent_color, str)
        and accent_color.strip().lower() in ("#000000", "#000", "black", "off")
    )
    img = Image.new("RGB", (90, 90), (8, 10, 14))
    draw = ImageDraw.Draw(img)

    if pressed:
        bg = blend_rgb((18, 22, 30), accent, 0.35)
        border = (255, 255, 255)
    elif active:
        bg = blend_rgb((14, 18, 24), accent, 0.22)
        border = accent
    elif is_black and passive_glow is not None:
        bg = blend_rgb((10, 12, 16), passive_glow, 0.40)
        border = passive_glow
        accent = passive_glow
    elif passive_glow is not None:
        bg = blend_rgb((16, 20, 27), passive_glow, 0.22)
        border = blend_rgb(blend_rgb((36, 42, 54), accent, 0.45), passive_glow, 0.50)
    else:
        bg = (16, 20, 27)
        border = blend_rgb((36, 42, 54), accent, 0.45)

    has_glow_border = (is_black and passive_glow is not None)
    draw.rounded_rectangle(
        [3, 3, 86, 86],
        radius=10,
        fill=bg,
        outline=border,
        width=2 if (active or pressed or has_glow_border) else 1,
    )

    bar_color = (255, 255, 255) if pressed else accent
    draw.rounded_rectangle([18, 4, 71, 7], radius=2, fill=bar_color)

    if sparkline and len(sparkline) >= 2:
        pts = []
        n = len(sparkline)
        x0, x1 = 10, 79
        y0, y1 = 34, 60
        for i, val in enumerate(sparkline):
            clamped = max(0.0, min(100.0, float(val)))
            px = x0 + int((x1 - x0) * i / max(1, n - 1))
            py = y1 - int((y1 - y0) * (clamped / 100.0))
            pts.append((px, py))
        if len(pts) >= 2:
            fill_poly = [(pts[0][0], y1)] + pts + [(pts[-1][0], y1)]
            draw.polygon(fill_poly, fill=blend_rgb(bg, accent, 0.22))
            draw.line(pts, fill=accent, width=2)
    else:
        has_mid_bar = (progress is not None) or bool(palette_dots)
        icon_y = (23 if has_mid_bar else 25) if subtitle else 31
        _draw_vector_icon(draw, icon, 45, icon_y, accent, active=active)

    if badge:
        f_badge = get_font("bold", 9)
        bbox = draw.textbbox((0, 0), badge, font=f_badge)
        bw = bbox[2] - bbox[0] + 6
        badge_bg = (
            (220, 45, 65)
            if badge in ("MUTE", "REC", "LIVE", "CUT LIVE?")
            else blend_rgb((30, 35, 45), accent, 0.6)
        )
        draw.rounded_rectangle([82 - bw, 8, 82, 20], radius=3, fill=badge_bg)
        draw.text((82 - bw // 2, 14), badge, fill=(255, 255, 255), font=f_badge, anchor="mm")

    if progress is not None:
        p = max(0.0, min(1.0, float(progress)))
        bar_y = 53 if subtitle else 54
        draw.rounded_rectangle([12, bar_y, 77, bar_y + 5], radius=2, fill=(32, 38, 48))
        if p > 0.01:
            fill_w = max(4, int(65 * p))
            draw.rounded_rectangle([12, bar_y, 12 + fill_w, bar_y + 5], radius=2, fill=accent)
    elif palette_dots:
        dots = list(palette_dots[:4])
        n_dots = len(dots)
        spacing = 15
        start_x = 45 - ((n_dots - 1) * spacing) // 2
        dot_y = 56 if subtitle else 55
        for i, d_col in enumerate(dots):
            drgb = hex_to_rgb(d_col)
            dx = start_x + i * spacing
            if i == selected_dot:
                draw.ellipse([dx - 5, dot_y - 5, dx + 5, dot_y + 5], fill=drgb, outline=(255, 255, 255), width=2)
            else:
                draw.ellipse([dx - 4, dot_y - 4, dx + 4, dot_y + 4], fill=drgb, outline=(36, 42, 54), width=1)

    if subtitle:
        f_sub = get_font("bold", 13 if len(subtitle) <= 9 else 11)
        has_mid_bar = (progress is not None) or bool(palette_dots)
        sub_y = 54 if (not has_mid_bar and not sparkline) else 43 if has_mid_bar else 21
        sub_fill = (255, 255, 255) if active or sparkline else blend_rgb((220, 230, 240), accent, 0.35)
        _draw_scrolling_text(
            base_img=img,
            draw=draw,
            text=subtitle,
            cx=45,
            cy=sub_y,
            max_width=74,
            font=f_sub,
            fill=sub_fill,
            ticker_offset=ticker_offset,
            box_height=16,
        )

    f_title = get_font("bold", 11 if len(title) <= 10 else 10)
    _draw_scrolling_text(
        base_img=img,
        draw=draw,
        text=title,
        cx=45,
        cy=74,
        max_width=74,
        font=f_title,
        fill=(235, 240, 248),
        ticker_offset=ticker_offset,
        box_height=16,
    )

    return img


def render_strip_slot(
    label: str,
    value_text: str = "",
    level: Optional[float] = None,
    muted: bool = False,
    accent_color: str | tuple[int, int, int] = "#00FF66",
    passive_glow: Optional[tuple[int, int, int]] = None,
    ticker_offset: Optional[float] = None,
) -> Image.Image:
    """Render a 60x90 dial indicator slot for the left (0..2) or right (3..5) side strip."""
    accent = (255, 65, 85) if muted else hex_to_rgb(accent_color)
    img = Image.new("RGB", (60, 90), (8, 10, 14))
    draw = ImageDraw.Draw(img)

    if muted:
        bg = (22, 14, 18)
    elif passive_glow is not None:
        bg = blend_rgb((14, 18, 25), passive_glow, 0.20)
    else:
        bg = (14, 18, 25)

    border = blend_rgb((34, 40, 52), accent, 0.5)
    if passive_glow is not None and not muted:
        border = blend_rgb(border, passive_glow, 0.40)

    draw.rounded_rectangle([2, 2, 57, 87], radius=7, fill=bg, outline=border, width=1)

    f_lbl = get_font("bold", 10)
    _draw_scrolling_text(
        base_img=img,
        draw=draw,
        text=label.upper(),
        cx=30,
        cy=13,
        max_width=48,
        font=f_lbl,
        fill=(210, 220, 232),
        ticker_offset=ticker_offset,
        box_height=14,
    )

    if level is not None:
        lv = max(0.0, min(1.0, float(level)))
        bbox = [11, 26, 49, 64]
        draw.arc(bbox, start=135, end=405, fill=(34, 40, 52), width=5)
        if lv > 0.01 and not muted:
            end_angle = 135 + int(270 * lv)
            draw.arc(bbox, start=135, end=end_angle, fill=accent, width=5)
        elif muted:
            draw.arc(bbox, start=135, end=405, fill=(140, 35, 45), width=4)

        f_val = get_font("bold", 11)
        center_txt = "MUTE" if muted else (value_text or f"{int(round(lv * 100))}%")
        draw.text((30, 45), center_txt[:6], fill=(255, 110, 120) if muted else (255, 255, 255), font=f_val, anchor="mm")
    else:
        f_val = get_font("bold", 12)
        _draw_scrolling_text(
            base_img=img,
            draw=draw,
            text=value_text,
            cx=30,
            cy=46,
            max_width=48,
            font=f_val,
            fill=accent,
            ticker_offset=ticker_offset,
            box_height=16,
        )

    draw.rounded_rectangle([14, 78, 46, 81], radius=1, fill=accent)

    return img
