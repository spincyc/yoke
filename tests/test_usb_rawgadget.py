"""Raw Gadget ABI encodings and the backend against the simulated kernel.

Golden values were produced on 2026-11-04 by compiling a probe against
``include/uapi/linux/usb/raw_gadget.h`` (linux-api-headers 7.3, identical to
torvalds/linux master apart from install-time guards) with GCC on x86_64.
arm64 uses the same asm-generic ``_IOC`` encoding. ⚠ Assumption: the Radxa
kernel's Raw Gadget matches this uapi; that is bench-unverified.
"""

from __future__ import annotations

import errno
import signal
import threading
import time
from pathlib import Path

import pytest

from tests.usbsim import build
from tests.usbsim.udc import FakeRawGadgetKernel, dwc3_like_endpoints
from yoke.usb import ch9
from yoke.usb import rawgadget as rg
from yoke.usb.ch9 import Setup, Speed
from yoke.usb.gadget import (
    HEADROOM,
    HEADROOM_SS,
    EventType,
    GadgetError,
    GadgetInterruptedError,
    GadgetShutdownError,
    UdcEndpoint,
)

GOLDEN = {
    "USB_RAW_IOCTL_INIT": 0x41015500,
    "USB_RAW_IOCTL_RUN": 0x00005501,
    "USB_RAW_IOCTL_EVENT_FETCH": 0x80085502,
    "USB_RAW_IOCTL_EP0_WRITE": 0x40085503,
    "USB_RAW_IOCTL_EP0_READ": 0xC0085504,
    "USB_RAW_IOCTL_EP_ENABLE": 0x40095505,
    "USB_RAW_IOCTL_EP_DISABLE": 0x40045506,
    "USB_RAW_IOCTL_EP_WRITE": 0x40085507,
    "USB_RAW_IOCTL_EP_READ": 0xC0085508,
    "USB_RAW_IOCTL_CONFIGURE": 0x00005509,
    "USB_RAW_IOCTL_VBUS_DRAW": 0x4004550A,
    "USB_RAW_IOCTL_EPS_INFO": 0x83C0550B,
    "USB_RAW_IOCTL_EP0_STALL": 0x0000550C,
    "USB_RAW_IOCTL_EP_SET_HALT": 0x4004550D,
    "USB_RAW_IOCTL_EP_CLEAR_HALT": 0x4004550E,
    "USB_RAW_IOCTL_EP_SET_WEDGE": 0x4004550F,
    "USB_RAW_IOCTL_EP_ENABLE_SS": 0x400F5510,
    "USB_RAW_IOCTL_EP_ALLOC_STREAMS": 0x40085511,
    "USB_RAW_IOCTL_EP_FREE_STREAMS": 0x40045512,
    "USB_RAW_IOCTL_EP_WRITE_SS": 0x400C5513,
    "USB_RAW_IOCTL_EP_READ_SS": 0xC00C5514,
}
# sizeof(): usb_raw_init 257, usb_raw_event 8, usb_raw_ep_io 8,
# usb_endpoint_descriptor 9 (packed), usb_raw_ep_info 32, usb_raw_eps_info 960;
# offsetof: init.speed 256, ep_info.addr 16, caps 20, limits 24;
# caps bitfield: type_control = bit 0, dir_out = bit 5.


@pytest.mark.parametrize(("name", "value"), sorted(GOLDEN.items()))
def test_ioctl_numbers_match_compiled_header(name: str, value: int) -> None:
    assert getattr(rg, name) == value


def test_struct_sizes_and_offsets() -> None:
    assert rg.SIZEOF_INIT == 257 and rg.SIZEOF_EVENT == 8 and rg.SIZEOF_EP_IO == 8
    assert rg.SIZEOF_ENDPOINT_DESCRIPTOR == 9 and rg.SIZEOF_EP_INFO == 32
    assert rg.SIZEOF_EPS_INFO == 960 and HEADROOM == rg.SIZEOF_EP_IO
    init = rg.pack_init("fcc00000.usb", "fcc00000.usb", Speed.FULL)
    assert len(init) == 257 and init[256] == 2
    assert init[:13] == b"fcc00000.usb\0" and init[128:141] == b"fcc00000.usb\0"
    assert rg.unpack_init(bytes(init)) == ("fcc00000.usb", "fcc00000.usb", 2)
    with pytest.raises(ValueError):
        rg.pack_init("x" * 128, "udc", 3)


def test_ep_io_and_event_layout() -> None:
    buf = bytearray(HEADROOM + 4)
    rg.pack_ep_io(buf, 3, 4, zero=True)
    assert buf[:8] == bytes([3, 0, 1, 0, 4, 0, 0, 0])  # native little endian
    assert rg.unpack_ep_io(buf) == (3, 1, 4)
    setup = Setup(0x80, 6, 0x0100, 0, 18).pack()
    raw = rg.pack_event(EventType.CONTROL, setup)
    assert raw[:8] == bytes([2, 0, 0, 0, 8, 0, 0, 0])
    assert rg.unpack_event(raw) == (2, setup)


def test_endpoint_descriptor_argument_is_nine_bytes() -> None:
    desc = bytes([7, 5, 0x81, 2, 0, 2, 0])
    arg = rg.endpoint_descriptor_arg(desc)
    assert arg == bytearray(desc + b"\0\0")
    with pytest.raises(ValueError):
        rg.endpoint_descriptor_arg(bytes([9, 4, 0, 0, 0, 0, 0, 0, 0]))


def test_eps_info_bitfields_round_trip() -> None:
    eps = [
        UdcEndpoint("ep1in", 1, False, False, True, True, True, False, 1024),
        UdcEndpoint("ep-a", None, False, True, False, False, False, True, 64),
    ]
    packed = rg.pack_ep_info(eps)
    assert len(packed) == 960
    assert packed[16:20] == bytes([1, 0, 0, 0])
    assert packed[20:24] == bytes([0b011100, 0, 0, 0])
    assert packed[32 + 16 : 32 + 20] == bytes([0xFF, 0, 0, 0])
    assert packed[32 + 20] == 0b100010
    assert rg.unpack_ep_info(packed, 2) == eps
    with pytest.raises(GadgetError):
        rg.unpack_ep_info(packed, 31)


def started() -> tuple[FakeRawGadgetKernel, rg.RawGadgetBackend]:
    kernel = FakeRawGadgetKernel()
    backend = kernel.backend()
    backend.start(Speed.HIGH)
    return kernel, backend


def test_backend_binds_and_reports_errors_like_the_kernel() -> None:
    kernel, backend = started()
    assert kernel.bound and kernel.requested_speed == Speed.HIGH
    assert backend.fetch_event().type is EventType.CONNECT
    with pytest.raises(GadgetError) as busy:
        backend.ep0_write(b"x", False)  # no control request pending
    assert busy.value.errno == errno.EBUSY
    assert backend.endpoints() == dwc3_like_endpoints()
    handle = backend.ep_enable(bytes([7, 5, 0x81, 2, 0, 2, 0]))
    with pytest.raises(GadgetError) as wrong:
        backend.ep_read(handle, bytearray(HEADROOM + 8), 8)
    assert wrong.value.errno == errno.EINVAL
    with pytest.raises(GadgetError) as missing:
        backend.ep_enable(bytes([7, 5, 0x8F, 2, 0, 2, 0]))  # no ep15 on this UDC
    assert missing.value.errno == errno.EINVAL
    backend.vbus_draw(500)
    assert kernel.vbus_ma == 500
    backend.close()
    assert not kernel.bound


def test_run_fails_when_another_gadget_owns_the_udc() -> None:
    kernel = FakeRawGadgetKernel()
    kernel.busy_with_other_gadget = True
    backend = kernel.backend()
    with pytest.raises(GadgetError, match="RUN"):
        backend.start(Speed.HIGH)
    assert kernel.dev_state == "closed"


def test_blocked_write_is_interrupted_and_queued_endpoint_cannot_halt() -> None:
    kernel, backend = started()
    handle = backend.ep_enable(bytes([7, 5, 0x81, 2, 0, 2, 0]))
    errors: list[BaseException] = []

    def write() -> None:
        try:
            backend.ep_write(handle, bytearray(HEADROOM + 4), 4, False)
        except GadgetError as exc:
            errors.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    deadline = time.monotonic() + 2
    while kernel._eps[handle].request is None and time.monotonic() < deadline:
        time.sleep(0.001)
    with pytest.raises(GadgetError) as queued:
        backend.ep_set_halt(handle)
    assert queued.value.errno == errno.EINVAL
    assert thread.ident is not None
    backend.interrupt(thread.ident)
    thread.join(2)
    assert isinstance(errors[0], GadgetInterruptedError)
    backend.ep_set_halt(handle)
    backend.ep_disable(handle)


def test_bus_reset_cancels_queued_requests_with_eshutdown() -> None:
    kernel, backend = started()
    kernel.host_attach(Speed.HIGH)
    handle = backend.ep_enable(bytes([7, 5, 0x02, 2, 0, 2, 0]))
    errors: list[BaseException] = []

    def read() -> None:
        try:
            backend.ep_read(handle, bytearray(HEADROOM + 512), 512)
        except GadgetError as exc:
            errors.append(exc)

    thread = threading.Thread(target=read)
    thread.start()
    deadline = time.monotonic() + 2
    while kernel._eps[handle].request is None and time.monotonic() < deadline:
        time.sleep(0.001)
    kernel.host_reset()
    thread.join(2)
    assert isinstance(errors[0], GadgetShutdownError)
    assert backend.link_speed() == Speed.HIGH


def test_start_requires_a_sigusr1_handler() -> None:
    kernel = FakeRawGadgetKernel()
    backend = rg.RawGadgetBackend(
        kernel.name,
        driver_name=kernel.gadget_name,
        opener=kernel.open,
        ioctl=kernel.ioctl,
        closer=kernel.close,
        interrupter=kernel.interrupt,
    )
    previous = signal.getsignal(signal.SIGUSR1)
    signal.signal(signal.SIGUSR1, signal.SIG_DFL)
    try:
        with pytest.raises(GadgetError, match="SIGUSR1"):
            backend.start(Speed.HIGH)
    finally:
        signal.signal(signal.SIGUSR1, previous)


def test_open_failures_are_gadget_errors() -> None:
    backend = rg.RawGadgetBackend(
        "udc",
        driver_name="udc",
        path="/dev/missing-raw-gadget",
        require_signal_handler=False,
    )
    with pytest.raises(GadgetError):
        backend.start(Speed.HIGH)


def test_superspeed_structs_packing_and_eps_info_streams() -> None:
    assert rg.SIZEOF_EP_ENABLE_SS == 15
    assert rg.SIZEOF_EP_STREAMS == 8
    assert rg.SIZEOF_EP_IO_SS == 12 == HEADROOM_SS
    assert rg.USB_RAW_EP_IO_MAX_LEN == 65536
    desc = build.endpoint(0x81, ch9.XFER_BULK, 1024)
    comp = build.ss_ep_comp(max_burst=15, attributes=4)
    packed_ss = rg.pack_ep_enable_ss(desc, comp)
    assert len(packed_ss) == 15
    u_desc, u_comp = rg.unpack_ep_enable_ss(packed_ss)
    assert u_desc == desc + b"\0\0" and u_comp == comp
    streams = rg.pack_ep_streams(3, 16)
    assert rg.unpack_ep_streams(streams) == (3, 16)
    buf = bytearray(HEADROOM_SS + 8)
    rg.pack_ep_io_ss(buf, 2, 8, stream_id=5, zero=True)
    assert rg.unpack_ep_io_ss(buf) == (2, 1, 8, 5, 0)
    eps = [
        UdcEndpoint(
            "ep1in", 1, False, True, True, True, True, False, 1024, max_streams=4
        )
    ]
    raw_eps = rg.pack_ep_info(eps)
    assert rg.unpack_ep_info(raw_eps, 1) == eps


def test_superspeed_enable_streams_and_large_io_against_fake_kernel() -> None:
    kernel = FakeRawGadgetKernel(endpoints=dwc3_like_endpoints(max_streams=4))
    backend = kernel.backend()
    backend.start(Speed.SUPER_PLUS)
    kernel.host_attach(Speed.SUPER_PLUS)
    assert backend.link_speed() == Speed.SUPER_PLUS

    desc_in = build.endpoint(0x81, ch9.XFER_BULK, 1024)
    desc_out = build.endpoint(0x02, ch9.XFER_BULK, 1024)
    comp = build.ss_ep_comp(max_burst=15, attributes=4)  # 2^4 = 16 streams
    h_in = backend.ep_enable_ss(desc_in, comp)
    h_out = backend.ep_enable_ss(desc_out, comp)
    assert kernel.ss_enable_calls == 2
    assert kernel._eps[h_in].maxburst == 16 and kernel._eps[h_in].mult == 1

    # >4096 B non-EP0 transfer succeeds via regular EP_WRITE (up to 64 KiB)
    payload = bytes(i & 0xFF for i in range(16384))
    tx_buf = bytearray(HEADROOM + len(payload))
    tx_buf[HEADROOM:] = payload
    received: list[tuple[str, bytes]] = []

    def host_read() -> None:
        received.append(kernel.host_in(0x81, len(payload), 2.0))

    t = threading.Thread(target=host_read)
    t.start()
    written = backend.ep_write(h_in, tx_buf, len(payload), False)
    t.join(2)
    assert written == len(payload)
    assert received == [("ok", payload)]

    # Allocate and exercise SuperSpeed bulk streams (EP_ALLOC_STREAMS, WRITE/READ_SS)
    assert backend.ep_alloc_streams(h_in, 8) == 8
    assert backend.ep_alloc_streams(h_out, 8) == 8
    # Legacy stream-0 write fails while streams are allocated
    with pytest.raises(GadgetError) as bad_stream0:
        backend.ep_write(h_in, bytearray(HEADROOM + 16), 16, False)
    assert bad_stream0.value.errno == errno.EINVAL
    # Out-of-range stream_id rejected
    with pytest.raises(GadgetError) as bad_sid:
        backend.ep_write_ss(h_in, bytearray(HEADROOM_SS + 16), 16, False, stream_id=9)
    assert bad_sid.value.errno == errno.EINVAL

    stream_payload = b"STREAM-5-PAYLOAD" * 64
    sbuf = bytearray(HEADROOM_SS + len(stream_payload))
    sbuf[HEADROOM_SS:] = stream_payload
    s_recv: list[tuple[str, bytes]] = []

    def host_read_stream() -> None:
        s_recv.append(kernel.host_in(0x81, len(stream_payload), 2.0, stream_id=5))

    t2 = threading.Thread(target=host_read_stream)
    t2.start()
    assert backend.ep_write_ss(
        h_in, sbuf, len(stream_payload), False, stream_id=5
    ) == len(stream_payload)
    t2.join(2)
    assert s_recv == [("ok", stream_payload)]

    rbuf = bytearray(HEADROOM_SS + len(stream_payload))
    t3 = threading.Thread(
        target=lambda: kernel.host_out(0x02, stream_payload, 2.0, stream_id=3)
    )
    t3.start()
    got = backend.ep_read_ss(h_out, rbuf, len(stream_payload), stream_id=3)
    t3.join(2)
    assert got == len(stream_payload)
    assert bytes(rbuf[HEADROOM_SS : HEADROOM_SS + got]) == stream_payload

    backend.ep_free_streams(h_in)
    backend.ep_free_streams(h_out)
    backend.ep_disable(h_in)
    backend.ep_disable(h_out)
    assert kernel._eps[h_in].comp_desc is None and kernel._eps[h_in].num_streams == 0
    backend.close()


def test_unpatched_kernel_enotty_surfaces_clear_diagnostic() -> None:
    kernel = FakeRawGadgetKernel(supports_ss_ioctls=False)
    backend = kernel.backend()
    backend.start(Speed.SUPER)
    desc = build.endpoint(0x81, ch9.XFER_BULK, 1024)
    comp = build.ss_ep_comp(max_burst=15)
    with pytest.raises(GadgetError, match="ADR 0037") as exc:
        backend.ep_enable_ss(desc, comp)
    assert exc.value.errno == errno.ENOTTY
    backend.close()


def test_linux_612_superspeed_patch_and_buildroot_wiring() -> None:
    root = Path(__file__).resolve().parents[1]
    patch = (
        root / "firmware/zero3e/board/yoke-zero3e/patches/linux/"
        "0001-usb-gadget-raw-gadget-add-superspeed-support.patch"
    )
    text = patch.read_text()
    for symbol in (
        "USB_RAW_EP_IO_MAX_LEN",
        "USB_RAW_IOCTL_EP_ENABLE_SS",
        "USB_RAW_IOCTL_EP_ALLOC_STREAMS",
        "USB_RAW_IOCTL_EP_FREE_STREAMS",
        "USB_RAW_IOCTL_EP_WRITE_SS",
        "USB_RAW_IOCTL_EP_READ_SS",
        "USB_SPEED_SUPER_PLUS",
    ):
        assert symbol in text, f"missing {symbol} in Linux 6.12.6 patch"
    defconfig = (root / "firmware/zero3e/configs/yoke_zero3e_defconfig").read_text()
    assert (
        'BR2_GLOBAL_PATCH_DIR="$(BR2_EXTERNAL_YOKE_ZERO3E_PATH)/board/yoke-zero3e/patches"'
        in defconfig
    )
