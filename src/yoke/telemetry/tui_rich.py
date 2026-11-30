"""btop-inspired rich color and Braille renderer for ``yoke top``.

Pure and deterministic: never samples, opens sockets, or mutates view state.
Untrusted endpoint, host, and error text is always sanitized to printable ASCII
so no remote device can inject terminal escape codes, bidi overrides, or wide
cells. Only trusted static UI chrome emits single-cell Unicode glyphs.
"""

from __future__ import annotations

import locale
import math
import os
import sys
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any

from yoke import __version__
from yoke.control import drop_summary, render_inspect_text
from yoke.core.types import MAX_JSON_DEPTH, Body, UsbResourceSummary
from yoke.telemetry.collector import DebugContext
from yoke.telemetry.model import DeviceSnapshot, Snapshot
from yoke.usb_topology import format_usb_tree_lines

if TYPE_CHECKING:
    import curses

    from yoke.telemetry.tui import ViewState

# Attribute flag bits used by _STYLE_SPECS before binding to curses.
_PLAIN = 0
_BOLD = 1
_DIM = 2
_REV = 4

# Symbolic 8-color slots resolved against curses.COLOR_* at runtime.
_C_DEF = -1
_C_BLK = 0
_C_RED = 1
_C_GRN = 2
_C_YEL = 3
_C_BLU = 4
_C_MAG = 5
_C_CYN = 6
_C_WHT = 7

# Style table: name -> (fg256, bg256, flags256, fg8, bg8, flags8).
# Kept strictly under 64 pairs so 8-color and 256-color terminals both support
# every semantic style without exhausting curses.COLOR_PAIRS.
_STYLE_SPECS: dict[str, tuple[int, int, int, int, int, int]] = {
    "bright": (255, -1, _BOLD, _C_WHT, _C_DEF, _BOLD),
    "soft": (250, -1, _PLAIN, _C_WHT, _C_DEF, _PLAIN),
    "muted": (244, -1, _PLAIN, _C_WHT, _C_DEF, _DIM),
    "track": (238, -1, _PLAIN, _C_WHT, _C_DEF, _DIM),
    # Top/bottom dark chrome bars
    "bar_bg": (252, 235, _PLAIN, _C_WHT, _C_BLK, _PLAIN),
    "bar_muted": (245, 235, _PLAIN, _C_WHT, _C_BLK, _DIM),
    "bar_key": (81, 235, _BOLD, _C_CYN, _C_BLK, _BOLD),
    "bar_key_warm": (221, 235, _BOLD, _C_YEL, _C_BLK, _BOLD),
    "bar_ok": (84, 235, _BOLD, _C_GRN, _C_BLK, _BOLD),
    "bar_warn": (220, 235, _BOLD, _C_YEL, _C_BLK, _BOLD),
    "bar_err": (203, 235, _BOLD, _C_RED, _C_BLK, _BOLD),
    # Solid high-contrast status pills
    "brand_pill": (16, 44, _BOLD, _C_BLK, _C_CYN, _BOLD),
    "pill_live": (16, 78, _BOLD, _C_BLK, _C_GRN, _BOLD),
    "pill_demo": (16, 81, _BOLD, _C_BLK, _C_CYN, _BOLD),
    "pill_paused": (16, 220, _BOLD, _C_BLK, _C_YEL, _BOLD),
    "pill_err": (255, 196, _BOLD, _C_WHT, _C_RED, _BOLD),
    "pill_ok": (16, 78, _BOLD, _C_BLK, _C_GRN, _BOLD),
    "pill_busy": (16, 214, _BOLD, _C_BLK, _C_YEL, _BOLD),
    # Panel border & title identities
    "border_cpu": (44, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "title_cpu": (87, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "border_mem": (141, -1, _PLAIN, _C_MAG, _C_DEF, _PLAIN),
    "title_mem": (183, -1, _BOLD, _C_MAG, _C_DEF, _BOLD),
    "border_net": (75, -1, _PLAIN, _C_BLU, _C_DEF, _BOLD),
    "title_net": (117, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "border_fleet": (179, -1, _PLAIN, _C_YEL, _C_DEF, _PLAIN),
    "title_fleet": (221, -1, _BOLD, _C_YEL, _C_DEF, _BOLD),
    "table_hdr": (222, -1, _BOLD, _C_YEL, _C_DEF, _BOLD),
    "border_detail": (78, -1, _PLAIN, _C_GRN, _C_DEF, _PLAIN),
    "title_detail": (121, -1, _BOLD, _C_GRN, _C_DEF, _BOLD),
    "modal_border": (81, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "modal_title": (123, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "warn_border": (203, -1, _BOLD, _C_RED, _C_DEF, _BOLD),
    "warn_title": (210, -1, _BOLD, _C_RED, _C_DEF, _BOLD),
    # 6-step thermal / CPU gradient (teal -> emerald -> lime -> gold -> orange -> red)
    "grad_0": (43, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "grad_1": (78, -1, _PLAIN, _C_GRN, _C_DEF, _PLAIN),
    "grad_2": (155, -1, _PLAIN, _C_GRN, _C_DEF, _BOLD),
    "grad_3": (220, -1, _PLAIN, _C_YEL, _C_DEF, _PLAIN),
    "grad_4": (208, -1, _PLAIN, _C_YEL, _C_DEF, _BOLD),
    "grad_5": (203, -1, _BOLD, _C_RED, _C_DEF, _BOLD),
    # 4-step memory gradient (sky -> periwinkle -> lavender -> hot pink)
    "mem_0": (75, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "mem_1": (111, -1, _PLAIN, _C_BLU, _C_DEF, _BOLD),
    "mem_2": (141, -1, _PLAIN, _C_MAG, _C_DEF, _PLAIN),
    "mem_3": (205, -1, _BOLD, _C_MAG, _C_DEF, _BOLD),
    # Dual-axis network gradient (RX cyan/aqua vs TX orchid/rose)
    "net_rx_lo": (44, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "net_rx_hi": (87, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "net_tx_lo": (171, -1, _PLAIN, _C_MAG, _C_DEF, _PLAIN),
    "net_tx_hi": (213, -1, _BOLD, _C_MAG, _C_DEF, _BOLD),
    # Endpoint semantic colors
    "state_active": (84, -1, _BOLD, _C_GRN, _C_DEF, _BOLD),
    "state_pending": (220, -1, _BOLD, _C_YEL, _C_DEF, _BOLD),
    "state_idle": (110, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "state_error": (203, -1, _BOLD, _C_RED, _C_DEF, _BOLD),
    "state_stale": (243, -1, _PLAIN, _C_WHT, _C_DEF, _DIM),
    "kind_usb": (81, -1, _BOLD, _C_CYN, _C_DEF, _BOLD),
    "kind_hdmi": (177, -1, _BOLD, _C_MAG, _C_DEF, _BOLD),
    "role_prod": (117, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    "role_cons": (216, -1, _PLAIN, _C_YEL, _C_DEF, _PLAIN),
    "route_arrow": (78, -1, _BOLD, _C_GRN, _C_DEF, _BOLD),
    "route_src": (121, -1, _PLAIN, _C_GRN, _C_DEF, _PLAIN),
    "route_in": (81, -1, _PLAIN, _C_CYN, _C_DEF, _PLAIN),
    # Highlighted selection row (deep slate-blue surface preserving vivid foregrounds)
    "sel_row": (255, 24, _BOLD, _C_WHT, _C_BLU, _BOLD),
    "sel_accent": (221, 24, _BOLD, _C_YEL, _C_BLU, _BOLD),
    "sel_active": (84, 24, _BOLD, _C_GRN, _C_BLU, _BOLD),
    "sel_pending": (220, 24, _BOLD, _C_YEL, _C_BLU, _BOLD),
    "sel_idle": (153, 24, _PLAIN, _C_CYN, _C_BLU, _PLAIN),
    "sel_error": (210, 24, _BOLD, _C_RED, _C_BLU, _BOLD),
    "sel_muted": (152, 24, _PLAIN, _C_WHT, _C_BLU, _PLAIN),
    "sel_usb": (87, 24, _BOLD, _C_CYN, _C_BLU, _BOLD),
    "sel_hdmi": (219, 24, _BOLD, _C_MAG, _C_BLU, _BOLD),
}

_CPU_GRAD = ("grad_0", "grad_1", "grad_2", "grad_3", "grad_4", "grad_5")
_MEM_GRAD = ("mem_0", "mem_1", "mem_2", "mem_3")
_BRAILLE_LEFT = (0x01, 0x02, 0x04, 0x40)
_BRAILLE_RIGHT = (0x08, 0x10, 0x20, 0x80)
_ASCII_BARS = " .:-=+*#%@"

StyledSpan = tuple[str, str]
StyledRow = tuple[StyledSpan, ...]


@dataclass(frozen=True)
class Theme:
    """Resolved terminal attributes for every semantic style token."""

    rich: bool
    colors: int
    attrs: Mapping[str, int]
    fallback_selection: int

    def attr(self, style: str) -> int:
        if style == "default":
            return 0
        return self.attrs.get(style, 0)


def supports_unicode() -> bool:
    """Return true when stdout/locale supports UTF-8 and ASCII mode is not forced."""
    if os.environ.get("YOKE_ASCII", "").strip().lower() in {"1", "true", "yes"}:
        return False
    encoding = getattr(sys.stdout, "encoding", None) or locale.getpreferredencoding(
        False
    )
    return "utf" in (encoding or "").lower()


def build_theme(terminal: ModuleType) -> Theme:
    """Initialize a 256-color or 8-color btop-inspired curses palette.

    Returns a non-rich Theme when ``NO_COLOR`` is set or the terminal reports no
    color support, allowing the caller to retain the minimal ASCII fallback.
    """
    reverse = int(getattr(terminal, "A_REVERSE", 0))
    if os.environ.get("NO_COLOR"):
        return Theme(False, 0, {}, reverse)
    try:
        if not terminal.has_colors():
            return Theme(False, 0, {}, reverse)
        terminal.start_color()
        default_bg = -1
        try:
            terminal.use_default_colors()
        except terminal.error:
            default_bg = int(getattr(terminal, "COLOR_BLACK", 0))
        colors = int(getattr(terminal, "COLORS", 8))
        max_pairs = int(getattr(terminal, "COLOR_PAIRS", 64))
        bold = int(getattr(terminal, "A_BOLD", 0))
        dim = int(getattr(terminal, "A_DIM", 0))
        c8_map = {
            _C_DEF: default_bg,
            _C_BLK: int(getattr(terminal, "COLOR_BLACK", 0)),
            _C_RED: int(getattr(terminal, "COLOR_RED", 1)),
            _C_GRN: int(getattr(terminal, "COLOR_GREEN", 2)),
            _C_YEL: int(getattr(terminal, "COLOR_YELLOW", 3)),
            _C_BLU: int(getattr(terminal, "COLOR_BLUE", 4)),
            _C_MAG: int(getattr(terminal, "COLOR_MAGENTA", 5)),
            _C_CYN: int(getattr(terminal, "COLOR_CYAN", 6)),
            _C_WHT: int(getattr(terminal, "COLOR_WHITE", 7)),
        }
        high_color = colors >= 256
        attrs: dict[str, int] = {"default": 0}
        pair_cache: dict[tuple[int, int], int] = {}
        next_pair = 1
        for name, (fg256, bg256, fl256, fg8, bg8, fl8) in _STYLE_SPECS.items():
            if high_color:
                fg = default_bg if fg256 == -1 else fg256
                bg = default_bg if bg256 == -1 else bg256
                flags = fl256
            else:
                fg = c8_map[fg8]
                bg = c8_map[bg8]
                flags = fl8
            extra = 0
            if flags & _BOLD:
                extra |= bold
            if flags & _DIM:
                extra |= dim
            if flags & _REV:
                extra |= reverse
            key = (fg, bg)
            pair_id = pair_cache.get(key)
            if pair_id is None and next_pair < max_pairs:
                try:
                    terminal.init_pair(next_pair, fg, bg)
                except terminal.error:
                    pair_id = None
                else:
                    pair_id = next_pair
                    pair_cache[key] = pair_id
                    next_pair += 1
            if pair_id is not None:
                attrs[name] = int(terminal.color_pair(pair_id)) | extra
            else:
                attrs[name] = reverse if name.startswith("sel_") else extra
        return Theme(True, colors, attrs, reverse)
    except terminal.error:
        return Theme(False, 0, {}, reverse)


def _safe(value: object) -> str:
    return "".join(char if " " <= char <= "~" else "?" for char in str(value))


def _clip(value: object, width: int) -> str:
    text = _safe(value)
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "~"


def _clip_trusted(text: str, width: int) -> str:
    """Clip a trusted static-chrome string without stripping safe UI glyphs."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "~"


def _bytes_compact(value: object) -> str:
    number = _number(value)
    if number is None:
        return "?"
    for unit in ("B", "K", "M", "G", "T"):
        if abs(number) < 1024 or unit == "T":
            return f"{number:.0f}{unit}" if unit == "B" else f"{number:.1f}{unit}"
        number /= 1024
    raise AssertionError("unreachable")


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
        return result if math.isfinite(result) else None
    return None


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        return []
    return [_mapping(item) for item in value]


def _percent(value: object) -> str:
    number = _number(value)
    return "unknown" if number is None else f"{100 * number:4.1f}%"


def _bytes(value: object) -> str:
    number = _number(value)
    if number is None:
        return "unknown"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(number) < 1024 or unit == "TiB":
            return f"{number:.0f}{unit}" if unit == "B" else f"{number:.1f}{unit}"
        number /= 1024
    raise AssertionError("unreachable")


def _age(value: object) -> str:
    number = _number(value)
    if number is None:
        return "?"
    if number < 60:
        return f"{max(0.0, number):.1f}s"
    if number < 3600:
        return f"{number / 60:.0f}m"
    return f"{number / 3600:.1f}h"


def _uptime(value: object) -> str:
    number = _number(value)
    if number is None:
        return "unknown"
    minutes = max(0, int(number)) // 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _network_rate(host: Mapping[str, object], key: str) -> float | None:
    values = [_number(item.get(key)) for item in _items(host.get("network"))]
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _history(values: deque[float | None], current: object) -> list[float | None]:
    return list(values) if values else [_number(current)]


def _grad_style(ratio: float | None, palette: tuple[str, ...]) -> str:
    if ratio is None:
        return "muted"
    clamped = max(0.0, min(1.0, ratio))
    index = min(len(palette) - 1, int(clamped * len(palette)))
    return palette[index]


def _temp_style(celsius: float | None) -> str:
    if celsius is None:
        return "muted"
    if celsius >= 75.0:
        return "grad_5"
    if celsius >= 58.0:
        return "grad_3"
    return "mem_0"


def usb_utilization(usb: UsbResourceSummary) -> float:
    """Return the highest resource utilization ratio (0.0..1.0+) for a USB lane."""
    ratios = [0.0]
    if usb.devices_max > 1:
        ratios.append(usb.devices / usb.devices_max)
    if usb.ep_in_max > 0:
        ratios.append(usb.ep_in / usb.ep_in_max)
    if usb.ep_out_max > 0:
        ratios.append(usb.ep_out / usb.ep_out_max)
    if usb.ifaces_max > 0:
        ratios.append(usb.ifaces / usb.ifaces_max)
    return max(ratios)


def usb_severity(item: DeviceSnapshot) -> str:
    """Classify a device's USB saturation/error state: none, ok, warn, or err."""
    if item.kind != "usb" or item.usb is None:
        return "none"
    u = item.usb
    if u.omitted > 0 or u.err_code is not None or item.state == "error":
        return "err"
    util = usb_utilization(u)
    if util >= 1.0:
        return "err"
    if util >= 0.8:
        return "warn"
    return "ok"


def usb_sort_key(item: DeviceSnapshot) -> tuple[int, int, int, float, int, str]:
    """Order USB endpoints with errors/omissions/highest saturation first, HDMI last."""
    if item.kind != "usb":
        return (2, 0, 0, 0.0, 0, item.node_id)
    if item.usb is None:
        return (1, 0, 0, 0.0, 0, item.node_id)
    u = item.usb
    has_problem = (
        0 if (u.omitted > 0 or u.err_code is not None or item.state == "error") else 1
    )
    return (0, has_problem, -u.omitted, -usb_utilization(u), -u.devices, item.node_id)


def format_usb_cell(item: DeviceSnapshot, *, width: int, unicode_box: bool) -> str:
    """Format compact USB column value: devices/max, binding EP, and !omitted badge."""
    if item.kind != "usb":
        return "—" if unicode_box else "-"
    if item.usb is None:
        return "?"
    u = item.usb
    in_ratio = u.ep_in / u.ep_in_max if u.ep_in_max > 0 else 0.0
    out_ratio = u.ep_out / u.ep_out_max if u.ep_out_max > 0 else 0.0
    ep_str = ""
    if u.err_code == "ep_out_full" or (
        out_ratio > in_ratio and u.err_code != "ep_in_full"
    ):
        if u.ep_out_max > 0:
            ep_str = f"{u.ep_out}/{u.ep_out_max}{'↓' if unicode_box else 'OUT'}"
    elif u.ep_in_max > 0:
        ep_str = f"{u.ep_in}/{u.ep_in_max}{'↑' if unicode_box else 'IN'}"
    elif u.ep_out_max > 0:
        ep_str = f"{u.ep_out}/{u.ep_out_max}{'↓' if unicode_box else 'OUT'}"

    badge = f"!{u.omitted}" if u.omitted > 0 else ("!" if u.err_code else "")
    dev_str = f"{u.devices}/{u.devices_max}"
    full_parts = [dev_str]
    if ep_str:
        full_parts.append(ep_str)
    if badge:
        full_parts.append(badge)
    full = " ".join(full_parts)
    if len(full) <= width:
        return full
    med = f"{dev_str} {badge}".strip()
    if len(med) <= width:
        return med
    return _clip_trusted(dev_str, width)


def format_usb_detail(usb: UsbResourceSummary, *, unicode_box: bool) -> str:
    """Format full single-line USB resource summary for detail and inspect panes."""
    sep = " · " if unicode_box else " | "
    base = (
        f"{usb.devices}/{usb.devices_max} dev{sep}"
        f"{usb.ep_in}/{usb.ep_in_max} IN{sep}"
        f"{usb.ep_out}/{usb.ep_out_max} OUT{sep}"
        f"{usb.ifaces}/{usb.ifaces_max} ifaces"
    )
    if usb.omitted > 0:
        code = f": {_safe(usb.err_code)}" if usb.err_code else ""
        base += f" [{usb.omitted} omitted{code}]"
    elif usb.err_code:
        base += f" [err: {_safe(usb.err_code)}]"
    return base


def _sanitize_value(value: object, depth: int) -> Any:
    if depth >= MAX_JSON_DEPTH:
        return "?"
    if isinstance(value, str):
        return _safe(value)
    if isinstance(value, dict):
        return {
            _safe(key): _sanitize_value(item, depth + 1) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value]
    return value


def sanitize_topology(topology: Body) -> Body:
    """Return a copy of a USB topology document with all strings ASCII-sanitized."""
    cleaned = _sanitize_value(topology, 0)
    return cleaned if isinstance(cleaned, dict) else {}


def usb_dropdown_lines(
    item: DeviceSnapshot,
    topology: Body | None,
    *,
    loading: bool,
    fetch_error: str | None,
    ascii_only: bool,
) -> list[tuple[str, str]]:
    """Build indented styled lines for an expanded USB endpoint dropdown."""
    dash = " - " if ascii_only else " — "
    sev = usb_severity(item)
    if topology is not None:
        raw_lines = format_usb_tree_lines(
            sanitize_topology(topology), ascii_only=ascii_only
        )
        is_fallback = topology.get("source") == "ywp-fallback"
        styled: list[tuple[str, str]] = []
        replaced_empty = False
        for line in raw_lines:
            if is_fallback and line == "(no USB devices attached)":
                styled.append(
                    (
                        f"(admin :9755 unreachable{dash}showing YWP/1 summary)",
                        "state_pending",
                    )
                )
                replaced_empty = True
                continue
            if (
                "[OMITTED]" in line
                or "[ERROR]" in line
                or "[UNBOUND]" in line
                or line.startswith("Error [")
            ):
                style = "state_error"
            elif line.startswith("USB Budget:"):
                if "[!" in line or "[err:" in line:
                    style = "state_error"
                elif sev == "warn":
                    style = "state_pending"
                else:
                    style = "title_cpu"
            elif "[HUB]" in line:
                style = "kind_usb"
            elif (
                "[INCLUDED]" in line
                or "[CONFIGURED]" in line
                or "[PASSTHROUGH]" in line
                or "[BOUND]" in line
            ):
                style = "state_active"
            elif line.startswith("(no USB "):
                style = "state_pending"
            else:
                style = "soft"
            styled.append((line, style))
        if is_fallback and not replaced_empty:
            styled.append(
                (
                    f"(admin :9755 unreachable{dash}showing YWP/1 summary)",
                    "state_pending",
                )
            )
        return styled

    lines: list[tuple[str, str]] = []
    if item.usb is not None:
        budget_style = (
            "state_error"
            if sev == "err"
            else ("state_pending" if sev == "warn" else "title_cpu")
        )
        lines.append(
            (
                "USB Budget: "
                + format_usb_detail(item.usb, unicode_box=not ascii_only),
                budget_style,
            )
        )
    if loading:
        lines.append(("Loading USB device chain...", "muted"))
    else:
        detail_note = f": {_safe(fetch_error)}" if fetch_error else ""
        lines.append(
            (
                f"(admin :9755 unreachable{dash}showing YWP/1 summary{detail_note})",
                "state_pending",
            )
        )
    return lines


class _RichCanvas:
    """Exact-size styled cell grid; untrusted text is always ASCII-sanitized."""

    def __init__(self, width: int, height: int, *, unicode_box: bool = True) -> None:
        self.width = max(0, width)
        self.height = max(0, height)
        self.unicode_box = unicode_box
        self._chars: list[list[str]] = [[" "] * self.width for _ in range(self.height)]
        self._styles: list[list[str]] = [
            ["default"] * self.width for _ in range(self.height)
        ]

    def fill_row(self, y: int, style: str, char: str = " ") -> None:
        if not 0 <= y < self.height or self.width <= 0:
            return
        self._chars[y] = [char] * self.width
        self._styles[y] = [style] * self.width

    def fill_rect(
        self, x: int, y: int, width: int, height: int, style: str = "default"
    ) -> None:
        x0 = max(0, x)
        x1 = min(self.width, x + width)
        y0 = max(0, y)
        y1 = min(self.height, y + height)
        if x0 >= x1 or y0 >= y1:
            return
        span = x1 - x0
        spaces = [" "] * span
        styles = [style] * span
        for row in range(y0, y1):
            self._chars[row][x0:x1] = spaces
            self._styles[row][x0:x1] = styles

    def dim_backdrop(self) -> None:
        """Subtly dim the main body behind a centered modal overlay."""
        for row in range(1, max(1, self.height - 1)):
            self._styles[row] = ["track"] * self.width

    def put_raw(
        self,
        x: int,
        y: int,
        text: str,
        style: str = "default",
        width: int | None = None,
    ) -> int:
        """Write trusted static UI glyphs (1 cell per char); return cells written."""
        if not 0 <= y < self.height or x >= self.width or not text:
            return 0
        if x < 0:
            text = text[-x:]
            if width is not None:
                width += x
            x = 0
        available = self.width - x
        limit = available if width is None else min(available, max(0, width))
        if limit <= 0:
            return 0
        chunk = text[:limit]
        row_chars = self._chars[y]
        row_styles = self._styles[y]
        for offset, ch in enumerate(chunk):
            row_chars[x + offset] = ch
            row_styles[x + offset] = style
        return len(chunk)

    def put(
        self,
        x: int,
        y: int,
        value: object,
        style: str = "default",
        width: int | None = None,
    ) -> int:
        """Write sanitized untrusted text (strictly printable ASCII)."""
        if not 0 <= y < self.height or x < 0 or x >= self.width:
            return 0
        available = self.width - x
        limit = available if width is None else min(available, max(0, width))
        if limit <= 0:
            return 0
        clipped = _clip(value, limit)
        return self.put_raw(x, y, clipped, style, limit)

    def box(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        title: str,
        *,
        border_style: str,
        title_style: str,
        right_title: str = "",
        right_style: str = "",
        bottom_right: str = "",
        bottom_right_style: str = "",
    ) -> None:
        if width < 2 or height < 2:
            return
        self.fill_rect(x, y, width, height, "default")
        if self.unicode_box:
            tl, tr, bl, br, hz, vt, lt, rt = "╭", "╮", "╰", "╯", "─", "│", "┤", "├"
        else:
            tl, tr, bl, br, hz, vt, lt, rt = "+", "+", "+", "+", "-", "|", "[", "]"
        self.put_raw(x, y, tl + hz * (width - 2) + tr, border_style)
        for row in range(y + 1, y + height - 1):
            self.put_raw(x, row, vt, border_style)
            self.put_raw(x + width - 1, row, vt, border_style)
        self.put_raw(x, y + height - 1, bl + hz * (width - 2) + br, border_style)

        left_end = x + 1
        if title and width >= 8:
            max_title = width - 8
            if right_title and width >= 22:
                candidate_max = width - len(right_title) - 14
                if candidate_max >= len(title):
                    max_title = candidate_max
                else:
                    right_title = ""
            clipped_title = _clip_trusted(title, max_title)
            col = x + 2
            col += self.put_raw(col, y, lt, border_style)
            col += self.put_raw(col, y, f" {clipped_title} ", title_style)
            col += self.put_raw(col, y, rt, border_style)
            left_end = col

        if right_title and width >= 16:
            max_r = (x + width - 3) - (left_end + 3)
            if max_r >= 3:
                clipped_r = _clip_trusted(right_title, max_r)
                total = len(clipped_r) + 4
                r_col = x + width - 2 - total
                if r_col > left_end:
                    r_col += self.put_raw(r_col, y, lt, border_style)
                    r_col += self.put_raw(
                        r_col, y, f" {clipped_r} ", right_style or title_style
                    )
                    self.put_raw(r_col, y, rt, border_style)

        if bottom_right and width >= 14:
            b_text = _clip_trusted(bottom_right, width - 8)
            total = len(b_text) + 4
            b_col = x + width - 2 - total
            if b_col > x + 1:
                b_col += self.put_raw(b_col, y + height - 1, lt, border_style)
                b_col += self.put_raw(
                    b_col,
                    y + height - 1,
                    f" {b_text} ",
                    bottom_right_style or border_style,
                )
                self.put_raw(b_col, y + height - 1, rt, border_style)

    def to_rows(self) -> list[StyledRow]:
        rows: list[StyledRow] = []
        for y in range(self.height):
            chars = self._chars[y]
            styles = self._styles[y]
            if not chars:
                rows.append(())
                continue
            spans: list[StyledSpan] = []
            start = 0
            cur_style = styles[0]
            for idx in range(1, self.width):
                if styles[idx] != cur_style:
                    spans.append(("".join(chars[start:idx]), cur_style))
                    start = idx
                    cur_style = styles[idx]
            spans.append(("".join(chars[start:]), cur_style))
            rows.append(tuple(spans))
        return rows


def braille_graph(
    values: Sequence[float | None],
    width: int,
    height: int,
    *,
    ceiling: float = 1.0,
    invert: bool = False,
    unicode_box: bool = True,
) -> tuple[list[str], bool]:
    """Render a multi-row 2x4 Braille (or ASCII fallback) filled area waveform.

    Returns ``(rows, has_known_data)``. Unknown (``None``) samples never render
    as synthetic zeros.
    """
    if width <= 0 or height <= 0:
        return [], False
    if not unicode_box:
        return _ascii_graph(values, width, height, ceiling=ceiling, invert=invert)
    sub_w = width * 2
    sub_h = height * 4
    recent = list(values)[-sub_w:]
    known = [val for val in recent if val is not None]
    if not known:
        return [" " * width for _ in range(height)], False
    scale = max(ceiling, max(known), 1e-6)
    pad = sub_w - len(recent)
    masks = [[0] * width for _ in range(height)]
    for idx, sample in enumerate(recent):
        if sample is None:
            continue
        sx = pad + idx
        col = sx // 2
        side = sx % 2
        ratio = max(0.0, min(1.0, sample / scale))
        filled = max(1, round(ratio * sub_h)) if sample > 0 else 1
        bits = _BRAILLE_LEFT if side == 0 else _BRAILLE_RIGHT
        if invert:
            start_sy, end_sy = 0, filled
        else:
            start_sy, end_sy = sub_h - filled, sub_h
        for sy in range(start_sy, end_sy):
            masks[sy // 4][col] |= bits[sy % 4]
    rows = [
        "".join(chr(0x2800 | cell) if cell else " " for cell in row_masks)
        for row_masks in masks
    ]
    return rows, True


def _ascii_graph(
    values: Sequence[float | None],
    width: int,
    height: int,
    *,
    ceiling: float = 1.0,
    invert: bool = False,
) -> tuple[list[str], bool]:
    recent = list(values)[-width:]
    known = [val for val in recent if val is not None]
    if not known:
        return [" " * width for _ in range(height)], False
    scale = max(ceiling, max(known), 1e-6)
    pad = width - len(recent)
    grid = [[" "] * width for _ in range(height)]
    for idx, sample in enumerate(recent):
        if sample is None:
            continue
        col = pad + idx
        ratio = max(0.0, min(1.0, sample / scale))
        level = ratio * height
        for row in range(height):
            band = row if invert else (height - 1 - row)
            frac = max(0.0, min(1.0, level - band))
            if frac > 0 or (band == 0 and sample >= 0):
                char_idx = min(
                    len(_ASCII_BARS) - 1, max(1, round(frac * (len(_ASCII_BARS) - 1)))
                )
                grid[row][col] = _ASCII_BARS[char_idx]
    return ["".join(row) for row in grid], True


def _put_graph(
    canvas: _RichCanvas,
    x: int,
    y: int,
    width: int,
    height: int,
    values: Sequence[float | None],
    *,
    row_styles: Sequence[str],
    ceiling: float = 1.0,
    invert: bool = False,
    empty_label: str = "no data / unknown",
) -> None:
    if width <= 0 or height <= 0:
        return
    rows, has_data = braille_graph(
        values,
        width,
        height,
        ceiling=ceiling,
        invert=invert,
        unicode_box=canvas.unicode_box,
    )
    if not has_data:
        mid = y + height // 2
        label = _clip(empty_label, width)
        offset = max(0, (width - len(label)) // 2)
        canvas.put_raw(x + offset, mid, label, "muted", width - offset)
        return
    for r_idx, line in enumerate(rows):
        style_idx = (
            round(r_idx * (len(row_styles) - 1) / (height - 1)) if height > 1 else 0
        )
        canvas.put_raw(x, y + r_idx, line, row_styles[style_idx], width)


def _put_meter(
    canvas: _RichCanvas,
    x: int,
    y: int,
    width: int,
    ratio: float | None,
    *,
    palette: tuple[str, ...],
) -> None:
    if width <= 0:
        return
    if ratio is None:
        label = _clip("unknown", width)
        pad = max(0, (width - len(label)) // 2)
        track_ch = "─" if canvas.unicode_box else "-"
        canvas.put_raw(x, y, track_ch * width, "track", width)
        canvas.put_raw(x + pad, y, label, "muted", width - pad)
        return
    clamped = max(0.0, min(1.0, ratio))
    filled = min(width, max(0, round(clamped * width)))
    fill_ch = "━" if canvas.unicode_box else "#"
    empty_ch = "─" if canvas.unicode_box else "."
    denom = max(1, width - 1)
    for idx in range(width):
        if idx < filled:
            pos = idx / denom
            style = palette[min(len(palette) - 1, int(pos * len(palette)))]
            canvas.put_raw(x + idx, y, fill_ch, style, 1)
        else:
            canvas.put_raw(x + idx, y, empty_ch, "track", 1)


def _put_right(
    canvas: _RichCanvas,
    x_right: int,
    y: int,
    text: str,
    style: str,
    *,
    min_x: int = 0,
    raw: bool = False,
) -> int:
    """Right-align text ending at ``x_right`` (exclusive); return start column."""
    cleaned = text if raw else _safe(text)
    max_len = x_right - min_x
    if max_len <= 0 or not cleaned:
        return x_right
    shown = cleaned[:max_len] if raw else _clip(cleaned, max_len)
    start = x_right - len(shown)
    canvas.put_raw(start, y, shown, style, len(shown))
    return start


def _version_tag(snapshot: Snapshot) -> str:
    raw = snapshot.version or __version__
    return f"v{_safe(raw)}"


def _header_bar(canvas: _RichCanvas, snapshot: Snapshot, state: ViewState) -> None:
    canvas.fill_row(0, "bar_bg")
    w = canvas.width
    ver = _version_tag(snapshot)
    col = 0
    col += canvas.put_raw(col, 0, " YOKE ", "brand_pill")
    if w >= 56:
        col += canvas.put_raw(col, 0, f" {ver}", "bar_muted")
    if w >= 76:
        sep = "▸" if canvas.unicode_box else "/"
        col += canvas.put_raw(col, 0, f" {sep} ", "bar_key")
        col += canvas.put_raw(col, 0, "telemetry ", "bar_bg")
    else:
        col += canvas.put_raw(col, 0, " ", "bar_bg")

    if state.source_error:
        icon = "✖" if canvas.unicode_box else "!"
        mode_text = f" {icon} DISCONNECTED / CACHED " if w >= 92 else f" {icon} CACHED "
        mode_style = "pill_err"
    elif snapshot.authentication == "demo":
        if state.paused:
            icon = "❚" if canvas.unicode_box else "||"
            mode_text = f" {icon} DEMO / PAUSED "
            mode_style = "pill_paused"
        else:
            icon = "◆" if canvas.unicode_box else "*"
            mode_text = f" {icon} DEMO "
            mode_style = "pill_demo"
    elif state.paused:
        icon = "❚" if canvas.unicode_box else "||"
        mode_text = f" {icon} PAUSED "
        mode_style = "pill_paused"
    else:
        icon = "●" if canvas.unicode_box else "*"
        mode_text = f" {icon} LIVE "
        mode_style = "pill_live"
    col += canvas.put_raw(col, 0, mode_text, mode_style)
    col += canvas.put_raw(col, 0, " ", "bar_bg")

    if state.source_error and state._displayed is None:
        auth_text, auth_style = "? auth unknown", "bar_warn"
    elif snapshot.authentication == "demo":
        sym = "◇" if canvas.unicode_box else "-"
        auth_text = f"{sym} synthetic" if w >= 76 else ""
        auth_style = "bar_key"
    elif snapshot.authentication == "site-psk":
        sym = "◆" if canvas.unicode_box else "+"
        auth_text = f"{sym} site PSK" if w >= 76 else f"{sym} PSK"
        auth_style = "bar_ok"
    else:
        sym = "▲" if canvas.unicode_box else "!"
        auth_text = f"{sym} OPEN / unauth" if w >= 88 else f"{sym} OPEN"
        auth_style = "bar_err"

    if auth_text and col + len(auth_text) + 6 < w:
        col += canvas.put_raw(col, 0, auth_text + " ", auth_style)

    rw_text = "[RW]" if state.writable else "[RO]"
    rw_style = "bar_ok" if state.writable else "bar_warn"
    if col + len(rw_text) < w:
        col += canvas.put_raw(col, 0, rw_text, rw_style)

    up_str = _uptime(snapshot.uptime_seconds)
    right_col = w - 1
    right_col = _put_right(
        canvas, right_col, 0, up_str, "bar_bg", min_x=col + 2, raw=True
    )
    right_col = _put_right(
        canvas, right_col, 0, "up ", "bar_muted", min_x=col + 2, raw=True
    )
    if w >= 98:
        cadence_ms = round(snapshot.sample_interval_seconds * 1000)
        dot = "·" if canvas.unicode_box else "/"
        _put_right(
            canvas,
            right_col,
            0,
            f"{cadence_ms}ms {dot} ",
            "bar_muted",
            min_x=col + 2,
            raw=True,
        )


def _host_ribbon(canvas: _RichCanvas, snapshot: Snapshot, state: ViewState) -> None:
    host = _mapping(snapshot.host)
    cpu = _mapping(host.get("cpu"))
    association = _safe(host.get("node_id") or "unassociated")
    rule = "─" if canvas.unicode_box else "-"
    arrow = "▸" if canvas.unicode_box else "/"
    dot = "·" if canvas.unicode_box else "/"

    canvas.fill_row(1, "track", rule)
    col = 0
    col += canvas.put_raw(col, 1, rule * 2 + " ", "track")
    col += canvas.put_raw(col, 1, "COLLECTOR HOST", "title_cpu")
    col += canvas.put_raw(col, 1, f" {arrow} ", "border_cpu")
    assoc_style = "bright" if host.get("node_id") else "muted"
    col += canvas.put(col, 1, association, assoc_style, max(8, canvas.width // 3))
    if state.source_error:
        col += canvas.put_raw(col, 1, "  [CACHED]", "state_pending")
    col += canvas.put_raw(col, 1, " ", "default")

    temps = [_number(item.get("celsius")) for item in _items(host.get("temperatures"))]
    known_temps = [t for t in temps if t is not None]
    max_temp = max(known_temps) if known_temps else None
    right_col = canvas.width - 3
    if right_col > col + 14:
        deg = "°C" if canvas.unicode_box else "C"
        if max_temp is not None:
            t_str = f"{max_temp:.1f}{deg}"
            right_col = _put_right(
                canvas,
                right_col,
                1,
                f" {t_str} ",
                _temp_style(max_temp),
                min_x=col + 2,
                raw=True,
            )
            right_col = _put_right(
                canvas, right_col, 1, f"{dot}", "muted", min_x=col + 2, raw=True
            )
        cores = cpu.get("logical_count")
        if cores is not None:
            right_col = _put_right(
                canvas,
                right_col,
                1,
                f" {cores}c ",
                "soft",
                min_x=col + 2,
                raw=True,
            )
            right_col = _put_right(
                canvas, right_col, 1, f"{dot}", "muted", min_x=col + 2, raw=True
            )
        up_text = _uptime(host.get("uptime_seconds"))
        _put_right(
            canvas,
            right_col,
            1,
            f" host up {up_text} ",
            "muted",
            min_x=col + 2,
            raw=True,
        )


def _host_panels_rich(canvas: _RichCanvas, snapshot: Snapshot, state: ViewState) -> int:
    host = _mapping(snapshot.host)
    cpu = _mapping(host.get("cpu"))
    memory = _mapping(host.get("memory"))
    swap = _mapping(host.get("swap"))
    rx = _network_rate(host, "rx_bytes_per_second")
    tx = _network_rate(host, "tx_bytes_per_second")
    cpu_ratio = _number(cpu.get("busy_ratio"))
    mem_ratio = _number(memory.get("used_ratio"))
    swap_ratio = _number(swap.get("used_ratio"))
    cpu_hist = _history(state.cpu_history, cpu_ratio)
    mem_hist = _history(state.memory_history, mem_ratio)
    rx_hist = _history(state.rx_history, rx)
    tx_hist = _history(state.tx_history, tx)

    if canvas.width < 76 or canvas.height < 19:
        title = "COLLECTOR HOST / CACHED" if state.source_error else "COLLECTOR HOST"
        canvas.box(
            0,
            1,
            canvas.width,
            5,
            title,
            border_style="border_cpu",
            title_style="title_cpu",
        )
        inner = canvas.width - 4
        if inner > 0:
            c = 2
            c += canvas.put_raw(c, 2, "CPU ", "title_cpu")
            c += canvas.put_raw(
                c, 2, _percent(cpu_ratio), _grad_style(cpu_ratio, _CPU_GRAD)
            )
            c += canvas.put_raw(c, 2, "  MEM ", "title_mem")
            c += canvas.put_raw(
                c, 2, _percent(mem_ratio), _grad_style(mem_ratio, _MEM_GRAD)
            )
            c = 2
            dn = "▼" if canvas.unicode_box else "v"
            up = "▲" if canvas.unicode_box else "^"
            c += canvas.put_raw(c, 3, f"{dn} RX ", "net_rx_hi")
            c += canvas.put_raw(c, 3, f"{_bytes(rx)}/s", "soft")
            c += canvas.put_raw(c, 3, f"  {up} TX ", "net_tx_hi")
            canvas.put_raw(c, 3, f"{_bytes(tx)}/s", "soft", max(0, 2 + inner - c))
            canvas.put_raw(2, 4, "cpu ", "muted")
            _put_graph(
                canvas,
                6,
                4,
                max(1, inner - 4),
                1,
                cpu_hist,
                row_styles=("grad_1",),
                ceiling=1.0,
                empty_label="unknown",
            )
        return 6

    _host_ribbon(canvas, snapshot, state)
    panel_height = 9 if canvas.height >= 34 else (8 if canvas.height >= 28 else 6)
    first = (canvas.width - 2) // 3
    widths = (first, first, canvas.width - 2 * first - 2)
    xs = (0, first + 1, first * 2 + 2)
    y0 = 2
    footer_rows = 1 if panel_height <= 6 else 2
    graph_rows = max(1, panel_height - 3 - footer_rows)

    # --- 1. CPU panel ---
    load1 = _number(cpu.get("load1"))
    load_str = "?" if load1 is None else f"{load1:.2f}"
    temps = [_number(item.get("celsius")) for item in _items(host.get("temperatures"))]
    known_temps = [t for t in temps if t is not None]
    max_temp = max(known_temps) if known_temps else None
    deg = "°C" if canvas.unicode_box else "C"
    temp_str = f"{max_temp:.1f}{deg}" if max_temp is not None else "unknown"
    cpu_right = f"load {load_str}" if load1 is not None else ""
    canvas.box(
        xs[0],
        y0,
        widths[0],
        panel_height,
        "CPU",
        border_style="border_cpu",
        title_style="title_cpu",
        right_title=cpu_right,
        right_style="soft",
    )
    cx, cw = xs[0] + 2, widths[0] - 4
    cpu_pct = _percent(cpu_ratio)
    c = cx
    c += canvas.put_raw(c, y0 + 1, cpu_pct, _grad_style(cpu_ratio, _CPU_GRAD))
    c += canvas.put_raw(c, y0 + 1, " ", "default")
    _put_meter(canvas, c, y0 + 1, max(0, cx + cw - c), cpu_ratio, palette=_CPU_GRAD)
    _put_graph(
        canvas,
        cx,
        y0 + 2,
        cw,
        graph_rows,
        cpu_hist,
        row_styles=("grad_5", "grad_3", "grad_1", "grad_0"),
        ceiling=1.0,
    )
    known_cpu = [v for v in cpu_hist if v is not None]
    cpu_peak = _percent(max(known_cpu)) if known_cpu else "unknown"
    cpu_peak_short = f"{round(100 * max(known_cpu))}%" if known_cpu else "?"
    foot_y = y0 + 2 + graph_rows
    dot = "·" if canvas.unicode_box else "/"
    if footer_rows == 1:
        c = cx
        c += canvas.put_raw(c, foot_y, f"{cpu.get('logical_count') or '?'}c ", "soft")
        c += canvas.put_raw(c, foot_y, f"{dot} ", "muted")
        c += canvas.put_raw(c, foot_y, temp_str, _temp_style(max_temp))
        _put_right(
            canvas,
            cx + cw,
            foot_y,
            f"pk {cpu_peak_short}",
            "muted",
            min_x=c + 1,
            raw=True,
        )
    else:
        c = cx
        c += canvas.put_raw(c, foot_y, "Cores ", "muted")
        c += canvas.put_raw(c, foot_y, str(cpu.get("logical_count") or "?"), "bright")
        c += canvas.put_raw(c, foot_y, "  Load ", "muted")
        c += canvas.put_raw(c, foot_y, load_str, "soft")
        _put_right(
            canvas, cx + cw, foot_y, f"Peak {cpu_peak}", "muted", min_x=c + 1, raw=True
        )
        c = cx
        c += canvas.put_raw(c, foot_y + 1, "Temp ", "muted")
        c += canvas.put_raw(c, foot_y + 1, temp_str, _temp_style(max_temp))
        _put_right(
            canvas,
            cx + cw,
            foot_y + 1,
            f"Up {_uptime(host.get('uptime_seconds'))}",
            "muted",
            min_x=c + 1,
            raw=True,
        )

    # --- 2. MEMORY panel ---
    total_mem = _number(memory.get("total_bytes"))
    avail_mem = _number(memory.get("available_bytes"))
    used_mem = (
        max(0.0, total_mem - avail_mem)
        if total_mem is not None and avail_mem is not None
        else None
    )
    mem_right = _bytes(total_mem) if total_mem is not None else ""
    canvas.box(
        xs[1],
        y0,
        widths[1],
        panel_height,
        "MEMORY",
        border_style="border_mem",
        title_style="title_mem",
        right_title=mem_right,
        right_style="soft",
    )
    mx, mw = xs[1] + 2, widths[1] - 4
    c = mx
    c += canvas.put_raw(
        c, y0 + 1, _percent(mem_ratio), _grad_style(mem_ratio, _MEM_GRAD)
    )
    c += canvas.put_raw(c, y0 + 1, " ", "default")
    _put_meter(canvas, c, y0 + 1, max(0, mx + mw - c), mem_ratio, palette=_MEM_GRAD)
    _put_graph(
        canvas,
        mx,
        y0 + 2,
        mw,
        graph_rows,
        mem_hist,
        row_styles=("mem_3", "mem_2", "mem_1", "mem_0"),
        ceiling=1.0,
    )
    if footer_rows == 1:
        c = mx
        if mw < 26:
            c += canvas.put_raw(c, foot_y, _bytes_compact(used_mem), "bright")
            c += canvas.put_raw(c, foot_y, f"/{_bytes_compact(total_mem)}", "muted")
            swp_str = (
                f"swp {round(100 * swap_ratio)}%" if swap_ratio is not None else "swp ?"
            )
            _put_right(canvas, mx + mw, foot_y, swp_str, "muted", min_x=c + 1, raw=True)
        else:
            c += canvas.put_raw(c, foot_y, _bytes(used_mem), "bright")
            c += canvas.put_raw(c, foot_y, f"/{_bytes(total_mem)}", "muted")
            _put_right(
                canvas,
                mx + mw,
                foot_y,
                f"swp {_percent(swap_ratio).strip()}",
                "muted",
                min_x=c + 1,
                raw=True,
            )
    else:
        c = mx
        c += canvas.put_raw(c, foot_y, "Used ", "muted")
        c += canvas.put_raw(c, foot_y, _bytes(used_mem), "bright")
        _put_right(
            canvas,
            mx + mw,
            foot_y,
            f"Avail {_bytes(avail_mem)}",
            "mem_0",
            min_x=c + 1,
            raw=True,
        )
        c = mx
        c += canvas.put_raw(c, foot_y + 1, "Swap ", "muted")
        c += canvas.put_raw(
            c,
            foot_y + 1,
            _percent(swap_ratio),
            _grad_style(swap_ratio, _MEM_GRAD),
        )
        c += canvas.put_raw(c, foot_y + 1, " ", "default")
        swap_total_text = _bytes(swap.get("total_bytes"))
        bar_end = mx + mw - len(swap_total_text) - 1
        if bar_end - c >= 4:
            _put_meter(
                canvas,
                c,
                foot_y + 1,
                bar_end - c,
                swap_ratio,
                palette=_MEM_GRAD,
            )
            _put_right(
                canvas,
                mx + mw,
                foot_y + 1,
                swap_total_text,
                "muted",
                min_x=bar_end,
                raw=True,
            )

    # --- 3. NETWORK / NIC panel (btop dual-axis mirrored RX up / TX down!) ---
    interfaces = _items(host.get("network"))
    if len(interfaces) == 1:
        nic_right = _safe(interfaces[0].get("interface") or "1 NIC")
    elif interfaces:
        nic_right = f"{len(interfaces)} NICs"
    else:
        nic_right = "0 NICs"
    canvas.box(
        xs[2],
        y0,
        widths[2],
        panel_height,
        "NETWORK / NIC",
        border_style="border_net",
        title_style="title_net",
        right_title=nic_right,
        right_style="soft",
    )
    nx, nw = xs[2] + 2, widths[2] - 4
    dn = "▼" if canvas.unicode_box else "v"
    up = "▲" if canvas.unicode_box else "^"
    known_rx = [v for v in rx_hist if v is not None]
    known_tx = [v for v in tx_hist if v is not None]
    rx_peak = _bytes(max(known_rx)) + "/s" if known_rx else "unknown"
    tx_peak = _bytes(max(known_tx)) + "/s" if known_tx else "unknown"
    rx_peak_short = _bytes_compact(max(known_rx)) + "/s" if known_rx else "?"
    errors = [
        _number(item.get(key))
        for item in interfaces
        for key in ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped")
    ]
    err_total: int | None = (
        int(sum(v for v in errors if v is not None))
        if errors and all(v is not None for v in errors)
        else None
    )
    err_text = "err ?" if err_total is None else f"{err_total} err"
    err_style = (
        "muted"
        if err_total is None
        else ("state_error" if err_total > 0 else "state_active")
    )

    if panel_height <= 6:
        c = nx
        rx_lbl = f"{_bytes_compact(rx)}/s" if nw < 28 else f"{_bytes(rx)}/s"
        tx_lbl = f"{_bytes_compact(tx)}/s" if nw < 28 else f"{_bytes(tx)}/s"
        c += canvas.put_raw(c, y0 + 1, f"{dn} ", "net_rx_hi")
        c += canvas.put_raw(c, y0 + 1, rx_lbl, "bright")
        _put_right(
            canvas,
            nx + nw,
            y0 + 1,
            f"{up} {tx_lbl}",
            "net_tx_hi",
            min_x=c + 1,
            raw=True,
        )
        _put_graph(
            canvas,
            nx,
            y0 + 2,
            nw,
            1,
            rx_hist,
            row_styles=("net_rx_hi",),
            ceiling=0.0,
            empty_label="rx unknown",
        )
        _put_graph(
            canvas,
            nx,
            y0 + 3,
            nw,
            1,
            tx_hist,
            row_styles=("net_tx_hi",),
            ceiling=0.0,
            invert=True,
            empty_label="tx unknown",
        )
        c = nx
        pk_label = f"pk {dn}{rx_peak_short}" if nw < 28 else f"pk {dn}{rx_peak}"
        c += canvas.put_raw(c, y0 + 4, pk_label, "muted", max(0, nw - 7))
        _put_right(canvas, nx + nw, y0 + 4, err_text, err_style, min_x=c + 1, raw=True)
    elif panel_height == 8:
        c = nx
        c += canvas.put_raw(c, y0 + 1, f"{dn} RX ", "net_rx_hi")
        c += canvas.put_raw(c, y0 + 1, f"{_bytes(rx)}/s", "bright")
        _put_right(canvas, nx + nw, y0 + 1, f"pk {rx_peak}", "muted", min_x=c + 1)
        _put_graph(
            canvas,
            nx,
            y0 + 2,
            nw,
            2,
            rx_hist,
            row_styles=("net_rx_hi", "net_rx_lo"),
            ceiling=0.0,
            empty_label="rx unknown",
        )
        _put_graph(
            canvas,
            nx,
            y0 + 4,
            nw,
            2,
            tx_hist,
            row_styles=("net_tx_lo", "net_tx_hi"),
            ceiling=0.0,
            invert=True,
            empty_label="tx unknown",
        )
        c = nx
        c += canvas.put_raw(c, y0 + 6, f"{up} TX ", "net_tx_hi")
        c += canvas.put_raw(c, y0 + 6, f"{_bytes(tx)}/s", "bright")
        _put_right(canvas, nx + nw, y0 + 6, err_text, err_style, min_x=c + 1)
    else:
        c = nx
        c += canvas.put_raw(c, y0 + 1, f"{dn} RX ", "net_rx_hi")
        c += canvas.put_raw(c, y0 + 1, f"{_bytes(rx)}/s", "bright")
        _put_right(canvas, nx + nw, y0 + 1, f"peak {rx_peak}", "muted", min_x=c + 1)
        _put_graph(
            canvas,
            nx,
            y0 + 2,
            nw,
            2,
            rx_hist,
            row_styles=("net_rx_hi", "net_rx_lo"),
            ceiling=0.0,
            empty_label="rx unknown",
        )
        _put_graph(
            canvas,
            nx,
            y0 + 4,
            nw,
            2,
            tx_hist,
            row_styles=("net_tx_lo", "net_tx_hi"),
            ceiling=0.0,
            invert=True,
            empty_label="tx unknown",
        )
        c = nx
        c += canvas.put_raw(c, y0 + 6, f"{up} TX ", "net_tx_hi")
        c += canvas.put_raw(c, y0 + 6, f"{_bytes(tx)}/s", "bright")
        _put_right(canvas, nx + nw, y0 + 6, f"peak {tx_peak}", "muted", min_x=c + 1)
        c = nx
        c += canvas.put_raw(c, y0 + 7, f"{len(interfaces)} observed ifc", "muted")
        _put_right(
            canvas,
            nx + nw,
            y0 + 7,
            f"err/drop: {'?' if err_total is None else err_total}",
            err_style,
            min_x=c + 1,
        )

    return y0 + panel_height


def _state_badge(
    item: DeviceSnapshot,
    *,
    cached: bool,
    selected: bool,
    unicode_box: bool,
) -> tuple[str, str, str]:
    """Return ``(icon, word, style)`` for an endpoint's live/cached state."""
    status = item.state if cached else ("stale" if not item.live else item.state)
    if unicode_box:
        icons = {
            "active": "●",
            "pending": "◐",
            "idle": "○",
            "error": "✖",
            "stale": "◌",
        }
    else:
        icons = {"active": "*", "pending": "~", "idle": "o", "error": "!", "stale": "-"}
    icon = icons.get(status, "?")
    if selected:
        styles = {
            "active": "sel_active",
            "pending": "sel_pending",
            "idle": "sel_idle",
            "error": "sel_error",
            "stale": "sel_muted",
        }
    else:
        styles = {
            "active": "state_active",
            "pending": "state_pending",
            "idle": "state_idle",
            "error": "state_error",
            "stale": "state_stale",
        }
    style = (
        "sel_pending"
        if cached and selected
        else ("state_pending" if cached else styles.get(status, "muted"))
    )
    return icon, status, style


def _consumers_by_producer(snapshot: Snapshot) -> dict[str, list[str]]:
    attached: dict[str, list[str]] = {}
    for dev in snapshot.devices:
        if dev.role == "consumer" and dev.pairing_producer:
            attached.setdefault(dev.pairing_producer, []).append(dev.node_id)
    for peers in attached.values():
        peers.sort()
    return attached


def _fleet_rich(
    canvas: _RichCanvas,
    snapshot: Snapshot,
    state: ViewState,
    y: int,
    height: int,
    *,
    expanded_usb: Collection[str],
    usb_topologies: Mapping[str, Body],
) -> None:
    if height < 3:
        return
    devices = state.ordered_devices(snapshot)
    live = sum(item.live for item in devices)
    err_count = sum(1 for item in devices if item.live and item.state == "error")
    usb_err_count = sum(
        1
        for item in devices
        if item.live
        and item.usb is not None
        and (item.usb.omitted > 0 or item.usb.err_code is not None)
    )
    dot = "·" if canvas.unicode_box else "/"
    freshness = "cached" if state.source_error else f"{live} live"
    title = f"ENDPOINTS {dot} {len(devices)} observed {dot} {freshness}"
    if err_count and not state.source_error:
        title += f" {dot} {err_count} err"
    if usb_err_count and not state.source_error:
        title += f" {dot} {usb_err_count} usb err"
    right_title = f"sort: {state.sort_key}" if canvas.width >= 70 else ""

    selected = state.selected_device(snapshot)
    capacity = max(0, height - 3)

    # Flatten endpoint rows and inline expanded USB chain lines into viewport entries.
    entries: list[tuple[str, DeviceSnapshot, tuple[str, str]]] = []
    sel_start = 0
    sel_end = 0
    for item in devices:
        is_sel = item == selected
        if is_sel:
            sel_start = len(entries)
            sel_end = sel_start
        entries.append(("device", item, ("", "default")))
        if item.kind == "usb" and item.node_id in expanded_usb:
            sub_lines = usb_dropdown_lines(
                item,
                usb_topologies.get(item.node_id),
                loading=item.node_id in state.usb_loading,
                fetch_error=state.usb_fetch_errors.get(item.node_id),
                ascii_only=not canvas.unicode_box,
            )
            for line_text, line_style in sub_lines:
                entries.append(("usb_line", item, (line_text, line_style)))
            if is_sel:
                sel_end = len(entries) - 1

    if capacity <= 0 or not entries:
        start = 0
    else:
        desired_bottom = min(sel_end, sel_start + capacity - 1)
        start = max(0, desired_bottom - capacity + 1)
        start = min(start, sel_start)
        start = min(start, max(0, len(entries) - capacity))

    scroll_note = ""
    if len(entries) > capacity and capacity > 0 and canvas.width >= 56:
        scroll_note = (
            f"{start + 1}-{min(start + capacity, len(entries))}/{len(entries)}"
        )

    canvas.box(
        0,
        y,
        canvas.width,
        height,
        title,
        border_style="border_fleet",
        title_style="title_fleet",
        right_title=right_title,
        right_style="title_fleet",
        bottom_right=scroll_note,
        bottom_right_style="muted",
    )

    inside = canvas.width - 4
    if inside <= 0:
        return
    show_prefix = canvas.width >= 60
    prefix_w = 4 if show_prefix else 2
    show_name = canvas.width >= 118
    show_role = canvas.width >= 76
    if canvas.width >= 118:
        usb_w = 13
    elif canvas.width >= 88:
        usb_w = 12
    elif canvas.width >= 76:
        usb_w = 9
    elif canvas.width >= 60:
        usb_w = 7
    else:
        usb_w = 0
    state_w = 10 if canvas.width >= 60 else 8
    age_w = 5 if canvas.width >= 60 else 4
    rem_w = inside - prefix_w
    fixed_w = (
        5
        + (5 if show_role else 0)
        + (state_w + 1)
        + (usb_w + 1 if usb_w else 0)
        + (age_w + 2)
    )
    if show_name:
        node_w = max(14, min(24, (rem_w - fixed_w) // 3))
        name_w = max(14, min(26, (rem_w - fixed_w) // 3))
    elif show_role:
        node_w = max(12, min(26, (rem_w - fixed_w) // 2))
        name_w = 0
    elif usb_w:
        node_w = max(8, min(18, (rem_w - fixed_w) // 2))
        name_w = 0
    else:
        node_w = max(6, min(14, rem_w - fixed_w - 4))
        name_w = 0

    # Column header row
    hx = 2
    col = hx + prefix_w
    col += canvas.put_raw(col, y + 1, f"{'NODE':<{node_w}} ", "table_hdr")
    if show_name:
        col += canvas.put_raw(col, y + 1, f"{'NAME':<{name_w}} ", "table_hdr")
    col += canvas.put_raw(col, y + 1, "KIND ", "table_hdr")
    if show_role:
        col += canvas.put_raw(col, y + 1, "ROLE ", "table_hdr")
    col += canvas.put_raw(col, y + 1, f"{'STATE':<{state_w}} ", "table_hdr")
    if usb_w:
        col += canvas.put_raw(col, y + 1, f"{'USB':<{usb_w}} ", "table_hdr")
    col += canvas.put_raw(col, y + 1, f"{'AGE':>{age_w}}  ", "table_hdr")
    canvas.put_raw(col, y + 1, "PAIRING", "table_hdr", max(0, hx + inside - col))

    if height < 4:
        return
    if not devices:
        canvas.put_raw(
            hx + 2, y + 2, "Waiting for endpoint announcements...", "muted", inside - 2
        )
        return

    attached = _consumers_by_producer(snapshot)
    arrow_out = "──▶ " if canvas.unicode_box else "-> "
    arrow_in = "◀── " if canvas.unicode_box else "<- "
    sel_mark = "▸" if canvas.unicode_box else ">"
    sel_bar = "▌" if canvas.unicode_box else ">"

    for idx, (entry_kind, item, payload) in enumerate(
        entries[start : start + capacity]
    ):
        row_y = y + 2 + idx
        if entry_kind == "usb_line":
            line_text, line_style = payload
            indent = "    " if show_prefix else "  "
            avail = max(0, inside - len(indent))
            canvas.put_raw(
                hx + len(indent),
                row_y,
                _clip_trusted(line_text, avail),
                line_style,
                avail,
            )
            continue

        is_sel = item == selected
        if is_sel:
            canvas.fill_rect(1, row_y, canvas.width - 2, 1, "sel_row")
        base = "sel_row" if is_sel else ("bright" if item.live else "state_stale")
        sub = "sel_muted" if is_sel else "muted"
        sev = usb_severity(item)

        col = hx
        if show_prefix:
            col += canvas.put_raw(
                col,
                row_y,
                f"{sel_bar} " if is_sel else "  ",
                "sel_accent" if is_sel else "default",
            )
            if item.kind == "usb":
                is_open = item.node_id in expanded_usb
                chev = (
                    ("▾" if is_open else "▸")
                    if canvas.unicode_box
                    else ("v" if is_open else ">")
                )
                chev_style = (
                    "sel_accent"
                    if is_sel
                    else ("state_error" if sev == "err" else "kind_usb")
                )
                col += canvas.put_raw(col, row_y, f"{chev} ", chev_style)
            else:
                col += canvas.put_raw(col, row_y, "  ", base)
        else:
            col += canvas.put_raw(
                col,
                row_y,
                f"{sel_mark} " if is_sel else "  ",
                "sel_accent" if is_sel else "default",
            )
        node_text = _clip(item.node_id, node_w).ljust(node_w)
        col += canvas.put_raw(col, row_y, node_text, base)
        col += canvas.put_raw(col, row_y, " ", base)

        if show_name:
            name_text = _clip(item.name, name_w).ljust(name_w)
            col += canvas.put_raw(
                col,
                row_y,
                name_text,
                "sel_muted" if is_sel else ("soft" if item.live else "state_stale"),
            )
            col += canvas.put_raw(col, row_y, " ", base)

        kind_label = item.kind.upper()[:4].ljust(4)
        if item.kind == "usb":
            kind_style = "sel_usb" if is_sel else "kind_usb"
        else:
            kind_style = "sel_hdmi" if is_sel else "kind_hdmi"
        col += canvas.put_raw(col, row_y, kind_label, kind_style)
        col += canvas.put_raw(col, row_y, " ", base)

        if show_role:
            role_label = "PROD" if item.role == "producer" else "CONS"
            role_style = (
                "sel_muted"
                if is_sel
                else ("role_prod" if item.role == "producer" else "role_cons")
            )
            col += canvas.put_raw(col, row_y, role_label, role_style)
            col += canvas.put_raw(col, row_y, " ", base)

        icon, status_word, st_style = _state_badge(
            item,
            cached=bool(state.source_error),
            selected=is_sel,
            unicode_box=canvas.unicode_box,
        )
        st_text = f"{icon} {status_word}"[:state_w].ljust(state_w)
        col += canvas.put_raw(col, row_y, st_text, st_style)
        col += canvas.put_raw(col, row_y, " ", base)

        if usb_w:
            usb_text = format_usb_cell(
                item, width=usb_w, unicode_box=canvas.unicode_box
            ).ljust(usb_w)
            if is_sel:
                usb_style = {
                    "err": "sel_error",
                    "warn": "sel_pending",
                    "ok": "sel_active",
                }.get(sev, "sel_muted")
            else:
                usb_style = {
                    "err": "state_error",
                    "warn": "state_pending",
                    "ok": "state_active",
                }.get(sev, "muted")
            col += canvas.put_raw(col, row_y, usb_text, usb_style)
            col += canvas.put_raw(col, row_y, " ", base)

        age_text = _age(item.last_seen_age_seconds).rjust(age_w)
        if is_sel:
            age_style = "sel_muted"
        elif item.last_seen_age_seconds > 6.5:
            age_style = "state_error"
        elif item.last_seen_age_seconds > 3.0:
            age_style = "state_pending"
        else:
            age_style = "soft"
        col += canvas.put_raw(col, row_y, age_text, age_style)
        col += canvas.put_raw(col, row_y, "  ", base)

        pair_avail = max(0, hx + inside - col)
        if pair_avail <= 0:
            continue
        if item.role == "consumer":
            if item.pairing_producer:
                col += canvas.put_raw(
                    col,
                    row_y,
                    arrow_out,
                    "sel_active" if is_sel else "route_arrow",
                    pair_avail,
                )
                rem = max(0, hx + inside - col)
                canvas.put(
                    col,
                    row_y,
                    item.pairing_producer,
                    "sel_row" if is_sel else "route_src",
                    rem,
                )
            else:
                canvas.put_raw(col, row_y, "unpaired", sub, pair_avail)
        else:
            peers = attached.get(item.node_id, [])
            if peers:
                col += canvas.put_raw(
                    col,
                    row_y,
                    arrow_in,
                    "sel_usb" if is_sel else "route_in",
                    pair_avail,
                )
                rem = max(0, hx + inside - col)
                peer_label = peers[0] if len(peers) == 1 else f"{len(peers)} paired"
                canvas.put(
                    col,
                    row_y,
                    peer_label,
                    "sel_row" if is_sel else "soft",
                    rem,
                )
            else:
                canvas.put_raw(col, row_y, "source", sub, pair_avail)


def _detail_rich(
    canvas: _RichCanvas, snapshot: Snapshot, state: ViewState, y: int, height: int
) -> None:
    if height <= 0:
        return
    selected = state.selected_device(snapshot)
    arrow = "──▶" if canvas.unicode_box else "->"
    if height < 4:
        if selected is None:
            canvas.put_raw(0, y, "Selected: none", "muted")
        else:
            c = 0
            c += canvas.put_raw(c, y, "Pair: ", "title_detail")
            c += canvas.put(c, y, selected.node_id, "bright")
            c += canvas.put_raw(c, y, f" {arrow} ", "route_arrow")
            canvas.put(c, y, selected.pairing_producer or "none", "route_src")
        return

    dot = "·" if canvas.unicode_box else "/"
    right_badge = ""
    right_style = "muted"
    if selected is not None:
        icon, word, st_style = _state_badge(
            selected,
            cached=bool(state.source_error),
            selected=False,
            unicode_box=canvas.unicode_box,
        )
        fresh = (
            "cached" if state.source_error else ("live" if selected.live else "stale")
        )
        right_badge = f"{icon} {word} {dot} {fresh}"
        right_style = st_style

    title = (
        f"SELECTED ENDPOINT {dot} {_safe(selected.node_id)}"
        if selected is not None and canvas.width >= 68
        else "SELECTED ENDPOINT"
    )
    canvas.box(
        0,
        y,
        canvas.width,
        height,
        title,
        border_style="border_detail",
        title_style="title_detail",
        right_title=right_badge,
        right_style=right_style,
    )
    width = canvas.width - 4
    if width <= 0:
        return
    if selected is None:
        canvas.put_raw(2, y + 1, "No endpoint selected", "muted", width)
        if state.source_error and height >= 4:
            canvas.put(
                2, y + 2, f"Source error: {state.source_error}", "state_error", width
            )
        return

    item = selected
    # Line 1: identity + age
    c = 2
    c += canvas.put(c, y + 1, item.node_id, "bright", width)
    if c + 5 < 2 + width:
        c += canvas.put_raw(c, y + 1, f"  {dot}  ", "muted")
        c += canvas.put(c, y + 1, item.name, "soft", max(0, 2 + width - c - 12))
    _put_right(
        canvas,
        2 + width,
        y + 1,
        f"age {_age(item.last_seen_age_seconds)}",
        "muted",
        min_x=c + 2,
    )

    # Line 2: kind, role, pairing route (+ compact USB tag if height < 7)
    c = 2
    c += canvas.put_raw(c, y + 2, "Kind ", "muted")
    kind_style = "kind_usb" if item.kind == "usb" else "kind_hdmi"
    c += canvas.put_raw(c, y + 2, item.kind.upper(), kind_style)
    c += canvas.put_raw(c, y + 2, "   Role ", "muted")
    role_style = "role_prod" if item.role == "producer" else "role_cons"
    c += canvas.put_raw(c, y + 2, item.role, role_style)
    c += canvas.put_raw(c, y + 2, "   Route ", "muted")
    rem = max(0, 2 + width - c)
    if item.role == "consumer":
        if item.pairing_producer:
            c += canvas.put_raw(c, y + 2, f"{arrow} ", "route_arrow", rem)
            c += canvas.put(
                c, y + 2, item.pairing_producer, "route_src", max(0, 2 + width - c)
            )
        else:
            c += canvas.put_raw(c, y + 2, "unpaired", "muted", rem)
    else:
        attached = _consumers_by_producer(snapshot).get(item.node_id, [])
        if attached:
            in_arr = "◀── " if canvas.unicode_box else "<- "
            c += canvas.put_raw(c, y + 2, in_arr, "route_in", rem)
            c += canvas.put(
                c, y + 2, ", ".join(attached), "soft", max(0, 2 + width - c)
            )
        else:
            c += canvas.put_raw(c, y + 2, "source (no paired consumers)", "muted", rem)
    if item.usb is not None and height < 7:
        sev = usb_severity(item)
        u_style = (
            "state_error"
            if sev == "err"
            else ("state_pending" if sev == "warn" else "state_active")
        )
        u_tag = "USB " + format_usb_cell(item, width=16, unicode_box=canvas.unicode_box)
        if item.usb.err_code:
            u_tag += f" [{_safe(item.usb.err_code)}]"
        _put_right(canvas, 2 + width, y + 2, u_tag, u_style, min_x=c + 2, raw=True)

    # Line 3: YWP CONTROL counters (distinct from NIC/media!)
    if height >= 5:
        event_count = sum(item.events.values())
        drops = drop_summary(snapshot.observer)
        c = 2
        c += canvas.put_raw(c, y + 3, "CONTROL ", "title_net")
        c += canvas.put_raw(c, y + 3, f"{item.control_frames}", "bright")
        c += canvas.put_raw(c, y + 3, " frames ", "muted")
        c += canvas.put_raw(c, y + 3, f"{dot} ", "track")
        c += canvas.put_raw(c, y + 3, _bytes(item.control_bytes), "net_rx_lo")
        c += canvas.put_raw(c, y + 3, f" {dot} ", "track")
        c += canvas.put_raw(
            c, y + 3, f"{event_count} events (observed)", "soft", max(0, 2 + width - c)
        )
        if drops and c + 12 < 2 + width:
            c += canvas.put_raw(c, y + 3, f" {dot} ", "track")
            canvas.put(
                c, y + 3, f"drops: {drops}", "state_error", max(0, 2 + width - c)
            )
        elif item.events:
            ev_tag = (
                "  ["
                + " ".join(f"{_safe(k)}={v}" for k, v in sorted(item.events.items()))
                + "]"
            )
            if c + len(ev_tag) <= 2 + width:
                canvas.put_raw(c, y + 3, ev_tag, "muted")

    # Line 4: Backend detail or source error
    if height >= 6:
        if state.source_error:
            c = 2
            err_mark = "✖ " if canvas.unicode_box else "! "
            c += canvas.put_raw(c, y + 4, f"{err_mark}Source error: ", "state_error")
            canvas.put(
                c, y + 4, state.source_error, "state_error", max(0, 2 + width - c)
            )
        else:
            c = 2
            c += canvas.put_raw(c, y + 4, "Backend ", "title_detail")
            detail_style = (
                "state_error"
                if item.state == "error"
                or (
                    item.usb is not None
                    and (item.usb.omitted > 0 or item.usb.err_code is not None)
                )
                else ("soft" if item.driver_detail else "muted")
            )
            canvas.put(
                c,
                y + 4,
                item.driver_detail or "no detail announced",
                detail_style,
                max(0, 2 + width - c),
            )

    if height >= 7:
        if item.usb is not None:
            sev = usb_severity(item)
            u_val_style = (
                "state_error"
                if sev == "err"
                else ("state_pending" if sev == "warn" else "state_active")
            )
            c = 2
            c += canvas.put_raw(c, y + 5, "USB: ", "kind_usb")
            usb_summary = format_usb_detail(item.usb, unicode_box=canvas.unicode_box)
            canvas.put_raw(
                c,
                y + 5,
                _clip_trusted(usb_summary, max(0, 2 + width - c)),
                u_val_style,
                max(0, 2 + width - c),
            )
        else:
            canvas.put_raw(
                2, y + 5, "Backend state is not proof of media flow.", "muted", width
            )
    if height >= 8:
        if item.usb is not None:
            canvas.put_raw(
                2,
                y + 6,
                "Backend state is not proof of media flow. (c/Tab toggles USB chain)",
                "muted",
                width,
            )
        else:
            canvas.put_raw(
                2,
                y + 6,
                "Observed counters reset on collector restart or endpoint eviction.",
                "muted",
                width,
            )


def _put_key_hint(
    canvas: _RichCanvas,
    col: int,
    y: int,
    key: str,
    label: str,
    *,
    key_style: str = "bar_key",
    max_x: int,
    gap: str = " ",
) -> int:
    token = f"[{key}]"
    needed = len(token) + len(label) + len(gap) + 1
    if col + needed > max_x:
        return col
    col += canvas.put_raw(col, y, token, key_style)
    col += canvas.put_raw(col, y, f"{label}{gap} ", "bar_muted")
    return col


def _footer_bar(canvas: _RichCanvas, state: ViewState) -> None:
    y = canvas.height - 1
    w = canvas.width
    canvas.fill_row(y, "bar_bg")
    col = 0
    if state.source_error:
        icon = "✖" if canvas.unicode_box else "!"
        col += canvas.put_raw(col, y, f" {icon} SOURCE ERROR ", "pill_err")
        col += canvas.put_raw(col, y, " ", "bar_bg")
        col += canvas.put(col, y, state.source_error, "bar_err", max(0, w - col - 12))
        _put_right(canvas, w - 1, y, "[q] quit", "bar_key", min_x=col + 1, raw=True)
        return
    if state.action_in_flight:
        icon = "◐" if canvas.unicode_box else "*"
        col += canvas.put_raw(col, y, f" {icon} BUSY ", "pill_busy")
        col += canvas.put_raw(col, y, " ", "bar_bg")
        col += canvas.put(
            col, y, f"{state.action_in_flight}...", "bar_bg", max(0, w - col - 24)
        )
        _put_right(canvas, w - 1, y, "CONTROL != NIC/media", "bar_muted", min_x=col + 2)
        return
    if state.action_status:
        if state.action_ok:
            icon = "✓" if canvas.unicode_box else "+"
            col += canvas.put_raw(col, y, f" {icon} OK ", "pill_ok")
            st = "bar_ok"
        else:
            icon = "▲" if canvas.unicode_box else "!"
            col += canvas.put_raw(col, y, f" {icon} NOTICE ", "pill_paused")
            st = "bar_warn"
        col += canvas.put_raw(col, y, " ", "bar_bg")
        col += canvas.put(col, y, state.action_status, st, max(0, w - col - 22))
        _put_right(
            canvas,
            w - 1,
            y,
            "[?] help  [q] quit",
            "bar_key",
            min_x=col + 1,
            raw=True,
        )
        return
    if state.paused:
        icon = "❚" if canvas.unicode_box else "||"
        col += canvas.put_raw(col, y, f" {icon} PAUSED ", "pill_paused")
        col += canvas.put_raw(col, y, " collection continues  ", "bar_bg")
        col = _put_key_hint(canvas, col, y, "space", " resume", max_x=w - 1)
        col = _put_key_hint(canvas, col, y, "?", " help", max_x=w - 1)
        _put_key_hint(canvas, col, y, "q", " quit", max_x=w - 1)
        return

    col = 1
    nav_sym = "↑↓" if canvas.unicode_box else "jk"
    if w >= 122:
        max_x = w - 23
        col = _put_key_hint(canvas, col, y, nav_sym, " sel", max_x=max_x)
        if state.writable:
            col = _put_key_hint(
                canvas, col, y, "p", " pair", key_style="bar_key_warm", max_x=max_x
            )
            col = _put_key_hint(
                canvas, col, y, "u", " unpair", key_style="bar_key_warm", max_x=max_x
            )
            col = _put_key_hint(
                canvas, col, y, "r", " reapply", key_style="bar_key_warm", max_x=max_x
            )
        col = _put_key_hint(canvas, col, y, "c/Tab", " usb chain", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "i", " inspect", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "l", " log", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "s", " sort", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "spc", " pause", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "?", " help", max_x=max_x)
        col = _put_key_hint(canvas, col, y, "q", " quit", max_x=max_x)
        _put_right(canvas, w - 1, y, "CONTROL != NIC/media", "bar_muted", min_x=col + 1)
    elif w >= 76:
        compact = w < 94
        max_x = w - 22 if w >= 106 else w - 1
        hints: list[tuple[str, str, str]] = [(nav_sym, "sel", "bar_key")]
        if state.writable:
            hints.extend(
                [
                    ("p", "pair", "bar_key_warm"),
                    ("u", "unp" if compact else "unpair", "bar_key_warm"),
                    ("r", "reap" if compact else "reapply", "bar_key_warm"),
                ]
            )
        hints.extend(
            [
                ("c/Tab", "usb", "bar_key"),
                ("i", "insp", "bar_key"),
                ("l", "log", "bar_key"),
                ("s", "sort", "bar_key"),
                ("spc", "pau" if compact else "pause", "bar_key"),
                ("?", "help", "bar_key"),
                ("q", "quit", "bar_key"),
            ]
        )
        for key_txt, lbl_txt, k_style in hints:
            col = _put_key_hint(
                canvas, col, y, key_txt, lbl_txt, key_style=k_style, max_x=max_x, gap=""
            )
        if w >= 106:
            _put_right(
                canvas, w - 1, y, "CONTROL != NIC/media", "bar_muted", min_x=col + 1
            )
    else:
        canvas.put_raw(
            1, y, "q quit jk sel c/Tab usb i insp l log s sort ?", "bar_key", w - 2
        )


def _help_rich(canvas: _RichCanvas, state: ViewState) -> None:
    keys = (
        ("q / Esc", "quit (Esc closes active modal)", "bright"),
        ("arrows / j k", "select endpoint (g/G top/bottom)", "bright"),
        ("c / Tab / ->", "toggle USB device chain dropdown (<- collapses)", "kind_usb"),
        ("s", "cycle sort: name / type / state / usb / age", "bright"),
        ("space", "pause display; collection keeps running", "bright"),
        ("i / Enter", "inspect selected endpoint (CLI: inspect)", "kind_usb"),
        ("l", "control-plane frame log (CLI: snoop)", "kind_usb"),
        ("p", "pair or switch route (CLI: pair)", "title_fleet"),
        ("u", "unpair consumer/producer (CLI: unpair)", "title_fleet"),
        ("r", "re-apply pairing intent (CLI: reapply)", "title_fleet"),
        ("?", "close help", "muted"),
    )
    access = (
        "Mode: READ/WRITE (sends signed YWP/1 intents)"
        if state.writable
        else f"Mode: READ-ONLY ({state.readonly_reason or 'writes disabled'})"
    )
    notes = (
        f"Version: Yoke v{_safe(__version__)}",
        "Host graphs describe the COLLECTOR HOST.",
        "NIC bytes differ from YWP CONTROL bytes.",
        "Active backend state does not prove media.",
    )
    total_lines = len(keys) + 2 + len(notes)
    width = min(canvas.width, 68)
    height = min(canvas.height, total_lines + 2)
    x, y = (canvas.width - width) // 2, (canvas.height - height) // 2
    dot = "·" if canvas.unicode_box else "/"
    canvas.box(
        x,
        y,
        width,
        height,
        "KEYS / OBSERVATION SCOPE",
        border_style="modal_border",
        title_style="modal_title",
        right_title=f"v{_safe(__version__)} {dot} Esc/? close",
        right_style="muted",
    )
    inner = width - 4
    row = y + 1
    limit_y = y + height - 1
    for key_text, desc, key_style in keys:
        if row >= limit_y:
            return
        canvas.put_raw(x + 2, row, f"{key_text:<14}", key_style, inner)
        canvas.put_raw(x + 16, row, desc, "soft", max(0, inner - 14))
        row += 1
    if row < limit_y:
        row += 1
    if row < limit_y:
        canvas.put(
            x + 2,
            row,
            access,
            "state_active" if state.writable else "state_pending",
            inner,
        )
        row += 1
    for note in notes:
        if row >= limit_y:
            return
        canvas.put_raw(x + 2, row, note, "muted", inner)
        row += 1


def _inspect_rich(
    canvas: _RichCanvas,
    snapshot: Snapshot,
    state: ViewState,
    debug: DebugContext | None,
) -> None:
    selected = state.selected_device(snapshot)
    lines: list[str] = []
    if selected is None:
        lines.append("No endpoint selected.")
    else:
        record = debug.nodes.get(selected.node_id) if debug is not None else None
        if record is not None:
            lines.extend(render_inspect_text(record).splitlines())
        else:
            status_label = "live" if selected.live else "stale"
            lines.extend(
                [
                    f"ID:      {selected.node_id}",
                    f"Name:    {selected.name}",
                    f"Role:    {selected.role} ({selected.kind})",
                    f"State:   {selected.state} ({status_label}, "
                    f"age {selected.last_seen_age_seconds:.1f}s)",
                    f"Pairing: {selected.pairing_producer or 'unpaired'}",
                    f"Backend: {selected.driver_detail or '(none announced)'}",
                ]
            )
            if selected.usb is not None:
                lines.append(
                    f"USB:     {format_usb_detail(selected.usb, unicode_box=False)}"
                )
            drops = drop_summary(snapshot.observer)
            if drops:
                lines.append(f"Drops:   {drops}")
        if selected.events:
            summary = ", ".join(
                f"{name}={count}" for name, count in sorted(selected.events.items())
            )
            lines.append(f"Events:  {summary}")
        else:
            lines.append("Events:  none observed")
        lines.append("")
        lines.append("Esc/i close   arrows/jk switch endpoint   q quit")

    width = min(canvas.width, max(54, canvas.width - 6))
    height = min(canvas.height, len(lines) + 2)
    x, y = (canvas.width - width) // 2, (canvas.height - height) // 2
    title = (
        f"INSPECT / {_safe(selected.node_id)}"
        if selected is not None
        else "INSPECT / none"
    )
    canvas.box(
        x,
        y,
        width,
        height,
        title,
        border_style="modal_border",
        title_style="modal_title",
        right_title="CLI: yoke inspect",
        right_style="muted",
    )
    inner = width - 4
    for idx, raw_line in enumerate(lines[: max(0, height - 2)]):
        row_y = y + 1 + idx
        if raw_line.startswith("Esc/i close"):
            canvas.put_raw(x + 2, row_y, raw_line, "muted", inner)
            continue
        if ":" in raw_line:
            label, rest = raw_line.split(":", 1)
            if len(label) <= 12 and label.strip():
                col = x + 2
                col += canvas.put(col, row_y, label + ":", "title_cpu", inner)
                val_style = "soft"
                lower = rest.lower()
                if label.strip() == "State":
                    if "error" in lower:
                        val_style = "state_error"
                    elif "active" in lower:
                        val_style = "state_active"
                    elif "pending" in lower:
                        val_style = "state_pending"
                elif label.strip() in ("Pairing", "Paired"):
                    val_style = "route_src" if "unpaired" not in lower else "muted"
                elif label.strip() == "Drops":
                    val_style = "state_error"
                elif label.strip() == "USB":
                    if "omitted" in lower or "err:" in lower:
                        val_style = "state_error"
                    else:
                        val_style = "state_active"
                elif label.strip() == "ID":
                    val_style = "bright"
                canvas.put(col, row_y, rest, val_style, max(0, x + 2 + inner - col))
                continue
        canvas.put(x + 2, row_y, raw_line, "soft", inner)


def _log_rich(
    canvas: _RichCanvas, snapshot: Snapshot, debug: DebugContext | None
) -> None:
    entries = list(debug.log) if debug is not None else []
    width = min(canvas.width, max(60, canvas.width - 4))
    height = min(canvas.height, max(8, canvas.height - 4))
    x, y = (canvas.width - width) // 2, (canvas.height - height) // 2
    canvas.box(
        x,
        y,
        width,
        height,
        "CONTROL LOG (CLI: yoke snoop)",
        border_style="modal_border",
        title_style="modal_title",
        right_title="Esc/l close",
        right_style="muted",
    )
    inner = width - 4
    col = x + 2
    col += canvas.put_raw(col, y + 1, "Verdicts: ", "muted", inner)
    non_zero = [(k, v) for k, v in sorted(snapshot.observer.items()) if v > 0]
    if not non_zero:
        canvas.put_raw(col, y + 1, "none", "muted", max(0, x + 2 + inner - col))
    else:
        for k, v in non_zero:
            v_style = "state_active" if k == "ok" else "state_error"
            col += canvas.put(
                col, y + 1, f"{k}={v} ", v_style, max(0, x + 2 + inner - col)
            )
    body_rows = max(0, height - 3)
    if not entries:
        if body_rows > 0:
            canvas.put_raw(
                x + 2, y + 2, "No control frames captured yet.", "muted", inner
            )
        return
    for idx, entry in enumerate(entries[-body_rows:]):
        row_y = y + 2 + idx
        upper = entry.upper()
        if "MALFORMED" in upper or "BAD" in upper or "DROP" in upper:
            line_style = "state_error"
        elif " int " in entry or " ack " in entry:
            line_style = "title_fleet"
        else:
            line_style = "soft"
        canvas.put(x + 2, row_y, entry, line_style, inner)


def _pair_picker_rich(
    canvas: _RichCanvas, snapshot: Snapshot, state: ViewState
) -> None:
    by_id = {item.node_id: item for item in snapshot.devices}
    anchor = by_id.get(state.picker_anchor_id)
    target_role = "producer" if state.picker_role == "consumer" else "consumer"
    arrow = "──▶" if canvas.unicode_box else "->"
    sel_mark = "▸" if canvas.unicode_box else ">"

    total_lines = len(state.picker_candidates) + 4
    width = min(canvas.width, max(56, min(74, canvas.width - 4)))
    height = min(canvas.height, total_lines + 2)
    x, y = (canvas.width - width) // 2, (canvas.height - height) // 2
    canvas.box(
        x,
        y,
        width,
        height,
        "PAIR ROUTE (CLI: yoke pair)",
        border_style="border_fleet",
        title_style="title_fleet",
        right_title="Enter confirm / Esc cancel",
        right_style="muted",
    )
    inner = width - 4
    if height < 4 or inner <= 0:
        return
    c = x + 2
    c += canvas.put_raw(c, y + 1, "Anchor: ", "muted", inner)
    c += canvas.put(
        c, y + 1, state.picker_anchor_id, "bright", max(0, x + 2 + inner - c)
    )
    c += canvas.put_raw(
        c,
        y + 1,
        f" ({state.picker_role}) {arrow} {target_role}:",
        "title_fleet",
        max(0, x + 2 + inner - c),
    )

    body_limit = y + height - 3
    for idx, candidate_id in enumerate(state.picker_candidates):
        row_y = y + 3 + idx
        if row_y >= body_limit:
            break
        is_sel = idx == state.picker_index
        if is_sel:
            canvas.fill_rect(x + 1, row_y, width - 2, 1, "sel_row")
        col = x + 2
        col += canvas.put_raw(
            col,
            row_y,
            f"{sel_mark} " if is_sel else "  ",
            "sel_accent" if is_sel else "default",
        )
        col += canvas.put(
            col,
            row_y,
            candidate_id,
            "sel_row" if is_sel else "bright",
            max(0, x + 2 + inner - col),
        )
        peer = by_id.get(candidate_id)
        if peer is not None and col + 4 < x + 2 + inner:
            col += canvas.put_raw(
                col, row_y, f"  ({peer.state})", "sel_muted" if is_sel else "muted"
            )
            if (
                anchor is not None
                and anchor.role == "consumer"
                and anchor.pairing_producer == candidate_id
            ):
                canvas.put_raw(
                    col,
                    row_y,
                    " [current]",
                    "sel_active" if is_sel else "state_active",
                    max(0, x + 2 + inner - col),
                )
            elif peer.role == "consumer" and peer.pairing_producer:
                canvas.put(
                    col,
                    row_y,
                    f" [paired->{peer.pairing_producer}]",
                    "sel_pending" if is_sel else "state_pending",
                    max(0, x + 2 + inner - col),
                )

    if y + height - 2 > y + 1:
        canvas.put_raw(
            x + 2,
            y + height - 2,
            "arrows/jk select   Enter/y confirm   Esc/n cancel",
            "muted",
            inner,
        )


def _confirm_rich(canvas: _RichCanvas, state: ViewState) -> None:
    prompt_w = len(_safe(state.confirm_prompt))
    width = min(canvas.width, max(46, min(74, prompt_w + 6)))
    height = min(canvas.height, 5)
    x, y = (canvas.width - width) // 2, (canvas.height - height) // 2
    canvas.box(
        x,
        y,
        width,
        height,
        "CONFIRM CONTROL INTENT",
        border_style="warn_border",
        title_style="warn_title",
    )
    inner = width - 4
    if height >= 3 and inner > 0:
        canvas.put(x + 2, y + 1, state.confirm_prompt, "bright", inner)
    if height >= 5 and inner > 0:
        c = x + 2
        c += canvas.put_raw(c, y + 3, "[y / Enter]", "state_active", inner)
        c += canvas.put_raw(
            c, y + 3, " confirm    ", "muted", max(0, x + 2 + inner - c)
        )
        c += canvas.put_raw(
            c, y + 3, "[n / Esc]", "state_error", max(0, x + 2 + inner - c)
        )
        canvas.put_raw(c, y + 3, " cancel", "muted", max(0, x + 2 + inner - c))


def render_rich(
    snapshot: Snapshot,
    *,
    width: int,
    height: int,
    state: ViewState,
    debug: DebugContext | None = None,
    unicode_box: bool = True,
    expanded_usb: Collection[str] | None = None,
    usb_topologies: Mapping[str, Body] | None = None,
) -> list[StyledRow]:
    """Return an exact-size styled btop-inspired frame without mutating state."""
    canvas = _RichCanvas(width, height, unicode_box=unicode_box)
    if width < 40 or height < 12:
        canvas.put_raw(
            0, 0, f"YOKE {_version_tag(snapshot)} / terminal too small", "warn_title"
        )
        canvas.put_raw(0, 1, "Use at least 40 columns x 12 rows", "muted")
        canvas.put_raw(0, 2, "q quit / resize to continue", "soft")
        return canvas.to_rows()

    snapshot = state.display_snapshot(snapshot)
    active_expanded: Collection[str] = (
        state.expanded_usb_nodes if expanded_usb is None else expanded_usb
    )
    active_topologies: Mapping[str, Body] = (
        state.usb_topologies if usb_topologies is None else usb_topologies
    )
    _header_bar(canvas, snapshot, state)
    fleet_y = _host_panels_rich(canvas, snapshot, state)
    remaining = height - fleet_y - 1
    detail_height = (
        8
        if remaining >= 20
        else (6 if remaining >= 12 else (4 if remaining >= 9 else 1))
    )
    fleet_height = max(0, remaining - detail_height)
    _fleet_rich(
        canvas,
        snapshot,
        state,
        fleet_y,
        fleet_height,
        expanded_usb=active_expanded,
        usb_topologies=active_topologies,
    )
    _detail_rich(canvas, snapshot, state, fleet_y + fleet_height, detail_height)
    _footer_bar(canvas, state)

    if state.modal == "inspect":
        canvas.dim_backdrop()
        _inspect_rich(canvas, snapshot, state, debug)
    elif state.modal == "log":
        canvas.dim_backdrop()
        _log_rich(canvas, snapshot, debug)
    elif state.modal == "pair_pick":
        canvas.dim_backdrop()
        _pair_picker_rich(canvas, snapshot, state)
    elif state.modal == "confirm":
        canvas.dim_backdrop()
        _confirm_rich(canvas, state)
    elif state.show_help:
        canvas.dim_backdrop()
        _help_rich(canvas, state)
    return canvas.to_rows()


def draw_styled(
    screen: curses.window,
    rows: Sequence[StyledRow],
    theme: Theme,
    width: int,
    height: int,
) -> None:
    """Write run-length styled rows onto a curses screen, clamping corner cell."""
    for row_idx, spans in enumerate(rows[:height]):
        limit = max(0, width - 1) if row_idx == height - 1 else width
        if limit == 0:
            continue
        col = 0
        for text, style in spans:
            if col >= limit:
                break
            count = min(len(text), limit - col)
            if count <= 0:
                continue
            screen.addnstr(row_idx, col, text, count, theme.attr(style))
            col += count


def render_ansi(rows: Sequence[StyledRow]) -> str:
    """Format styled rows as 256-color ANSI text for diagnostics and previews."""
    out_lines: list[str] = []
    for spans in rows:
        parts: list[str] = []
        for text, style in spans:
            if style == "default" or style not in _STYLE_SPECS:
                parts.append(text)
                continue
            fg, bg, flags, *_ = _STYLE_SPECS[style]
            codes: list[str] = []
            if flags & _BOLD:
                codes.append("1")
            if flags & _DIM:
                codes.append("2")
            if fg >= 0:
                codes.append(f"38;5;{fg}")
            if bg >= 0:
                codes.append(f"48;5;{bg}")
            prefix = f"\x1b[{';'.join(codes)}m" if codes else ""
            parts.append(f"{prefix}{text}\x1b[0m" if prefix else text)
        out_lines.append("".join(parts))
    return "\n".join(out_lines)
