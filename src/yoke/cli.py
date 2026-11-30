"""yoke command line: pair, unpair, reapply, status, inspect, snoop, agent.

Every decision lives in a pure function driven by injected callables
(:class:`IntentIO` for intents, plain ``recv``/``clock`` callables for
collection loops); everything returns strings and exit codes. ``main``
is the only place that parses arguments, opens the real multicast
socket, reads the real clock, and prints.
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import json
import math
import os
import secrets as secrets
import socket as socket_mod
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from yoke import __version__, config
from yoke.config import DEFAULT_PSK_PATH as DEFAULT_PSK_PATH
from yoke.config import OPEN_MODE_WARNING as OPEN_MODE_WARNING
from yoke.config import resolve_psk as resolve_psk
from yoke.control import (
    COLLECT_WINDOW as COLLECT_WINDOW,
)
from yoke.control import (
    RETRY_SPACING_BASE as RETRY_SPACING_BASE,
)
from yoke.control import (
    STATUS_SORT_KEYS as STATUS_SORT_KEYS,
)
from yoke.control import (
    BatchIntentResult as BatchIntentResult,
)
from yoke.control import (
    IntentIO as IntentIO,
)
from yoke.control import (
    IntentOutcome as IntentOutcome,
)
from yoke.control import (
    RecvFn as RecvFn,
)
from yoke.control import (
    _read,
)
from yoke.control import (
    collect as _control_collect,
)
from yoke.control import (
    compact_json as _json,
)
from yoke.control import (
    default_origin as default_origin,
)
from yoke.control import (
    driver_detail_text as _driver_detail,
)
from yoke.control import (
    drop_summary as _drop_summary,
)
from yoke.control import (
    id_errors as id_errors,
)
from yoke.control import (
    inspect_node_data as inspect_node_data,
)
from yoke.control import (
    intent_outcome_body as intent_outcome_body,
)
from yoke.control import (
    new_operation_author as new_operation_author,
)
from yoke.control import (
    render_inspect_text as render_inspect_text,
)
from yoke.control import (
    run_intent as run_intent,
)
from yoke.control import (
    run_reapply as run_reapply,
)
from yoke.control import (
    run_unpair_producer as run_unpair_producer,
)
from yoke.control import (
    sort_nodes as sort_nodes,
)
from yoke.core.types import (
    CONTROL_GROUP,
    CONTROL_PORT,
    NODE_ID_RE,
    PEER_TIMEOUT,
    VERSION_ZERO,
)
from yoke.net.mcast import open_multicast_socket, validate_multicast
from yoke.snoop import (
    NodeView,
    Snooper,
    SnoopRecord,
    render_json,
    render_text,
)
from yoke.terminal import escape_terminal


def _display(value: str) -> str:
    """Keep an untrusted label on one printable terminal line."""
    return escape_terminal(value)


def _validate_window(window: float) -> None:
    if not math.isfinite(window) or window <= 0:
        raise ValueError("collection window must be finite and positive")
    if window >= threading.TIMEOUT_MAX:
        raise ValueError("collection window exceeds the platform timeout limit")


def collect(
    recv: RecvFn,
    clock: Callable[[], float],
    psk: bytes,
    window: float,
    *,
    wall_clock: Callable[[], float] | None = None,
) -> Snooper:
    """Feed everything received within ``window`` seconds into a Snooper."""
    _validate_window(window)
    return _control_collect(recv, clock, psk, window, wall_clock=wall_clock)


# -- status & inspect --------------------------------------------------------


def _usb_cell(driver_status: dict[str, object] | None) -> str:
    if not isinstance(driver_status, dict):
        return "-"
    usb = driver_status.get("usb")
    if not isinstance(usb, dict):
        return "-"
    dev = usb.get("devices")
    dev_max = usb.get("devices_max")
    if type(dev) is not int or type(dev_max) is not int:
        return "-"
    parts = [f"{dev}/{dev_max}"]
    ep_in, ep_in_max = usb.get("ep_in"), usb.get("ep_in_max")
    ep_out, ep_out_max = usb.get("ep_out"), usb.get("ep_out_max")
    if (
        type(ep_in) is int
        and type(ep_in_max) is int
        and ep_in_max > 0
        and type(ep_out) is int
        and type(ep_out_max) is int
        and ep_out_max > 0
    ):
        if ep_in * ep_out_max >= ep_out * ep_in_max:
            parts.append(f"{ep_in}/{ep_in_max}IN")
        else:
            parts.append(f"{ep_out}/{ep_out_max}OUT")
    omitted = usb.get("omitted", 0)
    if type(omitted) is int and omitted > 0:
        parts.append(f"!{omitted}")
    elif isinstance(usb.get("err_code"), str) and usb["err_code"]:
        parts.append("!")
    return " ".join(parts)


def render_status_table(
    nodes: dict[str, NodeView],
    now: float,
    *,
    counts: dict[str, int] | None = None,
    sort_key: str = "id",
) -> str:
    """Table of announced nodes; stale/error nodes and drops flagged."""
    headers = ("ID", "ROLE", "KIND", "STATE", "USB", "PAIRING", "NAME", "DETAIL")
    rows: list[tuple[str, ...]] = [headers]
    for node_id, view in sort_nodes(nodes, now, sort_key):
        pairing = "-"
        if view.role == "consumer":
            version = view.pairing_version or VERSION_ZERO
            if view.pairing_producer:
                pairing = f"{node_id}->{view.pairing_producer}@{version[0]}"
            else:
                pairing = "unpaired"
        flags = []
        if now - view.last_seen > PEER_TIMEOUT:
            flags.append("stale")
        if view.state == "error":
            flags.append(f"err:{_display(view.err or '?')}")
        state = view.state + (f" [{','.join(flags)}]" if flags else "")
        rows.append(
            (
                node_id,
                view.role,
                view.kind,
                state,
                _usb_cell(view.driver_status),
                pairing,
                _display(view.name),
                _driver_detail(view.driver_status),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(headers))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        for row in rows
    ]
    if len(rows) == 1:
        lines.append("(no nodes announced)")
    drops = _drop_summary(counts)
    if drops:
        lines.append(f"dropped frames: {drops}")
    return "\n".join(lines)


def run_status(
    recv: RecvFn,
    clock: Callable[[], float],
    psk: bytes,
    window: float,
    *,
    json_mode: bool = False,
    sort_key: str = "id",
    wall_clock: Callable[[], float] | None = None,
) -> tuple[int, str]:
    snooper = collect(recv, clock, psk, window, wall_clock=wall_clock)
    now = clock()
    if json_mode:
        nodes = [
            {
                "id": node_id,
                "role": view.role,
                "kind": view.kind,
                "name": view.name,
                "state": view.state,
                "err": view.err,
                "pairing": (
                    {
                        "producer": view.pairing_producer,
                        "version": list(view.pairing_version or VERSION_ZERO),
                    }
                    if view.role == "consumer"
                    else None
                ),
                "media": view.media,
                "driver_status": view.driver_status,
                "age_seconds": round(max(0.0, now - view.last_seen), 6),
                "stale": now - view.last_seen > PEER_TIMEOUT,
            }
            for node_id, view in sort_nodes(snooper.nodes, now, sort_key)
        ]
        return 0, _json(
            {
                "schema_version": 1,
                "yoke_version": __version__,
                "authentication": "site-psk" if psk else "open-unauthenticated",
                "nodes": nodes,
                "counts": snooper.counts,
            }
        )
    return 0, render_status_table(
        snooper.nodes, now, counts=snooper.counts, sort_key=sort_key
    )


def run_inspect(
    recv: RecvFn,
    clock: Callable[[], float],
    psk: bytes,
    node_id: str,
    window: float,
    *,
    json_mode: bool = False,
    wall_clock: Callable[[], float] | None = None,
) -> tuple[int, str, str | None]:
    """Collect announces and return full debug details for one node."""
    if not NODE_ID_RE.fullmatch(node_id):
        message = f"invalid node id: {node_id!r}"
        if json_mode:
            return (
                2,
                _json({"schema_version": 1, "exit_code": 2, "errors": [message]}),
                message,
            )
        return 2, "", message
    snooper = collect(recv, clock, psk, window, wall_clock=wall_clock)
    data = inspect_node_data(snooper, node_id, clock(), psk=psk)
    if data is None:
        drops = _drop_summary(snooper.counts)
        drop_note = f" (dropped: {drops})" if drops else ""
        message = f"node {node_id!r} did not announce within {window:g}s{drop_note}"
        if json_mode:
            return (
                1,
                _json(
                    {
                        "schema_version": 1,
                        "authentication": "site-psk" if psk else "open-unauthenticated",
                        "exit_code": 1,
                        "node": None,
                        "counts": snooper.counts,
                        "errors": [message],
                    }
                ),
                message,
            )
        return 1, "", message
    if json_mode:
        return 0, _json(data), None
    return 0, render_inspect_text(data), None


# -- snoop -------------------------------------------------------------------


def render_topology(snooper: Snooper, *, now: float | None = None) -> str:
    return json.dumps(snooper.topology(now=now), sort_keys=True)


def run_snoop(
    recv: Callable[[], tuple[bytes, float] | None],
    psk: bytes,
    json_mode: bool,
    emit: Callable[[str], None],
    emit_err: Callable[[str], None],
    *,
    clock: Callable[[], float],
    wall_clock: Callable[[], float] | None = None,
    max_records: int | None = None,
) -> int:
    """Print every observed frame until ``recv`` ends, ``max_records`` is
    reached, or SIGINT arrives, then summarize topology at the injected
    monotonic clock's current time.

    Receive timestamps and ``clock`` must use the same time domain. No
    datagram is needed to expire liveness after a completely silent group.
    """
    if max_records is not None and (type(max_records) is not int or max_records <= 0):
        raise ValueError("snoop count must be a positive integer")
    start = clock()
    snooper = Snooper(
        psk, now=start, wall_time=wall_clock() if wall_clock is not None else start
    )
    render: Callable[[SnoopRecord], str] = render_json if json_mode else render_text
    emitted = 0
    try:
        while max_records is None or emitted < max_records:
            item = recv()
            if item is None:
                break
            for record in snooper.observe(*item, wall=_read(wall_clock)):
                emit(render(record))
                emitted += 1
                if max_records is not None and emitted >= max_records:
                    break
    except KeyboardInterrupt:
        pass
    emit_err(render_topology(snooper, now=clock()))
    return 0


# -- wiring ------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    from yoke import simulation
    from yoke.telemetry.cli import configure_parsers

    parser = argparse.ArgumentParser(
        prog="yoke", description="controllerless HDMI/USB pairing control plane"
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("--group", default=CONTROL_GROUP, help="control group address")
    parser.add_argument("--port", type=int, default=CONTROL_PORT, help="control port")
    parser.add_argument(
        "--interface", default="0.0.0.0", help="local IPv4 address on the control VLAN"
    )
    parser.add_argument(
        "--psk-file",
        default=None,
        help=f"PSK file (default: {DEFAULT_PSK_PATH} if it exists, else open mode)",
    )
    parser.add_argument("--origin", default=None, help="node id for sent frames")
    parser.add_argument(
        "--open",
        action="store_true",
        help="use UNAUTHENTICATED open mode (ignore default PSK; isolated labs only)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    pair = sub.add_parser("pair", help="pair CONSUMER to PRODUCER")
    pair.add_argument("producer")
    pair.add_argument("consumer")
    pair.add_argument("--json", action="store_true", help="emit a JSON result")
    unpair = sub.add_parser(
        "unpair",
        help="detach CONSUMER (or all consumers paired to --producer PRODUCER)",
    )
    unpair.add_argument("consumer", nargs="?", default=None)
    unpair.add_argument(
        "--producer",
        default=None,
        help="unpair all observed consumers currently paired to PRODUCER",
    )
    unpair.add_argument("--json", action="store_true", help="emit a JSON result")
    reapply = sub.add_parser(
        "reapply",
        help="re-assert CONSUMER's currently announced pairing at the next version",
    )
    reapply.add_argument("consumer")
    reapply.add_argument("--json", action="store_true", help="emit a JSON result")
    status = sub.add_parser("status", help="collect announces and show a table")
    status.add_argument(
        "--json", action="store_true", help="emit a JSON status snapshot"
    )
    status.add_argument(
        "--watch",
        type=float,
        default=None,
        metavar="SECONDS",
        help=f"collection window (default {COLLECT_WINDOW}s)",
    )
    status.add_argument(
        "--sort",
        choices=STATUS_SORT_KEYS,
        default="id",
        help="sort order (default: id)",
    )
    inspect_cmd = sub.add_parser(
        "inspect", help="show full debug details for one announced endpoint"
    )
    inspect_cmd.add_argument("node", help="endpoint node id to inspect")
    inspect_cmd.add_argument(
        "--json", action="store_true", help="emit a JSON inspection record"
    )
    inspect_cmd.add_argument(
        "--watch",
        type=float,
        default=None,
        metavar="SECONDS",
        help=f"collection window (default {COLLECT_WINDOW}s)",
    )
    snoop = sub.add_parser("snoop", help="passively render the control group")
    snoop.add_argument("--json", action="store_true", help="one JSON line per frame")
    snoop.add_argument(
        "--count",
        type=int,
        default=None,
        metavar="N",
        help="stop cleanly after observing N frames",
    )
    snoop.add_argument(
        "--window",
        type=float,
        default=None,
        metavar="SECONDS",
        help="stop cleanly after SECONDS",
    )
    agent = sub.add_parser("agent", help="run an endpoint agent")
    agent.add_argument("--config", required=True, help="agent TOML config path")
    agent_mode = agent.add_mutually_exclusive_group()
    agent_mode.add_argument(
        "--commission",
        action="store_true",
        help="one-time permission to create missing state; never resets existing state",
    )
    agent_mode.add_argument(
        "--commission-only",
        action="store_true",
        help="create missing state cleanly and exit without opening sockets (ADR 0036)",
    )
    agent_mode.add_argument(
        "--rebase-sequence",
        action="store_true",
        help="with the agent stopped and the clock confirmed correct, recover "
        "from a future sequence reservation (ADR 0023), then exit",
    )
    admission = sub.add_parser(
        "usbip-admission",
        help="root helper: apply the USB/IP data-plane allowlist (ADR 0024)",
    )
    admission.add_argument("action", choices=["apply"])
    admission.add_argument(
        "--port", type=int, required=True, help="usbipd TCP port to filter"
    )
    admission.add_argument(
        "--local-port",
        type=int,
        default=None,
        help="optional loopback-only plaintext usbipd TCP port (ADR 0034)",
    )
    admission.add_argument("--request", default="/run/yoke/usbip-admission.json")
    admission.add_argument("--status", default="/run/yoke-admission/status.json")
    admission.add_argument("--nft", default="nft", help="nft executable")
    rename = sub.add_parser(
        "rename",
        help="rename an endpoint locally, over LAN HTTP, or over SSH",
    )
    rename_transport = rename.add_mutually_exclusive_group()
    rename_transport.add_argument(
        "--ssh",
        default=None,
        metavar="TARGET",
        help="run remotely over OpenSSH (e.g. operator@10.20.30.2)",
    )
    rename_transport.add_argument(
        "--http",
        default=None,
        metavar="TARGET",
        help="run remotely over LAN HTTP without SSH (e.g. 10.20.30.2)",
    )
    rename.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port for --http (default: 9755)",
    )
    rename.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help=f"PSK file for --http (default: {DEFAULT_PSK_PATH})",
    )
    rename.add_argument(
        "--passphrase",
        default=None,
        help="household admin passphrase for --http (or set YOKE_PASSPHRASE)",
    )
    rename.add_argument(
        "--open",
        dest="sub_open",
        action="store_true",
        help="send unauthenticated --http request (isolated --open labs only)",
    )
    rename.add_argument(
        "--ssh-option",
        action="append",
        default=[],
        metavar="OPT",
        help="extra OpenSSH -o option (repeatable)",
    )
    rename.add_argument(
        "--config",
        type=Path,
        default=Path("/etc/yoke/agent.toml"),
        help="agent TOML config path (default: /etc/yoke/agent.toml)",
    )
    rename.add_argument("--node-id", default=None, help="new YWP/1 node_id")
    rename.add_argument("--name", default=None, help="new human display name")
    rename.add_argument(
        "--interface",
        dest="new_interface",
        default=None,
        help="new control-VLAN IPv4 address for interface (or 0.0.0.0)",
    )
    rename.add_argument(
        "--host",
        default=None,
        help="new [driver] host address (for usbip producers)",
    )
    rename.add_argument(
        "--hostname",
        default=None,
        help="new Linux hostname (with --http, persisted on ZERO 3E appliances)",
    )
    rename.add_argument(
        "--clear-pairing",
        action="store_true",
        help="clear saved consumer pairing in state.json",
    )
    rename.add_argument(
        "--no-restart",
        action="store_true",
        help="update files without stopping or starting the systemd service",
    )
    rename.add_argument(
        "--root",
        type=Path,
        default=Path("/opt/yoke"),
        help="remote install root (default: /opt/yoke)",
    )
    rename.add_argument(
        "--service",
        default="yoked.service",
        help="systemd service name (default: yoked.service)",
    )
    rename.add_argument(
        "--systemctl",
        default="/usr/bin/systemctl",
        help="systemctl executable for local restarts",
    )
    rename.add_argument(
        "--no-sudo",
        action="store_true",
        help="do not prefix remote command with sudo (e.g. when connecting as root)",
    )
    rename.add_argument("--dry-run", action="store_true", help="validate only")
    rename.add_argument("--json", action="store_true", help="emit a JSON result")
    upgrade = sub.add_parser(
        "upgrade",
        help="upgrade a Linux endpoint over LAN HTTP (ADR 0032) or OpenSSH (ADR 0018)",
    )
    upgrade.add_argument(
        "target",
        help="target host (10.20.30.2 for LAN HTTP or operator@10.20.30.2 for SSH)",
    )
    upgrade_pkg = upgrade.add_mutually_exclusive_group(required=True)
    upgrade_pkg.add_argument(
        "--artifact",
        type=Path,
        default=None,
        help="mutable-host release .tar built by yoke.update",
    )
    upgrade_pkg.add_argument(
        "--bundle",
        type=Path,
        default=None,
        help="signed RAUC .raucb appliance firmware bundle (flashed over LAN HTTP)",
    )
    upgrade.add_argument(
        "--sha256",
        default=None,
        help="64-hex SHA-256 digest (required for --artifact; optional for --bundle)",
    )
    upgrade.add_argument(
        "--http",
        action="store_true",
        help="use LAN HTTP admin transport (automatic for --bundle)",
    )
    upgrade.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    upgrade.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help=f"PSK file for LAN HTTP auth (default: {DEFAULT_PSK_PATH})",
    )
    upgrade.add_argument(
        "--passphrase",
        default=None,
        help="household admin passphrase for LAN HTTP auth (or set YOKE_PASSPHRASE)",
    )
    upgrade.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="with --bundle: override anti-rollback floor (requires operator auth)",
    )
    upgrade.add_argument(
        "--open",
        dest="sub_open",
        action="store_true",
        help="send unauthenticated LAN HTTP request (isolated --open labs only)",
    )
    upgrade.add_argument(
        "--no-reboot",
        action="store_true",
        help="with --bundle: install into inactive A/B slot without rebooting",
    )
    upgrade.add_argument(
        "--no-wait",
        action="store_true",
        help="with --bundle: return immediately after 202 pending-reboot",
    )
    upgrade.add_argument(
        "--wait-timeout",
        type=float,
        default=150.0,
        help="with --bundle: seconds to wait for reboot and slot health (default: 150)",
    )
    upgrade.add_argument(
        "--root",
        type=Path,
        default=Path("/opt/yoke"),
        help="remote install root for SSH mode (default: /opt/yoke)",
    )
    upgrade.add_argument(
        "--service",
        default="yoked.service",
        help="systemd service name (default: yoked.service)",
    )
    upgrade.add_argument(
        "--ssh-option",
        action="append",
        default=[],
        metavar="OPT",
        help="extra OpenSSH -o option (repeatable)",
    )
    upgrade.add_argument(
        "--no-sudo",
        action="store_true",
        help="do not prefix remote updater commands with sudo",
    )
    upgrade.add_argument(
        "--dry-run", action="store_true", help="verify and check status only"
    )
    upgrade.add_argument("--json", action="store_true", help="emit a JSON result")

    flash = sub.add_parser(
        "flash",
        help="flash a signed RAUC .raucb image to one or more appliances over LAN HTTP",
    )
    flash.add_argument(
        "targets",
        nargs="*",
        metavar="TARGET",
        help="appliance hostnames or IPs (or use --all for mDNS discovery)",
    )
    flash.add_argument(
        "--all",
        dest="flash_all",
        action="store_true",
        help="discover all LAN appliances via mDNS (_yoke._tcp) and flash each",
    )
    flash_src = flash.add_mutually_exclusive_group(required=True)
    flash_src.add_argument(
        "--bundle",
        type=Path,
        default=None,
        help="signed RAUC .raucb bundle (no PSK needed when keyring is active)",
    )
    flash_src.add_argument(
        "--pull",
        action="store_true",
        help="pull the latest signed release from each box's configured channel",
    )
    flash.add_argument(
        "--sha256",
        default=None,
        help="optional expected 64-hex SHA-256 digest of --bundle",
    )
    flash.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    flash.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help=f"optional PSK file for HTTP auth (default: {DEFAULT_PSK_PATH})",
    )
    flash.add_argument(
        "--passphrase",
        default=None,
        help="optional household admin passphrase (or set YOKE_PASSPHRASE)",
    )
    flash.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="override monotonic anti-rollback floor (requires operator auth)",
    )
    flash.add_argument(
        "--open",
        dest="sub_open",
        action="store_true",
        help="send unauthenticated LAN HTTP request (isolated --open labs only)",
    )
    flash.add_argument(
        "--no-reboot",
        action="store_true",
        help="install into inactive A/B slot without rebooting",
    )
    flash.add_argument(
        "--no-wait",
        action="store_true",
        help="return immediately after 202 pending-reboot",
    )
    flash.add_argument(
        "--wait-timeout",
        type=float,
        default=150.0,
        help="seconds to wait per device for reboot and slot health (default: 150)",
    )
    flash.add_argument(
        "--dry-run",
        action="store_true",
        help="validate bundle and check target status without flashing",
    )
    flash.add_argument(
        "--continue-on-error",
        action="store_true",
        help="continue flashing remaining targets even after a failure or rollback",
    )
    flash.add_argument("--json", action="store_true", help="emit a JSON result")

    disc = sub.add_parser(
        "discover",
        help="discover Yoke appliances on the LAN via mDNS (_yoke._tcp, ADR 0036)",
    )
    disc.add_argument(
        "--timeout",
        type=float,
        default=2.0,
        help="mDNS discovery window in seconds (default: 2.0)",
    )
    disc.add_argument(
        "--no-probe",
        action="store_true",
        help="skip HTTP /v1/status enrichment for discovered boxes",
    )
    disc.add_argument("--json", action="store_true", help="emit a JSON result")

    enroll = sub.add_parser(
        "enroll",
        help="provision a new box over SPAKE2+ using its 8-digit setup PIN (ADR 0036)",
    )
    enroll.add_argument("target", help="new unprovisioned appliance host or IP[:port]")
    enroll.add_argument(
        "--pin", required=True, help="8-digit setup PIN from the new appliance"
    )
    enroll.add_argument(
        "--role",
        choices=("computer", "device"),
        required=True,
        help="appliance role: computer (USB gadget) or device (USB/IP producer)",
    )
    enroll.add_argument("--node-id", required=True, help="YWP/1 node_id for the box")
    enroll.add_argument("--name", default=None, help="human display name")
    enroll.add_argument(
        "--from",
        dest="from_box",
        default=None,
        metavar="EXISTING_BOX",
        help="already-provisioned box that will push the site PSK box-to-box",
    )
    enroll.add_argument(
        "--busid",
        action="append",
        default=[],
        help="USB busid for device role (repeatable; defaults to auto)",
    )
    enroll.add_argument(
        "--host",
        default="auto",
        help="USB/IP driver host for device role (default: auto)",
    )
    enroll.add_argument(
        "--hostname",
        default=None,
        help="optional persistent Linux hostname to set on the new box",
    )
    enroll.add_argument(
        "--passphrase",
        default=None,
        help="household passphrase (for first-box init or authenticating --from box)",
    )
    enroll.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help="optional site PSK file (for authenticating --from box or direct join)",
    )
    enroll.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    enroll.add_argument(
        "--restart",
        action="store_true",
        help="start yoked on the new box immediately after provisioning",
    )
    enroll.add_argument("--json", action="store_true", help="emit a JSON result")

    admin_cmd = sub.add_parser(
        "admin",
        help="LAN HTTP admin daemon and status/reboot commands (ADRs 0032, 0036)",
    )
    admin_sub = admin_cmd.add_subparsers(dest="admin_command", required=True)
    admin_serve = admin_sub.add_parser(
        "serve", help="run the LAN HTTP administration and firmware update daemon"
    )
    admin_serve.add_argument(
        "--listen", default="127.0.0.1", help="literal IPv4 bind address"
    )
    admin_serve.add_argument(
        "--port",
        dest="admin_port",
        type=int,
        default=9755,
        help="HTTP listen port (default: 9755)",
    )
    admin_serve.add_argument(
        "--expose",
        action="store_true",
        help="allow binding a non-loopback IPv4 address (e.g. 0.0.0.0)",
    )
    admin_serve.add_argument(
        "--mode",
        choices=("auto", "rauc", "updater"),
        default="auto",
        help="update backend mode (default: auto)",
    )
    admin_serve.add_argument(
        "--config",
        type=Path,
        default=Path("/etc/yoke/agent.toml"),
        help="agent TOML config path",
    )
    admin_serve.add_argument(
        "--root",
        type=Path,
        default=Path("/opt/yoke"),
        help="updater install root (for mutable Linux hosts)",
    )
    admin_serve.add_argument(
        "--service",
        default="yoked.service",
        help="systemd service name (default: yoked.service)",
    )
    admin_serve.add_argument(
        "--staging-dir",
        type=Path,
        default=Path("/run/yoke-admin"),
        help="private directory for streaming uploads (default: /run/yoke-admin)",
    )
    admin_serve.add_argument(
        "--rauc", default="/usr/bin/rauc", help="rauc executable path"
    )
    admin_serve.add_argument(
        "--systemctl", default="/usr/bin/systemctl", help="systemctl executable path"
    )
    admin_serve.add_argument(
        "--signed-firmware-policy",
        choices=("auto", "open", "session", "psk"),
        default="auto",
        help="policy for unauthenticated signed RAUC bundles (default: auto)",
    )
    admin_serve.add_argument(
        "--release-url",
        default=None,
        help="configured HTTPS/HTTP URL for SSRF-safe signed firmware pull manifests",
    )
    admin_serve.add_argument(
        "--auth-file",
        type=Path,
        default=None,
        help="household auth store path (default: /etc/yoke/admin-auth.json)",
    )
    admin_serve.add_argument(
        "--min-version-file",
        type=Path,
        default=Path("/data/rauc/min-version"),
        help="monotonic anti-rollback firmware version floor path",
    )
    admin_serve.add_argument(
        "--local-ca",
        type=Path,
        default=Path("/data/rauc/local-ca.cert.pem"),
        help="optional operator-provisioned RAUC CA PEM path",
    )
    admin_serve.add_argument(
        "--firmware-cooldown",
        type=float,
        default=15.0,
        help="minimum seconds between unauthenticated signed firmware attempts",
    )
    admin_serve.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help=f"PSK file for authenticating writes (default: {DEFAULT_PSK_PATH})",
    )
    admin_serve.add_argument(
        "--open",
        dest="sub_open",
        action="store_true",
        help="allow UNAUTHENTICATED LAN writes (isolated labs only)",
    )

    admin_status = admin_sub.add_parser(
        "status", help="fetch read-only status from an endpoint over LAN HTTP"
    )
    admin_status.add_argument("target", help="target hostname or IP[:port]")
    admin_status.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    admin_status.add_argument("--json", action="store_true", help="emit a JSON result")

    admin_reboot = admin_sub.add_parser(
        "reboot", help="request an orderly reboot over LAN HTTP"
    )
    admin_reboot.add_argument("target", help="target hostname or IP[:port]")
    admin_reboot.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    admin_reboot.add_argument(
        "--psk-file",
        dest="sub_psk_file",
        default=None,
        help=f"PSK file for LAN HTTP auth (default: {DEFAULT_PSK_PATH})",
    )
    admin_reboot.add_argument(
        "--passphrase",
        default=None,
        help="household admin passphrase (or set YOKE_PASSPHRASE)",
    )
    admin_reboot.add_argument(
        "--open",
        dest="sub_open",
        action="store_true",
        help="send unauthenticated LAN HTTP request (isolated --open labs only)",
    )
    admin_reboot.add_argument("--json", action="store_true", help="emit a JSON result")

    admin_setpw = admin_sub.add_parser(
        "set-password",
        help="set or update the local household admin passphrase (ADR 0036)",
    )
    admin_setpw.add_argument(
        "--auth-file",
        type=Path,
        default=Path("/etc/yoke/admin-auth.json"),
        help="auth store path (default: /etc/yoke/admin-auth.json)",
    )
    admin_setpw.add_argument(
        "--passphrase",
        default=None,
        help="passphrase (min 8 chars; prompts interactively if omitted)",
    )

    admin_unlock = admin_sub.add_parser(
        "unlock",
        help="open a temporary local physical-presence admin window (ADR 0036)",
    )
    admin_unlock.add_argument(
        "--seconds",
        type=int,
        default=120,
        help="duration in seconds (1..3600, default: 120)",
    )
    admin_unlock.add_argument(
        "--presence-file",
        type=Path,
        default=Path("/run/yoke-admin/presence-until"),
        help="presence marker file (default: /run/yoke-admin/presence-until)",
    )

    admin_pull = admin_sub.add_parser(
        "pull",
        help="trigger a signed release-channel firmware pull on TARGET",
    )
    admin_pull.add_argument("target", help="target hostname or IP[:port]")
    admin_pull.add_argument(
        "--admin-port",
        type=int,
        default=9755,
        help="LAN HTTP admin port (default: 9755)",
    )
    admin_pull.add_argument("--no-reboot", action="store_true")
    admin_pull.add_argument("--no-wait", action="store_true")
    admin_pull.add_argument("--dry-run", action="store_true")
    admin_pull.add_argument("--allow-downgrade", action="store_true")
    admin_pull.add_argument("--wait-timeout", type=float, default=150.0)
    admin_pull.add_argument("--psk-file", dest="sub_psk_file", default=None)
    admin_pull.add_argument("--passphrase", default=None)
    admin_pull.add_argument("--open", dest="sub_open", action="store_true")
    admin_pull.add_argument("--json", action="store_true")
    simulate = sub.add_parser(
        "simulate", help="run deterministic offline failure scenarios"
    )
    simulation.configure_parser(simulate)
    configure_parsers(sub)
    return parser


def _err(line: str) -> None:
    print(escape_terminal(line), file=sys.stderr)


def _out(line: str) -> None:
    print(line, flush=True)


def _cmd_agent(
    config_path: str,
    *,
    commission: bool = False,
    commission_only: bool = False,
    rebase: bool = False,
) -> int:
    try:
        cfg = config.load(Path(config_path))
    except config.ConfigError as exc:
        _err(str(exc))
        return 2
    if commission_only:
        from yoke import statefile
        from yoke.net.runner import commission_state

        try:
            _out(commission_state(cfg))
        except statefile.StateError as exc:
            _err(f"yoke agent: {exc}")
            return 4
        except config.ConfigError as exc:
            _err(str(exc))
            return 2
        except OSError as exc:
            _err(f"agent I/O failed: {exc}")
            return 3
        return 0
    if rebase:
        from yoke import statefile
        from yoke.net.runner import rebase_sequence

        try:
            _out(rebase_sequence(cfg))
        except statefile.StateError as exc:
            _err(f"yoke agent: {exc}")
            return 4
        except OSError as exc:
            _err(f"agent I/O failed: {exc}")
            return 3
        return 0
    if commission:
        cfg = replace(cfg, allow_new_state=True)
    if not cfg.psk:
        _err(OPEN_MODE_WARNING)
    try:
        runner = importlib.import_module("yoke.net.runner")
    except ImportError:
        _err("agent runner not yet available")
        return 3
    try:
        result = runner.run_agent(cfg)
    except config.ConfigError as exc:
        _err(str(exc))
        return 2
    except OSError as exc:
        _err(f"agent I/O failed: {exc}")
        return 3
    return 0 if result is None else int(result)


def _command_error(args: argparse.Namespace, code: int, *errors: str) -> int:
    for message in errors:
        _err(message)
    if getattr(args, "json", False):
        _out(_json({"schema_version": 1, "exit_code": code, "errors": list(errors)}))
    return code


def _merge_psk_args(args: argparse.Namespace) -> tuple[str | None, bool]:
    """Merge global and subcommand --psk-file / --open flags."""
    global_psk = getattr(args, "psk_file", None)
    sub_psk = getattr(args, "sub_psk_file", None)
    if global_psk is not None and sub_psk is not None and global_psk != sub_psk:
        raise ValueError("conflicting --psk-file values specified")
    psk_file = sub_psk if sub_psk is not None else global_psk
    open_mode = bool(getattr(args, "open", False) or getattr(args, "sub_open", False))
    if open_mode and psk_file is not None:
        raise ValueError("choose either --psk-file or --open")
    return psk_file, open_mode


def _resolve_admin_credentials(
    args: argparse.Namespace, *, allow_keyless: bool = False
) -> tuple[bytes, str | None, str | None]:
    """Return ``(psk_bytes, passphrase, warning)`` for LAN HTTP admin clients.

    When ``allow_keyless`` is True (signed RAUC firmware operations or local
    presence windows), missing ``/etc/yoke/psk`` does not fail locally so the
    client can authenticate via signed-bundle verification or presence unlock.
    """
    psk_file, open_mode = _merge_psk_args(args)
    passphrase: str | None = getattr(args, "passphrase", None)
    if passphrase is None:
        env_pw = os.environ.get("YOKE_PASSPHRASE")
        if env_pw:
            passphrase = env_pw
    if open_mode:
        return b"", None, OPEN_MODE_WARNING
    if psk_file is not None:
        psk, warning = resolve_psk(psk_file)
        return psk, passphrase, warning
    if passphrase is not None:
        return b"", passphrase, None
    # Try default PSK silently if it exists on this host
    if DEFAULT_PSK_PATH.exists():
        psk, warning = resolve_psk(None)
        if psk:
            return psk, None, warning
    if allow_keyless:
        return b"", None, None
    raise ValueError(
        f"no credentials: pass --passphrase, --psk-file FILE "
        f"(default {DEFAULT_PSK_PATH}), or --open for unauthenticated requests"
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command: str = args.command
    if command == "agent":
        return _cmd_agent(
            str(args.config),
            commission=bool(args.commission),
            commission_only=bool(args.commission_only),
            rebase=bool(args.rebase_sequence),
        )
    if command == "discover":
        from yoke import discover as discover_mod

        try:
            devices = discover_mod.discover_mdns(
                timeout=float(args.timeout),
                interface=str(args.interface),
                probe_status=not bool(args.no_probe),
            )
        except (discover_mod.DiscoveryError, OSError, ValueError) as exc:
            return _command_error(args, 2, str(exc))
        if args.json:
            _out(
                _json(
                    {
                        "schema_version": 1,
                        "yoke_version": __version__,
                        "devices": [d.to_dict() for d in devices],
                    }
                )
            )
        else:
            _out(discover_mod.format_discovered_table(devices))
        return 0
    if command == "enroll":
        from yoke import admin as admin_mod

        try:
            busids = list(args.busid) if args.busid else None
            if args.from_box is not None:
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=True
                )
                if warn is not None:
                    _err(warn)
                payload = admin_mod.http_enroll_from_box(
                    str(args.from_box),
                    str(args.target),
                    pin=str(args.pin),
                    role=str(args.role),
                    node_id=str(args.node_id),
                    name=args.name,
                    busids=busids,
                    host_addr=str(args.host),
                    hostname=args.hostname,
                    restart=bool(args.restart),
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                )
            elif args.sub_psk_file is not None or args.psk_file is not None:
                psk_file, _ = _merge_psk_args(args)
                psk_bytes, _ = resolve_psk(psk_file)
                passphrase = args.passphrase or os.environ.get("YOKE_PASSPHRASE")
                payload = admin_mod.http_join_box_spake2(
                    str(args.target),
                    pin=str(args.pin),
                    psk_hex=psk_bytes.decode("ascii"),
                    role=str(args.role),
                    node_id=str(args.node_id),
                    name=args.name,
                    busids=busids,
                    host=str(args.host),
                    passphrase=passphrase,
                    hostname=args.hostname,
                    restart=bool(args.restart),
                    port=int(args.admin_port),
                )
            else:
                passphrase = args.passphrase or os.environ.get("YOKE_PASSPHRASE")
                if not passphrase:
                    return _command_error(
                        args,
                        2,
                        "first-box site initialization requires --passphrase "
                        "(or pass --from EXISTING_BOX to join an existing site)",
                    )
                payload = admin_mod.http_setup_init_spake2(
                    str(args.target),
                    pin=str(args.pin),
                    role=str(args.role),
                    node_id=str(args.node_id),
                    passphrase=passphrase,
                    name=args.name,
                    busids=busids,
                    host_addr=str(args.host),
                    hostname=args.hostname,
                    restart=bool(args.restart),
                    port=int(args.admin_port),
                )
        except (admin_mod.AdminError, OSError, ValueError) as exc:
            return _command_error(args, 2, str(exc))
        if args.json:
            _out(_json(payload))
        else:
            _out(
                f"enrolled {payload.get('target', args.target)}: "
                f"node_id={payload.get('node_id')} role={payload.get('role')}"
            )
        return 0
    if command == "usbip-admission":
        from yoke.drivers.shellcmd import SubprocessRunner
        from yoke.drivers.usbip import apply_admission

        if not 1 <= args.port <= 65535:
            return _command_error(args, 2, "--port must be 1 through 65535")
        local_port: int | None = args.local_port
        if local_port is not None:
            if not 1 <= local_port <= 65535:
                return _command_error(args, 2, "--local-port must be 1 through 65535")
            if local_port == int(args.port):
                return _command_error(args, 2, "--local-port must differ from --port")
        return apply_admission(
            request=Path(args.request),
            status=Path(args.status),
            port=int(args.port),
            runner=SubprocessRunner(),
            nft=str(args.nft),
            local_port=local_port,
        )
    if command == "rename":
        from yoke import admin as admin_mod
        from yoke import rename as rename_mod
        from yoke.update import SubprocessRunner as UpdateRunner

        has_spec_fields = any(
            v is not None
            for v in (args.node_id, args.name, args.new_interface, args.host)
        ) or bool(args.clear_pairing)
        if args.http is None and args.hostname is not None:
            return _command_error(
                args, 2, "--hostname is supported only with --http TARGET"
            )
        try:
            spec = (
                rename_mod.RenameSpec(
                    node_id=args.node_id,
                    name=args.name,
                    interface=args.new_interface,
                    host=args.host,
                    clear_pairing=bool(args.clear_pairing),
                )
                if (has_spec_fields or args.http is None)
                else None
            )
            if args.http is not None:
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=True
                )
                if warn is not None:
                    _err(warn)
                code, payload = admin_mod.http_rename(
                    str(args.http),
                    spec,
                    hostname=args.hostname,
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                    restart=not bool(args.no_restart),
                    dry_run=bool(args.dry_run),
                )
            elif args.ssh is not None:
                assert spec is not None
                code, payload = rename_mod.remote_rename(
                    str(args.ssh),
                    spec,
                    config_path=args.config,
                    root=args.root,
                    service=str(args.service),
                    restart=not bool(args.no_restart),
                    dry_run=bool(args.dry_run),
                    use_sudo=not bool(args.no_sudo),
                    ssh_options=list(args.ssh_option),
                )
            else:
                assert spec is not None
                svc = (
                    None
                    if args.no_restart
                    else rename_mod.SystemdRenameService(
                        UpdateRunner(),
                        unit=str(args.service),
                        systemctl=str(args.systemctl),
                    )
                )
                code, payload = rename_mod.rename_local(
                    args.config,
                    spec,
                    service=svc,
                    restart=not bool(args.no_restart),
                    dry_run=bool(args.dry_run),
                )
        except (
            rename_mod.RenameError,
            admin_mod.AdminError,
            OSError,
            ValueError,
        ) as exc:
            return _command_error(args, 2, str(exc))
        if args.json:
            _out(_json(payload))
        else:
            _out(rename_mod.format_rename_text(payload))
        return code
    if command == "upgrade":
        from yoke import admin as admin_mod
        from yoke import rename as rename_mod

        try:
            if args.bundle is not None:
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=not bool(args.allow_downgrade)
                )
                if warn is not None:
                    _err(warn)
                code, payload = admin_mod.http_flash(
                    str(args.target),
                    args.bundle,
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                    expected_sha256=args.sha256,
                    reboot=not bool(args.no_reboot),
                    wait=not bool(args.no_wait),
                    dry_run=bool(args.dry_run),
                    allow_downgrade=bool(args.allow_downgrade),
                    wait_timeout=float(args.wait_timeout),
                )
                if args.json:
                    _out(_json(payload))
                else:
                    _out(admin_mod.format_flash_text(payload))
                return code
            if not args.sha256:
                return _command_error(args, 2, "--sha256 is required with --artifact")
            if args.http:
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=True
                )
                if warn is not None:
                    _err(warn)
                code, payload = admin_mod.http_upgrade_release(
                    str(args.target),
                    args.artifact,
                    str(args.sha256),
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                    dry_run=bool(args.dry_run),
                )
            else:
                code, payload = rename_mod.remote_upgrade(
                    str(args.target),
                    args.artifact,
                    str(args.sha256),
                    root=args.root,
                    service=str(args.service),
                    dry_run=bool(args.dry_run),
                    use_sudo=not bool(args.no_sudo),
                    ssh_options=list(args.ssh_option),
                )
        except (
            rename_mod.RenameError,
            admin_mod.AdminError,
            OSError,
            ValueError,
        ) as exc:
            return _command_error(args, 2, str(exc))
        if args.json:
            _out(_json(payload))
        else:
            _out(rename_mod.format_upgrade_text(payload))
        return code
    if command == "flash":
        from yoke import admin as admin_mod
        from yoke import discover as discover_mod

        try:
            psk, passphrase, warn = _resolve_admin_credentials(
                args, allow_keyless=not bool(args.allow_downgrade)
            )
        except (admin_mod.AdminError, OSError, ValueError) as exc:
            return _command_error(args, 2, str(exc))
        if warn is not None:
            _err(warn)
        flash_targets: list[str] = [str(t) for t in args.targets]
        if args.flash_all:
            discovered = discover_mod.discover_mdns(
                timeout=2.0, interface=str(args.interface), probe_status=False
            )
            for dev in discovered:
                spec_t = f"{dev.primary_address}:{dev.port}"
                if spec_t not in flash_targets:
                    flash_targets.append(spec_t)
        if not flash_targets:
            return _command_error(
                args,
                2,
                "no flash targets specified (pass TARGET ... or --all for mDNS)",
            )
        results: list[dict[str, object]] = []
        worst = 0
        for raw_target in flash_targets:
            try:
                if args.pull:
                    code, payload = admin_mod.http_pull_firmware(
                        raw_target,
                        psk=psk,
                        passphrase=passphrase,
                        port=int(args.admin_port),
                        reboot=not bool(args.no_reboot),
                        wait=not bool(args.no_wait),
                        dry_run=bool(args.dry_run),
                        allow_downgrade=bool(args.allow_downgrade),
                        wait_timeout=float(args.wait_timeout),
                    )
                else:
                    assert args.bundle is not None
                    code, payload = admin_mod.http_flash(
                        raw_target,
                        args.bundle,
                        psk=psk,
                        passphrase=passphrase,
                        port=int(args.admin_port),
                        expected_sha256=args.sha256,
                        reboot=not bool(args.no_reboot),
                        wait=not bool(args.no_wait),
                        dry_run=bool(args.dry_run),
                        allow_downgrade=bool(args.allow_downgrade),
                        wait_timeout=float(args.wait_timeout),
                    )
            except (admin_mod.AdminError, OSError, ValueError) as exc:
                if len(flash_targets) == 1:
                    return _command_error(args, 2, str(exc))
                code = 2
                payload = {
                    "schema_version": 1,
                    "action": "flash",
                    "target": raw_target,
                    "status": "error",
                    "error": str(exc),
                }
                _err(f"flash {raw_target}: {exc}")
            results.append(payload)
            if code != 0 and (worst == 0 or code > worst):
                worst = code
            if not args.json and payload.get("status") != "error":
                _out(admin_mod.format_flash_text(payload))
            if code != 0 and not args.continue_on_error:
                break
        if args.json:
            if len(flash_targets) == 1:
                _out(_json(results[0]))
            else:
                _out(
                    _json(
                        {
                            "schema_version": 1,
                            "action": "flash-batch",
                            "exit_code": worst,
                            "results": results,
                        }
                    )
                )
        return worst
    if command == "admin":
        from yoke import admin as admin_mod
        from yoke import admin_auth

        admin_sub = str(args.admin_command)
        try:
            if admin_sub == "serve":
                psk_file, open_mode = _merge_psk_args(args)
                cfg = admin_mod.AdminConfig(
                    listen=str(args.listen),
                    port=int(args.admin_port),
                    expose=bool(args.expose),
                    psk_file=None
                    if open_mode
                    else (Path(psk_file) if psk_file is not None else DEFAULT_PSK_PATH),
                    open_mode=open_mode,
                    config_path=args.config,
                    root=args.root,
                    service=str(args.service),
                    staging_dir=args.staging_dir,
                    mode=str(args.mode),
                    rauc_bin=str(args.rauc),
                    systemctl=str(args.systemctl),
                    signed_firmware_policy=str(args.signed_firmware_policy),
                    release_channel_url=args.release_url,
                    auth_file=args.auth_file,
                    min_version_file=args.min_version_file,
                    local_ca_file=args.local_ca,
                    firmware_cooldown_seconds=float(args.firmware_cooldown),
                )
                return admin_mod.run_admin_server(cfg, emit_err=_err)
            if admin_sub == "status":
                payload = admin_mod.http_status(
                    str(args.target), port=int(args.admin_port)
                )
                if args.json:
                    _out(_json(payload))
                else:
                    _out(admin_mod.format_admin_status_text(payload))
                return 0
            if admin_sub == "reboot":
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=True
                )
                if warn is not None:
                    _err(warn)
                code, payload = admin_mod.http_reboot(
                    str(args.target),
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                )
                if args.json:
                    _out(_json(payload))
                else:
                    _out(f"reboot {payload.get('target', args.target)}: pending-reboot")
                return code
            if admin_sub == "set-password":
                pw = args.passphrase
                if pw is None:
                    pw = getpass.getpass("New household passphrase (min 8 chars): ")
                    confirm = getpass.getpass("Confirm household passphrase: ")
                    if pw != confirm:
                        return _command_error(args, 2, "passphrases do not match")
                store = admin_auth.AdminAuthStore(args.auth_file, boot_id="local-cli")
                store.set_password(pw)
                _out(f"updated household passphrase store at {args.auth_file}")
                return 0
            if admin_sub == "unlock":
                until = admin_auth.write_presence_unlock(
                    args.presence_file, int(args.seconds), now=time.time()
                )
                _out(
                    f"physical-presence unlock active for {args.seconds}s "
                    f"(until {until}, file={args.presence_file})"
                )
                return 0
            if admin_sub == "pull":
                psk, passphrase, warn = _resolve_admin_credentials(
                    args, allow_keyless=not bool(args.allow_downgrade)
                )
                if warn is not None:
                    _err(warn)
                code, payload = admin_mod.http_pull_firmware(
                    str(args.target),
                    psk=psk,
                    passphrase=passphrase,
                    port=int(args.admin_port),
                    reboot=not bool(args.no_reboot),
                    wait=not bool(args.no_wait),
                    dry_run=bool(args.dry_run),
                    allow_downgrade=bool(args.allow_downgrade),
                    wait_timeout=float(args.wait_timeout),
                )
                if args.json:
                    _out(_json(payload))
                else:
                    _out(admin_mod.format_flash_text(payload))
                return code
        except (admin_mod.AdminError, admin_auth.AuthError, OSError, ValueError) as exc:
            return _command_error(args, 2, str(exc))
        return 2
    if command == "simulate":
        from yoke import simulation

        return simulation.cmd_simulate(args, _out)

    if command in ("metrics", "top"):
        from yoke.telemetry.cli import run_command

        return run_command(args)

    if args.open and args.psk_file is not None:
        return _command_error(args, 2, "choose either --psk-file or --open")
    warning: str | None
    if args.open:
        psk, warning = b"", OPEN_MODE_WARNING
    else:
        try:
            psk, warning = resolve_psk(args.psk_file)
        except (OSError, ValueError) as exc:
            return _command_error(args, 2, f"cannot read PSK file: {exc}")
    origin: str = (
        args.origin
        if args.origin is not None
        else default_origin(socket_mod.gethostname())
    )

    producer: str | None = None
    unpair_by_producer: str | None = None
    if command == "inspect" and not NODE_ID_RE.fullmatch(str(args.node)):
        return _command_error(args, 2, f"invalid node id: {args.node!r}")
    if command == "snoop" and args.count is not None and args.count <= 0:
        return _command_error(args, 2, "--count must be a positive integer")
    if command in ("pair", "unpair", "reapply"):
        problems: list[str] = []
        targets: tuple[str, ...] = ()
        if command == "pair":
            producer = str(args.producer)
            problems = id_errors("pair", str(args.consumer), producer)
            targets = (str(args.consumer), producer)
        elif command == "unpair":
            if bool(args.consumer) == bool(args.producer):
                return _command_error(
                    args,
                    2,
                    "specify either CONSUMER or --producer PRODUCER (not both)",
                )
            if args.producer is not None:
                unpair_by_producer = str(args.producer)
                if not NODE_ID_RE.fullmatch(unpair_by_producer):
                    problems.append(f"invalid producer id: {unpair_by_producer!r}")
                targets = (unpair_by_producer,)
            else:
                problems = id_errors("unpair", str(args.consumer), None)
                targets = (str(args.consumer),)
        else:
            if not NODE_ID_RE.fullmatch(str(args.consumer)):
                problems.append(f"invalid consumer id: {args.consumer!r}")
            targets = (str(args.consumer),)
        if not NODE_ID_RE.fullmatch(origin):
            problems.append(f"invalid origin id: {origin!r}")
        elif origin in targets:
            problems.append("CLI origin must differ from endpoint ids")
        if problems:
            return _command_error(args, 2, *problems)
        if not psk and not args.open:
            # Unsigned intents only reach explicit open-mode labs (ADR 0023).
            return _command_error(
                args,
                2,
                f"no PSK: pass --psk-file FILE (default {DEFAULT_PSK_PATH}), or "
                "--open to send UNAUTHENTICATED lab intents",
            )
    if warning is not None:
        _err(warning)

    group: str = args.group
    port: int = args.port
    window = COLLECT_WINDOW
    if command in ("status", "inspect") and args.watch is not None:
        window = float(args.watch)
    elif command == "snoop" and args.window is not None:
        window = float(args.window)
    try:
        validate_multicast(group, port, interface=args.interface)
        _validate_window(window)
    except ValueError as exc:
        return _command_error(args, 2, str(exc))
    try:
        sock = open_multicast_socket(group, port, interface=args.interface)
    except OSError as exc:
        return _command_error(args, 3, f"cannot open control multicast socket: {exc}")
    try:

        def send(raw: bytes) -> None:
            sock.sendto(raw, (group, port))

        def recv_until(deadline: float) -> tuple[bytes, float] | None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            try:
                raw, _addr = sock.recvfrom(65535)
            except TimeoutError:
                return None
            return raw, time.monotonic()

        def recv_blocking() -> tuple[bytes, float] | None:
            sock.settimeout(None)
            raw, _addr = sock.recvfrom(65535)
            return raw, time.monotonic()

        def make_intent_io() -> IntentIO:
            last_seq = 0

            def next_seq() -> int:
                nonlocal last_seq
                last_seq = max(last_seq + 1, time.time_ns())
                return last_seq

            return IntentIO(
                send=send,
                recv=recv_until,
                clock=time.monotonic,
                seq=next_seq,
                psk=psk,
                origin=origin,
                wall_clock=time.time,
            )

        if command in ("pair", "unpair") and unpair_by_producer is None:
            outcome = run_intent(
                make_intent_io(), command, str(args.consumer), producer
            )
            if args.json:
                _out(
                    _json(
                        intent_outcome_body(
                            op=command,
                            consumer=str(args.consumer),
                            producer=producer,
                            psk=psk,
                            outcome=outcome,
                        )
                    )
                )
            else:
                for line in outcome.out:
                    _out(escape_terminal(line))
            for line in outcome.err:
                _err(line)
            return outcome.exit_code
        if command == "unpair" and unpair_by_producer is not None:
            batch = run_unpair_producer(make_intent_io(), unpair_by_producer)
            if args.json:
                _out(
                    _json(
                        {
                            "schema_version": 1,
                            "op": "unpair-producer",
                            "producer": batch.producer,
                            "authentication": "site-psk"
                            if psk
                            else "open-unauthenticated",
                            "exit_code": batch.exit_code,
                            "results": [
                                intent_outcome_body(
                                    op="unpair",
                                    consumer=consumer_id,
                                    producer=None,
                                    psk=psk,
                                    outcome=item,
                                )
                                for consumer_id, item in batch.results
                            ],
                            "errors": list(batch.err),
                        }
                    )
                )
            else:
                for line in batch.out:
                    _out(escape_terminal(line))
            for line in batch.err:
                _err(line)
            return batch.exit_code
        if command == "reapply":
            resolved_producer, outcome = run_reapply(
                make_intent_io(), str(args.consumer)
            )
            if args.json:
                body = intent_outcome_body(
                    op="reapply",
                    consumer=str(args.consumer),
                    producer=resolved_producer,
                    psk=psk,
                    outcome=outcome,
                )
                body["resolved_op"] = (
                    "pair" if resolved_producer is not None else "unpair"
                )
                _out(_json(body))
            else:
                for line in outcome.out:
                    _out(escape_terminal(line))
            for line in outcome.err:
                _err(line)
            return outcome.exit_code
        if command == "status":
            code, table = run_status(
                recv_until,
                time.monotonic,
                psk,
                window,
                json_mode=bool(args.json),
                sort_key=str(args.sort),
                wall_clock=time.time,
            )
            _out(table)
            return code
        if command == "inspect":
            code, output, err_msg = run_inspect(
                recv_until,
                time.monotonic,
                psk,
                str(args.node),
                window,
                json_mode=bool(args.json),
                wall_clock=time.time,
            )
            if output:
                _out(output)
            if err_msg:
                _err(err_msg)
            return code
        if command == "snoop":
            snoop_recv = recv_blocking
            if args.window is not None:
                deadline = time.monotonic() + window

                def recv_window() -> tuple[bytes, float] | None:
                    return recv_until(deadline)

                snoop_recv = recv_window
            return run_snoop(
                snoop_recv,
                psk,
                bool(args.json),
                _out,
                _err,
                clock=time.monotonic,
                wall_clock=time.time,
                max_records=args.count,
            )
        raise AssertionError(f"unhandled command: {command!r}")
    except OSError as exc:
        return _command_error(args, 3, f"control multicast I/O failed: {exc}")
    except KeyboardInterrupt:
        return 130
    finally:
        sock.close()


if __name__ == "__main__":
    raise SystemExit(main())
