"""End-to-end TLS 1.3 PSK encryption and device-side USB hub composite tests
(ADRs 0034, 0035).

Drives real compiled C binaries (``yoke-usbip-tlsd`` and
``yoke-gadget-worker-sim``) under ASan/UBSan over real loopback TCP and
OpenSSL TLS 1.3 external-PSK handshakes against ``FakeUsbipd`` and
``FakeRawGadgetKernel``. Simulated USB hardware evidence only.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from conftest import HERE, USB, library_sources
from conftest import build as build_unit
from tests.usbsim import build as desc_build
from tests.usbsim.classes import HidHost
from tests.usbsim.device import DeviceModel
from tests.usbsim.devices import (
    FullSpeedOnly,
    HidKeyboard,
    HidMouse,
    IsoAudioDevice,
    Loopback,
)
from tests.usbsim.host import UsbHost
from tests.usbsim.native import (
    BUSID,
    NativeRig,
    build,
    build_tlsd,
    wait_for,
)
from tests.usbsim.udc import FakeRawGadgetKernel
from tests.usbsim.usbipd import FakeUsbipd

from yoke.usb import ch9
from yoke.usb.ch9 import Setup, Speed
from yoke.usb.control import Target
from yoke.usb.descriptors import parse_configuration, parse_device

PSK_A = b"a" * 64 + b"\n"
PSK_B = b"b" * 64 + b"\n"


def _write_psk(path: Path, data: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data)
    path.chmod(mode)
    return path


class _SniffRelay:
    """Loopback TCP relay recording every raw byte that crosses the wire."""

    def __init__(self, target: tuple[str, int]) -> None:
        self._target = target
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.address: tuple[str, int] = self._listener.getsockname()[:2]
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self.captured = bytearray()
        self._stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._stopped:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(self._target, timeout=5)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._sockets += [client, upstream]
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(
                    target=self._pump, args=(src, dst), daemon=True
                ).start()

    def _pump(self, src: socket.socket, dst: socket.socket) -> None:
        while not self._stopped:
            try:
                ready, _, _ = select.select([src], [], [], 0.2)
                if not ready:
                    continue
                data = src.recv(65536)
            except OSError:
                break
            if not data:
                break
            with self._lock:
                self.captured.extend(data)
            try:
                dst.sendall(data)
            except OSError:
                break
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)

    def bytes_seen(self) -> bytes:
        with self._lock:
            return bytes(self.captured)

    def close(self) -> None:
        self._stopped = True
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        with self._lock:
            socks, self._sockets = self._sockets, []
        for s in socks:
            with contextlib.suppress(OSError):
                s.close()


class _FakeSysfs:
    """Minimal /sys/bus/usb/devices layout for hub discovery tests."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._drivers = root.parent / "drivers"
        (self._drivers / "usbip-host").mkdir(parents=True, exist_ok=True)
        (self._drivers / "hub").mkdir(parents=True, exist_ok=True)

    def add_hub(self, busid: str) -> None:
        d = self.root / busid
        d.mkdir(exist_ok=True)
        (d / "bDeviceClass").write_text("09\n")
        drv = d / "driver"
        if not drv.exists() and not drv.is_symlink():
            drv.symlink_to(self._drivers / "hub")

    def add_device(self, busid: str, *, bound: bool = True, cls: str = "00") -> None:
        d = self.root / busid
        d.mkdir(exist_ok=True)
        (d / "bDeviceClass").write_text(f"{cls}\n")
        drv = d / "driver"
        if drv.exists() or drv.is_symlink():
            drv.unlink()
        if bound:
            drv.symlink_to(self._drivers / "usbip-host")
            (d / "usbip_status").write_text("1\n")

    def remove_device(self, busid: str) -> None:
        shutil.rmtree(self.root / busid, ignore_errors=True)


class _TlsdProc:
    def __init__(
        self,
        upstream: tuple[str, int],
        *,
        psk_file: Path | None = None,
        plain: bool = False,
        sysfs: Path | None = None,
        status_file: Path | None = None,
        extra: tuple[str, ...] = (),
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ytlsd-"))
        self.log = self.tmp / "tlsd.log"
        cmd = [
            str(build_tlsd()),
            "--listen",
            "127.0.0.1:0",
            "--upstream",
            f"{upstream[0]}:{upstream[1]}",
            "--print-port",
            "--log-level",
            "DEBUG",
            *extra,
        ]
        if psk_file is not None:
            cmd += ["--psk-file", str(psk_file)]
        if plain:
            cmd += ["--plain"]
        if sysfs is not None:
            cmd += ["--sysfs", str(sysfs)]
        if status_file is not None:
            cmd += ["--status-file", str(status_file)]
        env = dict(os.environ)
        env.setdefault("ASAN_OPTIONS", "detect_leaks=1:abort_on_error=0")
        env.setdefault("TSAN_OPTIONS", "halt_on_error=0:second_deadlock_stack=1")
        if env_extra:
            env.update(env_extra)
        with self.log.open("w") as sink:
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=sink, text=True, env=env
            )
        assert self.process.stdout is not None
        line = self.process.stdout.readline().strip()
        assert line.isdigit(), (
            f"tlsd failed to start (rc={self.process.poll()}): {self.output()}"
        )
        self.port = int(line)
        self.address = ("127.0.0.1", self.port)

    def output(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(5)
        text = self.output()
        rc = self.process.returncode
        shutil.rmtree(self.tmp, ignore_errors=True)
        sanitizer = [
            ln for ln in text.splitlines() if "Sanitizer" in ln or "runtime error" in ln
        ]
        assert not sanitizer, "\n".join(text.splitlines()[-60:])
        assert rc == 0, f"tlsd exited {rc}:\n{text[-3000:]}"


@contextmanager
def _tls_rig(
    devices: dict[str, DeviceModel],
    *,
    server_psk: Path | None,
    worker_psk: Path | None,
    sysfs: Path | None = None,
    status_file: Path | None = None,
    plain_server: bool = False,
    sniff: bool = False,
    worker_env: dict[str, str] | None = None,
    host_speed: Speed = Speed.HIGH,
) -> Iterator[tuple[NativeRig, _TlsdProc, _SniffRelay | None]]:
    usbipd = FakeUsbipd(devices)
    up_addr = usbipd.listen()
    tlsd = _TlsdProc(
        up_addr,
        psk_file=server_psk,
        plain=plain_server,
        sysfs=sysfs,
        status_file=status_file,
    )
    relay = _SniffRelay(tlsd.address) if sniff else None
    target_addr = relay.address if relay is not None else tlsd.address
    kernel = FakeRawGadgetKernel()
    kernel.gadget_name = "dwc3-gadget"
    options: tuple[str, ...] = (
        ("--psk-file", str(worker_psk)) if worker_psk is not None else ()
    )
    rig = NativeRig(
        device=next(iter(devices.values())),
        usbipd=usbipd,
        kernel=kernel,
        host=UsbHost(kernel, max_speed=host_speed),
        binary=build("sim"),
        options=options,
    )
    old_env: dict[str, str | None] = {}
    if worker_env:
        for k, v in worker_env.items():
            old_env[k] = os.environ.get(k)
            os.environ[k] = v
    try:
        rig.start()
        rig.route(Target(target_addr[0], target_addr[1], BUSID, None))
        yield rig, tlsd, relay
    finally:
        for k, prev in old_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        with contextlib.suppress(BaseException):
            rig.close()
        if relay is not None:
            relay.close()
        tlsd.stop()


# --- Pure C unit tests (hub_mux.c + tls.c) ----------------------------------


def test_c_tls_and_hub_mux_unit_tests_pass() -> None:
    binary = build_unit(
        "tls-hub-test",
        [
            HERE / "tls_hub_test.c",
            *library_sources(),
            USB / "linux" / "tls.c",
            USB / "tlsd" / "hub_mux.c",
        ],
        std="gnu11",
        extra=("-I", str(USB / "tlsd")),
        libs=("-lssl", "-lcrypto"),
    )
    res = subprocess.run(
        [str(binary)], capture_output=True, text=True, timeout=30, check=False
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "all tls/hub unit tests passed" in res.stdout


# --- TLS 1.3 PSK encryption tests (ADR 0034) --------------------------------


def test_tls13_psk_encrypts_keystrokes_on_the_wire(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    kbd = HidKeyboard()
    secret_report = b"\x02\x00\x16\x08\x06\x15\x08\x17"  # Shift + "secret"
    with _tls_rig({BUSID: kbd}, server_psk=psk, worker_psk=psk, sniff=True) as (
        rig,
        _tlsd,
        relay,
    ):
        rig.wait_state("presenting", "attached")
        rig.host.attach()
        rig.host.enumerate("linux")
        rig.wait_state("configured")
        hid = HidHost(rig.host)
        assert kbd.press(0x16, 0x08, 0x06, 0x15, 0x08, 0x17, modifiers=0x02)
        assert hid.read_report(8) == secret_report
        assert relay is not None
        wire = relay.bytes_seen()
        assert len(wire) > 200
        # Starts with TLS 1.x record header (0x16 0x03 = Handshake)
        assert wire[:2] == b"\x16\x03"
        # Neither USB/IP OP_REQ_IMPORT, busid, nor plaintext keystroke appears on wire
        assert b"\x01\x11\x80\x03" not in wire
        assert b"1-1\x00\x00\x00\x00" not in wire
        assert secret_report not in wire
        assert b"Simulated" not in wire


def test_tls13_psk_autoloads_systemd_credentials_directory(tmp_path: Path) -> None:
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    psk = _write_psk(cred_dir / "psk", PSK_A, mode=0o400)
    kbd = HidKeyboard()
    with _tls_rig(
        {BUSID: kbd},
        server_psk=psk,
        worker_psk=None,
        worker_env={"CREDENTIALS_DIRECTORY": str(cred_dir)},
    ) as (rig, _tlsd, _relay):
        rig.wait_state("presenting", "attached")
        rig.host.attach()
        rig.host.enumerate("linux")
        rig.wait_state("configured")
        hid = HidHost(rig.host)
        assert kbd.press(0x04)
        assert hid.read_report(8) == kbd.report


def test_tls13_psk_rejects_wrong_key_and_plaintext_clients(tmp_path: Path) -> None:
    psk_srv = _write_psk(tmp_path / "psk_srv", PSK_A)
    psk_bad = _write_psk(tmp_path / "psk_bad", PSK_B)
    kbd = HidKeyboard()
    # 1. Wrong PSK must fail handshake and never reach FakeUsbipd
    with _tls_rig({BUSID: kbd}, server_psk=psk_srv, worker_psk=psk_bad) as (
        rig,
        tlsd,
        _relay,
    ):
        wait_for(
            lambda: (
                "rejected client" in tlsd.output() or "TLS handshake" in rig.output()
            ),
            timeout=5.0,
        )
        assert rig.status().state == "connecting"
        assert not rig.kernel.bound
        assert rig.usbipd.stats.imports == 0

    # 2. Plaintext client (no --psk-file) connecting to TLS server must fail
    with _tls_rig({BUSID: kbd}, server_psk=psk_srv, worker_psk=None) as (
        rig,
        tlsd,
        _relay,
    ):
        wait_for(lambda: "rejected client" in tlsd.output(), timeout=5.0)
        assert rig.status().state == "connecting"
        assert not rig.kernel.bound
        assert rig.usbipd.stats.imports == 0


def test_tls_binaries_fail_closed_on_insecure_psk_mode(tmp_path: Path) -> None:
    bad_psk = _write_psk(tmp_path / "world-psk", PSK_A, mode=0o644)
    # yoke-usbip-tlsd must exit 78 (EX_CONFIG) without listening
    res_tlsd = subprocess.run(
        [str(build_tlsd()), "--psk-file", str(bad_psk)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_tlsd.returncode == 78
    assert "chmod 600" in res_tlsd.stderr

    # yoke-usbip-tlsd without --psk-file or --plain also fails closed with 78
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("YOKE_GADGET_PSK_FILE", "CREDENTIALS_DIRECTORY")
    }
    res_none = subprocess.run(
        [str(build_tlsd())],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert res_none.returncode == 78

    # yoke-gadget-worker-sim with group/other-readable PSK exits 78
    res_wk = subprocess.run(
        [str(build("sim")), "--udc", "dummy_udc.0", "--psk-file", str(bad_psk)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_wk.returncode == 78
    assert "chmod 600" in res_wk.stderr


# --- Device-side USB hub & composite multiplexer tests (ADR 0035) ------------


def test_hub_single_child_passthrough_preserves_original_identity(
    tmp_path: Path,
) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    sysfs.add_device("1-1.2", bound=True)
    kbd = HidKeyboard()
    with _tls_rig({"1-1.2": kbd}, server_psk=psk, worker_psk=psk, sysfs=sysfs.root) as (
        rig,
        _tlsd,
        _relay,
    ):
        rig.wait_state("presenting", "attached")
        rig.host.attach()
        seen = rig.host.enumerate("linux")
        rig.wait_state("configured")
        # Exact original keyboard VID/PID preserved when 1 device is behind the hub
        dev = parse_device(seen.device)
        orig = parse_device(kbd.device_descriptor)
        assert (dev.vendor, dev.product) == (orig.vendor, orig.product)
        hid = HidHost(rig.host)
        assert kbd.press(0x05)
        assert hid.read_report(8) == kbd.report


def test_hub_empty_refuses_until_downstream_device_attaches(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    kbd = HidKeyboard()
    with _tls_rig({"1-1.1": kbd}, server_psk=psk, worker_psk=psk, sysfs=sysfs.root) as (
        rig,
        tlsd,
        _relay,
    ):
        wait_for(lambda: "no bound downstream devices" in tlsd.output(), timeout=5.0)
        assert not rig.kernel.bound
        # Now plug a keyboard into hub port 1
        sysfs.add_device("1-1.1", bound=True)
        rig.wait_state("presenting", "attached", timeout=10.0)
        rig.host.attach()
        rig.host.enumerate("linux")
        rig.wait_state("configured")
        hid = HidHost(rig.host)
        assert kbd.press(0x06)
        assert hid.read_report(8) == kbd.report


def test_hub_composite_multiplexes_keyboard_mouse_audio_and_nested_hub_over_tls(
    tmp_path: Path,
) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    sysfs.add_device("1-1.1", bound=True)
    sysfs.add_device("1-1.2", bound=True)
    sysfs.add_hub("1-1.3")  # nested hub!
    sysfs.add_device("1-1.3.1", bound=True)

    kbd = HidKeyboard()
    mouse = HidMouse()
    audio = IsoAudioDevice(auto_stream=True)

    with _tls_rig(
        {"1-1.1": kbd, "1-1.2": mouse, "1-1.3.1": audio},
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
        sniff=True,
    ) as (rig, _tlsd, relay):
        rig.wait_state("presenting", "attached", timeout=10.0)
        rig.host.attach()
        seen = rig.host.enumerate("linux")
        rig.wait_state("configured")

        # 1. Verify synthetic USB 2.0 IAD Composite device descriptor
        dev = parse_device(seen.device)
        assert (dev.vendor, dev.product) == (0x1D6B, 0x0104)
        assert (dev.device_class, dev.device_subclass, dev.device_protocol) == (
            0xEF,
            0x02,
            0x01,
        )
        cfg = parse_configuration(seen.configurations[0])

        # Child 0 (kbd): iface 0; Child 1 (mouse): iface 1;
        # Child 2 (audio+HID): AC=2, AS OUT=3, AS IN=4, HID=5
        assert len(cfg.interfaces) == 6

        # Verify HID report descriptors route through remapped interfaces
        kbd_rdesc = rig.host.control(Setup(0x81, ch9.GET_DESCRIPTOR, 0x2200, 0, 256))
        mouse_rdesc = rig.host.control(Setup(0x81, ch9.GET_DESCRIPTOR, 0x2200, 1, 256))
        assert (
            kbd_rdesc != mouse_rdesc and len(kbd_rdesc) > 20 and len(mouse_rdesc) > 20
        )

        # Find remapped endpoints per virtual interface
        kbd_ep = cfg.interfaces[0][0].endpoints[0].address
        mouse_ep = cfg.interfaces[1][0].endpoints[0].address
        audio_hid_ep = cfg.interfaces[5][0].endpoints[0].address
        assert len({kbd_ep, mouse_ep, audio_hid_ep}) == 3

        # 2. Simultaneous keyboard + mouse + headset HID traffic over one encrypted link
        assert kbd.press(0x0A, 0x0B, modifiers=0x01)
        assert mouse.move(5, -5, buttons=1)
        headset_btn = b"\x02\x00\x00\x00\x00\x00\x00\x00"
        assert audio.emit_hid(headset_btn)
        kbd_rep = kbd.report
        mouse_rep = mouse.report
        assert rig.host.transfer_in(kbd_ep, 8) == kbd_rep
        assert rig.host.transfer_in(mouse_ep, 4) == mouse_rep
        assert rig.host.transfer_in(audio_hid_ep, 8) == headset_btn

        # 3. UAC1 Feature Unit 2 Mute SET_CUR/GET_CUR via remapped Audio Control iface 2
        rig.host.control(Setup(0x21, 0x01, 0x0100, 0x0202, 1), b"\x01")
        assert rig.host.control(Setup(0xA1, 0x81, 0x0100, 0x0202, 1)) == b"\x01"
        assert audio.mute is True

        # 4. Full-duplex ISO OUT + ISO IN behind the nested hub
        audio_out_ep = cfg.interfaces[3][1].endpoints[0].address
        audio_in_ep = cfg.interfaces[4][1].endpoints[0].address
        rig.host.set_interface(3, 1)
        rig.host.set_interface(4, 1)
        pcm_out = bytes(range(192))
        rig.host.transfer_out(audio_out_ep, pcm_out)
        wait_for(lambda: pcm_out in audio.out_frames, timeout=5.0)
        pcm_in = rig.host.transfer_in(audio_in_ep, 96)
        assert len(pcm_in) == 96
        assert rig.host.control(
            Setup(0x82, ch9.SYNCH_FRAME, 0, audio_out_ep, 2)
        ) == struct.pack("<H", audio.synch_frame)

        # 5. Verify encryption on the wire: no plaintext keystrokes or PCM
        assert relay is not None
        wire = relay.bytes_seen()
        assert kbd_rep not in wire
        assert pcm_out not in wire


def test_hub_hotplug_upgrades_single_device_to_composite(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    sysfs.add_device("1-1.1", bound=True)
    kbd = HidKeyboard()
    loop = Loopback()
    with _tls_rig(
        {"1-1.1": kbd, "1-1.2": loop},
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
    ) as (rig, tlsd, _relay):
        rig.wait_state("presenting", "attached", timeout=10.0)
        rig.host.attach()
        seen1 = rig.host.enumerate("linux")
        orig_kbd = parse_device(kbd.device_descriptor)
        dev1 = parse_device(seen1.device)
        assert (dev1.vendor, dev1.product) == (orig_kbd.vendor, orig_kbd.product)

        # Hotplug a second device onto hub port 2 -> tlsd resets session and upgrades
        sysfs.add_device("1-1.2", bound=True)
        wait_for(
            lambda: "presenting composite of 2 device(s)" in tlsd.output(),
            timeout=10.0,
        )
        wait_for(
            lambda: (
                rig.status().device.get("vendor") == "1d6b"
                and rig.status().device.get("product") == "0104"
            ),
            timeout=10.0,
        )
        rig.host.attach()
        seen2 = rig.host.enumerate("linux")
        dev2 = parse_device(seen2.device)
        assert (dev2.vendor, dev2.product) == (0x1D6B, 0x0104)
        cfg2 = parse_configuration(seen2.configurations[0])
        assert len(cfg2.interfaces) == 2
        # Both keyboard (iface 0) and high-speed loopback (iface 1) work
        kbd_ep = cfg2.interfaces[0][0].endpoints[0].address
        bulk_in = next(e.address for e in cfg2.interfaces[1][0].endpoints if e.is_in)
        bulk_out = next(
            e.address for e in cfg2.interfaces[1][0].endpoints if not e.is_in
        )
        assert kbd.press(0x07)
        assert rig.host.transfer_in(kbd_ep, 8) == kbd.report
        rig.host.transfer_out(bulk_out, b"hello-over-hub-tls")
        assert rig.host.transfer_in(bulk_in, 512) == b"hello-over-hub-tls"
        assert struct.unpack("<H", seen2.device[8:10])[0] == 0x1D6B


# --- Atomic status JSON, saturation omission, overflow & mixed-speed (ADR 0038) ---


def _make_int_device(
    *,
    vid: int = 0x1209,
    pid: int = 0x4001,
    n_in: int = 1,
    n_out: int = 0,
    speed: Speed = Speed.FULL,
) -> DeviceModel:
    eps = [
        desc_build.endpoint(0x81 + i, ch9.XFER_INT, 8, interval=10) for i in range(n_in)
    ] + [
        desc_build.endpoint(0x01 + i, ch9.XFER_INT, 8, interval=10)
        for i in range(n_out)
    ]
    body = desc_build.interface(0, endpoints=len(eps), cls=0xFF) + b"".join(eps)
    return DeviceModel(
        speed=speed,
        device=desc_build.device(vendor=vid, product=pid, bcd_usb=0x0200),
        configurations=[desc_build.configuration(body, interfaces=1)],
    )


def _read_status(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_tlsd_status_file_direct_and_teardown(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    kbd = HidKeyboard()
    with _tls_rig(
        {BUSID: kbd},
        server_psk=psk,
        worker_psk=psk,
        status_file=status_path,
    ) as (rig, _tlsd, _relay):
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get(BUSID, {})
                .get("active")
                is True
            ),
            timeout=10.0,
        )
        doc = _read_status(status_path)
        assert doc["schema_version"] == 1
        assert isinstance(doc["updated"], float)
        root = doc["roots"][BUSID]
        assert root["busid"] == BUSID
        assert root["mode"] == "direct"
        assert root["active"] is True
        assert root["devices"] == 1
        assert root["devices_max"] == 1
        assert root["omitted"] == 0
        assert root["err_code"] is None
        assert root["error"] is None
        assert len(root["children"]) == 1
        assert root["children"][0]["status"] == "passthrough"

        # Detach route -> tlsd marks root inactive atomically without temp leftovers.
        rig.route(None)
        wait_for(
            lambda: _read_status(status_path)["roots"][BUSID]["active"] is False,
            timeout=10.0,
        )
        assert not list(tmp_path.glob("status.json.tmp.*"))


def test_tlsd_status_file_empty_hub_then_single_child(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    kbd = HidKeyboard()
    with _tls_rig(
        {"1-1.2": kbd},
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rig, _tlsd, _relay):
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1", {})
                .get("mode")
                == "empty"
            ),
            timeout=10.0,
        )
        empty = _read_status(status_path)["roots"]["1-1"]
        assert empty["active"] is False
        assert empty["devices"] == 0
        assert empty["devices_max"] == 8
        assert empty["omitted"] == 0
        assert empty["children"] == []

        sysfs.add_device("1-1.2", bound=True)
        wait_for(
            lambda: (
                _read_status(status_path)["roots"]["1-1"]["mode"] == "single"
                and _read_status(status_path)["roots"]["1-1"]["active"] is True
            ),
            timeout=10.0,
        )
        single = _read_status(status_path)["roots"]["1-1"]
        assert single["devices"] == 1
        assert single["devices_max"] == 8
        assert single["omitted"] == 0
        assert single["err_code"] is None
        assert len(single["children"]) == 1
        assert single["children"][0]["busid"] == "1-1.2"
        assert single["children"][0]["status"] == "passthrough"
        rig.wait_state("presenting", "attached", timeout=10.0)


def test_tlsd_status_file_composite_ep_saturation_omission(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    devices: dict[str, DeviceModel] = {}
    for idx, busid in enumerate(("1-1.1", "1-1.2", "1-1.3"), start=1):
        sysfs.add_device(busid, bound=True)
        devices[busid] = _make_int_device(vid=0x1209, pid=0x4100 + idx, n_in=3, n_out=0)

    with _tls_rig(
        devices,
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rig, _tlsd, _relay):
        rig.wait_state("presenting", "attached", timeout=10.0)
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1", {})
                .get("active")
                is True
            ),
            timeout=10.0,
        )
        root = _read_status(status_path)["roots"]["1-1"]
        assert root["mode"] == "composite"
        assert root["devices"] == 2
        assert root["devices_max"] == 8
        assert root["omitted"] == 1
        assert root["ep_in"] == 6
        assert root["ep_in_max"] == 7
        assert root["ep_out"] == 0
        assert root["ep_out_max"] == 7
        assert root["ifaces"] == 2
        assert root["ifaces_max"] == 32
        assert 0 < root["config_bytes"] <= 4096
        assert root["config_bytes_max"] == 4096
        assert root["err_code"] == "ep_in_full"
        assert "1-1.3" in (root["error"] or "")

        by_id = {ch["busid"]: ch for ch in root["children"]}
        assert by_id["1-1.1"]["status"] == "included"
        assert by_id["1-1.1"]["ep_in"] == 3
        assert by_id["1-1.2"]["status"] == "included"
        assert by_id["1-1.3"]["status"] == "omitted"
        assert by_id["1-1.3"]["err_code"] == "ep_in_full"
        assert "IN endpoints" in (by_id["1-1.3"]["reason"] or "")


def test_tlsd_status_file_hub_overflow_gt8_sorted(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    busids = [f"1-1.{i}" for i in range(1, 11)]
    devices: dict[str, DeviceModel] = {}
    # Alternate 1 IN and 1 OUT endpoints so all 8 lexically first leaves fit
    # within the 7 IN / 7 OUT composite endpoint budget.
    for idx, busid in enumerate(sorted(busids)):
        sysfs.add_device(busid, bound=True)
        devices[busid] = _make_int_device(
            vid=0x1209,
            pid=0x4200 + idx,
            n_in=1 if idx % 2 == 0 else 0,
            n_out=0 if idx % 2 == 0 else 1,
        )

    with _tls_rig(
        devices,
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rig, tlsd, _relay):
        rig.wait_state("presenting", "attached", timeout=10.0)
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1", {})
                .get("active")
                is True
            ),
            timeout=10.0,
        )
        root = _read_status(status_path)["roots"]["1-1"]
        assert root["mode"] == "composite"
        assert root["devices"] == 8
        assert root["devices_max"] == 8
        assert root["omitted"] == 2
        assert root["err_code"] == "max_devices"

        children = root["children"]
        assert len(children) == 10
        expected_included = [
            "1-1.1",
            "1-1.10",
            "1-1.2",
            "1-1.3",
            "1-1.4",
            "1-1.5",
            "1-1.6",
            "1-1.7",
        ]
        assert [c["busid"] for c in children[:8]] == expected_included
        assert all(
            c["status"] == "included" and c["err_code"] is None for c in children[:8]
        )
        assert [c["busid"] for c in children[8:]] == ["1-1.8", "1-1.9"]
        for oc in children[8:]:
            assert oc["status"] == "omitted"
            assert oc["err_code"] == "max_devices"
            assert oc["reason"] == "exceeds max 8 hub devices"
        log = tlsd.output()
        assert "WARNING" in log and "1-1.8" in log and "1-1.9" in log


def test_tlsd_mixed_speed_fs_bulk_does_not_evict_hs_child(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    sysfs.add_device("1-1.1", bound=True)
    sysfs.add_device("1-1.2", bound=True)
    sysfs.add_device("1-1.3", bound=True)

    devices: dict[str, DeviceModel] = {
        "1-1.1": FullSpeedOnly(),  # FS Bulk at lowest busid
        "1-1.2": Loopback(),  # High-Speed Bulk
        "1-1.3": HidMouse(),  # FS Interrupt
    }
    with _tls_rig(
        devices,
        server_psk=psk,
        worker_psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rig, _tlsd, _relay):
        rig.wait_state("presenting", "attached", timeout=10.0)
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1", {})
                .get("active")
                is True
            ),
            timeout=10.0,
        )
        root = _read_status(status_path)["roots"]["1-1"]
        assert root["mode"] == "composite"
        assert root["speed"] == "high"
        assert root["devices"] == 2
        assert root["omitted"] == 1
        assert root["err_code"] == "speed_mismatch"
        by_id = {ch["busid"]: ch for ch in root["children"]}
        assert by_id["1-1.1"]["status"] == "omitted"
        assert by_id["1-1.1"]["err_code"] == "speed_mismatch"
        assert by_id["1-1.2"]["status"] == "included"
        assert by_id["1-1.3"]["status"] == "included"
