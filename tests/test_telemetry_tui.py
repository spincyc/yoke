"""The terminal is a deterministic view; every interaction also runs offline."""

from __future__ import annotations

import copy
import sys
import time
from dataclasses import replace
from types import ModuleType
from typing import Any

import pytest

from yoke.core.types import Body, UsbResourceSummary
from yoke.telemetry import tui
from yoke.telemetry.collector import DebugContext
from yoke.telemetry.demo import demo_debug_context, demo_snapshot, demo_usb_topology
from yoke.telemetry.model import DeviceSnapshot, Snapshot
from yoke.telemetry.tui import (
    HISTORY_LENGTH,
    SORT_KEYS,
    ViewState,
    render,
    run_top,
    source_progress,
)
from yoke.telemetry.tui_rich import (
    braille_graph,
    build_theme,
    render_ansi,
    render_rich,
)


@pytest.mark.parametrize(
    ("width", "height"),
    [(0, 0), (1, 1), (20, 8), (40, 12), (60, 18), (80, 24), (120, 40), (160, 50)],
)
def test_canvas_is_exact_size_and_printable_ascii(width: int, height: int) -> None:
    snapshot = demo_snapshot(42)
    state = ViewState()
    state.observe(snapshot)
    lines = render(snapshot, width=width, height=height, state=state)
    assert len(lines) == height
    assert all(len(line) == width for line in lines)
    assert all(" " <= char <= "~" for line in lines for char in line)
    if width >= 40 and height >= 12:
        assert "COLLECTOR HOST" in "\n".join(lines)
        assert "DEMO" in lines[0]
        assert "ENDPOINTS" in "\n".join(lines)


def test_untrusted_text_cannot_inject_terminal_controls_or_wide_cells() -> None:
    snapshot = demo_snapshot(1)
    device = replace(
        snapshot.devices[0],
        name="\x1b[2J\n\r\t\x00\x7f\u202e\u0301\u754c\U0001f600",
        driver_detail="\x1b]0;surprise\x07\nbackend",
    )
    host = copy.deepcopy(snapshot.host)
    assert host is not None
    host["node_id"] = "\x1b[31mhost\n"
    snapshot = replace(snapshot, devices=(device,), host=host)
    state = ViewState(source_error="bad\x1b[H\nsource")
    lines = render(snapshot, width=120, height=30, state=state)
    text = "\n".join(lines)
    assert "?" in text
    assert all(len(line) == 120 for line in lines)
    assert all(" " <= char <= "~" for line in lines for char in line)


def test_missing_host_measurements_stay_unknown() -> None:
    snapshot = replace(demo_snapshot(1), host=None, devices=())
    state = ViewState()
    state.observe(snapshot)
    text = "\n".join(render(snapshot, width=100, height=24, state=state))
    assert "unknown" in text
    assert "0.0%" not in text
    assert "0B/s" not in text
    assert "Waiting for endpoint announcements" in text
    assert list(state.cpu_history) == [None]
    assert list(state.rx_history) == [None]


def test_partial_network_rates_are_unknown_instead_of_undercounted() -> None:
    snapshot = demo_snapshot(2)
    host = copy.deepcopy(snapshot.host)
    assert host is not None
    unavailable = {**host["network"][0], "interface": "demo1"}
    unavailable["rx_bytes_per_second"] = None
    host["network"].append(unavailable)
    snapshot = replace(snapshot, host=host)
    state = ViewState()
    state.observe(snapshot)
    assert list(state.rx_history) == [None]
    assert next(iter(state.tx_history)) is not None


def test_render_does_not_mutate_state_or_append_histories() -> None:
    state = ViewState()
    snapshot = demo_snapshot(2)
    state.observe(snapshot)
    before = copy.deepcopy(state)
    render(snapshot, width=80, height=24, state=state)
    render(snapshot, width=120, height=30, state=state)
    assert state == before


def test_histories_are_bounded_and_deduplicate_cached_samples() -> None:
    state = ViewState()
    for tick in range(HISTORY_LENGTH + 60):
        state.observe(demo_snapshot(tick))
        state.observe(demo_snapshot(tick))
    for history in (
        state.cpu_history,
        state.memory_history,
        state.rx_history,
        state.tx_history,
    ):
        assert len(history) == HISTORY_LENGTH
        assert history.maxlen == HISTORY_LENGTH


@pytest.mark.parametrize("cadence", [0.2, 1.0, 60.0])
def test_source_freshness_uses_advertised_cadence(cadence: float) -> None:
    snapshot = replace(demo_snapshot(600), sample_interval_seconds=cadence)
    progress = source_progress(None, snapshot, now=1000)
    tolerance = max(3 * cadence, 3)
    for elapsed in range(1, int(tolerance) + 1):
        assert source_progress(progress, snapshot, now=1000 + elapsed) is progress
    with pytest.raises(ValueError, match=r"not advanced.*freshness unknown"):
        source_progress(progress, snapshot, now=1000 + tolerance + 0.01)
    # Failed checks do not move the baseline or extend the cached sample's life.
    assert progress.advanced_at == 1000
    with pytest.raises(ValueError, match="not advanced"):
        source_progress(progress, snapshot, now=1000 + tolerance + 1)


def test_source_progress_recovers_on_advance_or_restart() -> None:
    snapshot = demo_snapshot(600)
    progress = source_progress(None, snapshot, now=10)
    with pytest.raises(ValueError, match="not advanced"):
        source_progress(progress, snapshot, now=14)
    advanced = source_progress(progress, demo_snapshot(601), now=15)
    assert advanced.uptime_seconds == 601
    assert advanced.advanced_at == 15
    assert source_progress(advanced, demo_snapshot(601), now=18) is advanced
    restarted = source_progress(advanced, demo_snapshot(0), now=19)
    assert restarted.uptime_seconds == 0
    assert restarted.advanced_at == 19
    assert source_progress(restarted, demo_snapshot(0), now=22) is restarted


def test_restart_clears_histories_but_defers_changes_to_a_paused_display() -> None:
    state = ViewState()
    state.observe(demo_snapshot(600))
    state.observe(demo_snapshot(601))
    state.observe(demo_snapshot(0))
    assert len(state.cpu_history) == 1
    state.observe(demo_snapshot(1))
    before = list(state.cpu_history)
    state.handle_key(" ", demo_snapshot(1))
    state.reset_history()
    state.observe(demo_snapshot(0))
    assert list(state.cpu_history) == before
    assert state.display_snapshot(demo_snapshot(0)).uptime_seconds == 1
    state.handle_key(" ", demo_snapshot(0))
    state.observe(demo_snapshot(0))
    assert len(state.cpu_history) == 1
    assert state.display_snapshot(demo_snapshot(0)).uptime_seconds == 0


def test_pause_freezes_display_and_history_and_resume_advances() -> None:
    state = ViewState()
    first = demo_snapshot(10)
    second = demo_snapshot(1000)
    state.observe(first)
    assert state.handle_key(" ", first)
    state.observe(second)
    paused = render(second, width=100, height=24, state=state)
    assert "PAUSED" in paused[0]
    assert "00:00" in paused[0]
    assert "collection continues" in paused[-1]
    assert state.display_snapshot(second) == first
    assert len(state.cpu_history) == 1
    narrow = render(second, width=40, height=12, state=state)
    assert "DEMO / PAUSED" in narrow[0]
    assert state.handle_key(" ", second)
    state.observe(second)
    assert state.display_snapshot(second) == second
    assert len(state.cpu_history) == 2


def test_selection_stays_on_node_when_sorting_and_handles_eviction() -> None:
    snapshot = demo_snapshot(2)
    state = ViewState()
    assert state.handle_key("down", snapshot)
    selected = state.selected_device(snapshot)
    assert selected is not None
    assert selected.node_id == state.ordered_devices(snapshot)[1].node_id
    observed_sorts = set()
    for _ in SORT_KEYS:
        assert state.handle_key("s", snapshot)
        assert state.selected_device(snapshot) == selected
        observed_sorts.add(state.sort_key)
    assert observed_sorts == set(SORT_KEYS)
    evicted = replace(
        snapshot, devices=tuple(d for d in snapshot.devices if d != selected)
    )
    assert state.selected_device(evicted) in evicted.devices
    assert state.selected_device(replace(snapshot, devices=())) is None
    assert state.handle_key("j", replace(snapshot, devices=()))


def test_selection_scrolls_into_view_and_help_keys_are_discoverable() -> None:
    snapshot = demo_snapshot(5)
    state = ViewState()
    for _ in range(10):
        state.handle_key("j", snapshot)
    selected = state.selected_device(snapshot)
    assert selected is not None
    lines = render(snapshot, width=40, height=12, state=state)
    assert any(" > " in line for line in lines)
    assert any(selected.node_id in line for line in lines)
    assert any("PAIR" in line for line in lines)
    assert any("Pair:" in line for line in lines)
    state.handle_key("?", snapshot)
    text = "\n".join(render(snapshot, width=80, height=24, state=state))
    assert "KEYS / OBSERVATION SCOPE" in text
    assert "collection runs" in text
    assert "COLLECTOR HOST" in text
    assert "NIC bytes differ from YWP CONTROL bytes" in text
    assert not state.handle_key("escape", snapshot)
    assert not state.handle_key("q", snapshot)


def test_demo_is_deterministic_valid_and_explicitly_synthetic() -> None:
    snapshot = demo_snapshot(24)
    assert snapshot == demo_snapshot(24)
    assert snapshot.authentication == "demo"
    assert Snapshot.from_body(snapshot.to_body()) == snapshot
    assert {device.kind for device in snapshot.devices} == {"hdmi", "usb"}
    assert all("demo" in device.name for device in snapshot.devices)
    assert snapshot.host is not None
    assert snapshot.host["scope"] == "collector-host"
    with pytest.raises(ValueError, match="finite"):
        demo_snapshot(float("nan"))


def test_control_counters_are_distinguished_from_nic_and_media() -> None:
    snapshot = demo_snapshot(24)
    lines = render(snapshot, width=100, height=24, state=ViewState())
    text = "\n".join(lines)
    assert "NETWORK / NIC" in text
    assert "CONTROL:" in text
    assert "events (observed)" in text
    assert "CONTROL != NIC/media" in text


class _TerminalError(Exception):
    pass


class _Screen:
    def __init__(self, keys: list[int], clock: list[float]) -> None:
        self.keys = iter(keys)
        self.clock = clock
        self.rows: dict[int, str] = {}
        self.frames: list[str] = []
        self.timeouts: list[int] = []

    def keypad(self, enabled: bool) -> None:
        assert enabled

    def getmaxyx(self) -> tuple[int, int]:
        return 24, 100

    def erase(self) -> None:
        self.rows.clear()

    def addnstr(self, row: int, column: int, text: str, count: int, attr: int) -> None:
        assert column == 0
        assert count <= (99 if row == 23 else 100)
        self.rows[row] = text[:count]

    def noutrefresh(self) -> None:
        self.frames.append("\n".join(self.rows[row] for row in sorted(self.rows)))

    def timeout(self, wait: int) -> None:
        assert 1 <= wait <= 1000
        self.timeouts.append(wait)

    def getch(self) -> int:
        self.clock[0] += 1
        return next(self.keys)


def _terminal() -> ModuleType:
    terminal = ModuleType("curses")
    values: dict[str, Any] = {
        "KEY_UP": 259,
        "KEY_DOWN": 258,
        "A_REVERSE": 1,
        "error": _TerminalError,
        "has_colors": lambda: False,
        "curs_set": lambda _: None,
        "doupdate": lambda: None,
    }
    for key, value in values.items():
        setattr(terminal, key, value)
    return terminal


def test_interactive_source_failure_retries_and_marks_cached_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _Screen([-1, -1, ord("q")], clock)
    calls = 0

    def source() -> Snapshot:
        nonlocal calls
        calls += 1
        if calls in (1, 3):
            raise OSError("offline\x1b[H\nretrying")
        return demo_snapshot(clock[0])

    assert tui._run_screen(screen, _terminal(), source, 1.0) == 0  # type: ignore[arg-type]
    assert calls == 3
    assert "DISCONNECTED" in screen.frames[0]
    assert "SOURCE ERROR: offline?[H?retrying" in screen.frames[0]
    assert "DEMO" in screen.frames[1]
    assert "DISCONNECTED / CACHED" in screen.frames[2]
    assert "freshness unknown" in screen.frames[2]
    assert "\x1b" not in "".join(screen.frames)


def test_interactive_pause_keeps_collecting_without_duplicate_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _Screen([ord(" "), -1, ord(" "), ord("q")], clock)
    states: list[ViewState] = []

    def new_state() -> ViewState:
        state = ViewState()
        states.append(state)
        return state

    monkeypatch.setattr(tui, "ViewState", new_state)
    calls: list[float] = []

    def source() -> Snapshot:
        calls.append(clock[0])
        return demo_snapshot(clock[0])

    assert tui._run_screen(screen, _terminal(), source, 1.0) == 0  # type: ignore[arg-type]
    assert calls == [0, 1, 2, 3]
    assert len(states[0].cpu_history) == 2
    assert "PAUSED" in screen.frames[1]
    assert "PAUSED" in screen.frames[2]


def test_successful_but_stalled_source_stays_cached_until_progress_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _Screen([-1] * 8 + [ord("q")], clock)
    states: list[ViewState] = []

    def new_state() -> ViewState:
        state = ViewState()
        states.append(state)
        return state

    monkeypatch.setattr(tui, "ViewState", new_state)

    def source() -> Snapshot:
        if clock[0] == 6:
            raise OSError("connection refused")
        uptime = 600 if clock[0] < 7 else 601
        return replace(demo_snapshot(uptime), authentication="site-psk")

    assert tui._run_screen(screen, _terminal(), source, 1.0) == 0  # type: ignore[arg-type]
    assert "LIVE" in screen.frames[3]
    for frame in screen.frames[4:7]:
        assert "DISCONNECTED / CACHED" in frame
        assert "freshness unknown" in frame
        assert "SOURCE ERROR" in frame
        assert "LIVE" not in frame
    assert "snapshot has not advanced for 4.0s" in screen.frames[4]
    assert "snapshot has not advanced for 5.0s" in screen.frames[5]
    assert "connection refused" in screen.frames[6]
    assert "LIVE" in screen.frames[7]
    assert "SOURCE ERROR" not in screen.frames[7]
    assert len(states[0].cpu_history) == 2


def test_paused_display_still_checks_source_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _Screen([ord(" "), -1, -1, -1, -1, ord(" "), ord("q")], clock)

    def source() -> Snapshot:
        uptime = 600 if clock[0] < 5 else 601 + clock[0] - 5
        return replace(demo_snapshot(uptime), authentication="site-psk")

    assert tui._run_screen(screen, _terminal(), source, 1.0) == 0  # type: ignore[arg-type]
    assert "PAUSED" in screen.frames[3]
    assert "DISCONNECTED / CACHED" in screen.frames[4]
    assert "freshness unknown" in screen.frames[4]
    assert "PAUSED" in screen.frames[5]
    assert "SOURCE ERROR" not in screen.frames[5]
    assert "LIVE" in screen.frames[6]


def test_interactive_restart_resets_source_progress_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _Screen([-1, -1, -1, ord("q")], clock)
    states: list[ViewState] = []

    def new_state() -> ViewState:
        state = ViewState()
        states.append(state)
        return state

    monkeypatch.setattr(tui, "ViewState", new_state)

    def source() -> Snapshot:
        uptime = 600 + clock[0] if clock[0] < 2 else clock[0] - 2
        return replace(demo_snapshot(uptime), authentication="site-psk")

    assert tui._run_screen(screen, _terminal(), source, 1.0) == 0  # type: ignore[arg-type]
    assert len(states[0].cpu_history) == 2
    assert states[0]._last_sample == 1
    assert all("SOURCE ERROR" not in frame for frame in screen.frames)


def test_top_rejects_nonterminal_and_cleans_up_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(RuntimeError, match="--once"):
        run_top(lambda: demo_snapshot(0))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    terminal = _terminal()
    restored = []

    def wrapper(*args: object) -> int:
        try:
            raise KeyboardInterrupt
        finally:
            restored.append(True)

    terminal.wrapper = wrapper  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "curses", terminal)
    assert run_top(lambda: demo_snapshot(0)) == 0
    assert restored == [True]


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf")])
def test_top_rejects_invalid_interval(interval: float) -> None:
    with pytest.raises(ValueError, match="interval"):
        run_top(lambda: demo_snapshot(0), interval)


@pytest.mark.parametrize("unicode_box", [True, False])
@pytest.mark.parametrize(
    ("width", "height"),
    [
        (0, 0),
        (1, 1),
        (20, 8),
        (40, 12),
        (60, 18),
        (80, 24),
        (100, 28),
        (120, 36),
        (160, 50),
    ],
)
def test_rich_canvas_exact_dimensions_and_chrome(
    width: int, height: int, unicode_box: bool
) -> None:
    state = ViewState(writable=True)
    for tick in range(25):
        snapshot = demo_snapshot(float(tick))
        state.observe(snapshot)
    before = copy.deepcopy(state)
    rows = render_rich(
        snapshot,
        width=width,
        height=height,
        state=state,
        debug=demo_debug_context(snapshot),
        unicode_box=unicode_box,
    )
    assert state == before
    assert len(rows) == height
    plain_lines = ["".join(text for text, _ in row) for row in rows]
    assert all(len(line) == width for line in plain_lines)
    if not unicode_box:
        assert all(" " <= ch <= "~" for line in plain_lines for ch in line)
    if width >= 80 and height >= 24:
        full_text = "\n".join(plain_lines)
        styles = {style for row in rows for _, style in row}
        assert "COLLECTOR HOST" in full_text
        assert "ENDPOINTS" in full_text
        assert "NETWORK / NIC" in full_text
        assert {"title_cpu", "title_mem", "title_net", "title_fleet", "sel_row"} <= (
            styles
        )
        if unicode_box:
            assert "╭" in full_text and "╯" in full_text
            assert any(0x2800 <= ord(ch) <= 0x28FF for ch in full_text)


def test_rich_canvas_neutralizes_untrusted_controls_and_wide_cells() -> None:
    snapshot = demo_snapshot(10)
    poisoned = replace(
        snapshot.devices[0],
        name="\x1b[2J\n\r\t\x00\x7f\u202e\u0301\u754c\U0001f600",
        driver_detail="\x1b]0;surprise\x07\nbackend",
    )
    host = copy.deepcopy(snapshot.host)
    assert host is not None
    host["node_id"] = "\x1b[31mhost\n"
    snapshot = replace(snapshot, devices=(poisoned,), host=host)
    debug = DebugContext(nodes={}, log=("\x1b[31m+10.0s bad\u202e\U0001f600 frame\n",))
    forbidden = ("\x1b", "\x00", "\x07", "\u202e", "\u0301", "\u754c", "\U0001f600")
    for modal in ("", "inspect", "log"):
        state = ViewState(
            source_error="bad\x1b[H\nsource",
            action_status="ok\x1b[2J\x07",
            modal=modal,
        )
        rows = render_rich(snapshot, width=120, height=32, state=state, debug=debug)
        plain = ["".join(text for text, _ in row) for row in rows]
        assert all(len(line) == 120 for line in plain)
        joined = "\n".join(plain)
        assert "?" in joined
        assert all(token not in joined for token in forbidden)


def test_rich_canvas_unknown_metrics_modals_and_jump_keys() -> None:
    empty = replace(demo_snapshot(1), host=None, devices=())
    empty_state = ViewState()
    empty_state.observe(empty)
    empty_rows = render_rich(empty, width=100, height=28, state=empty_state)
    empty_text = "\n".join("".join(t for t, _ in row) for row in empty_rows)
    assert "unknown" in empty_text
    assert "0.0%" not in empty_text
    assert "0B/s" not in empty_text
    assert "Waiting for endpoint announcements" in empty_text

    snapshot = demo_snapshot(15)
    debug = demo_debug_context(snapshot)
    state = ViewState(writable=True)
    state.observe(snapshot)
    ordered = state.ordered_devices(snapshot)
    assert state.handle_key("G", snapshot)
    assert state.selected_device(snapshot) == ordered[-1]
    assert state.handle_key("g", snapshot)
    assert state.selected_device(snapshot) == ordered[0]
    assert state.handle_key("pgdn", snapshot)
    assert state.selected_device(snapshot) == ordered[-1]
    assert state.handle_key("pgup", snapshot)
    assert state.selected_device(snapshot) == ordered[0]

    for key in ("?", "i", "l", "p", "u"):
        modal_state = ViewState(writable=True)
        modal_state.observe(snapshot)
        modal_state.selected_node_id = "usb-workstation"
        assert modal_state.handle_key(key, snapshot)
        for width, height in ((40, 12), (96, 26), (120, 36)):
            rows = render_rich(
                snapshot, width=width, height=height, state=modal_state, debug=debug
            )
            assert len(rows) == height
            assert all(sum(len(t) for t, _ in row) == width for row in rows)
            styles = {style for row in rows for _, style in row}
            if width >= 96:
                assert "track" in styles


def test_braille_graph_scaling_inversion_and_unknown_handling() -> None:
    empty_rows, has_data = braille_graph([None, None], 10, 2)
    assert not has_data
    assert empty_rows == [" " * 10, " " * 10]

    up_rows, up_ok = braille_graph([0.1, 0.2, 0.9, 1.0], 4, 2, ceiling=1.0)
    assert up_ok and len(up_rows) == 2 and all(len(r) == 4 for r in up_rows)
    # Rightmost columns are lit at the top row (peak) and bottom row.
    assert up_rows[0][-1] != " " and up_rows[1][-1] != " "

    down_rows, down_ok = braille_graph([0.1, 0.2], 4, 2, ceiling=1.0, invert=True)
    assert down_ok and len(down_rows) == 2
    # Small inverted values hang from top row, leaving bottom row blank.
    assert down_rows[0][-1] != " " and down_rows[1][-1] == " "

    ascii_rows, ascii_ok = braille_graph([0.2, 0.8], 6, 2, unicode_box=False)
    assert ascii_ok and len(ascii_rows) == 2
    assert all(" " <= ch <= "~" for r in ascii_rows for ch in r)


class _RichScreen:
    def __init__(
        self, keys: list[int], clock: list[float], size: tuple[int, int] = (30, 100)
    ) -> None:
        self.keys = iter(keys)
        self.clock = clock
        self.size = size
        self.calls: list[tuple[int, int, str, int, int]] = []
        self.frames: list[list[tuple[int, int, str, int, int]]] = []

    def keypad(self, enabled: bool) -> None:
        assert enabled

    def getmaxyx(self) -> tuple[int, int]:
        return self.size

    def erase(self) -> None:
        self.calls = []

    def addnstr(self, row: int, column: int, text: str, count: int, attr: int) -> None:
        height, width = self.size
        assert 0 <= row < height
        limit = width - 1 if row == height - 1 else width
        assert column >= 0 and column + count <= limit
        self.calls.append((row, column, text[:count], count, attr))

    def noutrefresh(self) -> None:
        self.frames.append(list(self.calls))

    def timeout(self, wait: int) -> None:
        assert 1 <= wait <= 1000

    def getch(self) -> int:
        self.clock[0] += 1
        return next(self.keys)


def _color_terminal(*, colors: int = 256, max_pairs: int = 256) -> ModuleType:
    terminal = ModuleType("curses")
    pairs: dict[int, tuple[int, int]] = {}

    def init_pair(pair_id: int, fg: int, bg: int) -> None:
        if not 1 <= pair_id < max_pairs:
            raise _TerminalError("pair out of range")
        pairs[pair_id] = (fg, bg)

    values: dict[str, Any] = {
        "KEY_UP": 259,
        "KEY_DOWN": 258,
        "KEY_HOME": 262,
        "KEY_END": 360,
        "KEY_PPAGE": 339,
        "KEY_NPAGE": 338,
        "A_REVERSE": 1 << 18,
        "A_BOLD": 1 << 21,
        "A_DIM": 1 << 20,
        "COLOR_BLACK": 0,
        "COLOR_RED": 1,
        "COLOR_GREEN": 2,
        "COLOR_YELLOW": 3,
        "COLOR_BLUE": 4,
        "COLOR_MAGENTA": 5,
        "COLOR_CYAN": 6,
        "COLOR_WHITE": 7,
        "COLORS": colors,
        "COLOR_PAIRS": max_pairs,
        "error": _TerminalError,
        "has_colors": lambda: True,
        "start_color": lambda: None,
        "use_default_colors": lambda: None,
        "init_pair": init_pair,
        "color_pair": lambda pid: pid << 8,
        "curs_set": lambda _: None,
        "doupdate": lambda: None,
        "_pairs": pairs,
    }
    for key, value in values.items():
        setattr(terminal, key, value)
    return terminal


def test_rich_theme_modes_and_interactive_styled_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("YOKE_ASCII", raising=False)

    term256 = _color_terminal(colors=256, max_pairs=256)
    theme256 = build_theme(term256)
    assert theme256.rich
    assert theme256.attr("title_cpu") != theme256.attr("title_mem")
    assert theme256.attr("grad_0") != theme256.attr("grad_5")
    assert theme256.attr("sel_row") != 0

    term8 = _color_terminal(colors=8, max_pairs=64)
    theme8 = build_theme(term8)
    assert theme8.rich
    assert len(term8._pairs) < 64

    monkeypatch.setenv("NO_COLOR", "1")
    assert not build_theme(_color_terminal(colors=256, max_pairs=256)).rich
    monkeypatch.delenv("NO_COLOR", raising=False)

    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    screen = _RichScreen([ord("j"), ord("?"), ord("?"), ord("q")], clock)
    assert (
        tui._run_screen(
            screen,  # type: ignore[arg-type]
            _color_terminal(colors=256, max_pairs=256),
            lambda: demo_snapshot(clock[0]),
            1.0,
        )
        == 0
    )
    assert len(screen.frames) == 4
    used_attrs = {attr for frame in screen.frames for *_, attr in frame}
    assert len(used_attrs) >= 12

    ansi = render_ansi(
        render_rich(demo_snapshot(12), width=100, height=28, state=ViewState())
    )
    assert "\x1b[" in ansi and "\x1b[0m" in ansi


def test_tui_displays_sanitized_version_in_plain_and_rich_views() -> None:
    from yoke import __version__

    snapshot = demo_snapshot(10)
    state = ViewState()
    state.observe(snapshot)

    plain = render(snapshot, width=100, height=24, state=state)
    assert f"Yoke v{__version__}" in plain[0]

    rich_rows = render_rich(snapshot, width=100, height=24, state=state)
    rich_header = "".join(text for text, _ in rich_rows[0])
    assert f"v{__version__}" in rich_header

    help_state = ViewState(show_help=True)
    help_plain = "\n".join(render(snapshot, width=80, height=24, state=help_state))
    assert f"Yoke v{__version__}" in help_plain
    help_rich = "\n".join(
        "".join(t for t, _ in row)
        for row in render_rich(snapshot, width=80, height=24, state=help_state)
    )
    assert f"v{__version__}" in help_rich

    untrusted = replace(snapshot, version="9.9\x1b[31m\n")
    plain_bad = render(untrusted, width=100, height=24, state=state)
    assert "\x1b" not in plain_bad[0]
    assert "v9.9?[31m?" in plain_bad[0]
    rich_bad = "".join(
        t for t, _ in render_rich(untrusted, width=100, height=24, state=state)[0]
    )
    assert "\x1b" not in rich_bad
    assert "v9.9?[31m?" in rich_bad


def test_usb_column_saturation_colors_detail_and_inspect_fallback() -> None:
    snap = demo_snapshot(12.0)
    # Add healthy green (<80%) and amber (>=80%) USB devices + healthy 1/1 computer box.
    extra_devices = (
        DeviceSnapshot(
            node_id="usb-green",
            name="Green Hub (demo)",
            kind="usb",
            role="producer",
            state="active",
            live=True,
            last_seen_age_seconds=0.2,
            pairing_producer=None,
            driver_detail="2 devices exported",
            control_frames=10,
            control_bytes=2000,
            events={},
            usb=UsbResourceSummary(
                devices=2,
                devices_max=8,
                ep_in=3,
                ep_in_max=7,
                ep_out=1,
                ep_out_max=7,
                ifaces=3,
                ifaces_max=32,
            ),
        ),
        DeviceSnapshot(
            node_id="usb-amber",
            name="Amber Hub (demo)",
            kind="usb",
            role="producer",
            state="active",
            live=True,
            last_seen_age_seconds=0.2,
            pairing_producer=None,
            driver_detail="6/7 IN",
            control_frames=10,
            control_bytes=2000,
            events={},
            usb=UsbResourceSummary(
                devices=3,
                devices_max=8,
                ep_in=6,
                ep_in_max=7,
                ep_out=1,
                ep_out_max=7,
                ifaces=6,
                ifaces_max=32,
            ),
        ),
        DeviceSnapshot(
            node_id="usb-pc-ok",
            name="Healthy PC (demo)",
            kind="usb",
            role="consumer",
            state="active",
            live=True,
            last_seen_age_seconds=0.2,
            pairing_producer="usb-green",
            driver_detail="configured",
            control_frames=10,
            control_bytes=2000,
            events={},
            usb=UsbResourceSummary(
                devices=1,
                devices_max=1,
                ep_in=2,
                ep_in_max=7,
                ep_out=1,
                ep_out_max=7,
                ifaces=3,
                ifaces_max=32,
            ),
        ),
    )
    extended = replace(snap, devices=(*snap.devices, *extra_devices))
    state = ViewState(selected_node_id="usb-desk")
    state.observe(extended)

    # Plain ASCII 120x36
    plain_lines = render(extended, width=120, height=36, state=state)
    plain_text = "\n".join(plain_lines)
    assert "1 usb err" in plain_text
    assert "3/8 7/7IN !1" in plain_text
    assert "1/1 7/7IN" in plain_text
    assert "USB: 3/8 dev | 7/7 IN | 2/7 OUT | 9/32 ifaces [1 omitted: ep_in_full]" in (
        plain_text
    )

    # Narrow 60x20 falls back to compact "3/8 !1"
    narrow_text = "\n".join(render(snap, width=60, height=20, state=state))
    assert "3/8 !1" in narrow_text

    # Rich 120x36 color checks (select HDMI so USB cells use unselected styles).
    rich_state = ViewState(selected_node_id="camera-east")
    rich_state.observe(extended)
    rich_rows = render_rich(extended, width=120, height=36, state=rich_state)
    rich_plain = "\n".join("".join(t for t, _ in row) for row in rich_rows)
    assert "1 usb err" in rich_plain
    assert "3/8 7/7↑ !1" in rich_plain

    def row_styles_for(node_id: str) -> dict[str, str]:
        for row in rich_rows:
            joined = "".join(t for t, _ in row)
            if f"▸ {node_id} " in joined or f"▾ {node_id} " in joined:
                return {t.strip(): s for t, s in row if t.strip()}
        return {}

    assert row_styles_for("usb-desk")["3/8 7/7↑ !1"] == "state_error"
    assert row_styles_for("usb-workstation")["1/1 7/7↑"] == "state_error"
    assert row_styles_for("usb-amber")["3/8 6/7↑"] == "state_pending"
    assert row_styles_for("usb-green")["2/8 3/7↑"] == "state_active"
    assert row_styles_for("usb-pc-ok")["1/1 2/7↑"] == "state_active"

    # Selected detail pane (rich) shows full USB budget line.
    desk_rich = "\n".join(
        "".join(t for t, _ in row)
        for row in render_rich(snap, width=120, height=36, state=state)
    )
    assert "USB: 3/8 dev · 7/7 IN · 2/7 OUT · 9/32 ifaces [1 omitted: ep_in_full]" in (
        desk_rich
    )

    # Inspect modal fallback (debug=None, e.g. --url mode) still shows USB summary.
    inspect_state = ViewState(selected_node_id="usb-desk", modal="inspect")
    inspect_plain = "\n".join(
        render(snap, width=100, height=28, state=inspect_state, debug=None)
    )
    inspect_rich = "\n".join(
        "".join(t for t, _ in row)
        for row in render_rich(
            snap, width=100, height=28, state=inspect_state, debug=None
        )
    )
    assert "USB:     3/8 dev | 7/7 IN | 2/7 OUT | 9/32 ifaces" in inspect_plain
    assert "USB:     3/8 dev | 7/7 IN | 2/7 OUT | 9/32 ifaces" in inspect_rich


def test_usb_sort_orders_errors_and_saturation_first_hdmi_last() -> None:
    assert "usb" in SORT_KEYS
    snap = demo_snapshot(12.0)
    light_usb = replace(
        next(d for d in snap.devices if d.node_id == "usb-desk"),
        node_id="usb-light",
        name="Light USB",
        usb=UsbResourceSummary(
            devices=1, devices_max=8, ep_in=1, ep_in_max=7, ep_out=0, ep_out_max=7
        ),
    )
    no_summary_usb = replace(light_usb, node_id="usb-unknown", usb=None)
    mixed = replace(snap, devices=(*snap.devices, light_usb, no_summary_usb))
    state = ViewState(sort_index=SORT_KEYS.index("usb"))
    ordered_ids = [d.node_id for d in state.ordered_devices(mixed)]
    # usb-desk (omitted + ep_in_full) first, usb-workstation (7/7 IN) second,
    # usb-light third, usb-unknown fourth, then HDMI devices last.
    assert ordered_ids[:4] == [
        "usb-desk",
        "usb-workstation",
        "usb-light",
        "usb-unknown",
    ]
    assert all(
        next(d for d in mixed.devices if d.node_id == nid).kind == "hdmi"
        for nid in ordered_ids[4:]
    )


def test_usb_chain_dropdown_toggle_render_sanitization_and_fallback() -> None:
    snap = demo_snapshot(12.0)
    topo = demo_usb_topology("usb-desk")
    assert topo is not None
    state = ViewState(selected_node_id="usb-desk")
    state.observe(snap)

    # Toggle open/close with c, Tab, right, left.
    for toggle_key in ("c", "\t", "tab", "right"):
        assert state.handle_key(toggle_key, snap)
        assert "usb-desk" in state.expanded_usb_nodes
        assert state.handle_key(toggle_key, snap)
        assert "usb-desk" not in state.expanded_usb_nodes
    assert state.handle_key("right", snap)
    assert "usb-desk" in state.expanded_usb_nodes
    assert state.handle_key("left", snap)
    assert "usb-desk" not in state.expanded_usb_nodes

    # Pressing 'c' on an HDMI node refuses cleanly without expanding.
    hdmi_state = ViewState(selected_node_id="camera-east")
    assert hdmi_state.handle_key("c", snap)
    assert not hdmi_state.expanded_usb_nodes
    assert hdmi_state.action_ok is False
    assert "not usb" in (hdmi_state.action_status or "")

    # Deterministic offline rendering via expanded_usb/usb_topologies (no mutation).
    before = copy.deepcopy(state)
    plain_exp = render(
        snap,
        width=120,
        height=36,
        state=state,
        expanded_usb={"usb-desk"},
        usb_topologies={"usb-desk": topo},
    )
    assert state == before
    assert len(plain_exp) == 36 and all(len(line) == 120 for line in plain_exp)
    assert all(" " <= ch <= "~" for line in plain_exp for ch in line)
    plain_text = "\n".join(plain_exp)
    assert "1-1 [HUB] Genesys Logic USB2.1 Hub" in plain_text
    assert "1-1.4 [HUB] Terminus 4-Port Internal Hub" in plain_text
    assert "1-1.4.2 [OMITTED] Corsair Gaming Mouse" in plain_text
    assert "Error [ep_in_full] 1-1.4.2:" in plain_text

    rich_exp = render_rich(
        snap,
        width=120,
        height=36,
        state=state,
        expanded_usb={"usb-desk"},
        usb_topologies={"usb-desk": topo},
    )
    assert state == before
    assert len(rich_exp) == 36
    rich_plain = ["".join(t for t, _ in row) for row in rich_exp]
    assert all(len(line) == 120 for line in rich_plain)
    rich_text = "\n".join(rich_plain)
    assert "▾ usb-desk" in rich_text
    assert "1-1.4.2 [OMITTED]" in rich_text
    assert "Error [ep_in_full]" in rich_text
    # Omitted and Error lines must carry error styling.
    omitted_styles = {
        style
        for row in rich_exp
        for text, style in row
        if "[OMITTED]" in text or "Error [ep_in_full]" in text
    }
    assert omitted_styles == {"state_error"}

    # Untrusted USB descriptor strings in topology cannot inject escape sequences.
    poisoned_topo = copy.deepcopy(topo)
    poisoned_topo["roots"][0]["children"][0]["product_name"] = (
        "Bad\x1b[31m\u202e\U0001f600Dev"
    )
    poisoned_rich = render_rich(
        snap,
        width=120,
        height=36,
        state=state,
        expanded_usb={"usb-desk"},
        usb_topologies={"usb-desk": poisoned_topo},
    )
    joined_poisoned = "\n".join("".join(t for t, _ in row) for row in poisoned_rich)
    assert "\x1b" not in joined_poisoned
    assert "\u202e" not in joined_poisoned
    assert "\U0001f600" not in joined_poisoned
    assert "Bad?[31m??Dev" in joined_poisoned

    # Fallback rendering when topology is missing or ywp-fallback.
    fallback_plain = "\n".join(
        render(
            snap,
            width=120,
            height=36,
            state=state,
            expanded_usb={"usb-desk"},
            usb_topologies={},
        )
    )
    assert "USB Budget: 3/8 dev | 7/7 IN" in fallback_plain
    assert "admin :9755 unreachable" in fallback_plain

    ywp_fallback_doc: Body = {
        "schema_version": 1,
        "source": "ywp-fallback",
        "summary": topo["summary"],
        "roots": [],
        "errors": [],
    }
    fallback_rich = "\n".join(
        "".join(t for t, _ in row)
        for row in render_rich(
            snap,
            width=120,
            height=36,
            state=state,
            expanded_usb={"usb-desk"},
            usb_topologies={"usb-desk": ywp_fallback_doc},
        )
    )
    assert "admin :9755 unreachable" in fallback_rich
    assert "(no USB devices attached)" not in fallback_rich

    # Help modal advertises c/Tab USB chain and usb sort key.
    help_text = "\n".join(
        render(snap, width=80, height=24, state=ViewState(show_help=True))
    )
    assert "c / Tab / ->" in help_text
    assert "name/type/state/usb/age" in help_text


def test_interactive_screen_async_usb_topology_fetch_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock[0])
    # Ordered by name: display-den (0), usb-desk (1). Move j, Right, wait, Left, q.
    terminal = _terminal()
    terminal.KEY_RIGHT = 261  # type: ignore[attr-defined]
    terminal.KEY_LEFT = 260  # type: ignore[attr-defined]
    fetched: list[str] = []

    def fake_fetch(device: DeviceSnapshot) -> Body | None:
        fetched.append(device.node_id)
        return demo_usb_topology(device.node_id)

    screen = _Screen([ord("j"), 261, -1, -1, 260, ord("q")], clock)
    orig_getch = screen.getch

    def slow_getch() -> int:
        time.sleep(0.02)
        return orig_getch()

    screen.getch = slow_getch  # type: ignore[method-assign]
    assert (
        tui._run_screen(
            screen,  # type: ignore[arg-type]
            terminal,
            lambda: demo_snapshot(clock[0]),
            1.0,
            fetch_topology=fake_fetch,
        )
        == 0
    )
    assert "usb-desk" in fetched
    assert any("Genesys Logic USB2.1 Hub" in frame for frame in screen.frames)
    # After KEY_LEFT collapses the dropdown, the final frame hides the hub tree.
    assert "Genesys Logic USB2.1 Hub" not in screen.frames[-1]

    # Failing fetch_topology degrades gracefully to YWP/1 summary without crashing.
    clock2 = [0.0]
    monkeypatch.setattr(tui.time, "monotonic", lambda: clock2[0])

    def failing_fetch(_device: DeviceSnapshot) -> Body | None:
        raise OSError("connection refused")

    screen2 = _Screen([ord("j"), ord("c"), -1, -1, ord("q")], clock2)
    orig_getch2 = screen2.getch

    def slow_getch2() -> int:
        time.sleep(0.02)
        return orig_getch2()

    screen2.getch = slow_getch2  # type: ignore[method-assign]
    assert (
        tui._run_screen(
            screen2,  # type: ignore[arg-type]
            terminal,
            lambda: demo_snapshot(clock2[0]),
            1.0,
            fetch_topology=failing_fetch,
        )
        == 0
    )
    assert any("admin :9755 unreachable" in frame for frame in screen2.frames)
