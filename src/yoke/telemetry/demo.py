"""Deterministic synthetic telemetry; no clocks, sockets or hardware access."""

from __future__ import annotations

import math
from typing import Any

from yoke.core.types import Body, UsbResourceSummary
from yoke.telemetry.collector import DebugContext
from yoke.telemetry.model import DeviceSnapshot, Snapshot


def demo_snapshot(now: float) -> Snapshot:
    """Build a repeatable example from elapsed seconds supplied by the caller."""
    if not math.isfinite(now):
        raise ValueError("demo elapsed time must be finite")
    elapsed = max(0.0, now)
    tick = int(elapsed)
    cpu = 0.19 + 0.12 * math.sin(elapsed / 5) + 0.035 * math.cos(elapsed / 1.7)
    memory = 0.43 + 0.025 * math.sin(elapsed / 19)
    rx = 312_000 + 190_000 * (1 + math.sin(elapsed / 7))
    tx = 76_000 + 48_000 * (1 + math.cos(elapsed / 11))
    definitions = (
        (
            "camera-east",
            "East camera (demo)",
            "hdmi",
            "producer",
            "active",
            True,
            None,
            "Demo backend reports ready",
        ),
        (
            "display-den",
            "Den display (demo)",
            "hdmi",
            "consumer",
            "active",
            True,
            "camera-east",
            "Demo IGMP membership applied",
        ),
        (
            "display-studio",
            "Studio display (demo)",
            "hdmi",
            "consumer",
            "pending",
            True,
            "camera-east",
            "Demo backend awaiting attachment",
        ),
        (
            "usb-desk",
            "Desk USB exporter (demo)",
            "usb",
            "producer",
            "active",
            True,
            None,
            (
                "3 device(s) exported via hub (1-1.1, 1-1.2, 1-1.4.1); "
                "1 omitted (ep_in_full)"
            ),
        ),
        (
            "usb-workstation",
            "Workstation USB (demo)",
            "usb",
            "consumer",
            "active",
            True,
            "usb-desk",
            "1d6b:0104 configured at high; UDC fcc00000.usb state configured",
        ),
        (
            "display-spare",
            "Spare display (demo)",
            "hdmi",
            "consumer",
            "idle",
            False,
            None,
            "Demo endpoint last seen before silence",
        ),
    )
    usb_by_id: dict[str, UsbResourceSummary] = {
        "usb-desk": UsbResourceSummary(
            devices=3,
            devices_max=8,
            omitted=1,
            ep_in=7,
            ep_in_max=7,
            ep_out=2,
            ep_out_max=7,
            ifaces=9,
            ifaces_max=32,
            err_code="ep_in_full",
        ),
        "usb-workstation": UsbResourceSummary(
            devices=1,
            devices_max=1,
            omitted=0,
            ep_in=7,
            ep_in_max=7,
            ep_out=2,
            ep_out_max=7,
            ifaces=9,
            ifaces_max=32,
            err_code=None,
        ),
    }
    usb_errors_by_id: dict[str, dict[str, int]] = {
        "usb-desk": {"ep_in_full": 1},
    }
    admin_host_by_id: dict[str, str] = {
        "usb-desk": "192.0.2.20",
        "usb-workstation": "192.0.2.21",
    }
    devices = tuple(
        DeviceSnapshot(
            node_id=node_id,
            name=name,
            kind=kind,
            role=role,
            state=state,
            live=live,
            last_seen_age_seconds=(elapsed % 2 + index / 10) if live else 48 + elapsed,
            pairing_producer=pair,
            driver_detail=detail,
            control_frames=150 + tick // 2 + index * 11,
            control_bytes=(150 + tick // 2 + index * 11) * 368,
            events={"media-up": 1, "pairing-applied": 1} if pair else {},
            usb=usb_by_id.get(node_id),
            usb_errors=dict(usb_errors_by_id.get(node_id, {})),
            admin_host=admin_host_by_id.get(node_id),
        )
        for index, (node_id, name, kind, role, state, live, pair, detail) in enumerate(
            definitions
        )
    )
    total_memory = 8 * 1024**3
    return Snapshot(
        uptime_seconds=elapsed,
        authentication="demo",
        devices=devices,
        observer={"ok": 1048 + tick * 3, "bad-sig": 0, "malformed": 0},
        host={
            "scope": "collector-host",
            "node_id": None,
            "cpu": {"busy_ratio": cpu, "logical_count": 4, "load1": 0.74 + cpu},
            "memory": {
                "total_bytes": total_memory,
                "available_bytes": int(total_memory * (1 - memory)),
                "used_ratio": memory,
            },
            "swap": {
                "total_bytes": 2 * 1024**3,
                "free_bytes": 2 * 1024**3,
                "used_ratio": 0.0,
            },
            "network": [
                {
                    "interface": "demo0",
                    "rx_bytes": 400_000_000 + tick * 502_000,
                    "tx_bytes": 120_000_000 + tick * 124_000,
                    "rx_errors": 0,
                    "tx_errors": 0,
                    "rx_dropped": 0,
                    "tx_dropped": 0,
                    "rx_bytes_per_second": rx,
                    "tx_bytes_per_second": tx,
                }
            ],
            "temperatures": [{"sensor": "demo-package", "celsius": 44 + cpu * 12}],
            "uptime_seconds": 18_000 + elapsed,
        },
    )


def demo_debug_context(snapshot: Snapshot) -> DebugContext:
    """Build synthetic inspection and log views matching a demo snapshot."""
    nodes: dict[str, dict[str, Any]] = {}
    media_by_id: dict[str, dict[str, Any]] = {
        "camera-east": {"group": "239.10.0.1", "port": 5004},
        "usb-desk": {"host": "192.0.2.20", "port": 3240, "busids": ["1-1"]},
    }
    log_lines: list[str] = []
    for device in snapshot.devices:
        paired_consumers = (
            sorted(
                peer.node_id
                for peer in snapshot.devices
                if peer.role == "consumer" and peer.pairing_producer == device.node_id
            )
            if device.role == "producer"
            else []
        )
        ds: dict[str, Any] = {}
        if device.driver_detail is not None:
            ds["detail"] = device.driver_detail
        if device.usb is not None:
            ds["usb"] = device.usb.to_wire()
        nodes[device.node_id] = {
            "schema_version": 1,
            "authentication": "demo",
            "node": {
                "id": device.node_id,
                "role": device.role,
                "kind": device.kind,
                "name": device.name,
                "state": device.state,
                "live": device.live,
                "stale": not device.live,
                "age_seconds": round(device.last_seen_age_seconds, 6),
                "err": None,
                "driver_status": ds or None,
                "pairing": (
                    {
                        "producer": device.pairing_producer,
                        "version": [1, "demo-cli"]
                        if device.pairing_producer
                        else [0, ""],
                    }
                    if device.role == "consumer"
                    else None
                ),
                "media": media_by_id.get(device.node_id),
                "paired_consumers": paired_consumers,
                "last_intent": None,
            },
            "counts": dict(snapshot.observer),
        }
        summary = f"{device.role}/{device.kind} state={device.state}"
        if device.pairing_producer:
            summary += f" pairing={device.pairing_producer}@[1,demo-cli]"
        log_lines.append(
            f"+{snapshot.uptime_seconds:8.3f}s {device.node_id:<16} ann  {summary}"
        )
    return DebugContext(nodes=nodes, log=tuple(log_lines))


def demo_usb_topology(node_id: str) -> Body | None:
    """Return deterministic synthetic USB chains for demo USB endpoints."""
    if node_id == "usb-desk":
        return {
            "schema_version": 1,
            "role": "device",
            "node_id": "usb-desk",
            "summary": {
                "devices": 3,
                "devices_max": 8,
                "omitted": 1,
                "ep_in": 7,
                "ep_in_max": 7,
                "ep_out": 2,
                "ep_out_max": 7,
                "ifaces": 9,
                "ifaces_max": 32,
                "config_bytes": 312,
                "config_bytes_max": 4096,
                "err_code": "ep_in_full",
                "error": "omitted 1-1.4.2: composite exceeds 7 IN endpoints",
            },
            "roots": [
                {
                    "busid": "1-1",
                    "parent_busid": None,
                    "mode": "composite",
                    "is_hub": True,
                    "device_class": "09",
                    "vendor": "05e3",
                    "product": "0610",
                    "manufacturer": "Genesys Logic",
                    "product_name": "USB2.1 Hub",
                    "speed": "high",
                    "max_power_ma": 100,
                    "driver": "hub",
                    "usbip_status": None,
                    "ifaces": 1,
                    "ep_in": 1,
                    "ep_out": 0,
                    "status": "hub",
                    "err_code": None,
                    "reason": None,
                    "children": [
                        {
                            "busid": "1-1.1",
                            "parent_busid": "1-1",
                            "is_hub": False,
                            "device_class": "00",
                            "vendor": "046d",
                            "product": "c52b",
                            "manufacturer": "Logitech",
                            "product_name": "Unifying Receiver",
                            "speed": "full",
                            "max_power_ma": 98,
                            "driver": "usbip-host",
                            "usbip_status": 2,
                            "ifaces": 3,
                            "ep_in": 3,
                            "ep_out": 0,
                            "status": "included",
                            "err_code": None,
                            "reason": None,
                            "children": [],
                        },
                        {
                            "busid": "1-1.2",
                            "parent_busid": "1-1",
                            "is_hub": False,
                            "device_class": "00",
                            "vendor": "0951",
                            "product": "16a4",
                            "manufacturer": "Kingston",
                            "product_name": "USB Audio Headset",
                            "speed": "full",
                            "max_power_ma": 100,
                            "driver": "usbip-host",
                            "usbip_status": 2,
                            "ifaces": 4,
                            "ep_in": 2,
                            "ep_out": 2,
                            "status": "included",
                            "err_code": None,
                            "reason": None,
                            "children": [],
                        },
                        {
                            "busid": "1-1.4",
                            "parent_busid": "1-1",
                            "is_hub": True,
                            "device_class": "09",
                            "vendor": "1a40",
                            "product": "0101",
                            "manufacturer": "Terminus",
                            "product_name": "4-Port Internal Hub",
                            "speed": "high",
                            "max_power_ma": 100,
                            "driver": "hub",
                            "usbip_status": None,
                            "ifaces": 1,
                            "ep_in": 1,
                            "ep_out": 0,
                            "status": "hub",
                            "err_code": None,
                            "reason": None,
                            "children": [
                                {
                                    "busid": "1-1.4.1",
                                    "parent_busid": "1-1.4",
                                    "is_hub": False,
                                    "device_class": "00",
                                    "vendor": "3434",
                                    "product": "0611",
                                    "manufacturer": "Keychron",
                                    "product_name": "Q1 Keyboard",
                                    "speed": "full",
                                    "max_power_ma": 500,
                                    "driver": "usbip-host",
                                    "usbip_status": 2,
                                    "ifaces": 2,
                                    "ep_in": 2,
                                    "ep_out": 0,
                                    "status": "included",
                                    "err_code": None,
                                    "reason": None,
                                    "children": [],
                                },
                                {
                                    "busid": "1-1.4.2",
                                    "parent_busid": "1-1.4",
                                    "is_hub": False,
                                    "device_class": "00",
                                    "vendor": "1b1c",
                                    "product": "1b2d",
                                    "manufacturer": "Corsair",
                                    "product_name": "Gaming Mouse",
                                    "speed": "full",
                                    "max_power_ma": 500,
                                    "driver": "usbip-host",
                                    "usbip_status": 1,
                                    "ifaces": 2,
                                    "ep_in": 2,
                                    "ep_out": 0,
                                    "status": "omitted",
                                    "err_code": "ep_in_full",
                                    "reason": "composite exceeds 7 IN endpoints",
                                    "children": [],
                                },
                            ],
                        },
                    ],
                }
            ],
            "errors": [
                {
                    "busid": "1-1.4.2",
                    "err_code": "ep_in_full",
                    "message": "composite exceeds 7 IN endpoints",
                }
            ],
        }
    if node_id == "usb-workstation":
        return {
            "schema_version": 1,
            "role": "computer",
            "node_id": "usb-workstation",
            "summary": {
                "devices": 1,
                "devices_max": 1,
                "omitted": 0,
                "ep_in": 7,
                "ep_in_max": 7,
                "ep_out": 2,
                "ep_out_max": 7,
                "ifaces": 9,
                "ifaces_max": 32,
                "config_bytes": 0,
                "config_bytes_max": 4096,
                "err_code": None,
                "error": None,
            },
            "roots": [
                {
                    "busid": "fcc00000.usb",
                    "parent_busid": None,
                    "mode": "gadget",
                    "is_hub": True,
                    "device_class": "udc",
                    "vendor": "",
                    "product": "",
                    "manufacturer": "UDC",
                    "product_name": "fcc00000.usb (configured)",
                    "speed": "high",
                    "max_power_ma": None,
                    "driver": "dwc3-gadget",
                    "usbip_status": None,
                    "ifaces": 9,
                    "ep_in": 7,
                    "ep_out": 2,
                    "status": "configured",
                    "err_code": None,
                    "reason": None,
                    "children": [
                        {
                            "busid": "1-1",
                            "parent_busid": "fcc00000.usb",
                            "is_hub": False,
                            "device_class": "ef",
                            "vendor": "1d6b",
                            "product": "0104",
                            "manufacturer": "remote 192.0.2.20:3240",
                            "product_name": "Yoke Composite Hub",
                            "speed": "high",
                            "max_power_ma": 500,
                            "driver": "raw-gadget",
                            "usbip_status": None,
                            "ifaces": 9,
                            "ep_in": 7,
                            "ep_out": 2,
                            "status": "configured",
                            "err_code": None,
                            "reason": None,
                            "children": [],
                        }
                    ],
                }
            ],
            "errors": [],
        }
    return None
