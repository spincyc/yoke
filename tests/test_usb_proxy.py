"""End-to-end simulation of the computer-side USB data path (ADRs 0021, 0022).

host model <-> simulated UDC/Raw Gadget <-> proxy <-> USB/IP <-> exporter
<-> device model. Assertions compare what the host sees with the device
model through an independent oracle of the documented descriptor rewrites.
Everything is simulated software evidence; nothing here proves hardware
behavior (the ⚠ list in doc/design/USB-DATAPATH.md stays open).
"""

from __future__ import annotations

import dataclasses
import errno
import struct
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from tests.usbsim import build
from tests.usbsim.classes import CdcHost, HidHost, MassStorageHost
from tests.usbsim.device import DeviceModel, Verdict
from tests.usbsim.devices import (
    ALL_DEVICES,
    AUDIO_HID_REPORT_DESCRIPTOR,
    GET_SCRATCH,
    SET_SCRATCH,
    CdcAcm,
    CompositeDevice,
    DisconnectingDevice,
    FullSpeedOnly,
    HidKeyboard,
    HidMouse,
    HubDevice,
    IsoAudioDevice,
    Loopback,
    ManyEndpointsDevice,
    MassStorage,
    StallingDevice,
    SuperSpeedDevice,
    ZeroBandwidthIsoDevice,
)
from tests.usbsim.harness import Rig, Transport, make_rig
from tests.usbsim.host import HostProtocolError, HostTimeoutError, StallError
from tests.usbsim.streams import memory_pair
from tests.usbsim.udc import dwc3_like_endpoints
from yoke.usb import ch9, rawgadget, usbip
from yoke.usb.ch9 import Setup, Speed
from yoke.usb.client import (
    ConnectionLostError,
    ImportRejectedError,
    UsbipConnection,
    import_device,
    recv_exact,
)
from yoke.usb.descriptors import UdcBudget, UnsupportedError, parse_configuration
from yoke.usb.policy import ProxyPolicy

PROFILES = ("linux", "windows", "macos")


@contextmanager
def rig_for(device: DeviceModel, **kwargs: Any) -> Iterator[Rig]:
    rig = make_rig(device, **kwargs)
    try:
        yield rig
    finally:
        rig.close()


def wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.002)


# --- independent oracle of the documented rewrites ---------------------------


def expected_device(device: DeviceModel) -> bytes:
    out = bytearray(device.device_descriptor)
    out[7] = (
        ch9.SS_EP0_MAX_PACKET_ENC if device.speed >= Speed.SUPER else 64
    )  # bMaxPacketSize0 of the UDC (9 => 512 B at SuperSpeed)
    return bytes(out)


def expected_config(raw: bytes, *, bcd_usb: int = 0x0200) -> bytes:
    out = bytearray(raw)
    out[7] = 0x80 | (out[7] & 0x1F)  # bus powered, no remote wakeup
    out[8] = 63 if bcd_usb >= 0x0300 else 250  # 500 mA (8 mA vs 2 mA units)
    return bytes(out)


def expected_bos(raw: bytes) -> bytes:
    out = bytearray(raw)
    offset = raw[0]
    while offset < len(raw):
        if raw[offset + 1] == 16 and raw[offset + 2] == 2:
            out[offset + 3] &= 0xFD  # LPM supported -> clear
        offset += raw[offset]
    return bytes(out)


def remote_answer(device: DeviceModel, setup: Setup) -> bytes | None:
    return device._descriptor(setup)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("name", sorted(ALL_DEVICES))
def test_enumeration_matches_device_modulo_documented_rewrites(
    name: str, profile: str
) -> None:
    device = ALL_DEVICES[name]()
    with rig_for(device) as rig:
        rig.host.attach()
        seen = rig.host.enumerate(profile)
        assert seen.device == expected_device(device)
        bcd_usb = int.from_bytes(device.device_descriptor[2:4], "little")
        assert seen.configurations == [
            expected_config(c, bcd_usb=bcd_usb) for c in device.config_descriptors
        ]
        for (index, lang), data in seen.strings.items():
            truth = remote_answer(device, ch9.get_descriptor(3, index, 255, lang=lang))
            assert data == truth, (index, lang)
        presented = (
            device.speed
            if device.speed >= Speed.SUPER
            else Speed.HIGH
            if device.speed == Speed.HIGH
            else Speed.FULL
        )
        assert seen.speed == presented == rig.kernel.link_speed
        if seen.qualifier is not None or presented == Speed.FULL:
            assert seen.qualifier is None  # FS-only devices stall the qualifier
        if seen.bos is not None:
            assert device.bos is not None and seen.bos == expected_bos(device.bos)
        # §9.2.6.4 gives no-data SET_CONFIGURATION 50 ms, which is an advisory
        # real-clock metric that shared CI VMs can exceed under host preemption;
        # enforce zero hard violations, zero non-SET_CONFIGURATION misses, and a
        # generous CI-safe ceiling on forwarded SET_CONFIGURATION.
        assert rig.host.violations == []
        assert [m for m in rig.host.deadline_misses if "request=9," not in m] == []
        set_cfg = [
            r for r in rig.host.records if r.setup.request == ch9.SET_CONFIGURATION
        ]
        assert set_cfg and max(r.elapsed for r in set_cfg) < ch9.DATA_STAGE_DEADLINE
        assert device.violations == [] and rig.usbipd.violations == []
        assert device.configuration == 1 and rig.kernel.usb_state == "configured"
        assert rig.kernel.vbus_ma == (504 if bcd_usb >= 0x0300 else 500)
        assert rig.proxy is not None and rig.proxy.error is None


def test_descriptor_reads_do_not_reach_the_device_after_import() -> None:
    device = CompositeDevice()
    with rig_for(device) as rig:
        imported = len(device.control_log)
        rig.host.attach()
        rig.host.enumerate("linux")
        later = [s for s in device.control_log[imported:] if s.request == 6]
        assert later == []  # served from the cache
        cached = [r for r in rig.host.records if r.setup.request == ch9.GET_DESCRIPTOR]
        assert cached and max(r.elapsed for r in cached) < ch9.DATA_STAGE_DEADLINE


def test_keyboard_class_traffic_and_remote_reset_restores_protocol() -> None:
    device = HidKeyboard()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        hid = HidHost(rig.host)
        assert hid.set_idle()
        report = hid.report_descriptor(device.class_descriptors[(0, 0x22, 0)].__len__())
        assert report == device.class_descriptors[(0, 0x22, 0)]
        device.press(0x04, modifiers=0x02)
        assert hid.read_report() == bytes([0x02, 0, 0x04, 0, 0, 0, 0, 0])
        device.release()
        assert hid.read_report() == bytes(8)
        hid.set_leds(0x02)  # control OUT with data
        wait_for(lambda: device.leds == 0x02)
        hid.set_protocol(0)
        assert hid.get_protocol() == 0
        rig.host.enumerate("windows")  # bus reset -> remote port reset
        wait_for(lambda: device.resets >= 2)
        assert HidHost(rig.host).get_protocol() == 1
        assert "reset_device" in rig.usbipd.stats.tweaks


def test_mouse_reports() -> None:
    device = HidMouse()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("macos")
        device.move(5, -3, buttons=1, wheel=1)
        assert HidHost(rig.host).read_report(4) == bytes([1, 5, 0xFD, 1])


@pytest.mark.parametrize("bot_sizing", [True, False])
def test_mass_storage_bot_round_trip_and_failed_command(bot_sizing: bool) -> None:
    device = MassStorage()
    with rig_for(device, policy=ProxyPolicy(bot_sizing=bot_sizing)) as rig:
        rig.host.attach()
        rig.host.enumerate("windows")
        storage = MassStorageHost(rig.host)
        assert storage.max_lun() == 0
        assert storage.inquiry()[8:12] != b""
        assert storage.read_capacity() == (2047, 512)
        payload = bytes((i * 7) & 0xFF for i in range(140 * 512))
        storage.write10(10, payload)
        assert bytes(device.disk[10 * 512 : 150 * 512]) == payload
        assert storage.read10(10, 140) == payload
        data, status = storage.command(bytes([0xFF]) + bytes(5), data_in=64)
        assert status.status == 1 and data == b""
        sense, ok = storage.command(bytes([0x03, 0, 0, 0, 18, 0]), data_in=18)
        assert ok.status == 0 and sense[2] & 0x0F == 0x05 and sense[12] == 0x20
        assert rig.proxy is not None and rig.proxy.counters.remote_stalls >= 1
        assert rig.host.violations == []


def bot_write_refused_then_recovers(
    storage: MassStorageHost, device: MassStorage
) -> None:
    """The write(-behind) error path, shared with the native worker's test.

    The device refuses a 128 KiB WRITE(10)'s data-out phase by STALL: the
    host sees the failure in the CSW (and, unless every packet was already
    acknowledged, as a STALL it clears). The next READ and WRITE succeed,
    so no stale data-out plan swallows their CBWs.
    """
    payload = bytes((i * 13) & 0xFF for i in range(256 * 512))
    before = bytes(device.disk[20 * 512 : 276 * 512])
    device.refuse_data_out = 1
    cb = struct.pack(">BBIBHB", 0x2A, 0, 20, 0, 256, 0)
    _, status = storage.command(cb, data_out=payload)
    assert (status.status, status.residue) == (1, len(payload))
    assert bytes(device.disk[20 * 512 : 276 * 512]) == before
    sense, ok = storage.command(bytes([0x03, 0, 0, 0, 18, 0]), data_in=18)
    assert ok.status == 0 and sense[2] & 0x0F == 0x03  # MEDIUM ERROR
    assert storage.read10(0, 16) == bytes(device.disk[: 16 * 512])
    storage.write10(20, payload)
    assert bytes(device.disk[20 * 512 : 276 * 512]) == payload
    assert storage.read10(20, 256) == payload


def test_mass_storage_refused_write_then_read_and_write_succeed() -> None:
    # out_window > 1 is excluded on purpose: it delays a data-out STALL onto
    # the next OUT transaction, the next CBW (documented, USB-DATAPATH.md).
    device = MassStorage()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        bot_write_refused_then_recovers(MassStorageHost(rig.host, timeout=2.0), device)
        assert rig.proxy is not None and rig.proxy.counters.remote_stalls >= 1
        assert rig.host.violations == []


def test_out_request_waiting_at_the_reset_gate_finishes_before_the_next_setup() -> None:
    """An OUT request with data is no longer owed once its data is read (the
    UDC completed the status stage), so a later SETUP must not abandon it
    while it waits for the remote reset; the next SETUP follows in order."""
    device = CompositeDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")  # the remote is dirty: a reset will follow
        rig.usbipd.reset_delay = 0.5
        rig.host.reset()  # the remote port reset is now in flight for 0.5 s
        data = bytes(range(16))
        rig.host.control(Setup(0x40, SET_SCRATCH, 0, 0, len(data)), data)
        assert rig.host.control(Setup(0xC0, GET_SCRATCH, 0, 0, 64)) == data
        assert device.scratch == data
        assert rig.proxy is not None and rig.proxy.counters.remote_resets >= 1


def test_cdc_acm_line_coding_notification_and_packet_exact_echo() -> None:
    device = CdcAcm()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        cdc = CdcHost(rig.host)
        cdc.set_line_coding(9600, bits=7)
        assert cdc.get_line_coding() == (9600, 0, 0, 7)
        cdc.set_control_lines(0x03)
        assert len(rig.host.transfer_in(0x83, 10)) == 10
        rig.host.transfer_out(0x02, b"a" * 64, zlp=True)
        assert rig.host.transfer_in(0x81, 128) == b"a" * 64  # ZLP terminates
        rig.host.transfer_out(0x02, b"b" * 100)
        assert rig.host.transfer_in(0x81, 512) == b"b" * 100


def test_composite_vendor_requests_and_concurrent_interfaces() -> None:
    device = CompositeDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("windows")
        host = rig.host
        assert host.control(Setup(0xC0, 0x01, 0, 0, 64)) == b"YOKE-SIM-1.0"
        host.control(Setup(0x40, 0x02, 0, 0, 5), b"hello")
        assert host.control(Setup(0xC0, 0x03, 0, 0, 64)) == b"hello"
        host.control(Setup(0x40, 0x04, 0, 0, 0))
        assert device.pings == 1
        with pytest.raises(StallError):
            host.control(Setup(0xC0, 0x7F, 0, 0, 4))
        reader = threading.Thread(target=lambda: device.press(0x05))
        reader.start()
        host.transfer_out(0x03, bytes(1024), zlp=True)
        assert host.transfer_in(0x82, 4096) == bytes(1024)
        assert HidHost(host).read_report()[2] == 0x05
        reader.join()


def test_full_speed_only_device_and_short_packets() -> None:
    device = FullSpeedOnly()
    with rig_for(device) as rig:
        rig.host.attach()
        seen = rig.host.enumerate("linux")
        assert seen.speed == Speed.FULL and seen.qualifier is None
        for size, zlp in (
            (0, False),
            (1, False),
            (63, False),
            (64, True),
            (129, False),
        ):
            rig.host.transfer_out(0x02, bytes([size & 0xFF]) * size, zlp=zlp)
            assert rig.host.transfer_in(0x81, 1024) == bytes([size & 0xFF]) * size
        device.emit(b"z" * 64, zlp=True)
        assert rig.host.transfer_in(0x81, 1024) == b"z" * 64
        device.emit(b"y" * 64)
        device.emit(b"x" * 10)
        assert rig.host.transfer_in(0x81, 1024) == b"y" * 64 + b"x" * 10


def test_stalls_halts_and_clear_halt_recovery() -> None:
    device = StallingDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        host = rig.host
        with pytest.raises(StallError):
            host.control(Setup(0xC0, 0x10, 0, 0, 1))
        host.control(Setup(0x40, 0x11, 0x81, 1024, 0))  # 1024 bytes then stall
        with pytest.raises(StallError):
            host.transfer_in(0x81, 4096)
        assert host.get_status(ch9.RECIP_ENDPOINT, 0x81) == b"\x01\x00"
        host.clear_halt(0x81)  # answered by the UDC; remote cleared by proxy
        assert host.transfer_in(0x81, 512) == b"RECOVERED"
        host.control(Setup(0x40, 0x11, 0x02, 0, 0))
        host.transfer_out(0x02, bytes(512))  # acknowledged by the UDC first
        with pytest.raises(StallError):
            host.transfer_out(0x02, b"next")  # the device's STALL surfaces here
        host.clear_halt(0x02)
        host.transfer_out(0x02, b"after")
        wait_for(lambda: device.received.endswith(b"after"))
        assert host.control(Setup(0xC0, 0x12, 0, 0, 1))[0] >= 2
        assert rig.proxy is not None
        assert rig.proxy.counters.remote_stalls == 2
        assert rig.proxy.counters.local_stalls == 2
        assert rig.usbipd.stats.tweaks.count("clear_halt 0x81") >= 1


def test_device_disconnect_mid_transfer_presents_disconnect_then_recovers() -> None:
    device = DisconnectingDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        device.arm_disconnect(1024)
        with pytest.raises((HostProtocolError, HostTimeoutError, StallError)):
            rig.host.transfer_out(0x02, bytes(4096), timeout=2)
        assert rig.proxy is not None and rig.proxy.ended.wait(3)
        assert "remote lost" in (rig.proxy.end_reason or "")
        rig.stop()
        assert not rig.kernel.bound  # the computer sees the device go away
        with pytest.raises(ImportRejectedError):
            rig.connect()  # device still unplugged
        device.replug()
        rig.connect()
        rig.host.attach()
        rig.host.enumerate("windows")
        device.emit(b"back")
        assert rig.host.transfer_in(0x81, 512) == b"back"


def test_bus_reset_unlinks_outstanding_urbs_and_reenumerates() -> None:
    device = Loopback()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        depth = rig.policy.in_depth_bulk
        wait_for(lambda: len(device.pipes[0x81].urbs) == depth)
        rig.host.reset()
        wait_for(lambda: rig.usbipd.stats.unlinked >= depth)
        wait_for(lambda: rig.proxy is not None and rig.proxy.state == "default")
        rig.host.enumerate("macos")
        device.emit(b"ok")
        assert rig.host.transfer_in(0x81, 512) == b"ok"


def test_interrupt_endpoint_keeps_its_own_depth() -> None:
    device = HidKeyboard()
    with rig_for(device, policy=ProxyPolicy(in_depth_interrupt=3)) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        wait_for(lambda: len(device.pipes[0x81].urbs) == 3)


def test_suspend_resume_and_host_disconnect() -> None:
    device = Loopback()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        assert rig.proxy is not None
        rig.host.suspend()
        wait_for(
            lambda: (
                rig.proxy is not None and rig.proxy.snapshot()["state"] == "suspended"
            )
        )
        rig.host.resume()
        wait_for(
            lambda: (
                rig.proxy is not None and rig.proxy.snapshot()["state"] == "configured"
            )
        )
        device.emit(b"awake")
        assert rig.host.transfer_in(0x81, 512) == b"awake"
        rig.host.disconnect()
        wait_for(lambda: rig.proxy is not None and rig.proxy.state == "disconnected")
        assert rig.proxy.counters.disconnects == 1
        rig.host.attach()
        rig.host.enumerate("windows")
        device.emit(b"again")
        assert rig.host.transfer_in(0x81, 512) == b"again"


def reconnect(rig: Rig) -> None:
    deadline = time.monotonic() + 3
    while True:
        try:
            rig.connect()
            return
        except ImportRejectedError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


@pytest.mark.parametrize("kind", ["memory", "tcp"])
def test_network_reset_presents_disconnect_and_reconnects(kind: str) -> None:
    device = Loopback()
    transport = Transport(kind=kind, latency=0.001, jitter=0.001, seed=3)
    with rig_for(device, transport=transport) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        transport.reset()
        assert rig.proxy is not None and rig.proxy.ended.wait(3)
        rig.stop()
        assert not rig.kernel.bound
        reconnect(rig)
        rig.host.attach()
        rig.host.enumerate("linux")
        rig.host.transfer_out(0x02, b"ping")
        assert rig.host.transfer_in(0x81, 512) == b"ping"


def test_exporter_restart_is_survived() -> None:
    device = MassStorage()
    with rig_for(device, transport=Transport(kind="tcp")) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        rig.usbipd.stop()
        assert rig.proxy is not None and rig.proxy.ended.wait(3)
        rig.stop()
        rig.transport.address = None  # daemon restarts on a new listener
        reconnect(rig)
        rig.host.attach()
        rig.host.enumerate("windows")
        storage = MassStorageHost(rig.host)
        storage.write10(0, bytes(range(256)) * 4)
        assert storage.read10(0, 2) == bytes(range(256)) * 4


def test_latency_and_jitter_still_meet_control_deadlines() -> None:
    device = CompositeDevice()
    transport = Transport(latency=0.004, jitter=0.002, seed=7)
    with rig_for(device, transport=transport) as rig:
        rig.host.attach()
        for profile in PROFILES:
            rig.host.enumerate(profile)
        assert rig.host.violations == []
        assert rig.host.control(Setup(0xC0, 0x01, 0, 0, 64)) == b"YOKE-SIM-1.0"


def test_round_trip_above_the_no_data_budget_misses_set_configuration() -> None:
    """Documents the RTT budget: SET_CONFIGURATION is forwarded (50 ms limit).

    Real hosts wait about 5 s, so enumeration succeeds; the miss is an
    advisory metric, while cached descriptor reads stay far inside it.
    """
    device = Loopback()
    with rig_for(device, transport=Transport(latency=0.03)) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        assert rig.host.violations == []
        assert any("request=9" in v for v in rig.host.deadline_misses)
        cached = [r for r in rig.host.records if r.setup.request == ch9.GET_DESCRIPTOR]
        assert cached and max(r.elapsed for r in cached) < ch9.NO_DATA_DEADLINE


def test_without_descriptor_cache_every_read_is_forwarded() -> None:
    device = CompositeDevice()
    with rig_for(device, policy=ProxyPolicy(descriptor_cache=False)) as rig:
        rig.host.attach()
        rig.host.enumerate("windows")
        assert rig.proxy is not None and rig.proxy.counters.forwarded > 10
        assert rig.host.violations == []


def test_delegating_udc_standard_requests_are_handled_by_the_proxy() -> None:
    device = StallingDevice()
    with rig_for(device, udc_handles_standard=False) as rig:
        rig.host.attach()
        rig.host.enumerate("windows")  # SET_ADDRESS and GET_STATUS reach the proxy
        assert device.violations == []  # SET_ADDRESS never forwarded
        assert rig.host.get_status() == b"\0\0"  # bus powered
        assert rig.host.get_status(ch9.RECIP_ENDPOINT, 0x81) == b"\0\0"
        rig.host.clear_halt(0x81)
        assert "clear_halt 0x81" in rig.usbipd.stats.tweaks
        with pytest.raises(StallError):
            rig.host.control(Setup(0, ch9.SET_FEATURE, 1))  # remote wakeup


@pytest.mark.parametrize(
    ("factory", "reason"),
    [
        (HubDevice, "hub"),
        (ManyEndpointsDevice, "UDC budget"),
    ],
)
def test_unsupported_devices_are_rejected_before_presentation(
    factory: Callable[[], DeviceModel], reason: str
) -> None:
    with rig_for(factory(), connect=False) as rig:
        with pytest.raises(UnsupportedError, match=reason):
            rig.connect()
        assert not rig.kernel.bound


def test_super_speed_rejected_when_budget_disables_superspeed() -> None:
    policy = ProxyPolicy(budget=UdcBudget(superspeed=False))
    with rig_for(SuperSpeedDevice(), policy=policy, connect=False) as rig:
        with pytest.raises(UnsupportedError, match="super-speed"):
            rig.connect()
        assert not rig.kernel.bound


def test_super_speed_enumeration_bos_ep_enable_ss_and_16kib_transfer() -> None:
    device = SuperSpeedDevice()
    policy = ProxyPolicy(power_ma=800)
    with rig_for(device, policy=policy, host_speed=Speed.SUPER) as rig:
        assert rig.host.attach() == Speed.SUPER
        seen = rig.host.enumerate("linux")
        assert seen.speed == Speed.SUPER
        assert seen.device[7] == ch9.SS_EP0_MAX_PACKET_ENC  # 9 => 512 B
        assert seen.bos is not None
        assert (seen.bos[5 + 3] & 0x02) == 0  # LPM stripped
        assert seen.qualifier is None
        # DEVICE_QUALIFIER must STALL at SuperSpeed
        assert rig.host.get_descriptor(ch9.DT_DEVICE_QUALIFIER, 0, 10) is None
        # USB 3.0 SET_ISOCH_DELAY handled locally without forwarding
        rig.host.control(Setup(0x00, ch9.SET_ISOCH_DELAY, 40, 0, 0))
        # Companion descriptors preserved & EP_ENABLE_SS invoked for both EPs
        cfg = parse_configuration(seen.configurations[0])
        alt = cfg.alt(0, 0)
        assert alt is not None and all(e.max_burst == 15 for e in alt.endpoints)
        assert rig.kernel.ss_enable_calls == 2
        assert seen.configurations[0][8] == 100  # 100 * 8 mA = 800 mA
        assert rig.kernel.vbus_ma == 800
        # 16 KiB (> 4096 B PAGE_SIZE) bulk loopback round-trip
        payload = bytes((i * 29) & 0xFF for i in range(16384))
        rig.host.transfer_out(device.BULK_OUT, payload, zlp=True)
        echoed = rig.host.transfer_in(device.BULK_IN, len(payload) + 1024)
        assert echoed == payload
        assert rig.host.violations == []


def test_super_speed_plus_and_slow_link_and_unpatched_kernel_enotty() -> None:
    # 1. SuperSpeedPlus passes through end-to-end
    with rig_for(
        SuperSpeedDevice(speed=Speed.SUPER_PLUS), host_speed=Speed.SUPER_PLUS
    ) as rig:
        assert rig.host.attach() == Speed.SUPER_PLUS
        seen = rig.host.enumerate("linux")
        assert seen.speed == Speed.SUPER_PLUS
        assert rig.kernel.ss_enable_calls == 2

    # 2. SuperSpeed device on a high-speed host link is rejected cleanly
    with rig_for(SuperSpeedDevice(), host_speed=Speed.HIGH) as rig:
        assert rig.host.attach() == Speed.HIGH
        rig.host.reset()
        with pytest.raises(StallError):
            rig.host.control(ch9.get_descriptor(ch9.DT_DEVICE, 0, 18))
        assert rig.proxy is not None and rig.proxy.rejected is not None
        assert "high-speed" in rig.proxy.rejected

    # 3. Unpatched host kernel (ENOTTY on EP_ENABLE_SS) surfaces ADR 0037 message
    with rig_for(
        SuperSpeedDevice(), host_speed=Speed.SUPER, supports_ss_ioctls=False
    ) as rig:
        assert rig.host.attach() == Speed.SUPER
        with pytest.raises(StallError):
            rig.host.enumerate("linux")
        assert rig.proxy is not None and rig.proxy.rejected is not None
        assert "ADR 0037" in rig.proxy.rejected

    # 4. Stream-capable SuperSpeed device requires UDC max_streams >= MaxStreams
    with rig_for(SuperSpeedDevice(max_streams_exp=4), host_speed=Speed.SUPER) as rig:
        assert rig.proxy is not None and rig.proxy.ended.wait(2)
        assert rig.proxy.rejected == "UDC lacks endpoints: 0x02, 0x81"

    stream_eps = dwc3_like_endpoints(max_streams=4)
    with rig_for(
        SuperSpeedDevice(max_streams_exp=4),
        host_speed=Speed.SUPER,
        udc_endpoints=stream_eps,
    ) as rig:
        assert rig.host.attach() == Speed.SUPER
        rig.host.enumerate("linux")
        assert rig.kernel.ss_enable_calls == 2


def test_iso_audio_rejected_when_budget_disables_iso() -> None:
    policy = ProxyPolicy(budget=UdcBudget(iso=False))
    with rig_for(IsoAudioDevice(), policy=policy, connect=False) as rig:
        with pytest.raises(UnsupportedError, match="isochronous"):
            rig.connect()
        assert not rig.kernel.bound


def test_udc_without_iso_capability_rejects_after_binding() -> None:
    no_iso = [dataclasses.replace(ep, iso=False) for ep in dwc3_like_endpoints()]
    with rig_for(IsoAudioDevice(), udc_endpoints=no_iso) as rig:
        assert rig.proxy is not None and rig.proxy.ended.wait(2)
        assert rig.proxy.rejected == "UDC lacks endpoints: 0x01, 0x82"


def test_udc_without_a_required_endpoint_rejects_after_binding() -> None:
    device = CompositeDevice()  # needs endpoint 3 OUT
    with rig_for(device, udc_endpoints=dwc3_like_endpoints(count=2)) as rig:
        assert rig.proxy is not None and rig.proxy.ended.wait(2)
        assert (rig.proxy.rejected or "").startswith("UDC lacks endpoints: 0x03")


def test_link_slower_than_device_is_rejected() -> None:
    device = Loopback()
    with rig_for(device, host_speed=Speed.FULL) as rig:
        rig.host.attach()
        with pytest.raises((StallError, HostProtocolError)):
            rig.host.enumerate("linux")
        assert rig.proxy is not None
        assert (rig.proxy.rejected or "").startswith("computer link is full-speed")


class AltDevice(DeviceModel):
    def __init__(self) -> None:
        body = (
            build.interface(0, endpoints=0, cls=0xFF)
            + build.interface(0, alternate=1, endpoints=2, cls=0xFF)
            + build.endpoint(0x81, 2, 512)
            + build.endpoint(0x02, 2, 512)
        )
        super().__init__(
            speed=Speed.HIGH,
            device=build.device(vendor=0x1209, product=0x99),
            configurations=[build.configuration(body, interfaces=1)],
            strings={1: "Yoke", 2: "Alt", 3: "A1"},
            qualifier=build.qualifier(),
        )

    def on_out(self, address: int, packet: bytes) -> Verdict:
        self.in_pipe(0x81).packets.append(packet)
        self.in_pipe(0x81).pump()
        return Verdict.ACCEPT


def test_set_interface_enables_and_disables_endpoints() -> None:
    device = AltDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        with pytest.raises(LookupError):
            rig.host.transfer_out(0x02, b"x")
        rig.host.set_interface(0, 1)
        assert device.alternates == {0: 1}
        rig.host.transfer_out(0x02, b"alt1")
        assert rig.host.transfer_in(0x81, 512) == b"alt1"
        assert rig.host.control(Setup(0x81, ch9.GET_INTERFACE, 0, 0, 1)) == b"\x01"
        rig.host.set_interface(0, 0)
        with pytest.raises(LookupError):
            rig.host.transfer_in(0x81, 512, timeout=0.2)
        assert "set_interface 0 1" in rig.usbipd.stats.tweaks


def test_out_window_pipelines_without_losing_order() -> None:
    device = Loopback()
    policy = ProxyPolicy(out_window=8)
    with rig_for(device, policy=policy, transport=Transport(latency=0.001)) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        payload = bytes(i & 0xFF for i in range(512 * 40)) + b"end"
        rig.host.transfer_out(0x02, payload)
        assert rig.host.transfer_in(0x81, len(payload) + 512) == payload


def test_real_tcp_mass_storage_with_latency() -> None:
    device = MassStorage()
    transport = Transport(kind="tcp", latency=0.0005, jitter=0.0005)
    with rig_for(device, transport=transport) as rig:
        rig.host.attach()
        rig.host.enumerate("macos")
        storage = MassStorageHost(rig.host)
        data = bytes((i * 13) & 0xFF for i in range(64 * 512))
        storage.write10(100, data)
        assert storage.read10(100, 64) == data
        assert rig.host.violations == []


def test_teardown_is_confirmed_and_closes_the_gadget() -> None:
    device = Loopback()
    rig = make_rig(device)
    rig.host.attach()
    rig.host.enumerate("linux")
    assert rig.proxy is not None
    rig.proxy.stop()
    assert rig.proxy.state == "stopped" and not rig.kernel.bound
    assert threading.active_count() < 50
    rig.close()


# --- Isochronous USB Audio (ADR 0033) ----------------------------------------


def test_zero_bandwidth_iso_alt_skips_ep_enable_and_streams_on_alt1() -> None:
    device = ZeroBandwidthIsoDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        # Alt 0 declares wMaxPacketSize=0 ISO endpoints: ep_enable was skipped.
        with pytest.raises(LookupError):
            rig.host.transfer_out(0x01, bytes(16))
        with pytest.raises(LookupError):
            rig.host.transfer_in(0x82, 16)

        rig.host.set_interface(0, 1)
        out_frame = bytes((i * 3) & 0xFF for i in range(192))
        rig.host.transfer_out(0x01, out_frame)
        wait_for(lambda: device.out_frames == [out_frame])

        in_frame = bytes((i * 5) & 0xFF for i in range(96))
        device.emit_audio(in_frame)
        assert rig.host.transfer_in(0x82, 96) == in_frame

        rig.host.set_interface(0, 0)
        with pytest.raises(LookupError):
            rig.host.transfer_out(0x01, bytes(16))
        assert rig.usbipd.violations == [] and rig.host.violations == []
        assert rig.proxy is not None and rig.proxy.error is None


def test_iso_audio_full_duplex_uac_synch_frame_and_hid() -> None:
    device = IsoAudioDevice()
    with rig_for(device, udc_handles_standard=False) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        host = rig.host
        assert rig.proxy is not None

        # HID report descriptor & interrupt report on interface 3.
        hid_desc = host.control(
            Setup(
                0x81,
                ch9.GET_DESCRIPTOR,
                (ch9.DT_HID_REPORT << 8),
                IsoAudioDevice.HID_IF,
                len(AUDIO_HID_REPORT_DESCRIPTOR),
            )
        )
        assert hid_desc == AUDIO_HID_REPORT_DESCRIPTOR
        hid_report = bytes([0x04, 0, 0, 0, 0, 0, 0, 0])
        device.emit_hid(hid_report)
        assert host.transfer_in(IsoAudioDevice.HID_IN, 8) == hid_report

        # UAC1 SET_CUR / GET_CUR / GET_MIN / GET_MAX / GET_RES.
        host.control(Setup(0x21, 0x01, 0x0100, 0x0200, 1), b"\x01")
        assert host.control(Setup(0xA1, 0x81, 0x0100, 0x0200, 1)) == b"\x01"
        host.control(Setup(0x21, 0x01, 0x0200, 0x0200, 2), struct.pack("<h", -2048))
        assert host.control(Setup(0xA1, 0x81, 0x0200, 0x0200, 2)) == struct.pack(
            "<h", -2048
        )
        host.control(
            Setup(0x22, 0x01, 0x0100, IsoAudioDevice.AUDIO_OUT, 3),
            (44100).to_bytes(3, "little"),
        )
        assert host.control(Setup(0xA2, 0x81, 0x0100, IsoAudioDevice.AUDIO_OUT, 3)) == (
            44100
        ).to_bytes(3, "little")

        # SYNCH_FRAME STALLs while streaming interfaces are on alt 0.
        with pytest.raises(StallError):
            host.control(Setup(0x82, ch9.SYNCH_FRAME, 0, IsoAudioDevice.AUDIO_OUT, 2))
        with pytest.raises(StallError):
            host.control(Setup(0x00, ch9.SET_DESCRIPTOR, 0x0100, 0, 18), bytes(18))

        # Activate full-duplex streaming (alt 1 on both AS interfaces).
        host.set_interface(IsoAudioDevice.AUDIO_OUT_IF, 1)
        host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)
        wait_for(
            lambda: (
                len(device.pipes[IsoAudioDevice.AUDIO_IN].urbs)
                == rig.policy.in_depth_iso
            )
        )

        # SYNCH_FRAME forwards on active ISO endpoints; ENDPOINT_HALT STALLs.
        assert host.control(
            Setup(0x82, ch9.SYNCH_FRAME, 0, IsoAudioDevice.AUDIO_OUT, 2)
        ) == struct.pack("<H", device.synch_frame)
        assert host.control(
            Setup(0x82, ch9.SYNCH_FRAME, 0, IsoAudioDevice.AUDIO_IN, 2)
        ) == struct.pack("<H", device.synch_frame)
        for ep in (IsoAudioDevice.AUDIO_OUT, IsoAudioDevice.AUDIO_IN):
            with pytest.raises(StallError):
                host.control(Setup(0x02, ch9.CLEAR_FEATURE, 0, ep, 0))
            with pytest.raises(StallError):
                host.control(Setup(0x02, ch9.SET_FEATURE, 0, ep, 0))

        # Bidirectional ISO OUT + ISO IN + concurrent HID, 1:1 non-coalesced frames.
        out_frames = [bytes((f + i) & 0xFF for i in range(192)) for f in range(6)]
        in_frames = [
            device.next_in_frame(96),
            device.next_in_frame(48),  # short audio frame
            device.next_in_frame(96),
            device.next_in_frame(96),
        ]
        for frame in in_frames:
            device.emit_audio(frame)
        device.emit_hid(bytes([0x08, 0, 0, 0, 0, 0, 0, 0]))

        for frame in out_frames:
            host.transfer_out(IsoAudioDevice.AUDIO_OUT, frame)
        got_in = [host.transfer_in(IsoAudioDevice.AUDIO_IN, 96) for _ in in_frames]
        assert got_in == in_frames
        assert host.transfer_in(IsoAudioDevice.HID_IN, 8) == bytes(
            [0x08, 0, 0, 0, 0, 0, 0, 0]
        )
        wait_for(lambda: device.out_frames == out_frames)

        # Toggle alt 1 -> 0 -> 1 and verify streaming resumes cleanly.
        host.set_interface(IsoAudioDevice.AUDIO_OUT_IF, 0)
        host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 0)
        host.set_interface(IsoAudioDevice.AUDIO_OUT_IF, 1)
        host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)
        resumed_in = device.next_in_frame(96)
        device.emit_audio(resumed_in)
        assert host.transfer_in(IsoAudioDevice.AUDIO_IN, 96) == resumed_in
        resumed_out = bytes([0x5A] * 192)
        host.transfer_out(IsoAudioDevice.AUDIO_OUT, resumed_out)
        wait_for(lambda: device.out_frames[-1] == resumed_out)

        assert rig.usbipd.violations == [] and rig.host.violations == []
        assert rig.proxy.error is None


def test_iso_transient_gadget_missed_error_recovers() -> None:
    """dwc3 missed-interval errnos (-EXDEV, -ENOSR, etc.) drop only that ISO frame."""
    device = IsoAudioDevice()
    with rig_for(device, connect=False) as rig:
        real_ioctl = rig.kernel.ioctl
        inject_write_errnos = [-errno.EXDEV]
        inject_read_errnos = [-errno.ENOSR]
        iso_handles: set[int] = set()

        def wrapped_ioctl(fd: int, request: int, arg: int | bytearray) -> int:
            if request == rawgadget.USB_RAW_IOCTL_EP_ENABLE and isinstance(
                arg, bytearray
            ):
                handle = real_ioctl(fd, request, arg)
                if handle >= 0 and (arg[3] & 3) == ch9.XFER_ISOC:
                    iso_handles.add(handle)
                return handle
            if request == rawgadget.USB_RAW_IOCTL_EP_WRITE and isinstance(
                arg, bytearray
            ):
                ep, _flags, _length = rawgadget.unpack_ep_io(arg)
                if ep in iso_handles and inject_write_errnos:
                    return inject_write_errnos.pop(0)
            if request == rawgadget.USB_RAW_IOCTL_EP_READ and isinstance(
                arg, bytearray
            ):
                ep, _flags, _length = rawgadget.unpack_ep_io(arg)
                if ep in iso_handles and inject_read_errnos:
                    return inject_read_errnos.pop(0)
            return real_ioctl(fd, request, arg)

        rig.kernel.ioctl = wrapped_ioctl  # type: ignore[method-assign]
        rig.connect()
        rig.host.attach()
        rig.host.enumerate("linux")
        assert rig.proxy is not None

        rig.host.set_interface(IsoAudioDevice.AUDIO_OUT_IF, 1)
        rig.host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)

        # First ISO IN ep_write hits -EXDEV and drops frame 1; frame 2 arrives.
        dropped_in = bytes([0x11] * 96)
        kept_in = bytes([0x22] * 96)
        device.emit_audio(dropped_in)
        device.emit_audio(kept_in)
        assert rig.host.transfer_in(IsoAudioDevice.AUDIO_IN, 96) == kept_in

        # First ISO OUT ep_read hits -ENOSR and retries; host frame arrives intact.
        kept_out = bytes([0x33] * 192)
        rig.host.transfer_out(IsoAudioDevice.AUDIO_OUT, kept_out)
        wait_for(lambda: device.out_frames == [kept_out])

        assert rig.proxy.counters.transaction_errors == 2
        assert rig.proxy.counters.local_stalls == 0
        assert rig.proxy.counters.dropped_out == 0
        assert rig.proxy.error is None

    # Non-ISO endpoints still treat -EXDEV as a fatal gadget error.
    bulk = Loopback()
    with rig_for(bulk, connect=False) as rig:
        real_ioctl = rig.kernel.ioctl
        injected = False

        def fail_bulk_write(fd: int, request: int, arg: int | bytearray) -> int:
            nonlocal injected
            if request == rawgadget.USB_RAW_IOCTL_EP_WRITE and not injected:
                injected = True
                return -errno.EXDEV
            return real_ioctl(fd, request, arg)

        rig.kernel.ioctl = fail_bulk_write  # type: ignore[method-assign]
        rig.connect()
        rig.host.attach()
        rig.host.enumerate("linux")
        bulk.emit(b"boom")
        wait_for(lambda: rig.proxy is not None and rig.proxy.error is not None)
        assert rig.proxy is not None and "write 0x81" in (rig.proxy.error or "")


def test_iso_remote_per_packet_error_recovers_without_halting() -> None:
    device = IsoAudioDevice()
    with rig_for(device) as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        assert rig.proxy is not None
        rig.host.set_interface(IsoAudioDevice.AUDIO_OUT_IF, 1)
        rig.host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)
        wait_for(
            lambda: (
                len(device.pipes[IsoAudioDevice.AUDIO_IN].urbs)
                == rig.policy.in_depth_iso
            )
        )

        # Remote ISO IN per-packet error drops only that frame; next frame succeeds.
        device.inject_in_error(-usbip.EXDEV)
        good_in = bytes([0x77] * 96)
        device.emit_audio(good_in)
        assert rig.host.transfer_in(IsoAudioDevice.AUDIO_IN, 96) == good_in

        # Remote ISO OUT per-packet error drops only that frame; next frames succeed.
        device.inject_out_error(-usbip.EPROTO)
        rig.host.transfer_out(IsoAudioDevice.AUDIO_OUT, bytes([0xAA] * 192))
        good_out = bytes([0xBB] * 192)
        rig.host.transfer_out(IsoAudioDevice.AUDIO_OUT, good_out)
        wait_for(lambda: device.out_frames == [good_out])
        # Send one more frame so the pipelined OUT pump drains the prior RET_SUBMIT.
        tail_out = bytes([0xCC] * 192)
        rig.host.transfer_out(IsoAudioDevice.AUDIO_OUT, tail_out)
        wait_for(lambda: device.out_frames == [good_out, tail_out])
        wait_for(
            lambda: rig.proxy is not None and rig.proxy.counters.transaction_errors >= 2
        )

        c = rig.proxy.counters
        assert c.transaction_errors >= 2
        assert c.remote_stalls == 0 and c.local_stalls == 0
        assert c.remote_clears == 0 and c.late_out_stalls == 0 and c.dropped_out == 0
        assert rig.proxy.error is None and rig.usbipd.violations == []


def test_iso_late_unlink_ret_submit_preserves_stream_sync() -> None:
    # 1. End-to-end via FakeUsbipd(unlink_mode="late-submit") on SET_INTERFACE.
    device = IsoAudioDevice()
    with rig_for(device, unlink_mode="late-submit") as rig:
        rig.host.attach()
        rig.host.enumerate("linux")
        assert rig.proxy is not None
        rig.host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)
        depth = rig.policy.in_depth_iso
        wait_for(lambda: len(device.pipes[IsoAudioDevice.AUDIO_IN].urbs) == depth)
        rig.host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 0)
        wait_for(
            lambda: rig.proxy is not None and rig.proxy.conn.late_ret_submits >= depth
        )
        assert rig.proxy.conn.lost is None and not rig.proxy.ended.is_set()
        rig.host.set_interface(IsoAudioDevice.AUDIO_IN_IF, 1)
        frame = device.next_in_frame(96)
        device.emit_audio(frame)
        assert rig.host.transfer_in(IsoAudioDevice.AUDIO_IN, 96) == frame
        assert rig.usbipd.violations == [] and rig.proxy.error is None

    # 2. Direct UsbipConnection tombstoned late ISO RET_SUBMIT (IN + OUT) and
    #    wire-validation error checks.
    info = usbip.DeviceInfo(
        path="/sys/devices/platform/sim/usb1/1-1",
        busid="1-1",
        busnum=1,
        devnum=2,
        speed=int(Speed.FULL),
        vendor=0x1209,
        product=0x000B,
        bcd_device=0x0100,
        device_class=0,
        device_subclass=0,
        device_protocol=0,
        configuration_value=1,
        num_configurations=1,
        num_interfaces=1,
    )

    def open_conn() -> tuple[UsbipConnection, Any]:
        client, server, _ = memory_pair()

        def accept() -> None:
            buf = bytearray(40)
            recv_exact(server, memoryview(buf))
            server.sendall(usbip.encode_rep_import(info))

        t = threading.Thread(target=accept)
        t.start()
        imported = import_device(client, "1-1", timeout=2)
        t.join(2)
        conn = UsbipConnection(client, imported)
        conn.start()
        return conn, server

    def read_cmd(server: Any) -> tuple[usbip.Message, bytes, list[usbip.IsoPacketDesc]]:
        hdr = bytearray(usbip.HEADER_SIZE)
        recv_exact(server, memoryview(hdr))
        msg = usbip.decode_header(hdr)
        data = b""
        descs: list[usbip.IsoPacketDesc] = []
        if isinstance(msg, usbip.CmdSubmit):
            if msg.direction == usbip.DIR_OUT and msg.transfer_buffer_length:
                buf = bytearray(msg.transfer_buffer_length)
                recv_exact(server, memoryview(buf))
                data = bytes(buf)
            if msg.number_of_packets != usbip.NON_ISO_PACKETS:
                raw = bytearray(msg.number_of_packets * usbip.ISO_DESC_SIZE)
                recv_exact(server, memoryview(raw))
                for off in range(0, len(raw), usbip.ISO_DESC_SIZE):
                    descs.append(
                        usbip.IsoPacketDesc.unpack(raw[off : off + usbip.ISO_DESC_SIZE])
                    )
        return msg, data, descs

    conn, server = open_conn()
    try:
        iso_in = conn.submit(2, usbip.DIR_IN, 96, interval=1, iso_packets=1)
        iso_out = conn.submit(
            1, usbip.DIR_OUT, 16, data=bytes(16), interval=1, iso_packets=1
        )
        cmd_in, _, descs_in = read_cmd(server)
        cmd_out, data_out, descs_out = read_cmd(server)
        assert isinstance(cmd_in, usbip.CmdSubmit) and cmd_in.number_of_packets == 1
        assert cmd_in.transfer_flags == (usbip.URB_DIR_IN | usbip.URB_ISO_ASAP)
        assert descs_in == [usbip.IsoPacketDesc(0, 96, 0, 0)]
        assert isinstance(cmd_out, usbip.CmdSubmit) and cmd_out.number_of_packets == 1
        assert cmd_out.transfer_flags == usbip.URB_ISO_ASAP and data_out == bytes(16)
        assert descs_out == [usbip.IsoPacketDesc(0, 16, 0, 0)]

        # Unlink both with -ECONNRESET -> tombstones store (dir, iso_packets=1).
        h_in = conn.unlink(iso_in)
        h_out = conn.unlink(iso_out)
        u_in, _, _ = read_cmd(server)
        u_out, _, _ = read_cmd(server)
        assert isinstance(u_in, usbip.CmdUnlink) and isinstance(u_out, usbip.CmdUnlink)
        server.sendall(usbip.RetUnlink(u_in.seqnum, -usbip.ECONNRESET).pack())
        server.sendall(usbip.RetUnlink(u_out.seqnum, -usbip.ECONNRESET).pack())
        assert h_in.wait(2).status == -usbip.ECONNRESET
        assert h_out.wait(2).status == -usbip.ECONNRESET
        assert iso_in.wait(2).unlinked and iso_out.wait(2).unlinked

        # Late tombstoned ISO RET_SUBMITs (IN payload + desc, OUT desc only).
        server.sendall(
            usbip.RetSubmit(cmd_in.seqnum, 0, 48, number_of_packets=1).pack()
            + bytes([0xCC] * 48)
            + usbip.IsoPacketDesc(0, 96, 48, 0).pack()
        )
        server.sendall(
            usbip.RetSubmit(cmd_out.seqnum, 0, 16, number_of_packets=1).pack()
            + usbip.IsoPacketDesc(0, 16, 16, 0).pack()
        )

        # Follow-up active ISO IN URB whose descriptor slices payload to actual.
        follow = conn.submit(2, usbip.DIR_IN, 96, interval=1, iso_packets=1)
        cmd_follow, _, _ = read_cmd(server)
        assert isinstance(cmd_follow, usbip.CmdSubmit)
        server.sendall(
            usbip.RetSubmit(cmd_follow.seqnum, 0, 64, number_of_packets=1).pack()
            + b"A" * 40
            + b"B" * 24
            + usbip.IsoPacketDesc(0, 96, 40, 0).pack()
        )
        res = follow.wait(2)
        assert res.status == 0 and res.actual_length == 40 and res.data == b"A" * 40
        assert conn.late_ret_submits == 2
    finally:
        conn.close()

    # Mismatched number_of_packets on active ISO RET_SUBMIT closes connection.
    conn, server = open_conn()
    try:
        urb = conn.submit(2, usbip.DIR_IN, 96, interval=1, iso_packets=1)
        cmd, _, _ = read_cmd(server)
        assert isinstance(cmd, usbip.CmdSubmit)
        server.sendall(usbip.RetSubmit(cmd.seqnum, 0, 0, number_of_packets=2).pack())
        with pytest.raises(ConnectionLostError, match="RET_SUBMIT iso packet count"):
            urb.wait(2)
    finally:
        conn.close()

    # Descriptor actual_length > header actual_length closes connection.
    conn, server = open_conn()
    try:
        urb = conn.submit(2, usbip.DIR_IN, 96, interval=1, iso_packets=1)
        cmd, _, _ = read_cmd(server)
        assert isinstance(cmd, usbip.CmdSubmit)
        server.sendall(
            usbip.RetSubmit(cmd.seqnum, 0, 10, number_of_packets=1).pack()
            + bytes(10)
            + usbip.IsoPacketDesc(0, 96, 20, 0).pack()
        )
        with pytest.raises(
            ConnectionLostError, match="iso descriptor actual_length out of range"
        ):
            urb.wait(2)
    finally:
        conn.close()

    # Mismatched number_of_packets on late tombstoned ISO RET_SUBMIT closes connection.
    conn, server = open_conn()
    try:
        urb = conn.submit(2, usbip.DIR_IN, 96, interval=1, iso_packets=1)
        cmd, _, _ = read_cmd(server)
        h = conn.unlink(urb)
        u, _, _ = read_cmd(server)
        assert isinstance(cmd, usbip.CmdSubmit) and isinstance(u, usbip.CmdUnlink)
        server.sendall(usbip.RetUnlink(u.seqnum, -usbip.ECONNRESET).pack())
        assert h.wait(2).status == -usbip.ECONNRESET
        server.sendall(usbip.RetSubmit(cmd.seqnum, 0, 0, number_of_packets=0).pack())
        wait_for(lambda: conn.lost is not None)
        assert "late ISO RET_SUBMIT packet count" in str(conn.lost)
    finally:
        conn.close()
