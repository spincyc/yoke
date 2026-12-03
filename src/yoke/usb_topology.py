"""Sysfs USB tree inspection, ``yoke-usbip-tlsd`` status merging, and topology API.

This module is pure standard library and works offline against synthetic
sysfs trees and status files. It never touches USB payload or credentials
(ADRs 0002, 0011, 0038).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from yoke.core.types import MAX_USB_COUNT, USB_ERROR_CODES, Body, UsbResourceSummary
from yoke.usb.control import DEFAULT_SOCKET, ControlClient, ControlError, WorkerStatus

DEFAULT_SYSFS_USB = Path("/sys/bus/usb/devices")
DEFAULT_SYSFS_UDC = Path("/sys/class/udc")
DEFAULT_TLSD_STATUS = Path("/run/yoke-usbip-tlsd/status.json")

DEFAULT_MAX_CHILDREN = 8
DEFAULT_MAX_EP_IN = 7
DEFAULT_MAX_EP_OUT = 7
DEFAULT_MAX_IFACES = 32
DEFAULT_MAX_CONFIG_BYTES = 4096
DEFAULT_MAX_SHARDS = 8
MAX_TOPOLOGY_BYTES = 256 * 1024

_BUSID_RE = re.compile(r"[0-9]+-[0-9]+(?:\.[0-9]+)*\Z")
_SHARDED_BUSID_RE = re.compile(r"[0-9]+-[0-9]+(?:\.[0-9]+)*(?:#[0-7])?\Z")
_IFACE_DIR_RE = re.compile(r"^([0-9]+-[0-9]+(?:\.[0-9]+)*):([0-9]+)\.([0-9]+)\Z")


def _split_sharded_busid(busid: str) -> tuple[str, int | None]:
    if "#" not in busid:
        return busid, None
    root, lane_s = busid.split("#", 1)
    try:
        return root, int(lane_s)
    except ValueError:
        return root, None


_EP_DIR_RE = re.compile(r"^ep_([0-9a-fA-F]{2})\Z")
_SPEED_MAP = {
    "1.5": "low",
    "12": "full",
    "480": "high",
    "5000": "super",
    "10000": "super-plus",
    "20000": "super-plus",
    "low": "low",
    "full": "full",
    "high": "high",
    "super": "super",
    "super-plus": "super-plus",
}


_EP_BUDGET_RE = re.compile(
    r"needs\s+(\d+)\s+in\s+and\s+(\d+)\s+out\s+endpoints?;\s+udc\s+budget\s+is\s+(\d+)\s+in\s+and\s+(\d+)\s+out"
)


def classify_usb_error(message: str | None) -> str | None:
    """Map a USB failure or omission diagnostic string to a bounded error code."""
    if not message:
        return None
    low = message.lower()
    if low in USB_ERROR_CODES:
        return low
    # ADR 0039: a valid hub or shard lane with 0 assigned devices is standby,
    # not an error (OP_REP_IMPORT status 2).
    if "is empty" in low or "awaiting devices" in low:
        return None
    budget_match = _EP_BUDGET_RE.search(low)
    if budget_match is not None:
        need_in, need_out, max_in, max_out = (int(g) for g in budget_match.groups())
        if need_in > max_in:
            return "ep_in_full"
        if need_out > max_out:
            return "ep_out_full"
    if "in endpoint" in low or "ep_in" in low or "in ep" in low:
        return "ep_in_full"
    if "out endpoint" in low or "ep_out" in low or "out ep" in low:
        return "ep_out_full"
    if "endpoint" in low and ("budget" in low or "exceed" in low or "lacks" in low):
        if "out" in low and "in" not in low:
            return "ep_out_full"
        return "ep_in_full"
    if "hub" in low and ("max" in low or "children" in low or "8" in low):
        return "max_devices"
    if "interface" in low and ("exceed" in low or "max" in low or "32" in low):
        return "max_ifaces"
    if "config" in low and (
        "4096" in low or "8192" in low or "ep0" in low or "size" in low
    ):
        return "config_too_large"
    if "speed" in low or "fs bulk" in low or "superspeed" in low:
        return "speed_mismatch"
    if "descriptor" in low or "nomem" in low or "64 interfaces" in low or "128" in low:
        return "descriptor_limit"
    if (
        "udc" in low
        or "configure" in low
        or "alternate setting" in low
        or "ep_enable" in low
    ):
        return "udc_fault"
    if "not bound" in low or "unbound" in low or "usbip-host" in low:
        return "unbound"
    if "import" in low or "refused" in low or "usbipd" in low:
        return "import_failed"
    return "other"


def _read_text(path: Path, limit: int = 128) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit].strip()
    except OSError:
        return ""


def _read_int(path: Path, base: int = 10) -> int | None:
    text = _read_text(path, 32)
    if not text:
        return None
    try:
        return int(text, base)
    except ValueError:
        return None


def _parse_power_ma(raw: str) -> int | None:
    text = raw.strip().lower()
    if text.endswith("ma"):
        text = text[:-2].strip()
    if not text:
        return None
    try:
        return max(0, int(text))
    except ValueError:
        return None


def _parent_busid(busid: str) -> str | None:
    if "." not in busid:
        return None
    return busid.rsplit(".", 1)[0]


def _scan_sysfs_device_endpoints(dev_dir: Path, busid: str) -> tuple[int, int, int]:
    """Return ``(ifaces, ep_in, ep_out)`` observed under one sysfs USB device."""
    in_eps: set[int] = set()
    out_eps: set[int] = set()
    iface_nums: set[int] = set()
    try:
        entries = sorted(dev_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = []
    for entry in entries:
        match = _IFACE_DIR_RE.fullmatch(entry.name)
        if match is None or match.group(1) != busid or not entry.is_dir():
            continue
        iface_nums.add(int(match.group(3)))
        try:
            ep_entries = sorted(entry.iterdir(), key=lambda p: p.name)
        except OSError:
            ep_entries = []
        for ep in ep_entries:
            ep_match = _EP_DIR_RE.fullmatch(ep.name)
            if ep_match is None or not ep.is_dir():
                continue
            addr = _read_int(ep / "bEndpointAddress", 16)
            if addr is None:
                addr = int(ep_match.group(1), 16)
            ep_num = addr & 0x0F
            if ep_num == 0:
                continue
            attrs = _read_int(ep / "bmAttributes", 16)
            max_pkt = _read_int(ep / "wMaxPacketSize", 16)
            if attrs is not None and (attrs & 0x03) == 1 and max_pkt == 0:
                continue
            if addr & 0x80:
                in_eps.add(ep_num)
            else:
                out_eps.add(ep_num)
    declared_ifaces = _read_int(dev_dir / "bNumInterfaces", 10)
    ifaces = max(len(iface_nums), declared_ifaces or 0)
    return ifaces, len(in_eps), len(out_eps)


def load_tlsd_status(path: Path = DEFAULT_TLSD_STATUS) -> Body | None:
    """Load ``/run/yoke-usbip-tlsd/status.json`` if present and valid."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_TOPOLOGY_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    roots = data.get("roots")
    if roots is not None and not isinstance(roots, dict):
        return None
    hubs = data.get("hubs")
    if hubs is not None and not isinstance(hubs, dict):
        return None
    return data


def _clamp_int(value: object, default: int = 0) -> int:
    if type(value) is int and 0 <= value <= MAX_USB_COUNT:
        return value
    return default


def _scan_sysfs_nodes(sysfs_dir: Path) -> dict[str, dict[str, Any]]:
    """Read all valid USB device directories (including hubs) from sysfs."""
    nodes: dict[str, dict[str, Any]] = {}
    if not sysfs_dir.is_dir():
        return nodes
    try:
        entries = sorted(sysfs_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return nodes
    for entry in entries:
        busid = entry.name
        if not _BUSID_RE.fullmatch(busid) or not entry.is_dir():
            continue
        vendor = _read_text(entry / "idVendor", 16).lower()
        product = _read_text(entry / "idProduct", 16).lower()
        dev_class = _read_text(entry / "bDeviceClass", 16).lower()
        if not vendor and not dev_class:
            continue
        driver = ""
        driver_link = entry / "driver"
        if driver_link.is_symlink() or driver_link.exists():
            try:
                driver = driver_link.resolve().name
            except OSError:
                driver = ""
        usbip_status = _read_int(entry / "usbip_status", 10)
        raw_speed = _read_text(entry / "speed", 32).lower()
        speed = _SPEED_MAP.get(raw_speed, raw_speed or "unknown")
        ifaces, ep_in, ep_out = _scan_sysfs_device_endpoints(entry, busid)
        is_hub = dev_class == "09"
        nodes[busid] = {
            "busid": busid,
            "parent_busid": _parent_busid(busid),
            "is_hub": is_hub,
            "device_class": dev_class,
            "vendor": vendor,
            "product": product,
            "manufacturer": _read_text(entry / "manufacturer", 128),
            "product_name": _read_text(entry / "product", 128),
            "speed": speed,
            "max_power_ma": _parse_power_ma(_read_text(entry / "bMaxPower", 32)),
            "driver": driver,
            "usbip_status": usbip_status,
            "ifaces": ifaces,
            "ep_in": ep_in,
            "ep_out": ep_out,
            "status": "hub"
            if is_hub
            else ("bound" if driver == "usbip-host" else "unbound"),
            "err_code": None,
            "reason": None,
            "children": [],
        }
    return nodes


def _project_root_from_sysfs(
    root_busid: str,
    root_node: dict[str, Any],
    leaf_nodes: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Project composite USB resource counts from sysfs without an active session."""
    errors: list[dict[str, Any]] = []
    if not root_node["is_hub"]:
        leaf = root_node
        bound = leaf["driver"] == "usbip-host"
        if not bound:
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": root_busid, "err_code": "unbound", "message": leaf["reason"]}
            )
        else:
            leaf["status"] = "bound"
        return (
            {
                "mode": "direct",
                "devices": 1 if bound else 0,
                "devices_max": DEFAULT_MAX_CHILDREN,
                "omitted": 0 if bound else 1,
                "ep_in": leaf["ep_in"] if bound else 0,
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": leaf["ep_out"] if bound else 0,
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": leaf["ifaces"] if bound else 0,
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": None if bound else "unbound",
                "error": None if bound else leaf["reason"],
            },
            errors,
        )

    if not leaf_nodes:
        return (
            {
                "mode": "empty",
                "devices": 0,
                "devices_max": DEFAULT_MAX_CHILDREN,
                "omitted": 0,
                "ep_in": 0,
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": 0,
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": 0,
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": None,
                "error": None,
            },
            errors,
        )

    included = 0
    omitted = 0
    total_in = 0
    total_out = 0
    total_ifaces = 0
    first_err_code: str | None = None
    first_error: str | None = None

    for leaf in leaf_nodes:
        bid = str(leaf["busid"])
        if leaf["driver"] != "usbip-host":
            omitted += 1
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": bid, "err_code": "unbound", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = "unbound", f"{bid}: {leaf['reason']}"
            continue
        if included >= DEFAULT_MAX_CHILDREN:
            omitted += 1
            leaf["status"] = "omitted"
            leaf["err_code"] = "max_devices"
            leaf["reason"] = f"exceeds max {DEFAULT_MAX_CHILDREN} hub devices"
            errors.append(
                {"busid": bid, "err_code": "max_devices", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = (
                    "max_devices",
                    f"omitted {bid}: {leaf['reason']}",
                )
            continue
        if total_in + leaf["ep_in"] > DEFAULT_MAX_EP_IN:
            omitted += 1
            leaf["status"] = "omitted"
            leaf["err_code"] = "ep_in_full"
            leaf["reason"] = f"exceeds {DEFAULT_MAX_EP_IN} IN endpoints"
            errors.append(
                {"busid": bid, "err_code": "ep_in_full", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = (
                    "ep_in_full",
                    f"omitted {bid}: {leaf['reason']}",
                )
            continue
        if total_out + leaf["ep_out"] > DEFAULT_MAX_EP_OUT:
            omitted += 1
            leaf["status"] = "omitted"
            leaf["err_code"] = "ep_out_full"
            leaf["reason"] = f"exceeds {DEFAULT_MAX_EP_OUT} OUT endpoints"
            errors.append(
                {"busid": bid, "err_code": "ep_out_full", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = (
                    "ep_out_full",
                    f"omitted {bid}: {leaf['reason']}",
                )
            continue
        if total_ifaces + leaf["ifaces"] > DEFAULT_MAX_IFACES:
            omitted += 1
            leaf["status"] = "omitted"
            leaf["err_code"] = "max_ifaces"
            leaf["reason"] = f"exceeds {DEFAULT_MAX_IFACES} composite interfaces"
            errors.append(
                {"busid": bid, "err_code": "max_ifaces", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = (
                    "max_ifaces",
                    f"omitted {bid}: {leaf['reason']}",
                )
            continue
        included += 1
        total_in += leaf["ep_in"]
        total_out += leaf["ep_out"]
        total_ifaces += leaf["ifaces"]
        leaf["status"] = "passthrough" if len(leaf_nodes) == 1 else "included"

    mode = "single" if len(leaf_nodes) == 1 and included == 1 else "composite"
    return (
        {
            "mode": mode,
            "devices": included,
            "devices_max": DEFAULT_MAX_CHILDREN,
            "omitted": omitted,
            "ep_in": total_in,
            "ep_in_max": DEFAULT_MAX_EP_IN,
            "ep_out": total_out,
            "ep_out_max": DEFAULT_MAX_EP_OUT,
            "ifaces": total_ifaces,
            "ifaces_max": DEFAULT_MAX_IFACES,
            "config_bytes": 0,
            "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
            "err_code": first_err_code,
            "error": first_error,
        },
        errors,
    )


def _merge_tlsd_root(
    root_busid: str,
    tlsd_root: dict[str, Any],
    leaf_nodes: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Overlay live ``yoke-usbip-tlsd`` session telemetry onto sysfs leaves."""
    errors: list[dict[str, Any]] = []
    by_busid: dict[str, dict[str, Any]] = {}
    raw_children = tlsd_root.get("children")
    if isinstance(raw_children, list):
        for child in raw_children:
            if isinstance(child, dict) and isinstance(child.get("busid"), str):
                by_busid[child["busid"]] = child

    seen_tlsd: set[str] = set()
    for leaf in leaf_nodes:
        bid = str(leaf["busid"])
        info = by_busid.get(bid)
        if info is not None:
            seen_tlsd.add(bid)
            if isinstance(info.get("status"), str):
                leaf["status"] = info["status"]
            if type(info.get("ifaces")) is int:
                leaf["ifaces"] = info["ifaces"]
            if type(info.get("ep_in")) is int:
                leaf["ep_in"] = info["ep_in"]
            if type(info.get("ep_out")) is int:
                leaf["ep_out"] = info["ep_out"]
            if isinstance(info.get("speed"), str) and info["speed"]:
                leaf["speed"] = info["speed"]
            err_code = info.get("err_code")
            reason = info.get("reason")
            leaf["err_code"] = (
                err_code
                if isinstance(err_code, str) and err_code in USB_ERROR_CODES
                else classify_usb_error(reason if isinstance(reason, str) else None)
            )
            leaf["reason"] = reason if isinstance(reason, str) and reason else None
            if leaf["status"] in ("omitted", "error") or leaf["err_code"]:
                errors.append(
                    {
                        "busid": bid,
                        "err_code": leaf["err_code"] or "other",
                        "message": leaf["reason"] or f"{bid} {leaf['status']}",
                    }
                )
        elif leaf["driver"] != "usbip-host":
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": bid, "err_code": "unbound", "message": leaf["reason"]}
            )

    # Include any tlsd-reported error child absent from current sysfs scan.
    for bid, info in sorted(by_busid.items()):
        if bid in seen_tlsd:
            continue
        status = str(info.get("status") or "omitted")
        reason = info.get("reason") if isinstance(info.get("reason"), str) else None
        raw_err = info.get("err_code")
        err_code = (
            raw_err
            if isinstance(raw_err, str) and raw_err in USB_ERROR_CODES
            else classify_usb_error(reason)
        )
        if status in ("omitted", "error") or err_code:
            errors.append(
                {
                    "busid": bid,
                    "err_code": err_code or "other",
                    "message": reason or f"{bid} {status}",
                }
            )

    raw_root_err = tlsd_root.get("err_code")
    root_err_msg = (
        tlsd_root.get("error") if isinstance(tlsd_root.get("error"), str) else None
    )
    root_err_code = (
        raw_root_err
        if isinstance(raw_root_err, str) and raw_root_err in USB_ERROR_CODES
        else classify_usb_error(root_err_msg)
    )
    if root_err_code is None and errors:
        root_err_code = str(errors[0]["err_code"])
        root_err_msg = root_err_msg or str(errors[0]["message"])
    if root_err_msg and not errors:
        errors.append(
            {
                "busid": root_busid,
                "err_code": root_err_code or "other",
                "message": root_err_msg,
            }
        )

    return (
        {
            "mode": str(tlsd_root.get("mode") or "composite"),
            "devices": _clamp_int(tlsd_root.get("devices"), 0),
            "devices_max": _clamp_int(
                tlsd_root.get("devices_max"), DEFAULT_MAX_CHILDREN
            ),
            "omitted": max(
                _clamp_int(tlsd_root.get("omitted"), 0),
                sum(
                    1
                    for leaf in leaf_nodes
                    if leaf["status"] in ("omitted", "unbound", "error")
                ),
            ),
            "ep_in": _clamp_int(tlsd_root.get("ep_in"), 0),
            "ep_in_max": _clamp_int(tlsd_root.get("ep_in_max"), DEFAULT_MAX_EP_IN),
            "ep_out": _clamp_int(tlsd_root.get("ep_out"), 0),
            "ep_out_max": _clamp_int(tlsd_root.get("ep_out_max"), DEFAULT_MAX_EP_OUT),
            "ifaces": _clamp_int(tlsd_root.get("ifaces"), 0),
            "ifaces_max": _clamp_int(tlsd_root.get("ifaces_max"), DEFAULT_MAX_IFACES),
            "config_bytes": _clamp_int(tlsd_root.get("config_bytes"), 0),
            "config_bytes_max": _clamp_int(
                tlsd_root.get("config_bytes_max"), DEFAULT_MAX_CONFIG_BYTES
            ),
            "err_code": root_err_code,
            "error": root_err_msg,
        },
        errors,
    )


def _project_sharded_root_from_sysfs(
    root_busid: str,
    root_node: dict[str, Any],
    leaf_nodes: list[dict[str, Any]],
    shard_busids: list[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Project multi-lane First-Fit USB resource counts from sysfs (ADR 0039)."""
    lane_specs = [(sb, _split_sharded_busid(sb)[1] or 0) for sb in shard_busids]
    errors: list[dict[str, Any]] = []

    if not root_node["is_hub"]:
        leaf = root_node
        bound = leaf["driver"] == "usbip-host"
        first_sb, first_lane = lane_specs[0]
        leaf["lane"] = first_lane
        leaf["shard_busid"] = first_sb
        if not bound:
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": root_busid, "err_code": "unbound", "message": leaf["reason"]}
            )
        else:
            leaf["status"] = "bound"
        lanes_out: list[dict[str, Any]] = [
            {
                "busid": first_sb,
                "lane": first_lane,
                "mode": "direct",
                "active": False,
                "devices": 1 if bound else 0,
                "devices_max": 1,
                "omitted": 0 if bound else 1,
                "ep_in": leaf["ep_in"] if bound else 0,
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": leaf["ep_out"] if bound else 0,
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": leaf["ifaces"] if bound else 0,
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": None if bound else "unbound",
                "error": None if bound else leaf["reason"],
            }
        ]
        for sb, lnum in lane_specs[1:]:
            lanes_out.append(
                {
                    "busid": sb,
                    "lane": lnum,
                    "mode": "empty",
                    "active": False,
                    "devices": 0,
                    "devices_max": DEFAULT_MAX_CHILDREN,
                    "omitted": 0,
                    "ep_in": 0,
                    "ep_in_max": DEFAULT_MAX_EP_IN,
                    "ep_out": 0,
                    "ep_out_max": DEFAULT_MAX_EP_OUT,
                    "ifaces": 0,
                    "ifaces_max": DEFAULT_MAX_IFACES,
                    "config_bytes": 0,
                    "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                    "err_code": None,
                    "error": None,
                }
            )
        root_node["lanes"] = lanes_out
        return (
            {
                "mode": "direct",
                "devices": 1 if bound else 0,
                "devices_max": 1,
                "omitted": 0 if bound else 1,
                "ep_in": leaf["ep_in"] if bound else 0,
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": leaf["ep_out"] if bound else 0,
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": leaf["ifaces"] if bound else 0,
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": None if bound else "unbound",
                "error": None if bound else leaf["reason"],
            },
            errors,
        )

    buckets: list[dict[str, Any]] = [
        {
            "busid": sb,
            "lane": lnum,
            "devices": 0,
            "ep_in": 0,
            "ep_out": 0,
            "ifaces": 0,
            "leaves": [],
        }
        for sb, lnum in lane_specs
    ]
    omitted = 0
    first_err_code: str | None = None
    first_error: str | None = None

    for leaf in leaf_nodes:
        bid = str(leaf["busid"])
        if leaf["driver"] != "usbip-host":
            omitted += 1
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": bid, "err_code": "unbound", "message": leaf["reason"]}
            )
            if first_err_code is None:
                first_err_code, first_error = "unbound", f"{bid}: {leaf['reason']}"
            continue
        placed = False
        spill_code: str | None = None
        spill_reason: str | None = None
        for bucket in buckets:
            if bucket["devices"] >= DEFAULT_MAX_CHILDREN:
                if spill_code is None:
                    spill_code = "max_devices"
                    spill_reason = f"exceeds max {DEFAULT_MAX_CHILDREN} hub devices"
                continue
            if bucket["ep_in"] + leaf["ep_in"] > DEFAULT_MAX_EP_IN:
                if spill_code is None:
                    spill_code = "ep_in_full"
                    spill_reason = f"exceeds {DEFAULT_MAX_EP_IN} IN endpoints"
                continue
            if bucket["ep_out"] + leaf["ep_out"] > DEFAULT_MAX_EP_OUT:
                if spill_code is None:
                    spill_code = "ep_out_full"
                    spill_reason = f"exceeds {DEFAULT_MAX_EP_OUT} OUT endpoints"
                continue
            if bucket["ifaces"] + leaf["ifaces"] > DEFAULT_MAX_IFACES:
                if spill_code is None:
                    spill_code = "max_ifaces"
                    spill_reason = f"exceeds {DEFAULT_MAX_IFACES} composite interfaces"
                continue
            bucket["devices"] += 1
            bucket["ep_in"] += leaf["ep_in"]
            bucket["ep_out"] += leaf["ep_out"]
            bucket["ifaces"] += leaf["ifaces"]
            bucket["leaves"].append(leaf)
            leaf["lane"] = bucket["lane"]
            leaf["shard_busid"] = bucket["busid"]
            placed = True
            break
        if not placed:
            omitted += 1
            code = spill_code or "max_devices"
            detail = (
                f"overflowed {len(lane_specs)} configured lanes "
                f"({spill_reason or 'capacity exceeded'})"
            )
            leaf["status"] = "omitted"
            leaf["err_code"] = code
            leaf["reason"] = detail
            errors.append({"busid": bid, "err_code": code, "message": detail})
            if first_err_code is None:
                first_err_code, first_error = code, f"omitted {bid}: {detail}"

    lanes_summary: list[dict[str, Any]] = []
    total_devices = 0
    total_in = 0
    total_out = 0
    total_ifaces = 0
    for bucket in buckets:
        n = int(bucket["devices"])
        for leaf in bucket["leaves"]:
            leaf["status"] = "passthrough" if n == 1 else "included"
        lane_mode = "empty" if n == 0 else ("single" if n == 1 else "composite")
        lanes_summary.append(
            {
                "busid": bucket["busid"],
                "lane": bucket["lane"],
                "mode": lane_mode,
                "active": False,
                "devices": n,
                "devices_max": DEFAULT_MAX_CHILDREN,
                "omitted": 0,
                "ep_in": int(bucket["ep_in"]),
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": int(bucket["ep_out"]),
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": int(bucket["ifaces"]),
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": None,
                "error": None,
            }
        )
        total_devices += n
        total_in += int(bucket["ep_in"])
        total_out += int(bucket["ep_out"])
        total_ifaces += int(bucket["ifaces"])

    root_node["lanes"] = lanes_summary
    nlanes = len(lane_specs)
    mode = "empty" if total_devices == 0 and omitted == 0 else "sharded"
    return (
        {
            "mode": mode,
            "devices": total_devices,
            "devices_max": DEFAULT_MAX_CHILDREN * nlanes,
            "omitted": omitted,
            "ep_in": total_in,
            "ep_in_max": DEFAULT_MAX_EP_IN * nlanes,
            "ep_out": total_out,
            "ep_out_max": DEFAULT_MAX_EP_OUT * nlanes,
            "ifaces": total_ifaces,
            "ifaces_max": DEFAULT_MAX_IFACES * nlanes,
            "config_bytes": 0,
            "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
            "err_code": first_err_code,
            "error": first_error,
        },
        errors,
    )


def _merge_tlsd_sharded_root(
    root_busid: str,
    root_node: dict[str, Any],
    leaf_nodes: list[dict[str, Any]],
    shard_busids: list[str],
    tlsd_roots: dict[str, Any],
    tlsd_hub: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Merge live multi-lane ``yoke-usbip-tlsd`` shard/hub telemetry (ADR 0039)."""
    lane_specs = [(sb, _split_sharded_busid(sb)[1] or 0) for sb in shard_busids]
    lane_to_sbid = {lnum: sb for sb, lnum in lane_specs}
    errors: list[dict[str, Any]] = []

    live_by_leaf: dict[str, tuple[int, str, dict[str, Any]]] = {}
    for sbid, lnum in lane_specs:
        raw_root = tlsd_roots.get(sbid)
        if not isinstance(raw_root, dict):
            continue
        raw_children = raw_root.get("children")
        if not isinstance(raw_children, list):
            continue
        for child in raw_children:
            if isinstance(child, dict) and isinstance(child.get("busid"), str):
                live_by_leaf[child["busid"]] = (lnum, sbid, child)

    hub_by_leaf: dict[str, dict[str, Any]] = {}
    if isinstance(tlsd_hub, dict) and isinstance(tlsd_hub.get("children"), list):
        for child in tlsd_hub["children"]:
            if isinstance(child, dict) and isinstance(child.get("busid"), str):
                hub_by_leaf[child["busid"]] = child

    standby: dict[int, dict[str, int]] = {
        lnum: {"devices": 0, "ep_in": 0, "ep_out": 0, "ifaces": 0}
        for _, lnum in lane_specs
    }

    seen_live: set[str] = set()
    for leaf in leaf_nodes:
        bid = str(leaf["busid"])
        live_hit = live_by_leaf.get(bid)
        if live_hit is not None:
            lnum, sbid, info = live_hit
            seen_live.add(bid)
            leaf["lane"] = lnum
            leaf["shard_busid"] = sbid
            if isinstance(info.get("status"), str):
                leaf["status"] = info["status"]
            if type(info.get("ifaces")) is int:
                leaf["ifaces"] = info["ifaces"]
            if type(info.get("ep_in")) is int:
                leaf["ep_in"] = info["ep_in"]
            if type(info.get("ep_out")) is int:
                leaf["ep_out"] = info["ep_out"]
            if isinstance(info.get("speed"), str) and info["speed"]:
                leaf["speed"] = info["speed"]
            err_code = info.get("err_code")
            reason = info.get("reason")
            leaf["err_code"] = (
                err_code
                if isinstance(err_code, str) and err_code in USB_ERROR_CODES
                else classify_usb_error(reason if isinstance(reason, str) else None)
            )
            leaf["reason"] = reason if isinstance(reason, str) and reason else None
            if leaf["status"] in ("omitted", "error") or leaf["err_code"]:
                errors.append(
                    {
                        "busid": bid,
                        "err_code": leaf["err_code"] or "other",
                        "message": leaf["reason"] or f"{bid} {leaf['status']}",
                    }
                )
            continue

        if leaf["driver"] != "usbip-host":
            leaf["status"] = "unbound"
            leaf["err_code"] = "unbound"
            leaf["reason"] = "device not bound to usbip-host"
            errors.append(
                {"busid": bid, "err_code": "unbound", "message": leaf["reason"]}
            )
            continue

        hub_info = hub_by_leaf.get(bid)
        if hub_info is not None:
            if type(hub_info.get("ifaces")) is int:
                leaf["ifaces"] = hub_info["ifaces"]
            if type(hub_info.get("ep_in")) is int:
                leaf["ep_in"] = hub_info["ep_in"]
            if type(hub_info.get("ep_out")) is int:
                leaf["ep_out"] = hub_info["ep_out"]
            if isinstance(hub_info.get("speed"), str) and hub_info["speed"]:
                leaf["speed"] = hub_info["speed"]
            assigned = hub_info.get("lane")
            if type(assigned) is int and assigned in lane_to_sbid:
                leaf["lane"] = assigned
                leaf["shard_busid"] = lane_to_sbid[assigned]
                leaf["status"] = "assigned"
                leaf["err_code"] = None
                leaf["reason"] = None
                sb_acc = standby[assigned]
                sb_acc["devices"] += 1
                sb_acc["ep_in"] += int(leaf["ep_in"])
                sb_acc["ep_out"] += int(leaf["ep_out"])
                sb_acc["ifaces"] += int(leaf["ifaces"])
            elif type(assigned) is int:
                raw_spill_reason = hub_info.get("spill_reason")
                spill_reason = (
                    raw_spill_reason
                    if isinstance(raw_spill_reason, str) and raw_spill_reason
                    else f"requires lane {assigned}"
                )
                raw_spill_code = hub_info.get("spill_err_code")
                spill_code = (
                    raw_spill_code
                    if isinstance(raw_spill_code, str)
                    and raw_spill_code in USB_ERROR_CODES
                    else (classify_usb_error(spill_reason) or "max_devices")
                )
                detail = (
                    f"overflowed {len(lane_specs)} configured lanes "
                    f"(needs lane {assigned}: {spill_reason})"
                )
                leaf["lane"] = assigned
                leaf["status"] = "omitted"
                leaf["err_code"] = spill_code
                leaf["reason"] = detail
                errors.append({"busid": bid, "err_code": spill_code, "message": detail})
            else:
                raw_reason = hub_info.get("reason")
                reason = (
                    raw_reason
                    if isinstance(raw_reason, str) and raw_reason
                    else "incompatible USB device"
                )
                raw_err = hub_info.get("err_code")
                err_code = (
                    raw_err
                    if isinstance(raw_err, str) and raw_err in USB_ERROR_CODES
                    else (classify_usb_error(reason) or "other")
                )
                leaf["status"] = "omitted"
                leaf["err_code"] = err_code
                leaf["reason"] = reason
                errors.append({"busid": bid, "err_code": err_code, "message": reason})

    # Include any tlsd-reported error child absent from current sysfs scan.
    for bid, (_lnum, _sbid, info) in sorted(live_by_leaf.items()):
        if bid in seen_live:
            continue
        status = str(info.get("status") or "omitted")
        reason = info.get("reason") if isinstance(info.get("reason"), str) else None
        raw_err = info.get("err_code")
        err_code = (
            raw_err
            if isinstance(raw_err, str) and raw_err in USB_ERROR_CODES
            else classify_usb_error(reason)
        )
        if status in ("omitted", "error") or err_code:
            errors.append(
                {
                    "busid": bid,
                    "err_code": err_code or "other",
                    "message": reason or f"{bid} {status}",
                }
            )

    lanes_out: list[dict[str, Any]] = []
    total_devices = 0
    total_devices_max = 0
    total_root_omitted = 0
    total_ep_in = 0
    total_ep_in_max = 0
    total_ep_out = 0
    total_ep_out_max = 0
    total_ifaces = 0
    total_ifaces_max = 0
    max_cfg = 0
    max_cfg_cap = DEFAULT_MAX_CONFIG_BYTES
    root_err_code: str | None = None
    root_err_msg: str | None = None

    for sbid, lnum in lane_specs:
        raw_root = tlsd_roots.get(sbid)
        sb_acc = standby[lnum]
        if isinstance(raw_root, dict) and (
            raw_root.get("active") is True
            or raw_root.get("err_code")
            or raw_root.get("error")
            or sb_acc["devices"] == 0
        ):
            raw_err_str = raw_root.get("error")
            r_err_msg = raw_err_str if isinstance(raw_err_str, str) else None
            r_raw_code = raw_root.get("err_code")
            r_err_code = (
                r_raw_code
                if isinstance(r_raw_code, str) and r_raw_code in USB_ERROR_CODES
                else classify_usb_error(r_err_msg)
            )
            if r_err_msg and not any(e["message"] == r_err_msg for e in errors):
                errors.append(
                    {
                        "busid": sbid,
                        "err_code": r_err_code or "other",
                        "message": r_err_msg,
                    }
                )
            if root_err_code is None and r_err_code:
                root_err_code = r_err_code
                root_err_msg = r_err_msg or r_err_code
            l_dev = _clamp_int(raw_root.get("devices"), 0)
            l_dev_max = _clamp_int(raw_root.get("devices_max"), DEFAULT_MAX_CHILDREN)
            l_omit = _clamp_int(raw_root.get("omitted"), 0)
            l_in = _clamp_int(raw_root.get("ep_in"), 0)
            l_in_max = _clamp_int(raw_root.get("ep_in_max"), DEFAULT_MAX_EP_IN)
            l_out = _clamp_int(raw_root.get("ep_out"), 0)
            l_out_max = _clamp_int(raw_root.get("ep_out_max"), DEFAULT_MAX_EP_OUT)
            l_if = _clamp_int(raw_root.get("ifaces"), 0)
            l_if_max = _clamp_int(raw_root.get("ifaces_max"), DEFAULT_MAX_IFACES)
            l_cfg = _clamp_int(raw_root.get("config_bytes"), 0)
            l_cfg_max = _clamp_int(
                raw_root.get("config_bytes_max"), DEFAULT_MAX_CONFIG_BYTES
            )
            l_mode = str(raw_root.get("mode") or "empty")
            l_active = raw_root.get("active") is True
        else:
            l_dev = sb_acc["devices"]
            l_dev_max = DEFAULT_MAX_CHILDREN
            l_omit = 0
            l_in = sb_acc["ep_in"]
            l_in_max = DEFAULT_MAX_EP_IN
            l_out = sb_acc["ep_out"]
            l_out_max = DEFAULT_MAX_EP_OUT
            l_if = sb_acc["ifaces"]
            l_if_max = DEFAULT_MAX_IFACES
            l_cfg = 0
            l_cfg_max = DEFAULT_MAX_CONFIG_BYTES
            l_mode = (
                "empty" if l_dev == 0 else ("single" if l_dev == 1 else "composite")
            )
            l_active = False
            r_err_code = None
            r_err_msg = None

        lanes_out.append(
            {
                "busid": sbid,
                "lane": lnum,
                "mode": l_mode,
                "active": l_active,
                "devices": l_dev,
                "devices_max": l_dev_max,
                "omitted": l_omit,
                "ep_in": l_in,
                "ep_in_max": l_in_max,
                "ep_out": l_out,
                "ep_out_max": l_out_max,
                "ifaces": l_if,
                "ifaces_max": l_if_max,
                "config_bytes": l_cfg,
                "config_bytes_max": l_cfg_max,
                "err_code": r_err_code,
                "error": r_err_msg,
            }
        )
        total_devices += l_dev
        total_devices_max += l_dev_max
        total_root_omitted += l_omit
        total_ep_in += l_in
        total_ep_in_max += l_in_max
        total_ep_out += l_out
        total_ep_out_max += l_out_max
        total_ifaces += l_if
        total_ifaces_max += l_if_max
        max_cfg = max(max_cfg, l_cfg)
        max_cfg_cap = l_cfg_max

    leaf_omitted = sum(
        1 for leaf in leaf_nodes if leaf["status"] in ("omitted", "unbound", "error")
    )
    total_omitted = max(total_root_omitted, leaf_omitted)
    if root_err_code is None and errors:
        root_err_code = str(errors[0]["err_code"])
        root_err_msg = root_err_msg or str(errors[0]["message"])

    root_node["lanes"] = lanes_out
    if not root_node["is_hub"]:
        # Direct non-hub device on sharded port: Lane 0 owns the single device.
        total_devices_max = 1
        total_ep_in_max = DEFAULT_MAX_EP_IN
        total_ep_out_max = DEFAULT_MAX_EP_OUT
        total_ifaces_max = DEFAULT_MAX_IFACES
        mode = "direct"
    else:
        mode = "empty" if total_devices == 0 and total_omitted == 0 else "sharded"

    return (
        {
            "mode": mode,
            "devices": total_devices,
            "devices_max": total_devices_max,
            "omitted": total_omitted,
            "ep_in": total_ep_in,
            "ep_in_max": total_ep_in_max,
            "ep_out": total_ep_out,
            "ep_out_max": total_ep_out_max,
            "ifaces": total_ifaces,
            "ifaces_max": total_ifaces_max,
            "config_bytes": max_cfg,
            "config_bytes_max": max_cfg_cap,
            "err_code": root_err_code,
            "error": root_err_msg,
        },
        errors,
    )


def _group_root_busids(
    nodes: dict[str, dict[str, Any]],
    configured: list[str] | None,
    tlsd_roots: dict[str, Any],
) -> list[tuple[str, list[str]]]:
    """Group configured (possibly sharded) busids by physical root busid."""
    if configured:
        grouped: dict[str, list[str]] = {}
        for item in configured:
            phys, _ = _split_sharded_busid(item)
            if phys not in nodes:
                continue
            entries = grouped.setdefault(phys, [])
            if item not in entries:
                entries.append(item)
        return list(grouped.items())

    # Top-level external devices/hubs attached to root hubs (no parent in nodes).
    phys_roots = sorted(
        busid
        for busid, node in nodes.items()
        if node["parent_busid"] is None or node["parent_busid"] not in nodes
    )
    groups: list[tuple[str, list[str]]] = []
    for phys in phys_roots:
        prefix = f"{phys}#"
        shards = sorted(
            key
            for key in tlsd_roots
            if isinstance(key, str)
            and key.startswith(prefix)
            and _SHARDED_BUSID_RE.fullmatch(key)
        )
        groups.append((phys, shards if shards else [phys]))
    return groups


def build_device_usb_topology(
    *,
    sysfs_dir: Path = DEFAULT_SYSFS_USB,
    tlsd_status_path: Path = DEFAULT_TLSD_STATUS,
    configured_busids: list[str] | None = None,
    node_id: str | None = None,
) -> Body:
    """Build the device-box USB hub tree, resource summary, and active errors."""
    nodes = _scan_sysfs_nodes(sysfs_dir)
    tlsd_doc = load_tlsd_status(tlsd_status_path)
    raw_roots = tlsd_doc.get("roots") if isinstance(tlsd_doc, dict) else None
    tlsd_roots: dict[str, Any] = raw_roots if isinstance(raw_roots, dict) else {}
    raw_hubs = tlsd_doc.get("hubs") if isinstance(tlsd_doc, dict) else None
    tlsd_hubs: dict[str, Any] = raw_hubs if isinstance(raw_hubs, dict) else {}

    root_groups = _group_root_busids(nodes, configured_busids, tlsd_roots)

    # Wire parent -> children links across the discovered sysfs tree.
    for busid in sorted(nodes):
        parent = nodes[busid]["parent_busid"]
        if parent is not None and parent in nodes:
            nodes[parent]["children"].append(nodes[busid])

    roots_out: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []

    total_devices = 0
    total_devices_max = 0
    total_omitted = 0
    total_ep_in = 0
    total_ep_in_max = 0
    total_ep_out = 0
    total_ep_out_max = 0
    total_ifaces = 0
    total_ifaces_max = 0
    total_cfg = 0
    total_cfg_max = DEFAULT_MAX_CONFIG_BYTES
    agg_err_code: str | None = None
    agg_error: str | None = None

    def _collect_leaves(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
        if not node["is_hub"]:
            out.append(node)
            return
        for child in node["children"]:
            _collect_leaves(child, out)

    for root_busid, shard_busids in root_groups:
        root_node = nodes[root_busid]
        leaves: list[dict[str, Any]] = []
        _collect_leaves(root_node, leaves)
        sharded = any("#" in sb for sb in shard_busids)
        if sharded:
            has_tlsd = any(
                isinstance(tlsd_roots.get(sb), dict) for sb in shard_busids
            ) or isinstance(tlsd_hubs.get(root_busid), dict)
            if has_tlsd:
                hub_raw = tlsd_hubs.get(root_busid)
                stats, errs = _merge_tlsd_sharded_root(
                    root_busid,
                    root_node,
                    leaves,
                    shard_busids,
                    tlsd_roots,
                    hub_raw if isinstance(hub_raw, dict) else None,
                )
            else:
                stats, errs = _project_sharded_root_from_sysfs(
                    root_busid, root_node, leaves, shard_busids
                )
        else:
            tlsd_root = (
                tlsd_roots.get(root_busid) if isinstance(tlsd_roots, dict) else None
            )
            if isinstance(tlsd_root, dict):
                stats, errs = _merge_tlsd_root(root_busid, tlsd_root, leaves)
            else:
                stats, errs = _project_root_from_sysfs(root_busid, root_node, leaves)
        root_node["mode"] = stats["mode"]
        roots_out.append(root_node)
        all_errors.extend(errs)
        total_devices += int(stats["devices"])
        total_devices_max += int(stats["devices_max"])
        total_omitted += int(stats["omitted"])
        total_ep_in += int(stats["ep_in"])
        total_ep_in_max += int(stats["ep_in_max"])
        total_ep_out += int(stats["ep_out"])
        total_ep_out_max += int(stats["ep_out_max"])
        total_ifaces += int(stats["ifaces"])
        total_ifaces_max += int(stats["ifaces_max"])
        total_cfg = max(total_cfg, int(stats["config_bytes"]))
        total_cfg_max = int(stats["config_bytes_max"])
        if agg_err_code is None and stats["err_code"]:
            agg_err_code = str(stats["err_code"])
            agg_error = str(stats["error"]) if stats["error"] else agg_err_code

    if not root_groups:
        lane_mult = (
            max(1, len(configured_busids))
            if configured_busids and any("#" in b for b in configured_busids)
            else 1
        )
        total_devices_max = DEFAULT_MAX_CHILDREN * lane_mult
        total_ep_in_max = DEFAULT_MAX_EP_IN * lane_mult
        total_ep_out_max = DEFAULT_MAX_EP_OUT * lane_mult
        total_ifaces_max = DEFAULT_MAX_IFACES * lane_mult

    summary: Body = {
        "devices": min(MAX_USB_COUNT, total_devices),
        "devices_max": min(MAX_USB_COUNT, total_devices_max),
        "omitted": min(MAX_USB_COUNT, total_omitted),
        "ep_in": min(MAX_USB_COUNT, total_ep_in),
        "ep_in_max": min(MAX_USB_COUNT, total_ep_in_max),
        "ep_out": min(MAX_USB_COUNT, total_ep_out),
        "ep_out_max": min(MAX_USB_COUNT, total_ep_out_max),
        "ifaces": min(MAX_USB_COUNT, total_ifaces),
        "ifaces_max": min(MAX_USB_COUNT, total_ifaces_max),
        "config_bytes": min(MAX_USB_COUNT * 16, total_cfg),
        "config_bytes_max": total_cfg_max,
        "err_code": agg_err_code,
        "error": agg_error,
    }
    return {
        "schema_version": 1,
        "role": "device",
        "node_id": node_id,
        "summary": summary,
        "roots": roots_out,
        "errors": all_errors,
    }


def summary_from_topology(topology: Body) -> UsbResourceSummary | None:
    """Convert a topology document's ``summary`` into a wire-safe summary."""
    raw = topology.get("summary")
    if not isinstance(raw, dict):
        return None
    return UsbResourceSummary.from_wire(raw)


def build_computer_usb_topology(
    *,
    udc: str = "",
    socket_path: str = DEFAULT_SOCKET,
    sysfs_udc: Path = DEFAULT_SYSFS_UDC,
    node_id: str | None = None,
    worker_status: WorkerStatus | None = None,
) -> Body:
    """Build the computer-box USB gadget topology and UDC budget document."""
    status = worker_status
    socket_err: str | None = None
    if status is None:
        try:
            status = ControlClient(socket_path, timeout=1.0).status()
        except ControlError as exc:
            socket_err = str(exc)

    udc_name = udc or (status.udc if status is not None else "")
    udc_state = "unavailable"
    udc_speed = "unknown"
    if udc_name:
        udc_dir = sysfs_udc / udc_name
        udc_state = _read_text(udc_dir / "state", 64) or "unavailable"
        udc_speed = _read_text(udc_dir / "current_speed", 64) or "unknown"

    errors: list[dict[str, Any]] = []
    if socket_err:
        err_code = "udc_fault"
        errors.append(
            {"busid": udc_name or "udc", "err_code": err_code, "message": socket_err}
        )
        return {
            "schema_version": 1,
            "role": "computer",
            "node_id": node_id,
            "summary": {
                "devices": 0,
                "devices_max": 1,
                "omitted": 0,
                "ep_in": 0,
                "ep_in_max": DEFAULT_MAX_EP_IN,
                "ep_out": 0,
                "ep_out_max": DEFAULT_MAX_EP_OUT,
                "ifaces": 0,
                "ifaces_max": DEFAULT_MAX_IFACES,
                "config_bytes": 0,
                "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
                "err_code": err_code,
                "error": socket_err,
            },
            "roots": [],
            "errors": errors,
        }

    assert status is not None
    usb_raw = status.usb if isinstance(status.usb, dict) else {}
    presented = status.state in (
        "presenting",
        "attached",
        "default",
        "addressed",
        "configured",
        "suspended",
    )
    devices = _clamp_int(usb_raw.get("devices"), 1 if presented else 0)
    devices_max = _clamp_int(usb_raw.get("devices_max"), 1)
    ep_in = _clamp_int(usb_raw.get("ep_in"), 0)
    ep_in_max = _clamp_int(usb_raw.get("ep_in_max"), DEFAULT_MAX_EP_IN)
    ep_out = _clamp_int(usb_raw.get("ep_out"), 0)
    ep_out_max = _clamp_int(usb_raw.get("ep_out_max"), DEFAULT_MAX_EP_OUT)
    ifaces = _clamp_int(usb_raw.get("ifaces"), 0)
    ifaces_max = _clamp_int(usb_raw.get("ifaces_max"), DEFAULT_MAX_IFACES)

    raw_err_code = usb_raw.get("err_code")
    err_code_val: str | None = (
        raw_err_code
        if isinstance(raw_err_code, str) and raw_err_code in USB_ERROR_CODES
        else None
    )
    err_msg: str | None = None
    if status.state in ("rejected", "error") or (
        status.detail and status.state != "connecting"
    ):
        err_msg = status.detail or status.state
        if err_code_val is None:
            err_code_val = classify_usb_error(err_msg)
    if err_msg:
        errors.append(
            {
                "busid": status.target.busid if status.target else (udc_name or "udc"),
                "err_code": err_code_val or "other",
                "message": err_msg,
            }
        )

    children: list[dict[str, Any]] = []
    if status.target is not None:
        dev = status.device
        _, target_lane = _split_sharded_busid(status.target.busid)
        child_entry: dict[str, Any] = {
            "busid": status.target.busid,
            "parent_busid": udc_name or "udc",
            "is_hub": False,
            "device_class": "",
            "vendor": dev.get("vendor", ""),
            "product": dev.get("product", ""),
            "manufacturer": f"remote {status.target.host}:{status.target.port}",
            "product_name": (
                "Yoke Composite Hub"
                if dev.get("vendor") == "1d6b" and dev.get("product") == "0104"
                else f"USB/IP {status.target.busid}"
            ),
            "speed": status.link_speed or dev.get("presented_speed", "unknown"),
            "max_power_ma": None,
            "driver": "raw-gadget",
            "usbip_status": None,
            "ifaces": ifaces,
            "ep_in": ep_in,
            "ep_out": ep_out,
            "status": "error"
            if status.state in ("rejected", "error")
            else status.state,
            "err_code": err_code_val,
            "reason": err_msg,
            "children": [],
        }
        if target_lane is not None:
            child_entry["lane"] = target_lane
        children.append(child_entry)

    roots: list[dict[str, Any]] = []
    if udc_name or children:
        roots.append(
            {
                "busid": udc_name or "udc",
                "parent_busid": None,
                "mode": "gadget",
                "is_hub": True,
                "device_class": "udc",
                "vendor": "",
                "product": "",
                "manufacturer": "UDC",
                "product_name": f"{udc_name or 'udc'} ({udc_state})",
                "speed": status.link_speed or udc_speed,
                "max_power_ma": None,
                "driver": "dwc3-gadget",
                "usbip_status": None,
                "ifaces": ifaces,
                "ep_in": ep_in,
                "ep_out": ep_out,
                "status": udc_state,
                "err_code": err_code_val,
                "reason": err_msg,
                "children": children,
            }
        )

    return {
        "schema_version": 1,
        "role": "computer",
        "node_id": node_id,
        "summary": {
            "devices": devices,
            "devices_max": devices_max,
            "omitted": 0,
            "ep_in": ep_in,
            "ep_in_max": ep_in_max,
            "ep_out": ep_out,
            "ep_out_max": ep_out_max,
            "ifaces": ifaces,
            "ifaces_max": ifaces_max,
            "config_bytes": 0,
            "config_bytes_max": DEFAULT_MAX_CONFIG_BYTES,
            "err_code": err_code_val,
            "error": err_msg,
        },
        "roots": roots,
        "errors": errors,
    }


def format_usb_tree_lines(topology: Body, *, ascii_only: bool = False) -> list[str]:
    """Render a compact indented USB chain suitable for TUI dropdowns and CLI."""
    lines: list[str] = []
    summary = topology.get("summary")
    if isinstance(summary, dict):
        dev = summary.get("devices", 0)
        dev_max = summary.get("devices_max", 0)
        ep_in = summary.get("ep_in", 0)
        ep_in_max = summary.get("ep_in_max", 0)
        ep_out = summary.get("ep_out", 0)
        ep_out_max = summary.get("ep_out_max", 0)
        ifaces = summary.get("ifaces", 0)
        ifaces_max = summary.get("ifaces_max", 0)
        omitted = summary.get("omitted", 0)
        err_code = summary.get("err_code")
        header = (
            f"USB Budget: {dev}/{dev_max} dev | "
            f"{ep_in}/{ep_in_max} IN | {ep_out}/{ep_out_max} OUT | "
            f"{ifaces}/{ifaces_max} ifaces"
        )
        cfg_bytes = summary.get("config_bytes", 0)
        cfg_max = summary.get("config_bytes_max", 0)
        if (
            isinstance(cfg_bytes, int)
            and cfg_bytes > 0
            and isinstance(cfg_max, int)
            and cfg_max > 0
        ):
            header += f" | {cfg_bytes}/{cfg_max}B"
        if isinstance(omitted, int) and omitted > 0:
            code_tag = f": {err_code}" if err_code else ""
            header += f"  [!{omitted} omitted{code_tag}]"
        elif err_code:
            header += f"  [err: {err_code}]"
        lines.append(header)

    branch_mid = "|-- " if ascii_only else "├─ "
    branch_end = "`-- " if ascii_only else "└─ "
    trunk = "|   " if ascii_only else "│  "
    blank = "    " if ascii_only else "   "

    def _walk(items: list[Any], prefix: str) -> None:
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            last = idx == len(items) - 1
            connector = branch_end if last else branch_mid
            busid = str(item.get("busid", "?"))
            status = str(
                item.get("status") or ("hub" if item.get("is_hub") else "?")
            ).upper()
            lane = item.get("lane")
            if type(lane) is int and not item.get("is_hub"):
                status = f"{status} L{lane}"
            vendor = str(item.get("vendor") or "")
            product = str(item.get("product") or "")
            vidpid = f" ({vendor}:{product})" if vendor and product else ""
            label_parts = [
                str(item.get("manufacturer") or "").strip(),
                str(item.get("product_name") or "").strip(),
            ]
            label = " ".join(p for p in label_parts if p) or (
                "USB Hub" if item.get("is_hub") else "USB Device"
            )
            speed = str(item.get("speed") or "")
            meta_parts: list[str] = []
            if speed and speed != "unknown":
                meta_parts.append(speed)
            lanes = item.get("lanes")
            if isinstance(lanes, list) and len(lanes) > 1:
                lane_tags = [
                    f"L{ln.get('lane', i)}:"
                    f"{ln.get('devices', 0)}/{ln.get('devices_max', 8)}"
                    for i, ln in enumerate(lanes)
                    if isinstance(ln, dict)
                ]
                if lane_tags:
                    meta_parts.append(f"{len(lanes)} lanes {' '.join(lane_tags)}")
            if not item.get("is_hub"):
                ifaces_n = item.get("ifaces", 0)
                in_n = item.get("ep_in", 0)
                out_n = item.get("ep_out", 0)
                up = "IN" if ascii_only else "↑"
                dn = "OUT" if ascii_only else "↓"
                meta_parts.append(f"{ifaces_n}if {in_n}{up} {out_n}{dn}")
            reason = item.get("reason")
            err_code = item.get("err_code")
            suffix = ""
            if isinstance(reason, str) and reason:
                suffix = f" -- {reason}"
            elif isinstance(err_code, str) and err_code:
                suffix = f" -- {err_code}"
            meta = f" [{' '.join(meta_parts)}]" if meta_parts else ""
            lines.append(
                f"{prefix}{connector}{busid} [{status}] {label}{vidpid}{meta}{suffix}"
            )
            children = item.get("children")
            if isinstance(children, list) and children:
                _walk(children, prefix + (blank if last else trunk))

    roots = topology.get("roots")
    if isinstance(roots, list) and roots:
        _walk(roots, "")
    else:
        lines.append("(no USB devices attached)")

    errors = topology.get("errors")
    if isinstance(errors, list):
        for err in errors[:4]:
            if isinstance(err, dict):
                bid = err.get("busid", "")
                code = err.get("err_code", "error")
                msg = err.get("message", "")
                lines.append(f"Error [{code}] {bid}: {msg}".strip())
    return lines
