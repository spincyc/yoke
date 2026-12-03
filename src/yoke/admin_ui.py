"""Zero-dependency HTML dashboard and static JS bundle for ``yoke-admin`` (ADR 0036).

Security invariants:
- Strict CSP: ``default-src 'self'; style-src 'unsafe-inline'; base-uri 'none';
  form-action 'self'`` (zero inline ``<script>`` tags, zero external CDNs).
- Every server-rendered dynamic value is HTML-escaped.
- Secrets (site PSK, setup PIN, session tokens, password hashes) are NEVER
  rendered into HTML or JSON responses.
- Every mutating browser ``fetch()`` sends ``X-Yoke-CSRF: 1`` and same-origin
  credentials.
"""

from __future__ import annotations

import html
from typing import Any

from yoke import __version__

HTML_CSP = (
    "default-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'"
)
JS_CONTENT_TYPE = "application/javascript; charset=utf-8"


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _safe_int(value: object, default: int = 0) -> int:
    return value if type(value) is int else default


def _capacity_pill_class(
    used: int,
    limit: int,
    *,
    force_err: bool = False,
    allow_single_full: bool = False,
) -> str:
    if force_err:
        return "pill err"
    if allow_single_full and limit == 1:
        return "pill ok" if used == 1 else "pill"
    if limit > 0 and used >= limit:
        return "pill err"
    if limit > 0 and used * 5 >= limit * 4:
        return "pill warn"
    return "pill"


def _node_status_pill_class(status_raw: str, err_code: object) -> str:
    low = status_raw.lower()
    if low in {"omitted", "unbound", "error", "rejected", "unavailable"} or bool(
        err_code
    ):
        return "pill err"
    if low in {
        "included",
        "passthrough",
        "assigned",
        "bound",
        "configured",
        "presenting",
        "attached",
    }:
        return "pill ok"
    return "pill"


def _render_usb_node_html(node: dict[str, Any], *, depth: int = 0) -> str:
    if depth > 16:
        return ""
    busid = _esc(node.get("busid") or "?")
    is_hub = bool(node.get("is_hub", False))
    status_raw = str(node.get("status") or ("hub" if is_hub else "unknown"))
    err_code = node.get("err_code")
    pill_cls = _node_status_pill_class(status_raw, err_code)
    lane = node.get("lane")
    status_tag = (
        f"{status_raw.upper()} L{lane}"
        if type(lane) is int and not is_hub
        else status_raw.upper()
    )
    status_label = _esc(f"[{status_tag}]")

    mfr = str(node.get("manufacturer") or "").strip()
    prod = str(node.get("product_name") or "").strip()
    label = _esc(
        " ".join(p for p in (mfr, prod) if p) or ("USB Hub" if is_hub else "USB Device")
    )

    vendor = str(node.get("vendor") or "").strip()
    product = str(node.get("product") or "").strip()
    vidpid_html = (
        f'<code class="usb-meta">{_esc(vendor)}:{_esc(product)}</code>'
        if vendor and product
        else ""
    )

    meta_parts: list[str] = []
    speed = str(node.get("speed") or "").strip()
    if speed and speed != "unknown":
        meta_parts.append(_esc(speed))
    mode = str(node.get("mode") or "").strip()
    if mode:
        meta_parts.append(f"mode={_esc(mode)}")
    lanes = node.get("lanes")
    if isinstance(lanes, list) and len(lanes) > 1:
        lane_bits = [
            f"L{_safe_int(ln.get('lane'), i)}:{_safe_int(ln.get('devices'), 0)}/"
            f"{_safe_int(ln.get('devices_max'), 8)}"
            for i, ln in enumerate(lanes)
            if isinstance(ln, dict)
        ]
        if lane_bits:
            meta_parts.append(f"{len(lanes)} lanes ({_esc(' '.join(lane_bits))})")
    ifaces = _safe_int(node.get("ifaces"), 0)
    ep_in = _safe_int(node.get("ep_in"), 0)
    ep_out = _safe_int(node.get("ep_out"), 0)
    if not is_hub or node.get("device_class") == "udc" or ifaces or ep_in or ep_out:
        meta_parts.append(f"{ifaces} ifaces · {ep_in} IN / {ep_out} OUT EPs")
    meta_html = (
        f'<span class="usb-meta">{" · ".join(meta_parts)}</span>' if meta_parts else ""
    )

    reason_raw = node.get("reason")
    reason_text = reason_raw.strip() if isinstance(reason_raw, str) else ""
    err_text = err_code.strip() if isinstance(err_code, str) else ""
    reason_html = ""
    if err_text and reason_text:
        reason_html = (
            f'<div class="usb-reason">{_esc(err_text)}: {_esc(reason_text)}</div>'
        )
    elif reason_text:
        reason_html = f'<div class="usb-reason">{_esc(reason_text)}</div>'
    elif err_text:
        reason_html = f'<div class="usb-reason">{_esc(err_text)}</div>'

    children = node.get("children")
    children_html = ""
    if isinstance(children, list) and children:
        items = "".join(
            _render_usb_node_html(child, depth=depth + 1)
            for child in children
            if isinstance(child, dict)
        )
        if items:
            children_html = f'<ul class="usb-nodes">{items}</ul>'

    return (
        '<li class="usb-node">'
        '<div class="usb-node-row">'
        f"<code>{busid}</code>"
        f'<span class="{pill_cls}">{status_label}</span>'
        f"<span>{label}</span>"
        f"{vidpid_html}{meta_html}"
        "</div>"
        f"{reason_html}{children_html}"
        "</li>"
    )


def _render_usb_topology_body_html(topology: dict[str, Any] | None) -> str:
    if not isinstance(topology, dict):
        return (
            '<p class="muted">'
            "USB topology unavailable; click Refresh USB to query live state.</p>"
        )

    raw_summary = topology.get("summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    devices = _safe_int(summary.get("devices"), 0)
    devices_max = _safe_int(summary.get("devices_max"), 0)
    omitted = _safe_int(summary.get("omitted"), 0)
    ep_in = _safe_int(summary.get("ep_in"), 0)
    ep_in_max = _safe_int(summary.get("ep_in_max"), 0)
    ep_out = _safe_int(summary.get("ep_out"), 0)
    ep_out_max = _safe_int(summary.get("ep_out_max"), 0)
    ifaces = _safe_int(summary.get("ifaces"), 0)
    ifaces_max = _safe_int(summary.get("ifaces_max"), 0)
    cfg_bytes = _safe_int(summary.get("config_bytes"), 0)
    cfg_max = _safe_int(summary.get("config_bytes_max"), 0)
    raw_err = summary.get("err_code")
    err_code = raw_err.strip() if isinstance(raw_err, str) and raw_err.strip() else ""

    dev_cls = _capacity_pill_class(
        devices,
        devices_max,
        force_err=err_code == "max_devices",
        allow_single_full=True,
    )
    in_cls = _capacity_pill_class(ep_in, ep_in_max, force_err=err_code == "ep_in_full")
    out_cls = _capacity_pill_class(
        ep_out, ep_out_max, force_err=err_code == "ep_out_full"
    )
    if_cls = _capacity_pill_class(
        ifaces, ifaces_max, force_err=err_code == "max_ifaces"
    )
    pills = [
        f'<span class="{dev_cls}">Devices {devices}/{devices_max}</span>',
        f'<span class="{in_cls}">IN EP {ep_in}/{ep_in_max}</span>',
        f'<span class="{out_cls}">OUT EP {ep_out}/{ep_out_max}</span>',
        f'<span class="{if_cls}">Ifaces {ifaces}/{ifaces_max}</span>',
    ]
    if cfg_bytes > 0 and cfg_max > 0:
        cfg_cls = _capacity_pill_class(
            cfg_bytes, cfg_max, force_err=err_code == "config_too_large"
        )
        pills.append(f'<span class="{cfg_cls}">Config {cfg_bytes}/{cfg_max}B</span>')
    omitted_cls = "pill err" if omitted > 0 else ("pill ok" if not err_code else "pill")
    pills.append(f'<span class="{omitted_cls}">Omitted: {omitted}</span>')
    if err_code:
        pills.append(f'<span class="pill err">Error: {_esc(err_code)}</span>')

    err_items: list[str] = []
    raw_errors = topology.get("errors")
    if isinstance(raw_errors, list):
        for entry in raw_errors:
            if not isinstance(entry, dict):
                continue
            e_busid = _esc(entry.get("busid") or "usb")
            e_code = _esc(entry.get("err_code") or "other")
            e_msg = _esc(entry.get("message") or e_code)
            err_items.append(
                f'<li><code>{e_busid}</code> <span class="pill err">{e_code}</span> '
                f"{e_msg}</li>"
            )
    if not err_items and err_code:
        e_msg = _esc(summary.get("error") or err_code)
        err_items.append(
            f'<li><span class="pill err">{_esc(err_code)}</span> {e_msg}</li>'
        )
    alert_html = (
        '<div class="usb-alert" role="alert"><strong>Active USB Errors</strong>'
        f"<ul>{''.join(err_items)}</ul></div>"
        if err_items
        else ""
    )

    role_label = _esc(topology.get("role") or "usb")
    raw_roots = topology.get("roots")
    root_items = (
        "".join(
            _render_usb_node_html(root) for root in raw_roots if isinstance(root, dict)
        )
        if isinstance(raw_roots, list)
        else ""
    )
    tree_inner = (
        f'<ul class="usb-nodes">{root_items}</ul>'
        if root_items
        else '<p class="muted">No USB devices attached.</p>'
    )
    details_html = (
        '<details class="usb-tree" open>'
        f"<summary>USB Device Chain ({role_label})</summary>"
        f"{tree_inner}</details>"
    )
    return f'<div class="usb-summary">{"".join(pills)}</div>{alert_html}{details_html}'


def render_admin_status_html(
    payload: dict[str, Any],
    *,
    usb_topology: dict[str, Any] | None = None,
) -> bytes:
    """Render the CSP-locked household management and status dashboard for ``GET /``."""
    esc = _esc

    hostname = esc(payload.get("hostname") or "yoke-endpoint")
    yoke_ver = esc(payload.get("yoke_version") or __version__)
    fw_ver_raw = payload.get("firmware_version")
    fw_ver = esc(fw_ver_raw) if fw_ver_raw else "n/a"
    mode = esc(payload.get("mode") or "unknown")
    role = esc(payload.get("role") or "unprovisioned")
    auth = esc(payload.get("authentication") or "unknown")
    setup_mode = bool(payload.get("setup_mode", False))
    signed_ota_open = bool(payload.get("signed_firmware_open", False))
    password_configured = bool(payload.get("password_configured", False))
    presence_active = bool(payload.get("presence_active", False))
    channel_configured = bool(payload.get("release_channel_configured", False))
    health = payload.get("health_confirmed")
    health_label = (
        "confirmed" if health is True else ("pending" if health is False else "n/a")
    )
    busy_label = (
        esc(payload.get("operation") or "busy") if payload.get("busy") else "idle"
    )

    def row(label: str, value_html: str) -> str:
        return f"<tr><th>{label}</th><td>{value_html}</td></tr>"

    endpoint = payload.get("endpoint")
    ep_node_id = ""
    ep_name = ""
    ep_iface = ""
    ep_host = ""
    if isinstance(endpoint, dict):
        if "error" in endpoint:
            endpoint_rows = row("Status", f"Error: {esc(endpoint['error'])}")
        else:
            ep_node_id = esc(endpoint.get("node_id") or "")
            ep_name = esc(endpoint.get("name") or "")
            ep_iface = esc(endpoint.get("interface") or "")
            ep_host = esc(endpoint.get("host") or "")
            pairing = endpoint.get("pairing")
            pair_text = "unpaired"
            if isinstance(pairing, dict) and pairing.get("producer"):
                pair_text = str(pairing["producer"])
            role_kind = (
                f"{esc(endpoint.get('role', '?'))} / {esc(endpoint.get('kind', '?'))}"
            )
            endpoint_rows = "".join(
                [
                    row("Node ID", f"<code>{ep_node_id or '?'}</code>"),
                    row("Name", ep_name or "?"),
                    row("Role / Kind", role_kind),
                    row("Interface", f"<code>{ep_iface or '?'}</code>"),
                    row("Pairing", f"<code>{esc(pair_text)}</code>"),
                ]
            )
    else:
        endpoint_rows = row("Status", "Not configured")

    update_rows: list[str] = []
    rauc = payload.get("rauc")
    if isinstance(rauc, dict):
        if "error" in rauc:
            update_rows.append(row("RAUC", f"Error: {esc(rauc['error'])}"))
        else:
            booted = esc(rauc.get("booted", "?"))
            primary = esc(rauc.get("boot_primary", "?"))
            update_rows.append(
                row(
                    "Booted / Primary",
                    f"<code>{booted}</code> / <code>{primary}</code>",
                )
            )
            slots = rauc.get("slots")
            if isinstance(slots, dict):
                for name in sorted(slots):
                    info = slots[name]
                    if isinstance(info, dict):
                        slot_dev = esc(info.get("slot", "?"))
                        slot_st = esc(info.get("state", "?"))
                        boot_st = esc(info.get("boot_status", "?"))
                        update_rows.append(
                            row(
                                f"Slot {esc(name)}",
                                f"<code>{slot_dev}</code> ({slot_st}, boot={boot_st})",
                            )
                        )
    updater = payload.get("updater")
    if isinstance(updater, dict):
        if "error" in updater:
            update_rows.append(row("Updater", f"Error: {esc(updater['error'])}"))
        else:
            state = updater.get("state")
            phase = state.get("phase", "?") if isinstance(state, dict) else "?"
            current_rel = esc(updater.get("current", "?"))
            update_rows.append(
                row(
                    "Current release",
                    f"<code>{current_rel}</code> (phase: {esc(phase)})",
                )
            )
    if not update_rows:
        update_rows.append(row("Updater", "No slot/release status reported"))

    slots_html = "".join(update_rows)

    setup_badge = '<span class="pill warn">Setup needed</span>' if setup_mode else ""
    presence_badge = (
        '<span class="pill ok">Presence unlocked</span>' if presence_active else ""
    )
    signed_note = (
        "Signed .raucb upgrades are verified by the RAUC keyring and anti-rollback "
        "floor (no site PSK required)."
        if signed_ota_open
        else "Signed .raucb upload requires operator sign-in or site PSK."
    )

    pull_btn = (
        '<button type="button" id="btn-pull-fw">'
        "Check &amp; Pull Signed Release</button>"
        if channel_configured
        else ""
    )

    setup_section = ""
    if setup_mode:
        setup_section = (
            '<section id="setup-panel"><h2>First-Boot Setup</h2>'
            '<p class="muted">This box is unprovisioned. Either enroll it from an '
            "existing Yoke box using its 8-digit setup PIN (in "
            "<code>/run/yoke-admin/setup-pin</code>), or initialize a brand-new "
            "Yoke site below after unlocking physical presence "
            "(<code>yoke admin unlock</code>).</p>"
            '<form id="form-setup-init">'
            '<div class="grid">'
            '<label>Role<select name="role">'
            '<option value="computer">Computer (USB gadget)</option>'
            '<option value="device">Device (USB/IP producer)</option>'
            "</select></label>"
            "<label>Node ID"
            '<input name="node_id" placeholder="desk-usb" required></label>'
            '<label>Display Name<input name="name" placeholder="Desk USB"></label>'
            "<label>Household Passphrase (min 8 chars)"
            '<input type="password" name="passphrase" minlength="8" required></label>'
            "<label>USB Bus IDs (device role, comma-separated or auto)"
            '<input name="busids" value="auto"></label>'
            "</div>"
            '<div class="actions">'
            '<button type="submit">Initialize New Site</button>'
            "</div>"
            "</form></section>\n"
        )

    auth_panel_note = (
        "Sign in with your household passphrase to rename, enroll new boxes, or reboot."
        if password_configured
        else "No household passphrase set yet; unlock presence locally or use site PSK."
    )

    usb_body_html = _render_usb_topology_body_html(usb_topology)

    doc = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{hostname} · Yoke v{yoke_ver}</title>\n"
        "<style>"
        ":root{color-scheme:light dark;--bg:#f8f7f4;--fg:#17202a;--muted:#5b6470;"
        "--card:#ffffff;--line:#d9dce0;--pill:#e8eefc;--pill-fg:#244d9d;"
        "--warn-bg:#fff3cd;--warn-fg:#7c4d03;--ok-bg:#dcfce7;--ok-fg:#166534;"
        "--err-bg:#fee2e2;--err-fg:#991b1b;--err-line:#fca5a5;"
        "--btn:#244d9d;--btn-fg:#ffffff;}"
        "@media(prefers-color-scheme:dark){:root{--bg:#15191f;--fg:#f3f4f6;"
        "--muted:#9aa4b2;--card:#1b2028;--line:#353d49;--pill:#223354;"
        "--pill-fg:#c6d6ff;--warn-bg:#3b2d0a;--warn-fg:#fde68a;"
        "--ok-bg:#123524;--ok-fg:#86efac;--err-bg:#3f1515;--err-fg:#fca5a5;"
        "--err-line:#7f1d1d;--btn:#3b82f6;--btn-fg:#ffffff;}}"
        "body{margin:0;padding:24px;background:var(--bg);color:var(--fg);"
        "font:15px/1.5 system-ui,-apple-system,sans-serif;}"
        "main{max-width:780px;margin:0 auto;}"
        "header{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px 12px;"
        "margin-bottom:20px;border-bottom:1px solid var(--line);padding-bottom:14px;}"
        "h1{margin:0;font-size:22px;}"
        ".pill{display:inline-block;padding:2px 9px;border-radius:999px;"
        "background:var(--pill);color:var(--pill-fg);font-size:12px;font-weight:600;}"
        ".pill.warn{background:var(--warn-bg);color:var(--warn-fg);}"
        ".pill.ok{background:var(--ok-bg);color:var(--ok-fg);}"
        ".pill.err{background:var(--err-bg);color:var(--err-fg);}"
        "section{background:var(--card);border:1px solid var(--line);"
        "border-radius:8px;padding:14px 18px;margin-bottom:16px;}"
        "h2{margin:0 0 10px;font-size:13px;text-transform:uppercase;"
        "letter-spacing:.06em;color:var(--muted);}"
        "table{width:100%;border-collapse:collapse;}"
        "th,td{text-align:left;padding:6px 0;border-top:1px solid var(--line);"
        "vertical-align:top;}"
        "tr:first-child th,tr:first-child td{border-top:0;}"
        "th{width:34%;color:var(--muted);font-weight:500;padding-right:12px;}"
        "code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:13px;}"
        ".muted{color:var(--muted);font-size:13px;margin:0 0 10px;}"
        ".usb-head{display:flex;justify-content:space-between;align-items:center;"
        "gap:8px;margin-bottom:10px;}"
        ".usb-head h2{margin:0;}"
        ".usb-summary{display:flex;flex-wrap:wrap;gap:6px 8px;margin-bottom:10px;}"
        ".usb-alert{padding:10px 12px;border-radius:6px;margin-bottom:10px;"
        "background:var(--err-bg);color:var(--err-fg);border:1px solid var(--err-line);"
        "font-size:13px;}"
        ".usb-alert ul{margin:6px 0 0;padding-left:18px;}"
        ".usb-alert li{margin:2px 0;}"
        "details.usb-tree{margin-top:6px;}"
        "details.usb-tree>summary{cursor:pointer;font-size:13px;font-weight:600;"
        "color:var(--muted);padding:4px 0;}"
        "ul.usb-nodes{list-style:none;margin:6px 0 0;padding-left:0;}"
        "ul.usb-nodes ul.usb-nodes{margin:4px 0 0 18px;padding-left:12px;"
        "border-left:1px solid var(--line);}"
        ".usb-node{padding:5px 0;font-size:13px;}"
        ".usb-node-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px;}"
        ".usb-meta{color:var(--muted);font-size:12px;}"
        ".usb-reason{color:var(--err-fg);font-size:12px;margin-top:2px;}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));"
        "gap:10px 14px;margin-bottom:10px;}"
        "label{display:flex;flex-direction:column;gap:4px;font-size:13px;"
        "color:var(--muted);}"
        "input,select{padding:7px 9px;border:1px solid var(--line);border-radius:6px;"
        "background:var(--bg);color:var(--fg);font:inherit;}"
        ".actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:8px;}"
        "button{padding:7px 14px;border:0;border-radius:6px;background:var(--btn);"
        "color:var(--btn-fg);font:600 13px/1.3 inherit;cursor:pointer;}"
        "button.secondary{background:transparent;color:var(--fg);"
        "border:1px solid var(--line);}"
        "#flash-msg{padding:10px 14px;border-radius:6px;margin-bottom:14px;"
        "border:1px solid var(--line);display:none;white-space:pre-wrap;"
        "font-size:13px;}"
        "footer{font-size:12px;color:var(--muted);margin-top:18px;}"
        "a{color:var(--pill-fg);}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<main>\n"
        "<header>"
        f"<h1>{hostname}</h1>"
        f'<span class="pill">Yoke v{yoke_ver}</span>'
        f'<span class="pill">Firmware {fw_ver}</span>'
        f'<span class="pill">{role}</span>'
        f"{setup_badge}{presence_badge}"
        "</header>\n"
        '<div id="flash-msg" role="status"></div>\n'
        f"{setup_section}"
        "<section><h2>System</h2><table>"
        f"{row('Yoke version', f'<code>v{yoke_ver}</code>')}"
        f"{row('Firmware version', f'<code>{fw_ver}</code>')}"
        f"{row('Update mode', f'<code>{mode}</code>')}"
        f"{row('Health', f'{health_label} ({busy_label})')}"
        f"{row('Admin auth', f'<code>{auth}</code>')}"
        "</table></section>\n"
        f"<section><h2>Endpoint</h2><table>{endpoint_rows}</table></section>\n"
        '<section class="card" id="usb-topology-card">'
        '<div class="usb-head">'
        "<h2>USB Resources &amp; Device Chain</h2>"
        '<button type="button" id="btn-refresh-usb" class="secondary">'
        "Refresh USB</button>"
        "</div>"
        f'<div id="usb-topology-body">{usb_body_html}</div>'
        "</section>\n"
        f"<section><h2>Firmware / Slots</h2><table>{slots_html}</table></section>\n"
        "<section><h2>Firmware Upgrade</h2>"
        f'<p class="muted">{esc(signed_note)}</p>'
        '<form id="form-firmware">'
        '<div class="actions">'
        '<input type="file" id="fw-file" accept=".raucb" required>'
        '<button type="submit">Upload &amp; Flash Signed .raucb</button>'
        f"{pull_btn}"
        "</div></form></section>\n"
        "<section><h2>Operator Session</h2>"
        f'<p class="muted">{esc(auth_panel_note)}</p>'
        '<form id="form-login">'
        '<div class="actions">'
        '<input type="password" name="passphrase" placeholder="Household passphrase" '
        'autocomplete="current-password" required>'
        '<button type="submit">Sign In</button>'
        '<button type="button" id="btn-logout" class="secondary">Sign Out</button>'
        '<button type="button" id="btn-reboot" class="secondary">Reboot Box</button>'
        "</div></form></section>\n"
        "<section><h2>Rename &amp; Config</h2>"
        '<form id="form-config">'
        '<div class="grid">'
        f'<label>Node ID<input name="node_id" value="{ep_node_id}"></label>'
        f'<label>Display Name<input name="name" value="{ep_name}"></label>'
        f'<label>Hostname<input name="hostname" value="{hostname}"></label>'
        f'<label>Interface<input name="interface" value="{ep_iface}" '
        'placeholder="0.0.0.0"></label>'
        f'<label>USB/IP Host<input name="host" value="{ep_host}" '
        'placeholder="auto"></label>'
        "</div>"
        '<div class="actions"><button type="submit">Save Configuration</button></div>'
        "</form></section>\n"
        "<section><h2>Enroll Another Box (Box-to-Box SPAKE2+)</h2>"
        '<p class="muted">Transfer this site&#x27;s mesh PSK directly from this box '
        "to a new box using its 8-digit setup PIN. Your browser never sees the PSK.</p>"
        '<form id="form-enroll">'
        '<div class="grid">'
        '<label>Target Host / IP<input name="target" placeholder="yoke-a3f1.local" '
        "required></label>"
        '<label>8-Digit Setup PIN<input name="pin" placeholder="1234-5678" '
        "required></label>"
        '<label>Role<select name="role">'
        '<option value="computer">Computer (USB gadget)</option>'
        '<option value="device">Device (USB/IP producer)</option>'
        "</select></label>"
        '<label>Node ID<input name="node_id" placeholder="lounge-usb" required></label>'
        '<label>Display Name<input name="name" placeholder="Lounge USB"></label>'
        "</div>"
        '<div class="actions"><button type="submit">Enroll Box</button></div>'
        "</form></section>\n"
        "<section><h2>LAN Fleet Discovery</h2>"
        '<div class="actions">'
        '<button type="button" id="btn-fleet" class="secondary">'
        "Scan LAN (_yoke._tcp)</button>"
        "</div>"
        '<div id="fleet-list" class="muted"></div>'
        "</section>\n"
        "<footer>LAN admin dashboard · "
        '<a href="/v1/status">JSON (/v1/status)</a> · '
        '<a href="/v1/usb/topology">USB (/v1/usb/topology)</a></footer>\n'
        "</main>\n"
        '<script src="/assets/admin.js" defer></script>\n'
        "</body>\n"
        "</html>\n"
    )
    return doc.encode("utf-8")


ADMIN_JS: bytes = b"""(function () {
  "use strict";
  const banner = document.getElementById("flash-msg");
  function showMsg(text, isErr) {
    if (!banner) return;
    banner.style.display = "block";
    banner.style.borderColor = isErr ? "#dc2626" : "var(--line)";
    banner.textContent = text;
  }

  async function apiJson(method, path, body) {
    const opts = {
      method: method,
      credentials: "same-origin",
      headers: { "X-Yoke-CSRF": "1" }
    };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(function () { return {}; });
    if (!resp.ok) {
      throw new Error(data.error || ("HTTP " + resp.status));
    }
    return data;
  }

  const loginForm = document.getElementById("form-login");
  if (loginForm) {
    loginForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fd = new FormData(loginForm);
      try {
        await apiJson("POST", "/v1/auth/login", {
          passphrase: String(fd.get("passphrase") || "")
        });
        loginForm.reset();
        showMsg("Signed in.", false);
      } catch (err) {
        showMsg("Sign-in failed: " + err.message, true);
      }
    });
  }

  const logoutBtn = document.getElementById("btn-logout");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async function () {
      try {
        await apiJson("POST", "/v1/auth/logout", {});
        showMsg("Signed out.", false);
      } catch (err) {
        showMsg("Sign-out failed: " + err.message, true);
      }
    });
  }

  const rebootBtn = document.getElementById("btn-reboot");
  if (rebootBtn) {
    rebootBtn.addEventListener("click", async function () {
      try {
        const res = await apiJson("POST", "/v1/reboot", {});
        showMsg("Reboot scheduled: " + (res.status || "ok"), false);
      } catch (err) {
        showMsg("Reboot failed: " + err.message, true);
      }
    });
  }

  const fwForm = document.getElementById("form-firmware");
  if (fwForm) {
    fwForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const input = document.getElementById("fw-file");
      if (!input || !input.files || !input.files[0]) return;
      const file = input.files[0];
      showMsg("Uploading " + file.name + " (" + file.size + " bytes)...", false);
      try {
        const resp = await fetch("/v1/firmware", {
          method: "PUT",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/octet-stream",
            "X-Yoke-CSRF": "1"
          },
          body: file
        });
        const data = await resp.json().catch(function () { return {}; });
        if (!resp.ok) {
          throw new Error(data.error || ("HTTP " + resp.status));
        }
        showMsg("Firmware flashed: " + (data.status || "ok"), false);
      } catch (err) {
        showMsg("Firmware flash failed: " + err.message, true);
      }
    });
  }

  const pullBtn = document.getElementById("btn-pull-fw");
  if (pullBtn) {
    pullBtn.addEventListener("click", async function () {
      showMsg("Checking signed release channel...", false);
      try {
        const data = await apiJson("POST", "/v1/firmware/pull", {});
        showMsg("Release pull: " + (data.status || JSON.stringify(data)), false);
      } catch (err) {
        showMsg("Release pull failed: " + err.message, true);
      }
    });
  }

  const cfgForm = document.getElementById("form-config");
  if (cfgForm) {
    cfgForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fd = new FormData(cfgForm);
      const body = {};
      ["node_id", "name", "hostname", "interface", "host"].forEach(function (k) {
        const v = String(fd.get(k) || "").trim();
        if (v) body[k] = v;
      });
      try {
        const data = await apiJson("PUT", "/v1/config", body);
        showMsg("Updated: " + (data.changed || []).join(", "), false);
      } catch (err) {
        showMsg("Config update failed: " + err.message, true);
      }
    });
  }

  const setupForm = document.getElementById("form-setup-init");
  if (setupForm) {
    setupForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fd = new FormData(setupForm);
      const rawBus = String(fd.get("busids") || "auto");
      const busids = rawBus
        .split(",")
        .map(function (s) { return s.trim(); })
        .filter(Boolean);
      try {
        const data = await apiJson("POST", "/v1/setup/init", {
          role: String(fd.get("role") || "computer"),
          node_id: String(fd.get("node_id") || "").trim(),
          name: String(fd.get("name") || "").trim() || undefined,
          passphrase: String(fd.get("passphrase") || ""),
          busids: busids
        });
        showMsg(
          "Site initialized (" + (data.node_id || "ok") + "). Reloading...",
          false
        );
        setTimeout(function () { window.location.reload(); }, 1000);
      } catch (err) {
        showMsg("Setup failed: " + err.message, true);
      }
    });
  }

  const enrollForm = document.getElementById("form-enroll");
  if (enrollForm) {
    enrollForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const fd = new FormData(enrollForm);
      showMsg("Running box-to-box SPAKE2+ enrollment...", false);
      try {
        const data = await apiJson("POST", "/v1/enroll", {
          target: String(fd.get("target") || "").trim(),
          pin: String(fd.get("pin") || "").trim(),
          role: String(fd.get("role") || "computer"),
          node_id: String(fd.get("node_id") || "").trim(),
          name: String(fd.get("name") || "").trim() || undefined
        });
        showMsg(
          "Enrolled " + (data.target || "box") + " as " + (data.node_id || "ok"),
          false
        );
      } catch (err) {
        showMsg("Enrollment failed: " + err.message, true);
      }
    });
  }

  const fleetBtn = document.getElementById("btn-fleet");
  const fleetList = document.getElementById("fleet-list");
  if (fleetBtn && fleetList) {
    fleetBtn.addEventListener("click", async function () {
      fleetList.textContent = "Scanning LAN...";
      try {
        const data = await apiJson("GET", "/v1/fleet");
        const devices = data.devices || [];
        if (!devices.length) {
          fleetList.textContent = "No Yoke appliances discovered on LAN.";
          return;
        }
        fleetList.textContent = "";
        devices.forEach(function (dev) {
          const line = document.createElement("div");
          const link = document.createElement("a");
          link.href = dev.url || ("http://" + dev.address + ":" + dev.port);
          const label = (dev.hostname || dev.address) +
            " (" + dev.address + ":" + dev.port + ")";
          link.textContent = label;
          line.appendChild(link);
          fleetList.appendChild(line);
        });
      } catch (err) {
        fleetList.textContent = "Discovery failed: " + err.message;
      }
    });
  }

  function makeEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function capPillClass(used, limit, forceErr, allowSingleFull) {
    if (forceErr) return "pill err";
    if (allowSingleFull && limit === 1) return used === 1 ? "pill ok" : "pill";
    if (limit > 0 && used >= limit) return "pill err";
    if (limit > 0 && used * 5 >= limit * 4) return "pill warn";
    return "pill";
  }

  function nodePillClass(statusRaw, errCode) {
    const low = String(statusRaw || "").toLowerCase();
    if (
      low === "omitted" ||
      low === "unbound" ||
      low === "error" ||
      low === "rejected" ||
      low === "unavailable" ||
      Boolean(errCode)
    ) {
      return "pill err";
    }
    if (
      low === "included" ||
      low === "passthrough" ||
      low === "assigned" ||
      low === "bound" ||
      low === "configured" ||
      low === "presenting" ||
      low === "attached"
    ) {
      return "pill ok";
    }
    return "pill";
  }

  function buildUsbNode(node, depth) {
    if (!node || typeof node !== "object" || depth > 16) return null;
    const li = makeEl("li", "usb-node");
    const row = makeEl("div", "usb-node-row");
    const isHub = Boolean(node.is_hub);
    const statusRaw = String(node.status || (isHub ? "hub" : "unknown"));
    row.appendChild(makeEl("code", "", node.busid || "?"));
    const statusTag =
      !isHub && typeof node.lane === "number"
        ? statusRaw.toUpperCase() + " L" + node.lane
        : statusRaw.toUpperCase();
    row.appendChild(
      makeEl(
        "span",
        nodePillClass(statusRaw, node.err_code),
        "[" + statusTag + "]"
      )
    );
    const mfr = String(node.manufacturer || "").trim();
    const prod = String(node.product_name || "").trim();
    const fallbackName = isHub ? "USB Hub" : "USB Device";
    const label = [mfr, prod].filter(Boolean).join(" ") || fallbackName;
    row.appendChild(makeEl("span", "", label));
    const vendor = String(node.vendor || "").trim();
    const product = String(node.product || "").trim();
    if (vendor && product) {
      row.appendChild(makeEl("code", "usb-meta", vendor + ":" + product));
    }
    const meta = [];
    const speed = String(node.speed || "").trim();
    if (speed && speed !== "unknown") meta.push(speed);
    const mode = String(node.mode || "").trim();
    if (mode) meta.push("mode=" + mode);
    if (Array.isArray(node.lanes) && node.lanes.length > 1) {
      const laneBits = node.lanes.map(function (ln, idx) {
        const lnum = typeof ln.lane === "number" ? ln.lane : idx;
        return "L" + lnum + ":" + numOrZero(ln.devices) + "/" +
          (typeof ln.devices_max === "number" ? ln.devices_max : 8);
      });
      meta.push(node.lanes.length + " lanes (" + laneBits.join(" ") + ")");
    }
    const ifaces = typeof node.ifaces === "number" ? node.ifaces : 0;
    const epIn = typeof node.ep_in === "number" ? node.ep_in : 0;
    const epOut = typeof node.ep_out === "number" ? node.ep_out : 0;
    if (!isHub || node.device_class === "udc" || ifaces || epIn || epOut) {
      meta.push(ifaces + " ifaces \\u00b7 " + epIn + " IN / " + epOut + " OUT EPs");
    }
    if (meta.length) {
      row.appendChild(makeEl("span", "usb-meta", meta.join(" \\u00b7 ")));
    }
    li.appendChild(row);

    const errText = typeof node.err_code === "string" ? node.err_code.trim() : "";
    const reasonText = typeof node.reason === "string" ? node.reason.trim() : "";
    if (errText && reasonText) {
      li.appendChild(makeEl("div", "usb-reason", errText + ": " + reasonText));
    } else if (reasonText) {
      li.appendChild(makeEl("div", "usb-reason", reasonText));
    } else if (errText) {
      li.appendChild(makeEl("div", "usb-reason", errText));
    }

    if (Array.isArray(node.children) && node.children.length) {
      const childList = makeEl("ul", "usb-nodes");
      node.children.forEach(function (child) {
        const childEl = buildUsbNode(child, depth + 1);
        if (childEl) childList.appendChild(childEl);
      });
      if (childList.childNodes.length) {
        li.appendChild(childList);
      }
    }
    return li;
  }

  function numOrZero(val) {
    return typeof val === "number" ? val : 0;
  }

  function renderUsbTopology(container, data) {
    container.textContent = "";
    const summary = (data && typeof data.summary === "object" && data.summary) || {};
    const devices = numOrZero(summary.devices);
    const devicesMax = numOrZero(summary.devices_max);
    const omitted = numOrZero(summary.omitted);
    const epIn = numOrZero(summary.ep_in);
    const epInMax = numOrZero(summary.ep_in_max);
    const epOut = numOrZero(summary.ep_out);
    const epOutMax = numOrZero(summary.ep_out_max);
    const ifaces = numOrZero(summary.ifaces);
    const ifacesMax = numOrZero(summary.ifaces_max);
    const cfgBytes = numOrZero(summary.config_bytes);
    const cfgMax = numOrZero(summary.config_bytes_max);
    const errCode = typeof summary.err_code === "string" ? summary.err_code.trim() : "";

    const bar = makeEl("div", "usb-summary");
    bar.appendChild(
      makeEl("span", capPillClass(devices, devicesMax, errCode === "max_devices", true),
        "Devices " + devices + "/" + devicesMax)
    );
    bar.appendChild(
      makeEl("span", capPillClass(epIn, epInMax, errCode === "ep_in_full"),
        "IN EP " + epIn + "/" + epInMax)
    );
    bar.appendChild(
      makeEl("span", capPillClass(epOut, epOutMax, errCode === "ep_out_full"),
        "OUT EP " + epOut + "/" + epOutMax)
    );
    bar.appendChild(
      makeEl("span", capPillClass(ifaces, ifacesMax, errCode === "max_ifaces"),
        "Ifaces " + ifaces + "/" + ifacesMax)
    );
    if (cfgBytes > 0 && cfgMax > 0) {
      bar.appendChild(
        makeEl("span", capPillClass(cfgBytes, cfgMax, errCode === "config_too_large"),
          "Config " + cfgBytes + "/" + cfgMax + "B")
      );
    }
    const omittedCls = omitted > 0 ? "pill err" : (errCode ? "pill" : "pill ok");
    bar.appendChild(makeEl("span", omittedCls, "Omitted: " + omitted));
    if (errCode) {
      bar.appendChild(makeEl("span", "pill err", "Error: " + errCode));
    }
    container.appendChild(bar);

    const errors = Array.isArray(data && data.errors) ? data.errors : [];
    const alertList = makeEl("ul", "");
    errors.forEach(function (entry) {
      if (!entry || typeof entry !== "object") return;
      const li = makeEl("li", "");
      li.appendChild(makeEl("code", "", entry.busid || "usb"));
      li.appendChild(document.createTextNode(" "));
      li.appendChild(makeEl("span", "pill err", entry.err_code || "other"));
      const msg = String(entry.message || entry.err_code || "");
      li.appendChild(document.createTextNode(" " + msg));
      alertList.appendChild(li);
    });
    if (!alertList.childNodes.length && errCode) {
      const li = makeEl("li", "");
      li.appendChild(makeEl("span", "pill err", errCode));
      li.appendChild(document.createTextNode(" " + String(summary.error || errCode)));
      alertList.appendChild(li);
    }
    if (alertList.childNodes.length) {
      const alertBox = makeEl("div", "usb-alert");
      alertBox.setAttribute("role", "alert");
      alertBox.appendChild(makeEl("strong", "", "Active USB Errors"));
      alertBox.appendChild(alertList);
      container.appendChild(alertBox);
    }

    const details = makeEl("details", "usb-tree");
    details.open = true;
    const roleLabel = (data && data.role) ? String(data.role) : "usb";
    details.appendChild(makeEl("summary", "", "USB Device Chain (" + roleLabel + ")"));
    const roots = Array.isArray(data && data.roots) ? data.roots : [];
    const rootList = makeEl("ul", "usb-nodes");
    roots.forEach(function (root) {
      const nodeEl = buildUsbNode(root, 0);
      if (nodeEl) rootList.appendChild(nodeEl);
    });
    if (rootList.childNodes.length) {
      details.appendChild(rootList);
    } else {
      details.appendChild(makeEl("p", "muted", "No USB devices attached."));
    }
    container.appendChild(details);
  }

  const refreshUsbBtn = document.getElementById("btn-refresh-usb");
  const usbBody = document.getElementById("usb-topology-body");
  if (refreshUsbBtn && usbBody) {
    refreshUsbBtn.addEventListener("click", async function () {
      refreshUsbBtn.disabled = true;
      try {
        const data = await apiJson("GET", "/v1/usb/topology");
        renderUsbTopology(usbBody, data);
      } catch (err) {
        usbBody.textContent = "";
        usbBody.appendChild(
          makeEl("p", "muted", "Failed to load USB topology: " + err.message)
        );
        showMsg("USB topology refresh failed: " + err.message, true);
      } finally {
        refreshUsbBtn.disabled = false;
      }
    });
  }
})();
"""
