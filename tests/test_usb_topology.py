"""Offline unit tests for ADR 0038 USB resource observability & topology."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from yoke.cli import render_status_table
from yoke.control import render_inspect_text
from yoke.core.node import Node
from yoke.core.types import (
    DriverStatus,
    FrameType,
    Kind,
    NodeConfig,
    NodeState,
    PersistedState,
    Role,
    SendFrame,
    UsbResourceSummary,
)
from yoke.drivers.gadget import UsbGadgetDriver
from yoke.drivers.shellcmd import CommandResult
from yoke.drivers.usbip import UsbipBindDriver
from yoke.snoop import NodeView
from yoke.usb import ch9
from yoke.usb.control import Route, Target, WorkerStatus
from yoke.usb.descriptors import (
    AltSetting,
    Configuration,
    DeviceDescriptor,
    Endpoint,
    UdcBudget,
    check_supported,
)
from yoke.usb_topology import (
    build_computer_usb_topology,
    build_device_usb_topology,
    classify_usb_error,
    format_usb_tree_lines,
)


def _mk_usb_sysfs_dev(
    root: Path,
    busid: str,
    *,
    dev_class: str = "00",
    vendor: str = "046d",
    product: str = "c52b",
    manufacturer: str = "Vendor",
    product_name: str = "Device",
    speed: str = "12",
    driver: str | None = "usbip-host",
    usbip_status: int | None = 2,
    eps: list[tuple[int, int, int]] | None = None,
) -> Path:
    dev = root / busid
    dev.mkdir(parents=True, exist_ok=True)
    (dev / "bDeviceClass").write_text(f"{dev_class}\n", encoding="utf-8")
    (dev / "idVendor").write_text(f"{vendor}\n", encoding="utf-8")
    (dev / "idProduct").write_text(f"{product}\n", encoding="utf-8")
    (dev / "manufacturer").write_text(f"{manufacturer}\n", encoding="utf-8")
    (dev / "product").write_text(f"{product_name}\n", encoding="utf-8")
    (dev / "speed").write_text(f"{speed}\n", encoding="utf-8")
    (dev / "bMaxPower").write_text("100mA\n", encoding="utf-8")
    if driver is not None:
        drv_dir = root.parent / "_drivers" / driver
        drv_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(drv_dir, dev / "driver")
    if usbip_status is not None:
        (dev / "usbip_status").write_text(f"{usbip_status}\n", encoding="utf-8")
    if eps:
        (dev / "bNumInterfaces").write_text(f"{len(eps)}\n", encoding="utf-8")
        for idx, (addr, attrs, max_pkt) in enumerate(eps):
            if_dir = dev / f"{busid}:1.{idx}"
            if_dir.mkdir(exist_ok=True)
            ep_dir = if_dir / f"ep_{addr:02x}"
            ep_dir.mkdir(exist_ok=True)
            (ep_dir / "bEndpointAddress").write_text(f"{addr:02x}\n", encoding="utf-8")
            (ep_dir / "bmAttributes").write_text(f"{attrs:02x}\n", encoding="utf-8")
            (ep_dir / "wMaxPacketSize").write_text(f"{max_pkt:04x}\n", encoding="utf-8")
    return dev


def test_usb_resource_summary_wire_roundtrip_and_unknown_err_code() -> None:
    summary = UsbResourceSummary(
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
    )
    wire = summary.to_wire()
    assert UsbResourceSummary.from_wire(wire) == summary

    wire["err_code"] = "future_unseen_code"
    parsed = UsbResourceSummary.from_wire(wire)
    assert parsed is not None
    assert parsed.err_code == "other"

    clean = UsbResourceSummary(devices=1, devices_max=8)
    assert "err_code" not in clean.to_wire()


def test_node_emits_driver_status_usb_and_announces_on_change() -> None:
    cfg = NodeConfig(node_id="usb-desk", role=Role.PRODUCER, kind=Kind.USB, name="Desk")
    node = Node(
        cfg,
        state=PersistedState(),
        now=100.0,
        media={"host": "192.0.2.10", "port": 3240, "busids": ["1-1"]},
    )
    node.start(100.0)
    node.on_persist_result(1, True, 100.1)

    usb1 = UsbResourceSummary(
        devices=2, devices_max=8, ep_in=4, ep_in_max=7, ep_out=1, ep_out_max=7
    )
    fx1 = node.on_driver_status(
        DriverStatus(NodeState.ACTIVE, "2 exported", usb=usb1), 101.0
    )
    anns1 = [e for e in fx1 if isinstance(e, SendFrame) and e.type is FrameType.ANN]
    assert len(anns1) == 1
    assert anns1[0].body["driver_status"]["usb"] == usb1.to_wire()

    # Same state (ACTIVE) but new saturation -> must announce immediately.
    usb2 = UsbResourceSummary(
        devices=3,
        devices_max=8,
        omitted=1,
        ep_in=7,
        ep_in_max=7,
        ep_out=2,
        ep_out_max=7,
        err_code="ep_in_full",
    )
    fx2 = node.on_driver_status(
        DriverStatus(NodeState.ACTIVE, "3 exported; 1 omitted", usb=usb2), 102.0
    )
    anns2 = [e for e in fx2 if isinstance(e, SendFrame) and e.type is FrameType.ANN]
    assert len(anns2) == 1
    assert anns2[0].body["driver_status"]["usb"]["omitted"] == 1
    assert anns2[0].body["driver_status"]["usb"]["err_code"] == "ep_in_full"

    # Unchanged usb -> no spurious announce.
    fx3 = node.on_driver_status(
        DriverStatus(NodeState.ACTIVE, "3 exported; 1 omitted", usb=usb2), 103.0
    )
    assert not [e for e in fx3 if isinstance(e, SendFrame) and e.type is FrameType.ANN]


def test_device_usb_topology_sysfs_projection_and_tlsd_merge(tmp_path: Path) -> None:
    sysfs = tmp_path / "usb"
    _mk_usb_sysfs_dev(
        sysfs,
        "1-1",
        dev_class="09",
        vendor="05e3",
        product="0610",
        manufacturer="Genesys",
        product_name="USB2 Hub",
        speed="480",
        driver="hub",
        usbip_status=None,
    )
    _mk_usb_sysfs_dev(
        sysfs,
        "1-1.1",
        vendor="046d",
        product="c52b",
        manufacturer="Logitech",
        product_name="Receiver",
        eps=[(0x81, 0x03, 8), (0x82, 0x03, 8), (0x83, 0x03, 8), (0x84, 0x03, 8)],
    )
    _mk_usb_sysfs_dev(
        sysfs,
        "1-1.2",
        dev_class="09",
        vendor="1a40",
        product="0101",
        manufacturer="Terminus",
        product_name="SubHub",
        speed="480",
        driver="hub",
        usbip_status=None,
    )
    _mk_usb_sysfs_dev(
        sysfs,
        "1-1.2.1",
        vendor="0951",
        product="16a4",
        manufacturer="Kingston",
        product_name="Headset",
        eps=[(0x81, 0x01, 192), (0x82, 0x03, 8), (0x83, 0x03, 8), (0x02, 0x01, 192)],
    )
    _mk_usb_sysfs_dev(
        sysfs,
        "1-1.2.2",
        vendor="1b1c",
        product="1b2d",
        manufacturer="Corsair",
        product_name="Mouse",
        eps=[(0x81, 0x03, 8), (0x82, 0x03, 8)],
    )

    # Without tlsd status file: sysfs projects 7/7 IN saturated, 1-1.2.2 omitted!
    topo = build_device_usb_topology(
        sysfs_dir=sysfs,
        tlsd_status_path=tmp_path / "missing.json",
        configured_busids=["1-1"],
        node_id="usb-desk",
    )
    assert topo["role"] == "device"
    assert topo["summary"]["devices"] == 2
    assert topo["summary"]["omitted"] == 1
    assert topo["summary"]["ep_in"] == 7
    assert topo["summary"]["ep_in_max"] == 7
    assert topo["summary"]["err_code"] == "ep_in_full"
    assert len(topo["roots"]) == 1
    assert topo["roots"][0]["busid"] == "1-1"
    assert topo["roots"][0]["is_hub"] is True
    assert len(topo["errors"]) == 1
    assert topo["errors"][0]["busid"] == "1-1.2.2"

    # Merge live tlsd status file
    tlsd_file = tmp_path / "tlsd.json"
    tlsd_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated": 1795900000.0,
                "roots": {
                    "1-1": {
                        "busid": "1-1",
                        "mode": "composite",
                        "speed": "high",
                        "active": True,
                        "devices": 2,
                        "devices_max": 8,
                        "omitted": 1,
                        "ep_in": 7,
                        "ep_in_max": 7,
                        "ep_out": 1,
                        "ep_out_max": 7,
                        "ifaces": 8,
                        "ifaces_max": 32,
                        "config_bytes": 280,
                        "config_bytes_max": 4096,
                        "err_code": "ep_in_full",
                        "error": "omitted 1-1.2.2: composite exceeds 7 IN endpoints",
                        "children": [
                            {
                                "busid": "1-1.1",
                                "status": "included",
                                "ifaces": 4,
                                "ep_in": 4,
                                "ep_out": 0,
                            },
                            {
                                "busid": "1-1.2.1",
                                "status": "included",
                                "ifaces": 4,
                                "ep_in": 3,
                                "ep_out": 1,
                            },
                            {
                                "busid": "1-1.2.2",
                                "status": "omitted",
                                "ifaces": 2,
                                "ep_in": 2,
                                "ep_out": 0,
                                "err_code": "ep_in_full",
                                "reason": "composite exceeds 7 IN endpoints",
                            },
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    merged = build_device_usb_topology(
        sysfs_dir=sysfs,
        tlsd_status_path=tlsd_file,
        configured_busids=["1-1"],
        node_id="usb-desk",
    )
    assert merged["summary"]["config_bytes"] == 280
    lines = format_usb_tree_lines(merged, ascii_only=True)
    text = "\n".join(lines)
    assert "2/8 dev" in text
    assert "7/7 IN" in text
    assert "[!1 omitted: ep_in_full]" in text
    assert "1-1.2.2 [OMITTED]" in text


def test_usbip_bind_driver_surfaces_tlsd_omissions(tmp_path: Path) -> None:
    sysfs = tmp_path / "usb"
    _mk_usb_sysfs_dev(sysfs, "1-1", dev_class="09", driver="hub", usbip_status=None)
    _mk_usb_sysfs_dev(sysfs, "1-1.1", eps=[(0x81, 0x03, 8)])
    _mk_usb_sysfs_dev(sysfs, "1-1.2", eps=[(0x81, 0x03, 8)])

    tlsd_file = tmp_path / "status.json"
    tlsd_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roots": {
                    "1-1": {
                        "busid": "1-1",
                        "mode": "composite",
                        "devices": 1,
                        "devices_max": 8,
                        "omitted": 1,
                        "ep_in": 7,
                        "ep_in_max": 7,
                        "ep_out": 0,
                        "ep_out_max": 7,
                        "ifaces": 4,
                        "ifaces_max": 32,
                        "err_code": "ep_in_full",
                        "error": "omitted 1-1.2: composite exceeds 7 IN endpoints",
                        "children": [
                            {
                                "busid": "1-1.1",
                                "status": "included",
                                "ep_in": 7,
                                "ep_out": 0,
                                "ifaces": 4,
                            },
                            {
                                "busid": "1-1.2",
                                "status": "omitted",
                                "ep_in": 1,
                                "ep_out": 0,
                                "ifaces": 1,
                                "err_code": "ep_in_full",
                                "reason": "composite exceeds 7 IN endpoints",
                            },
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeRunner:
        def run(self, argv: list[str], *, timeout: float) -> CommandResult:
            del timeout
            if "list" in argv:
                return CommandResult(
                    0, "Exportable USB devices\n - 1-1.1: dev\n - 1-1.2: dev\n", ""
                )
            return CommandResult(0, "", "")

    drv = UsbipBindDriver(
        _FakeRunner(),
        host="192.0.2.10",
        busids=["1-1"],
        sysfs_root=sysfs,
        tlsd_status_path=tlsd_file,
    )
    st = drv.poll()
    assert st.state is NodeState.ACTIVE
    assert "1 omitted (ep_in_full)" in st.detail
    assert st.usb is not None
    assert st.usb.devices == 1
    assert st.usb.omitted == 1
    assert st.usb.ep_in == 7
    assert st.usb.err_code == "ep_in_full"


class _StubControlClient:
    def __init__(self, status: WorkerStatus) -> None:
        self._status = status

    def status(self) -> WorkerStatus:
        return self._status

    def route(self, route: Route) -> WorkerStatus:
        self._status = WorkerStatus(
            generation=route.generation,
            state="configured" if route.target else "idle",
            detail=self._status.detail,
            target=route.target,
            udc=self._status.udc,
            link_speed=self._status.link_speed,
            device=self._status.device,
            updated=self._status.updated,
            usb=self._status.usb,
        )
        return self._status


def test_gadget_driver_preserves_px_fault_and_usb_summary(tmp_path: Path) -> None:
    udc_dir = tmp_path / "udc" / "fcc00000.usb"
    udc_dir.mkdir(parents=True)
    (udc_dir / "state").write_text("configured\n", encoding="utf-8")
    (udc_dir / "current_speed").write_text("high-speed\n", encoding="utf-8")

    target = Target("192.0.2.10", 3240, "1-1")
    usb_dict: dict[str, object] = {
        "devices": 1,
        "devices_max": 1,
        "omitted": 0,
        "ep_in": 7,
        "ep_in_max": 7,
        "ep_out": 2,
        "ep_out_max": 7,
        "ifaces": 9,
        "ifaces_max": 32,
        "err_code": None,
    }
    fault_status = WorkerStatus(
        generation=1,
        state="configured",
        detail="UDC could not enable alternate setting: ENOSPC",
        target=target,
        udc="fcc00000.usb",
        link_speed="high",
        device={"vendor": "1d6b", "product": "0104"},
        updated=100.0,
        usb=usb_dict,
    )
    stub: Any = _StubControlClient(fault_status)
    drv = UsbGadgetDriver(
        udc="fcc00000.usb",
        sysfs_udc=tmp_path / "udc",
        client=stub,
        clock=lambda: 100.5,
    )
    drv.attach("usb-desk", {"host": "192.0.2.10", "port": 3240, "busids": ["1-1"]})
    st = drv.poll()
    # Previously swallowed as ACTIVE; now reported as ERROR with udc_fault!
    assert st.state is NodeState.ERROR
    assert "ENOSPC" in st.detail
    assert st.usb is not None
    assert st.usb.err_code == "udc_fault"
    assert st.usb.ep_in == 7

    comp_topo = build_computer_usb_topology(
        udc="fcc00000.usb",
        sysfs_udc=tmp_path / "udc",
        node_id="usb-pc",
        worker_status=fault_status,
    )
    assert comp_topo["role"] == "computer"
    assert comp_topo["summary"]["err_code"] == "udc_fault"
    assert len(comp_topo["errors"]) == 1


def test_zero_bw_iso_endpoints_not_overcounted_in_check_supported() -> None:
    dev = DeviceDescriptor(
        bcd_usb=0x0200,
        device_class=0,
        device_subclass=0,
        device_protocol=0,
        max_packet0=64,
        vendor=0x0951,
        product=0x16A4,
        bcd_device=0x0100,
        i_manufacturer=0,
        i_product=0,
        i_serial=0,
        num_configurations=1,
        raw=b"\x00" * 18,
    )
    # Alt 0 has a zero-bandwidth ISO IN endpoint; alt 1 has a real ISO IN endpoint.
    # Plus 7 real IN endpoints total across two interfaces: must fit in 7 IN!
    if0_alt0 = AltSetting(
        interface=0,
        alternate=0,
        interface_class=1,
        interface_subclass=2,
        interface_protocol=0,
        string_index=0,
        endpoints=(
            Endpoint(
                address=0x81, attributes=0x01, max_packet=0, interval=1, raw=b"\x00" * 7
            ),
            Endpoint(
                address=0x82, attributes=0x01, max_packet=0, interval=1, raw=b"\x00" * 7
            ),
        ),
    )
    if0_alt1 = AltSetting(
        interface=0,
        alternate=1,
        interface_class=1,
        interface_subclass=2,
        interface_protocol=0,
        string_index=0,
        endpoints=(
            Endpoint(
                address=0x81,
                attributes=0x01,
                max_packet=192,
                interval=1,
                raw=b"\x00" * 7,
            ),
        ),
    )
    if1_alt0 = AltSetting(
        interface=1,
        alternate=0,
        interface_class=3,
        interface_subclass=0,
        interface_protocol=0,
        string_index=0,
        endpoints=tuple(
            Endpoint(
                address=0x80 | n,
                attributes=0x03,
                max_packet=8,
                interval=4,
                raw=b"\x00" * 7,
            )
            for n in range(2, 8)
        ),
    )
    cfg = Configuration(
        value=1,
        attributes=0x80,
        max_power=50,
        string_index=0,
        interfaces={0: {0: if0_alt0, 1: if0_alt1}, 1: {0: if1_alt0}},
        raw=b"\x09\x02\x09\x00\x02\x01\x00\x80\x32",
    )
    # 1 real IN on if0 + 6 real IN on if1 = 7 IN (8 if zero-BW alt0 were counted).
    check_supported(
        dev, [cfg], ch9.Speed.FULL, UdcBudget(max_in=7, max_out=7, iso=True)
    )


def test_cli_status_and_inspect_render_usb_summary() -> None:
    usb = UsbResourceSummary(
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
    )
    view = NodeView(
        node_id="usb-desk",
        role="producer",
        kind="usb",
        name="Desk USB",
        state="active",
        err=None,
        pairing_producer=None,
        pairing_version=None,
        media={"host": "192.0.2.10", "port": 3240, "busids": ["1-1"]},
        last_seen=1000.0,
        driver_status={"detail": "3 exported", "usb": usb.to_wire()},
    )
    table = render_status_table({"usb-desk": view}, now=1001.0)
    assert "3/8 7/7IN !1" in table

    inspected = render_inspect_text(
        {
            "node": {
                "id": "usb-desk",
                "role": "producer",
                "kind": "usb",
                "name": "Desk USB",
                "state": "active",
                "live": True,
                "age_seconds": 1.0,
                "paired_consumers": [],
                "media": view.media,
                "err": None,
                "driver_status": view.driver_status,
            },
            "counts": {},
        }
    )
    assert (
        "USB:     3/8 dev, 7/7 IN, 2/7 OUT, 9/32 ifaces [1 omitted: ep_in_full]"
        in inspected
    )
    assert classify_usb_error("composite exceeds 7 IN endpoints") == "ep_in_full"
    assert (
        classify_usb_error(
            "configuration 1 needs 9 IN and 0 OUT endpoints; "
            "UDC budget is 7 IN and 7 OUT"
        )
        == "ep_in_full"
    )
    assert (
        classify_usb_error(
            "configuration 1 needs 2 IN and 9 OUT endpoints; "
            "UDC budget is 7 IN and 7 OUT"
        )
        == "ep_out_full"
    )
    assert (
        classify_usb_error("config descriptor exceeds 4096 B EP0 limit")
        == "config_too_large"
    )
