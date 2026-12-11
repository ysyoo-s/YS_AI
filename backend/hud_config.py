"""HUD v2 personalization: theme tokens, widget layout, avatar mode and system stats.

``validate_hud_config`` is strict (bad input raises ValueError, so the API can answer
400); ``load_hud_config`` is lenient (a broken stored profile falls back to defaults).
"""

from __future__ import annotations

import re
from typing import Any

THEME_TOKENS = ("accent", "bg", "border", "text", "opacity")
THEME_PRESETS: dict[str, dict[str, Any]] = {
    "cyber_cyan": {"accent": "#00E5FF", "bg": "#0A1220", "border": "#1F6F8B", "text": "#E6F7FF", "opacity": 0.86},
    "stark_gold": {"accent": "#FFC247", "bg": "#1A0F0A", "border": "#B3261E", "text": "#FFF3DC", "opacity": 0.88},
    "emerald": {"accent": "#2EE59D", "bg": "#07160F", "border": "#1E7A52", "text": "#E3FFF2", "opacity": 0.86},
    "obsidian": {"accent": "#B8C2CC", "bg": "#0B0B0E", "border": "#3A3F47", "text": "#F2F4F7", "opacity": 0.92},
}
DEFAULT_PRESET = "cyber_cyan"
OPACITY_RANGE = (0.4, 1.0)

WIDGET_TYPES = ("clock", "system_stats", "quick_buttons", "recent_expenses")
AVATAR_MODES = ("2d_orb", "3d_holo")

_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def default_hud_config() -> dict[str, Any]:
    return {
        "theme": {"preset": DEFAULT_PRESET, **THEME_PRESETS[DEFAULT_PRESET]},
        "widgets": [{"type": t, "enabled": True, "order": i} for i, t in enumerate(WIDGET_TYPES)],
        "avatarMode": AVATAR_MODES[0],
    }


def validate_theme(theme: Any) -> dict[str, Any]:
    """Preset (optional) plus token overrides. Colors must be #RRGGBB, opacity 0.4..1.0."""
    if theme is None:
        theme = {}
    if not isinstance(theme, dict):
        raise ValueError("theme은 객체여야 합니다.")
    preset = theme.get("preset", DEFAULT_PRESET)
    if preset not in THEME_PRESETS:
        raise ValueError(f"알 수 없는 테마 프리셋입니다: {preset}")
    result: dict[str, Any] = {"preset": preset, **THEME_PRESETS[preset]}
    for token in THEME_TOKENS[:-1]:
        if token in theme:
            value = theme[token]
            if not isinstance(value, str) or not _HEX_COLOR.fullmatch(value):
                raise ValueError(f"{token} 색상은 #RRGGBB 형식이어야 합니다.")
            result[token] = value.upper()
    if "opacity" in theme:
        value = theme["opacity"]
        low, high = OPACITY_RANGE
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"opacity는 {low}~{high} 사이 숫자여야 합니다.")
        result["opacity"] = float(value)
    return result


def validate_widgets(widgets: Any) -> list[dict[str, Any]]:
    """Known types only, no duplicates; ordered by ``order`` (else list position).

    Types the client left out are appended disabled, so every widget keeps a slot.
    """
    if widgets is None:
        return default_hud_config()["widgets"]
    if not isinstance(widgets, list):
        raise ValueError("widgets는 목록이어야 합니다.")
    seen: list[tuple[float, int, str, bool]] = []
    for index, item in enumerate(widgets):
        if not isinstance(item, dict) or item.get("type") not in WIDGET_TYPES:
            raise ValueError(f"알 수 없는 위젯입니다: {item!r}")
        if any(entry[2] == item["type"] for entry in seen):
            raise ValueError(f"위젯이 중복되었습니다: {item['type']}")
        order = item.get("order", index)
        if isinstance(order, bool) or not isinstance(order, (int, float)):
            raise ValueError("위젯 order는 숫자여야 합니다.")
        seen.append((order, index, item["type"], item.get("enabled", True) is not False))
    seen.sort()
    types = [entry[2] for entry in seen] + [t for t in WIDGET_TYPES if t not in {e[2] for e in seen}]
    enabled = {entry[2]: entry[3] for entry in seen}
    return [{"type": t, "enabled": enabled.get(t, False), "order": i} for i, t in enumerate(types)]


def validate_hud_config(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("HUD 설정은 객체여야 합니다.")
    avatar = data.get("avatarMode", AVATAR_MODES[0])
    if avatar not in AVATAR_MODES:
        raise ValueError(f"avatarMode는 {', '.join(AVATAR_MODES)} 중 하나여야 합니다.")
    return {
        "theme": validate_theme(data.get("theme")),
        "widgets": validate_widgets(data.get("widgets")),
        "avatarMode": avatar,
    }


def load_hud_config(stored: Any) -> dict[str, Any]:
    """Stored profile -> valid config; anything unreadable falls back to the defaults."""
    if stored is None:
        return default_hud_config()
    try:
        return validate_hud_config(stored)
    except ValueError:
        return default_hud_config()


def get_system_stats() -> dict[str, Any]:
    """CPU / RAM percent and battery level. Without psutil every value is None."""
    try:
        import psutil  # type: ignore
    except ImportError:
        return {"available": False, "cpuPercent": None, "ramPercent": None, "batteryPercent": None}
    battery = None
    try:
        info = psutil.sensors_battery()
        battery = round(info.percent) if info is not None else None
    except (AttributeError, NotImplementedError, OSError):
        pass
    return {
        "available": True,
        "cpuPercent": psutil.cpu_percent(interval=None),
        "ramPercent": psutil.virtual_memory().percent,
        "batteryPercent": battery,
    }
