"""Strictly read-only Fleet Web UI for ``yoke metrics`` (ADR 0038).

Security invariants:
- Strict CSP: ``default-src 'self'; style-src 'unsafe-inline'; base-uri 'none';
  form-action 'self'`` (zero inline ``<script>`` tags, zero external assets).
- Every server-rendered dynamic value is HTML-escaped.
- Client script constructs all dynamic DOM nodes via ``document.createElement``
  and ``textContent`` (never ``innerHTML`` or HTML string interpolation).
- Strictly read-only: exposes no mutation endpoints or forms.
"""

from __future__ import annotations

import html
import math
from collections.abc import Mapping
from typing import Any

from yoke import __version__
from yoke.core.types import UsbResourceSummary
from yoke.telemetry.model import DeviceSnapshot, Snapshot

HTML_CONTENT_TYPE = "text/html; charset=utf-8"
JS_CONTENT_TYPE = "application/javascript; charset=utf-8"
HTML_CSP = (
    "default-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'"
)
_DROP_VERDICTS = ("bad-sig", "stale", "version", "malformed", "oversize")


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _num(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
        return result if math.isfinite(result) else None
    return None


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _pct(value: object) -> str:
    n = _num(value)
    return "unknown" if n is None else f"{100.0 * n:.1f}%"


def _fmt_bytes(value: object) -> str:
    n = _num(value)
    if n is None:
        return "unknown"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    raise AssertionError("unreachable")


def _fmt_age(value: float) -> str:
    if not math.isfinite(value):
        return "?"
    if value < 60:
        return f"{max(0.0, value):.1f}s"
    if value < 3600:
        return f"{value / 60:.0f}m"
    return f"{value / 3600:.1f}h"


def _fmt_uptime(value: object) -> str:
    n = _num(value)
    if n is None:
        return "unknown"
    minutes = max(0, int(n)) // 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _usb_utilization(usb: UsbResourceSummary) -> float:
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


def _usb_severity(device: DeviceSnapshot) -> str:
    if device.kind != "usb" or device.usb is None:
        return "none"
    u = device.usb
    if u.omitted > 0 or u.err_code is not None or device.state == "error":
        return "err"
    util = _usb_utilization(u)
    if util >= 1.0:
        return "err"
    if util >= 0.8:
        return "warn"
    return "ok"


def _render_usb_cell_html(device: DeviceSnapshot) -> str:
    if device.kind != "usb":
        return '<span class="muted">&mdash;</span>'
    if device.usb is None:
        return '<span class="muted">?</span>'
    u = device.usb
    sev = _usb_severity(device)
    cls = f"usb-badge usb-{sev}"
    parts = [
        f"{u.devices}/{u.devices_max} dev",
        f"{u.ep_in}/{u.ep_in_max} IN",
        f"{u.ep_out}/{u.ep_out_max} OUT",
    ]
    extra = ""
    if u.omitted > 0:
        code = f" {_esc(u.err_code)}" if u.err_code else ""
        extra = f' <span class="pill err">!{u.omitted} omitted{code}</span>'
    elif u.err_code:
        extra = f' <span class="pill err">{_esc(u.err_code)}</span>'
    return f'<span class="{cls}">{_esc(" · ".join(parts))}</span>{extra}'


def _render_usb_alerts_html(devices: tuple[DeviceSnapshot, ...]) -> str:
    alerts: list[str] = []
    for dev in sorted(devices, key=lambda d: d.node_id):
        if dev.kind != "usb":
            continue
        u = dev.usb
        has_usb_err = u is not None and (u.omitted > 0 or u.err_code is not None)
        if not has_usb_err and dev.state != "error":
            continue
        bits = [f"<strong>{_esc(dev.node_id)}</strong>"]
        if u is not None:
            bits.append(
                f"{u.devices}/{u.devices_max} dev, "
                f"{u.ep_in}/{u.ep_in_max} IN, {u.ep_out}/{u.ep_out_max} OUT"
            )
            if u.omitted > 0:
                bits.append(f"!{u.omitted} omitted")
            if u.err_code:
                bits.append(f"code={_esc(u.err_code)}")
        if dev.driver_detail:
            bits.append(_esc(dev.driver_detail))
        alerts.append("<li>" + " · ".join(bits) + "</li>")
    if not alerts:
        return (
            '<section id="usb-alert-banner" class="alert-banner hidden" role="alert">'
            "</section>"
        )
    return (
        '<section id="usb-alert-banner" class="alert-banner" role="alert">'
        "<h2>USB Saturation / Error Alert</h2>"
        f"<ul>{''.join(alerts)}</ul>"
        "</section>"
    )


def _render_host_html(snapshot: Snapshot) -> str:
    host = _mapping(snapshot.host)
    association = host.get("node_id") or "unassociated"
    cpu = _mapping(host.get("cpu"))
    mem = _mapping(host.get("memory"))
    swap = _mapping(host.get("swap"))
    raw_net = host.get("network")
    ifcs: list[Mapping[str, Any]] = (
        [item for item in raw_net if isinstance(item, dict)]
        if isinstance(raw_net, list)
        else []
    )
    raw_temps = host.get("temperatures")
    temps = [
        _num(item.get("celsius"))
        for item in (raw_temps if isinstance(raw_temps, list) else [])
        if isinstance(item, dict)
    ]
    known_temps = [t for t in temps if t is not None]
    max_temp = f"{max(known_temps):.1f} °C" if known_temps else "unknown"

    rx_vals = [_num(i.get("rx_bytes_per_second")) for i in ifcs]
    tx_vals = [_num(i.get("tx_bytes_per_second")) for i in ifcs]
    rx_rate = (
        sum(v for v in rx_vals if v is not None)
        if rx_vals and all(v is not None for v in rx_vals)
        else None
    )
    tx_rate = (
        sum(v for v in tx_vals if v is not None)
        if tx_vals and all(v is not None for v in tx_vals)
        else None
    )
    err_vals = [
        _num(i.get(k))
        for i in ifcs
        for k in ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped")
    ]
    err_total = (
        int(sum(v for v in err_vals if v is not None))
        if err_vals and all(v is not None for v in err_vals)
        else None
    )

    cpu_ratio = _num(cpu.get("busy_ratio"))
    mem_ratio = _num(mem.get("used_ratio"))
    cpu_bar_w = (
        round(max(0.0, min(1.0, cpu_ratio)) * 100) if cpu_ratio is not None else 0
    )
    mem_bar_w = (
        round(max(0.0, min(1.0, mem_ratio)) * 100) if mem_ratio is not None else 0
    )

    load1 = _num(cpu.get("load1"))
    load_str = "unknown" if load1 is None else f"{load1:.2f}"
    cores = cpu.get("logical_count")
    cores_str = str(cores) if cores is not None else "?"

    drops = [
        f"{key}={snapshot.observer[key]}"
        for key in _DROP_VERDICTS
        if snapshot.observer.get(key, 0) > 0
    ]
    ok_count = snapshot.observer.get("ok", 0)
    drop_html = (
        f'<span class="pill err">drops: {_esc(", ".join(drops))}</span>'
        if drops
        else '<span class="pill ok">0 drops</span>'
    )

    return (
        '<section id="host-section">'
        f'<h2>Collector Host · <span id="host-assoc">{_esc(association)}</span></h2>'
        '<div class="cards" id="host-cards">'
        '<div class="card">'
        '<div class="card-label">CPU</div>'
        f'<div class="card-value" id="host-cpu-val">{_esc(_pct(cpu_ratio))}</div>'
        '<div class="meter"><div class="meter-fill" id="host-cpu-bar" '
        f'style="width:{cpu_bar_w}%"></div></div>'
        f'<div class="card-sub" id="host-cpu-sub">cores {_esc(cores_str)} · '
        f"load {_esc(load_str)}</div>"
        "</div>"
        '<div class="card">'
        '<div class="card-label">Memory &amp; Swap</div>'
        f'<div class="card-value" id="host-mem-val">{_esc(_pct(mem_ratio))}</div>'
        '<div class="meter"><div class="meter-fill" id="host-mem-bar" '
        f'style="width:{mem_bar_w}%"></div></div>'
        f'<div class="card-sub" id="host-mem-sub">'
        f"avail {_esc(_fmt_bytes(mem.get('available_bytes')))} / "
        f"{_esc(_fmt_bytes(mem.get('total_bytes')))} · "
        f"swap {_esc(_pct(swap.get('used_ratio')))}</div>"
        "</div>"
        '<div class="card">'
        '<div class="card-label">Network / NIC</div>'
        f'<div class="card-value" id="host-nic-val">'
        f"RX {_esc(_fmt_bytes(rx_rate))}/s · TX {_esc(_fmt_bytes(tx_rate))}/s</div>"
        f'<div class="card-sub" id="host-nic-sub">'
        f"{len(ifcs)} interface(s) · err/drop "
        f"{'unknown' if err_total is None else err_total}</div>"
        "</div>"
        '<div class="card">'
        '<div class="card-label">Thermal &amp; Observer</div>'
        f'<div class="card-value" id="host-temp-val">{_esc(max_temp)}</div>'
        f'<div class="card-sub" id="host-obs-sub">'
        f"host up {_esc(_fmt_uptime(host.get('uptime_seconds')))} · "
        f"ok={ok_count} {drop_html}</div>"
        "</div>"
        "</div>"
        "</section>"
    )


def _render_fleet_rows_html(snapshot: Snapshot) -> str:
    devices = sorted(
        snapshot.devices, key=lambda item: (item.name.lower(), item.node_id)
    )
    if not devices:
        return (
            '<tr><td colspan="9" class="muted">'
            "Waiting for endpoint announcements...</td></tr>"
        )
    attached: dict[str, list[str]] = {}
    for dev in snapshot.devices:
        if dev.role == "consumer" and dev.pairing_producer:
            attached.setdefault(dev.pairing_producer, []).append(dev.node_id)
    for peers in attached.values():
        peers.sort()

    rows: list[str] = []
    for dev in devices:
        status = dev.state if dev.live else "stale"
        st_cls = {
            "active": "ok",
            "pending": "warn",
            "error": "err",
            "stale": "muted-pill",
        }.get(status, "")
        if dev.role == "consumer":
            pairing = (
                f"&rarr; {_esc(dev.pairing_producer)}"
                if dev.pairing_producer
                else '<span class="muted">unpaired</span>'
            )
        else:
            peers = attached.get(dev.node_id, [])
            pairing = (
                f"&larr; {_esc(', '.join(peers))}"
                if peers
                else '<span class="muted">source</span>'
            )
        if dev.kind == "usb":
            toggle = (
                f'<button type="button" class="usb-toggle" '
                f'data-usb-toggle="{_esc(dev.node_id)}" aria-expanded="false" '
                f'title="Toggle USB device chain">&#x25b8;</button> '
            )
        else:
            toggle = '<span class="usb-spacer"></span>'
        detail = _esc(dev.driver_detail or "")
        rows.append(
            f'<tr data-node-id="{_esc(dev.node_id)}">'
            f"<td>{toggle}<code>{_esc(dev.node_id)}</code></td>"
            f"<td>{_esc(dev.name)}</td>"
            f'<td><span class="pill kind-{_esc(dev.kind)}">'
            f"{_esc(dev.kind.upper())}</span></td>"
            f"<td>{_esc(dev.role)}</td>"
            f'<td><span class="pill {st_cls}">{_esc(status)}</span></td>'
            f"<td>{_render_usb_cell_html(dev)}</td>"
            f'<td class="num">{_esc(_fmt_age(dev.last_seen_age_seconds))}</td>'
            f"<td>{pairing}</td>"
            f'<td class="detail-cell">{detail}</td>'
            "</tr>"
        )
    return "".join(rows)


def render_fleet_html(snapshot: Snapshot) -> str:
    """Render the strictly read-only, CSP-locked Fleet Web UI for ``GET /``."""
    ver = _esc(snapshot.version or __version__)
    is_demo = snapshot.authentication == "demo"
    mode_label = "DEMO" if is_demo else "LIVE"
    mode_cls = "pill" if is_demo else "pill ok"
    if is_demo:
        auth_label, auth_cls = "synthetic data", "pill"
    elif snapshot.authentication == "site-psk":
        auth_label, auth_cls = "site PSK", "pill ok"
    else:
        auth_label, auth_cls = "OPEN / unauthenticated", "pill err"

    live = sum(1 for d in snapshot.devices if d.live)
    err_count = sum(1 for d in snapshot.devices if d.live and d.state == "error")
    usb_err_count = sum(
        1
        for d in snapshot.devices
        if d.live
        and d.usb is not None
        and (d.usb.omitted > 0 or d.usb.err_code is not None)
    )
    summary_parts = [f"{len(snapshot.devices)} observed", f"{live} live"]
    if err_count:
        summary_parts.append(f"{err_count} err")
    if usb_err_count:
        summary_parts.append(f"{usb_err_count} usb err")

    interval_ms = max(200, min(60_000, round(snapshot.sample_interval_seconds * 1000)))

    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>Yoke Fleet · v{ver}</title>\n"
        "<style>"
        ":root{color-scheme:light dark;--bg:#f8f7f4;--fg:#17202a;--muted:#5b6470;"
        "--card:#ffffff;--line:#d9dce0;--pill:#e8eefc;--pill-fg:#244d9d;"
        "--warn-bg:#fff3cd;--warn-fg:#7c4d03;--ok-bg:#dcfce7;--ok-fg:#166534;"
        "--err-bg:#fee2e2;--err-fg:#991b1b;--btn:#244d9d;--btn-fg:#ffffff;"
        "--sub-bg:#f2f4f7;}"
        "@media(prefers-color-scheme:dark){:root{--bg:#15191f;--fg:#f3f4f6;"
        "--muted:#9aa4b2;--card:#1b2028;--line:#353d49;--pill:#223354;"
        "--pill-fg:#c6d6ff;--warn-bg:#3b2d0a;--warn-fg:#fde68a;"
        "--ok-bg:#123524;--ok-fg:#86efac;--err-bg:#450a0a;--err-fg:#fca5a5;"
        "--btn:#3b82f6;--btn-fg:#ffffff;--sub-bg:#11151b;}}"
        "*{box-sizing:border-box;}"
        "body{margin:0;padding:20px;background:var(--bg);color:var(--fg);"
        "font:14px/1.45 system-ui,-apple-system,sans-serif;}"
        "main{max-width:1280px;margin:0 auto;}"
        "header{display:flex;flex-wrap:wrap;align-items:center;gap:8px 10px;"
        "margin-bottom:16px;border-bottom:1px solid var(--line);padding-bottom:12px;}"
        "h1{margin:0;font-size:21px;}"
        ".spacer{flex:1;}"
        ".pill{display:inline-block;padding:2px 9px;border-radius:999px;"
        "background:var(--pill);color:var(--pill-fg);font-size:12px;font-weight:600;}"
        ".pill.ok{background:var(--ok-bg);color:var(--ok-fg);}"
        ".pill.warn{background:var(--warn-bg);color:var(--warn-fg);}"
        ".pill.err{background:var(--err-bg);color:var(--err-fg);}"
        ".pill.muted-pill{background:var(--sub-bg);color:var(--muted);}"
        ".pill.kind-usb{background:var(--pill);color:var(--pill-fg);}"
        ".pill.kind-hdmi{background:var(--sub-bg);color:var(--fg);}"
        "section{background:var(--card);border:1px solid var(--line);"
        "border-radius:8px;padding:14px 16px;margin-bottom:14px;}"
        ".alert-banner{background:var(--err-bg);border-color:var(--err-fg);"
        "color:var(--err-fg);}"
        ".alert-banner h2{color:var(--err-fg);}"
        ".alert-banner ul{margin:0;padding-left:18px;}"
        ".hidden{display:none;}"
        "h2{margin:0 0 10px;font-size:12px;text-transform:uppercase;"
        "letter-spacing:.06em;color:var(--muted);}"
        ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));"
        "gap:10px;}"
        ".card{background:var(--bg);border:1px solid var(--line);border-radius:6px;"
        "padding:10px 12px;}"
        ".card-label{font-size:11px;text-transform:uppercase;letter-spacing:.05em;"
        "color:var(--muted);margin-bottom:4px;}"
        ".card-value{font-size:16px;font-weight:600;margin-bottom:4px;}"
        ".card-sub{font-size:12px;color:var(--muted);}"
        ".meter{height:6px;background:var(--line);border-radius:999px;overflow:hidden;"
        "margin:4px 0 6px;}"
        ".meter-fill{height:100%;background:var(--btn);}"
        ".toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;"
        "margin-bottom:10px;}"
        ".toolbar label{font-size:12px;color:var(--muted);display:flex;"
        "align-items:center;gap:6px;}"
        "select,button{padding:5px 10px;border-radius:6px;font:600 12px/1.3 inherit;}"
        "select{border:1px solid var(--line);background:var(--bg);color:var(--fg);}"
        "button{border:1px solid var(--line);background:var(--bg);color:var(--fg);"
        "cursor:pointer;}"
        "button.primary{border:0;background:var(--btn);color:var(--btn-fg);}"
        ".table-wrap{overflow-x:auto;}"
        "table{width:100%;border-collapse:collapse;font-size:13px;}"
        "th,td{text-align:left;padding:7px 8px;border-top:1px solid var(--line);"
        "vertical-align:top;}"
        "thead th{border-top:0;font-size:11px;text-transform:uppercase;"
        "letter-spacing:.05em;color:var(--muted);white-space:nowrap;}"
        "td.num,th.num{text-align:right;white-space:nowrap;}"
        ".detail-cell{max-width:300px;color:var(--muted);font-size:12px;"
        "word-break:break-word;}"
        "code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;}"
        ".muted{color:var(--muted);}"
        ".usb-badge{display:inline-block;padding:2px 7px;border-radius:6px;"
        "font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;"
        "font-weight:600;white-space:nowrap;}"
        ".usb-ok{background:var(--ok-bg);color:var(--ok-fg);}"
        ".usb-warn{background:var(--warn-bg);color:var(--warn-fg);}"
        ".usb-err{background:var(--err-bg);color:var(--err-fg);}"
        ".usb-toggle{padding:1px 6px;font-size:12px;line-height:1.2;margin-right:4px;}"
        ".usb-spacer{display:inline-block;width:24px;}"
        ".usb-chain-row td{background:var(--sub-bg);padding:10px 14px;}"
        ".usb-budget{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;"
        "font-size:12px;font-weight:600;margin-bottom:8px;}"
        ".usb-note{font-size:12px;color:var(--warn-fg);background:var(--warn-bg);"
        "padding:4px 8px;border-radius:4px;margin-bottom:8px;display:inline-block;}"
        ".usb-tree{list-style:none;margin:0;padding-left:18px;}"
        ".usb-tree.root{padding-left:0;}"
        ".usb-tree li{margin:4px 0;}"
        ".usb-node{display:flex;flex-wrap:wrap;align-items:center;gap:6px;"
        "font-size:12px;}"
        ".usb-reason{color:var(--err-fg);font-weight:600;}"
        "footer{font-size:12px;color:var(--muted);margin-top:12px;display:flex;"
        "flex-wrap:wrap;gap:8px 14px;}"
        "a{color:var(--pill-fg);}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        f'<main id="fleet-app" data-interval="{interval_ms}">\n'
        "<header>"
        "<h1>Yoke Fleet</h1>"
        f'<span class="pill" id="version-pill">v{ver}</span>'
        f'<span class="{mode_cls}" id="status-pill">{mode_label}</span>'
        f'<span class="{auth_cls}" id="auth-pill">{auth_label}</span>'
        '<span class="pill muted-pill">READ-ONLY</span>'
        '<span class="spacer"></span>'
        '<span class="muted" id="uptime-text">'
        f"up {_esc(_fmt_uptime(snapshot.uptime_seconds))}</span>"
        "</header>\n"
        f"{_render_usb_alerts_html(snapshot.devices)}\n"
        f"{_render_host_html(snapshot)}\n"
        "<section>"
        '<div class="toolbar">'
        '<h2>Endpoints · <span id="fleet-summary">'
        f"{_esc(' · '.join(summary_parts))}</span></h2>"
        '<span class="spacer"></span>'
        '<label>Sort <select id="sort-select">'
        '<option value="name">name</option>'
        '<option value="type">type</option>'
        '<option value="state">state</option>'
        '<option value="usb">usb</option>'
        '<option value="age">age</option>'
        "</select></label>"
        '<button type="button" id="btn-pause">Pause</button>'
        "</div>"
        '<div class="table-wrap">'
        '<table id="fleet-table">'
        "<thead><tr>"
        "<th>NODE</th><th>NAME</th><th>KIND</th><th>ROLE</th><th>STATE</th>"
        '<th>USB</th><th class="num">AGE</th><th>PAIRING</th><th>DETAIL</th>'
        "</tr></thead>"
        f'<tbody id="fleet-tbody">{_render_fleet_rows_html(snapshot)}</tbody>'
        "</table>"
        "</div>"
        "</section>\n"
        "<footer>"
        "<span>Strictly read-only · Host metrics describe the collector host · "
        "Backend state is not proof of media flow.</span>"
        '<a href="/metrics">Prometheus (/metrics)</a>'
        '<a href="/v1/snapshot">JSON (/v1/snapshot)</a>'
        "</footer>\n"
        "</main>\n"
        '<script src="/assets/fleet.js" defer></script>\n'
        "</body>\n"
        "</html>\n"
    )


FLEET_JS: str = """(function () {
  "use strict";

  const app = document.getElementById("fleet-app");
  const tbody = document.getElementById("fleet-tbody");
  const sortSelect = document.getElementById("sort-select");
  const pauseBtn = document.getElementById("btn-pause");
  const statusPill = document.getElementById("status-pill");
  const versionPill = document.getElementById("version-pill");
  const authPill = document.getElementById("auth-pill");
  const uptimeText = document.getElementById("uptime-text");
  const alertBanner = document.getElementById("usb-alert-banner");
  const fleetSummary = document.getElementById("fleet-summary");
  const hostAssoc = document.getElementById("host-assoc");
  const hostCpuVal = document.getElementById("host-cpu-val");
  const hostCpuBar = document.getElementById("host-cpu-bar");
  const hostCpuSub = document.getElementById("host-cpu-sub");
  const hostMemVal = document.getElementById("host-mem-val");
  const hostMemBar = document.getElementById("host-mem-bar");
  const hostMemSub = document.getElementById("host-mem-sub");
  const hostNicVal = document.getElementById("host-nic-val");
  const hostNicSub = document.getElementById("host-nic-sub");
  const hostTempVal = document.getElementById("host-temp-val");
  const hostObsSub = document.getElementById("host-obs-sub");

  const DROP_VERDICTS = ["bad-sig", "stale", "version", "malformed", "oversize"];
  let paused = false;
  let sortKey = sortSelect ? sortSelect.value : "name";
  let intervalMs = Number(app && app.dataset.interval) || 1000;
  let timerId = null;
  let lastSnapshot = null;
  const expanded = new Set();
  const topoCache = new Map();

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function fmtPct(v) {
    return isFiniteNum(v) ? (100 * v).toFixed(1) + "%" : "unknown";
  }

  function fmtBytes(v) {
    if (!isFiniteNum(v)) return "unknown";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let n = v;
    for (let i = 0; i < units.length; i += 1) {
      if (Math.abs(n) < 1024 || i === units.length - 1) {
        return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
      }
      n /= 1024;
    }
    return String(v);
  }

  function fmtAge(v) {
    if (!isFiniteNum(v)) return "?";
    if (v < 60) return Math.max(0, v).toFixed(1) + "s";
    if (v < 3600) return Math.round(v / 60) + "m";
    return (v / 3600).toFixed(1) + "h";
  }

  function fmtUptime(v) {
    if (!isFiniteNum(v)) return "unknown";
    const mins = Math.floor(Math.max(0, v) / 60);
    const h = String(Math.floor(mins / 60)).padStart(2, "0");
    const m = String(mins % 60).padStart(2, "0");
    return h + ":" + m;
  }

  function usbUtilization(u) {
    if (!u) return 0;
    let best = 0;
    if (u.devices_max > 1) best = Math.max(best, u.devices / u.devices_max);
    if (u.ep_in_max > 0) best = Math.max(best, u.ep_in / u.ep_in_max);
    if (u.ep_out_max > 0) best = Math.max(best, u.ep_out / u.ep_out_max);
    if (u.ifaces_max > 0) best = Math.max(best, u.ifaces / u.ifaces_max);
    return best;
  }

  function usbSeverity(dev) {
    if (dev.kind !== "usb" || !dev.usb) return "none";
    const u = dev.usb;
    if (u.omitted > 0 || u.err_code || dev.state === "error") return "err";
    const util = usbUtilization(u);
    if (util >= 1.0) return "err";
    if (util >= 0.8) return "warn";
    return "ok";
  }

  function compareUsb(a, b) {
    const rank = function (d) {
      if (d.kind !== "usb") return 2;
      return d.usb ? 0 : 1;
    };
    const ra = rank(a);
    const rb = rank(b);
    if (ra !== rb) return ra - rb;
    if (ra === 0) {
      const ua = a.usb;
      const ub = b.usb;
      const probA = (ua.omitted > 0 || ua.err_code || a.state === "error") ? 0 : 1;
      const probB = (ub.omitted > 0 || ub.err_code || b.state === "error") ? 0 : 1;
      if (probA !== probB) return probA - probB;
      if (ub.omitted !== ua.omitted) return ub.omitted - ua.omitted;
      const utilDiff = usbUtilization(ub) - usbUtilization(ua);
      if (Math.abs(utilDiff) > 1e-9) return utilDiff > 0 ? 1 : -1;
      if (ub.devices !== ua.devices) return ub.devices - ua.devices;
    }
    return a.node_id.localeCompare(b.node_id);
  }

  function sortDevices(devices) {
    const copy = devices.slice();
    copy.sort(function (a, b) {
      if (sortKey === "type") {
        return a.kind.localeCompare(b.kind) || a.node_id.localeCompare(b.node_id);
      }
      if (sortKey === "state") {
        return a.state.localeCompare(b.state) || a.node_id.localeCompare(b.node_id);
      }
      if (sortKey === "age") {
        return (a.last_seen_age_seconds - b.last_seen_age_seconds) ||
          a.node_id.localeCompare(b.node_id);
      }
      if (sortKey === "usb") {
        return compareUsb(a, b);
      }
      return String(a.name || "").toLowerCase().localeCompare(
        String(b.name || "").toLowerCase()
      ) || a.node_id.localeCompare(b.node_id);
    });
    return copy;
  }

  function statusClass(status) {
    if (status === "active" || status === "included" || status === "passthrough" ||
        status === "assigned" || status === "configured" || status === "bound") {
      return "pill ok";
    }
    if (status === "pending") return "pill warn";
    if (status === "error" || status === "omitted" || status === "unbound") {
      return "pill err";
    }
    if (status === "hub") return "pill kind-usb";
    return "pill muted-pill";
  }

  function renderUsbAlerts(devices) {
    if (!alertBanner) return;
    clear(alertBanner);
    const items = [];
    devices.forEach(function (dev) {
      if (dev.kind !== "usb") return;
      const u = dev.usb;
      const hasErr = Boolean(u && (u.omitted > 0 || u.err_code));
      if (!hasErr && dev.state !== "error") return;
      const li = el("li");
      li.appendChild(el("strong", "", dev.node_id));
      const parts = [];
      if (u) {
        parts.push(
          u.devices + "/" + u.devices_max + " dev, " +
          u.ep_in + "/" + u.ep_in_max + " IN, " +
          u.ep_out + "/" + u.ep_out_max + " OUT"
        );
        if (u.omitted > 0) parts.push("!" + u.omitted + " omitted");
        if (u.err_code) parts.push("code=" + u.err_code);
      }
      if (dev.driver_detail) parts.push(dev.driver_detail);
      if (parts.length) {
        li.appendChild(document.createTextNode(" · " + parts.join(" · ")));
      }
      items.push(li);
    });
    if (!items.length) {
      alertBanner.classList.add("hidden");
      return;
    }
    alertBanner.classList.remove("hidden");
    alertBanner.appendChild(el("h2", "", "USB Saturation / Error Alert"));
    const ul = el("ul");
    items.forEach(function (li) { ul.appendChild(li); });
    alertBanner.appendChild(ul);
  }

  function renderHost(snap) {
    const host = snap.host || {};
    const cpu = host.cpu || {};
    const mem = host.memory || {};
    const swap = host.swap || {};
    const ifcs = Array.isArray(host.network) ? host.network : [];
    const temps = Array.isArray(host.temperatures) ? host.temperatures : [];

    if (hostAssoc) hostAssoc.textContent = host.node_id || "unassociated";
    if (hostCpuVal) hostCpuVal.textContent = fmtPct(cpu.busy_ratio);
    if (hostCpuBar) {
      const pct = isFiniteNum(cpu.busy_ratio)
        ? Math.round(Math.max(0, Math.min(1, cpu.busy_ratio)) * 100)
        : 0;
      hostCpuBar.style.width = pct + "%";
    }
    if (hostCpuSub) {
      const loadStr = isFiniteNum(cpu.load1) ? cpu.load1.toFixed(2) : "unknown";
      hostCpuSub.textContent =
        "cores " + (cpu.logical_count || "?") + " · load " + loadStr;
    }

    if (hostMemVal) hostMemVal.textContent = fmtPct(mem.used_ratio);
    if (hostMemBar) {
      const pct = isFiniteNum(mem.used_ratio)
        ? Math.round(Math.max(0, Math.min(1, mem.used_ratio)) * 100)
        : 0;
      hostMemBar.style.width = pct + "%";
    }
    if (hostMemSub) {
      hostMemSub.textContent =
        "avail " + fmtBytes(mem.available_bytes) + " / " +
        fmtBytes(mem.total_bytes) + " · swap " + fmtPct(swap.used_ratio);
    }

    let rxRate = ifcs.length ? 0 : null;
    let txRate = ifcs.length ? 0 : null;
    let errTotal = ifcs.length ? 0 : null;
    ifcs.forEach(function (ifc) {
      if (!isFiniteNum(ifc.rx_bytes_per_second)) rxRate = null;
      else if (rxRate !== null) rxRate += ifc.rx_bytes_per_second;
      if (!isFiniteNum(ifc.tx_bytes_per_second)) txRate = null;
      else if (txRate !== null) txRate += ifc.tx_bytes_per_second;
      ["rx_errors", "tx_errors", "rx_dropped", "tx_dropped"].forEach(function (k) {
        if (!isFiniteNum(ifc[k])) errTotal = null;
        else if (errTotal !== null) errTotal += ifc[k];
      });
    });
    if (hostNicVal) {
      hostNicVal.textContent =
        "RX " + fmtBytes(rxRate) + "/s · TX " + fmtBytes(txRate) + "/s";
    }
    if (hostNicSub) {
      hostNicSub.textContent =
        ifcs.length + " interface(s) · err/drop " +
        (errTotal === null ? "unknown" : String(Math.round(errTotal)));
    }

    const knownTemps = temps
      .map(function (t) { return t.celsius; })
      .filter(isFiniteNum);
    if (hostTempVal) {
      hostTempVal.textContent = knownTemps.length
        ? Math.max.apply(null, knownTemps).toFixed(1) + " °C"
        : "unknown";
    }
    if (hostObsSub) {
      clear(hostObsSub);
      const obs = snap.observer || {};
      hostObsSub.appendChild(document.createTextNode(
        "host up " + fmtUptime(host.uptime_seconds) + " · ok=" + (obs.ok || 0) + " "
      ));
      const drops = DROP_VERDICTS
        .filter(function (k) { return (obs[k] || 0) > 0; })
        .map(function (k) { return k + "=" + obs[k]; });
      if (drops.length) {
        hostObsSub.appendChild(el("span", "pill err", "drops: " + drops.join(", ")));
      } else {
        hostObsSub.appendChild(el("span", "pill ok", "0 drops"));
      }
    }
  }

  function renderUsbTreeList(nodes, isRoot) {
    const ul = el("ul", isRoot ? "usb-tree root" : "usb-tree");
    nodes.forEach(function (node) {
      const li = el("li");
      const row = el("div", "usb-node");
      row.appendChild(el("code", "", node.busid || "?"));
      const st = String(node.status || (node.is_hub ? "hub" : "?"));
      const stLabel = (!node.is_hub && typeof node.lane === "number")
        ? st.toUpperCase() + " L" + node.lane
        : st.toUpperCase();
      row.appendChild(el("span", statusClass(st.toLowerCase()), stLabel));
      const nameParts = [node.manufacturer, node.product_name].filter(Boolean);
      const label = nameParts.join(" ") || (node.is_hub ? "USB Hub" : "USB Device");
      row.appendChild(el("span", "", label));
      if (node.vendor && node.product) {
        row.appendChild(el("code", "muted", node.vendor + ":" + node.product));
      }
      const meta = [];
      if (node.speed && node.speed !== "unknown") meta.push(node.speed);
      if (Array.isArray(node.lanes) && node.lanes.length > 1) {
        const laneBits = node.lanes.map(function (ln, idx) {
          const lnum = typeof ln.lane === "number" ? ln.lane : idx;
          return "L" + lnum + ":" + (ln.devices || 0) + "/" +
            (typeof ln.devices_max === "number" ? ln.devices_max : 8);
        });
        meta.push(node.lanes.length + " lanes " + laneBits.join(" "));
      }
      if (!node.is_hub) {
        meta.push(
          (node.ifaces || 0) + "if " + (node.ep_in || 0) + "IN " +
            (node.ep_out || 0) + "OUT"
        );
      }
      if (meta.length) {
        row.appendChild(el("span", "muted", "[" + meta.join(" · ") + "]"));
      }
      if (node.reason || node.err_code) {
        const why = node.reason || node.err_code;
        row.appendChild(el("span", "usb-reason", "-- " + why));
      }
      li.appendChild(row);
      if (Array.isArray(node.children) && node.children.length) {
        li.appendChild(renderUsbTreeList(node.children, false));
      }
      ul.appendChild(li);
    });
    return ul;
  }

  function renderChainCell(td, dev) {
    const entry = topoCache.get(dev.node_id);
    if (!entry || (entry.loading && !entry.data)) {
      td.appendChild(el("div", "muted", "Loading USB device chain..."));
      return;
    }
    const topo = entry.data;
    const summary = (topo && topo.summary) || dev.usb;
    if (summary) {
      let line =
        "USB Budget: " + summary.devices + "/" + summary.devices_max + " dev · " +
        summary.ep_in + "/" + summary.ep_in_max + " IN · " +
        summary.ep_out + "/" + summary.ep_out_max + " OUT · " +
        summary.ifaces + "/" + summary.ifaces_max + " ifaces";
      if (summary.config_bytes > 0 && summary.config_bytes_max > 0) {
        line += " · " + summary.config_bytes + "/" + summary.config_bytes_max + "B";
      }
      if (summary.omitted > 0) {
        line += " [!" + summary.omitted + " omitted" +
          (summary.err_code ? ": " + summary.err_code : "") + "]";
      } else if (summary.err_code) {
        line += " [err: " + summary.err_code + "]";
      }
      td.appendChild(el("div", "usb-budget", line));
    }
    if ((topo && topo.source === "ywp-fallback") || entry.error) {
      const note = entry.error
        ? "Admin :9755 unavailable (" + entry.error + ") — showing YWP/1 summary."
        : "Box admin :9755 unreachable — showing YWP/1 summary.";
      td.appendChild(el("div", "usb-note", note));
    }
    if (topo && Array.isArray(topo.roots) && topo.roots.length) {
      td.appendChild(renderUsbTreeList(topo.roots, true));
    } else if (!entry.error && (!topo || topo.source !== "ywp-fallback")) {
      td.appendChild(el("div", "muted", "(no USB devices attached)"));
    }
    if (topo && Array.isArray(topo.errors) && topo.errors.length) {
      topo.errors.forEach(function (err) {
        const msg = "Error [" + (err.err_code || "other") + "] " +
          (err.busid || "") + ": " + (err.message || "");
        td.appendChild(el("div", "usb-reason", msg.trim()));
      });
    }
  }

  async function fetchTopology(nodeId) {
    const prev = topoCache.get(nodeId) || {};
    topoCache.set(nodeId, {
      data: prev.data || null,
      error: prev.error || null,
      loading: true,
      fetchedAt: prev.fetchedAt || 0
    });
    try {
      const resp = await fetch(
        "/v1/usb/topology?node_id=" + encodeURIComponent(nodeId),
        { cache: "no-store" }
      );
      if (!resp.ok) {
        throw new Error("HTTP " + resp.status);
      }
      const data = await resp.json();
      topoCache.set(nodeId, {
        data: data,
        error: null,
        loading: false,
        fetchedAt: Date.now()
      });
    } catch (err) {
      topoCache.set(nodeId, {
        data: prev.data || null,
        error: err && err.message ? err.message : "fetch failed",
        loading: false,
        fetchedAt: Date.now()
      });
    }
    if (lastSnapshot) renderTable(lastSnapshot);
  }

  function renderTable(snap) {
    if (!tbody) return;
    clear(tbody);
    const devices = sortDevices(Array.isArray(snap.devices) ? snap.devices : []);
    if (!devices.length) {
      const tr = el("tr");
      const td = el("td", "muted", "Waiting for endpoint announcements...");
      td.colSpan = 9;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    const attached = new Map();
    devices.forEach(function (d) {
      if (d.role === "consumer" && d.pairing_producer) {
        const list = attached.get(d.pairing_producer) || [];
        list.push(d.node_id);
        attached.set(d.pairing_producer, list);
      }
    });
    attached.forEach(function (list) { list.sort(); });

    devices.forEach(function (dev) {
      const tr = el("tr");
      tr.dataset.nodeId = dev.node_id;

      const tdNode = el("td");
      if (dev.kind === "usb") {
        const isOpen = expanded.has(dev.node_id);
        const btn = el("button", "usb-toggle", isOpen ? "▾" : "▸");
        btn.type = "button";
        btn.dataset.usbToggle = dev.node_id;
        btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
        btn.title = "Toggle USB device chain";
        tdNode.appendChild(btn);
      } else {
        tdNode.appendChild(el("span", "usb-spacer"));
      }
      tdNode.appendChild(el("code", "", dev.node_id));
      tr.appendChild(tdNode);

      tr.appendChild(el("td", "", dev.name || ""));

      const tdKind = el("td");
      tdKind.appendChild(
        el("span", "pill kind-" + dev.kind, String(dev.kind || "").toUpperCase())
      );
      tr.appendChild(tdKind);

      tr.appendChild(el("td", "", dev.role || ""));

      const st = dev.live ? dev.state : "stale";
      const tdState = el("td");
      tdState.appendChild(el("span", statusClass(st), st));
      tr.appendChild(tdState);

      const tdUsb = el("td");
      if (dev.kind !== "usb") {
        tdUsb.appendChild(el("span", "muted", "—"));
      } else if (!dev.usb) {
        tdUsb.appendChild(el("span", "muted", "?"));
      } else {
        const u = dev.usb;
        const sev = usbSeverity(dev);
        const label =
          u.devices + "/" + u.devices_max + " dev · " +
          u.ep_in + "/" + u.ep_in_max + " IN · " +
          u.ep_out + "/" + u.ep_out_max + " OUT";
        tdUsb.appendChild(el("span", "usb-badge usb-" + sev, label));
        if (u.omitted > 0) {
          tdUsb.appendChild(document.createTextNode(" "));
          tdUsb.appendChild(
            el("span", "pill err", "!" + u.omitted + " omitted" +
              (u.err_code ? " " + u.err_code : ""))
          );
        } else if (u.err_code) {
          tdUsb.appendChild(document.createTextNode(" "));
          tdUsb.appendChild(el("span", "pill err", u.err_code));
        }
      }
      tr.appendChild(tdUsb);

      tr.appendChild(el("td", "num", fmtAge(dev.last_seen_age_seconds)));

      const tdPair = el("td");
      if (dev.role === "consumer") {
        if (dev.pairing_producer) {
          tdPair.textContent = "→ " + dev.pairing_producer;
        } else {
          tdPair.appendChild(el("span", "muted", "unpaired"));
        }
      } else {
        const peers = attached.get(dev.node_id) || [];
        if (peers.length) {
          tdPair.textContent = "← " + peers.join(", ");
        } else {
          tdPair.appendChild(el("span", "muted", "source"));
        }
      }
      tr.appendChild(tdPair);

      tr.appendChild(el("td", "detail-cell", dev.driver_detail || ""));
      tbody.appendChild(tr);

      if (dev.kind === "usb" && expanded.has(dev.node_id)) {
        const subTr = el("tr", "usb-chain-row");
        const subTd = el("td");
        subTd.colSpan = 9;
        renderChainCell(subTd, dev);
        subTr.appendChild(subTd);
        tbody.appendChild(subTr);
      }
    });
  }

  function renderSnapshot(snap) {
    lastSnapshot = snap;
    if (versionPill && snap.version) versionPill.textContent = "v" + snap.version;
    if (uptimeText) uptimeText.textContent = "up " + fmtUptime(snap.uptime_seconds);
    const isDemo = snap.authentication === "demo";
    if (statusPill) {
      if (paused) {
        statusPill.className = "pill warn";
        statusPill.textContent = isDemo ? "DEMO / PAUSED" : "PAUSED";
      } else {
        statusPill.className = isDemo ? "pill" : "pill ok";
        statusPill.textContent = isDemo ? "DEMO" : "LIVE";
      }
    }
    if (authPill) {
      if (isDemo) {
        authPill.className = "pill";
        authPill.textContent = "synthetic data";
      } else if (snap.authentication === "site-psk") {
        authPill.className = "pill ok";
        authPill.textContent = "site PSK";
      } else {
        authPill.className = "pill err";
        authPill.textContent = "OPEN / unauthenticated";
      }
    }
    const devices = Array.isArray(snap.devices) ? snap.devices : [];
    const live = devices.filter(function (d) { return d.live; }).length;
    const errCount = devices.filter(function (d) {
      return d.live && d.state === "error";
    }).length;
    const usbErrCount = devices.filter(function (d) {
      return d.live && d.usb && (d.usb.omitted > 0 || d.usb.err_code);
    }).length;
    if (fleetSummary) {
      const parts = [devices.length + " observed", live + " live"];
      if (errCount) parts.push(errCount + " err");
      if (usbErrCount) parts.push(usbErrCount + " usb err");
      fleetSummary.textContent = parts.join(" · ");
    }
    renderUsbAlerts(devices);
    renderHost(snap);
    renderTable(snap);

    const now = Date.now();
    expanded.forEach(function (nodeId) {
      const dev = devices.find(function (d) {
        return d.node_id === nodeId && d.kind === "usb";
      });
      if (!dev) return;
      const entry = topoCache.get(nodeId);
      if (!entry || (!entry.loading && now - entry.fetchedAt >= 2000)) {
        fetchTopology(nodeId);
      }
    });
  }

  async function poll() {
    if (paused) return;
    try {
      const resp = await fetch("/v1/snapshot", { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const snap = await resp.json();
      if (isFiniteNum(snap.sample_interval_seconds)) {
        intervalMs = Math.max(
          200,
          Math.min(60000, Math.round(snap.sample_interval_seconds * 1000))
        );
      }
      renderSnapshot(snap);
    } catch (_err) {
      if (statusPill) {
        statusPill.className = "pill err";
        statusPill.textContent = "DISCONNECTED / CACHED";
      }
    }
    if (!paused) {
      timerId = window.setTimeout(poll, intervalMs);
    }
  }

  if (tbody) {
    tbody.addEventListener("click", function (ev) {
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const btn = target.closest("[data-usb-toggle]");
      if (!btn) return;
      const nodeId = btn.getAttribute("data-usb-toggle");
      if (!nodeId) return;
      if (expanded.has(nodeId)) {
        expanded.delete(nodeId);
        if (lastSnapshot) renderTable(lastSnapshot);
      } else {
        expanded.add(nodeId);
        if (lastSnapshot) renderTable(lastSnapshot);
        fetchTopology(nodeId);
      }
    });
  }

  if (sortSelect) {
    sortSelect.addEventListener("change", function () {
      sortKey = sortSelect.value;
      if (lastSnapshot) renderTable(lastSnapshot);
    });
  }

  if (pauseBtn) {
    pauseBtn.addEventListener("click", function () {
      paused = !paused;
      pauseBtn.textContent = paused ? "Resume" : "Pause";
      if (paused) {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
        if (lastSnapshot) renderSnapshot(lastSnapshot);
      } else {
        poll();
      }
    });
  }

  poll();
})();
"""
