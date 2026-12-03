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
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from conftest import HERE, USB, library_sources
from conftest import build as build_unit
from tests.usbsim import build as desc_build
from tests.usbsim.classes import HidHost
from tests.usbsim.device import DeviceModel, InPipe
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

    def add_device(
        self,
        busid: str,
        *,
        bound: bool = True,
        cls: str = "00",
        device: DeviceModel | None = None,
        devnum: int | None = None,
    ) -> None:
        d = self.root / busid
        d.mkdir(exist_ok=True)
        (d / "bDeviceClass").write_text(f"{cls}\n")
        if device is not None:
            speed_map = {
                Speed.LOW: "1.5",
                Speed.FULL: "12",
                Speed.HIGH: "480",
                Speed.SUPER: "5000",
                Speed.SUPER_PLUS: "10000",
            }
            (d / "descriptors").write_bytes(
                device.device_descriptor + b"".join(device.config_descriptors)
            )
            (d / "speed").write_text(f"{speed_map.get(device.speed, '12')}\n")
            (d / "bConfigurationValue").write_text(f"{device.configuration}\n")
            vid, pid = struct.unpack_from("<HH", device.device_descriptor, 8)
            (d / "idVendor").write_text(f"{vid:04x}\n")
            (d / "idProduct").write_text(f"{pid:04x}\n")
            if devnum is not None:
                (d / "devnum").write_text(f"{devnum}\n")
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


# --- Multi-lane USB hub sharding end-to-end tests (ADR 0039) -----------------


def _emit_int(dev: DeviceModel, ep: int, data: bytes) -> None:
    with dev.locked():
        pipe = dev.pipes[ep]
        assert isinstance(pipe, InPipe)
        pipe.send(data)


@contextmanager
def _multi_lane_rig(
    devices: dict[str, DeviceModel],
    busids: tuple[str, ...],
    *,
    psk: Path,
    sysfs: Path,
    status_file: Path,
    host_speed: Speed = Speed.HIGH,
) -> Iterator[tuple[list[NativeRig], _TlsdProc, FakeUsbipd]]:
    """Run N concurrent NativeRig workers over TLS 1.3 PSK against one tlsd."""
    usbipd = FakeUsbipd(devices)
    up_addr = usbipd.listen()
    tlsd = _TlsdProc(
        up_addr,
        psk_file=psk,
        sysfs=sysfs,
        status_file=status_file,
    )
    first_dev = next(iter(devices.values()))
    worker_bin = build("sim")
    rigs: list[NativeRig] = []
    for _ in busids:
        kernel = FakeRawGadgetKernel()
        kernel.gadget_name = "dwc3-gadget"
        rigs.append(
            NativeRig(
                device=first_dev,
                usbipd=usbipd,
                kernel=kernel,
                host=UsbHost(kernel, max_speed=host_speed),
                binary=worker_bin,
                options=("--psk-file", str(psk)),
            )
        )
    try:
        for rig, target_busid in zip(rigs, busids, strict=True):
            rig.start()
            rig.route(Target(tlsd.address[0], tlsd.address[1], target_busid, None))
        yield rigs, tlsd, usbipd
    finally:
        for rig in rigs:
            with contextlib.suppress(BaseException):
                rig.stop()
        errors: list[BaseException] = []
        for rig in rigs:
            try:
                rig.close()
            except BaseException as exc:
                errors.append(exc)
        try:
            tlsd.stop()
        except BaseException as exc:
            errors.append(exc)
        if errors:
            raise errors[0]


def test_sharded_2lane_ep_in_saturation_split(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")

    # 4 devices totaling 10 IN EPs (3 + 3 + 2 + 2 > 7 single-lane limit)
    # -> Lane 0 packs {1-1.1, 1-1.2} (6 IN), Lane 1 packs {1-1.3, 1-1.4} (4 IN).
    in_counts = {"1-1.1": 3, "1-1.2": 3, "1-1.3": 2, "1-1.4": 2}
    devices: dict[str, DeviceModel] = {}
    for idx, (busid, nin) in enumerate(in_counts.items(), start=1):
        dev = _make_int_device(vid=0x1209, pid=0x4500 + idx, n_in=nin, n_out=0)
        devices[busid] = dev
        sysfs.add_device(busid, bound=True, device=dev, devnum=idx + 1)

    with _multi_lane_rig(
        devices,
        ("1-1#0", "1-1#1"),
        psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rigs, _tlsd, _usbipd):
        rig0, rig1 = rigs
        rig0.wait_state("presenting", "attached", timeout=10.0)
        rig1.wait_state("presenting", "attached", timeout=10.0)

        rig0.host.attach()
        seen0 = rig0.host.enumerate("linux")
        rig0.wait_state("configured", timeout=10.0)

        rig1.host.attach()
        seen1 = rig1.host.enumerate("linux")
        rig1.wait_state("configured", timeout=10.0)

        cfg0 = parse_configuration(seen0.configurations[0])
        cfg1 = parse_configuration(seen1.configurations[0])
        assert len(cfg0.interfaces) == 2
        assert len(cfg1.interfaces) == 2

        # Parallel real USB transfers across BOTH lanes simultaneously.
        ep0_a = cfg0.interfaces[0][0].endpoints[0].address
        ep0_b = cfg0.interfaces[1][0].endpoints[0].address
        ep1_a = cfg1.interfaces[0][0].endpoints[0].address
        ep1_b = cfg1.interfaces[1][0].endpoints[0].address

        p0a, p0b = b"lane0-d1", b"lane0-d2"
        p1a, p1b = b"lane1-d3", b"lane1-d4"
        _emit_int(devices["1-1.1"], 0x81, p0a)
        _emit_int(devices["1-1.2"], 0x81, p0b)
        _emit_int(devices["1-1.3"], 0x81, p1a)
        _emit_int(devices["1-1.4"], 0x81, p1b)

        assert rig0.host.transfer_in(ep0_a, 8) == p0a
        assert rig0.host.transfer_in(ep0_b, 8) == p0b
        assert rig1.host.transfer_in(ep1_a, 8) == p1a
        assert rig1.host.transfer_in(ep1_b, 8) == p1b

        # Verify status.json roots and hub-wide shard telemetry.
        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1#0", {})
                .get("active")
                is True
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1#1", {})
                .get("active")
                is True
            ),
            timeout=10.0,
        )
        doc = _read_status(status_path)
        r0 = doc["roots"]["1-1#0"]
        r1 = doc["roots"]["1-1#1"]
        assert r0["root_busid"] == "1-1" and r0["lane"] == 0
        assert r0["mode"] == "composite" and r0["devices"] == 2 and r0["omitted"] == 0
        assert r0["ep_in"] == 6 and r0["err_code"] is None
        assert r1["root_busid"] == "1-1" and r1["lane"] == 1
        assert r1["mode"] == "composite" and r1["devices"] == 2 and r1["omitted"] == 0
        assert r1["ep_in"] == 4 and r1["err_code"] is None

        hub = doc["hubs"]["1-1"]
        assert hub["lanes_needed"] == 2
        by_id = {ch["busid"]: ch for ch in hub["children"]}
        assert by_id["1-1.1"]["lane"] == 0 and by_id["1-1.1"]["err_code"] is None
        assert by_id["1-1.2"]["lane"] == 0 and by_id["1-1.2"]["err_code"] is None
        assert by_id["1-1.3"]["lane"] == 1 and by_id["1-1.3"]["err_code"] is None
        assert by_id["1-1.4"]["lane"] == 1 and by_id["1-1.4"]["err_code"] is None


def test_sharded_hs_and_fs_bulk_split_simultaneous(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    # Deliberately omit sysfs binary descriptors here to exercise one-shot usbipd
    # probing + coordinator cache fallback end-to-end!
    sysfs.add_device("1-1.1", bound=True)
    sysfs.add_device("1-1.2", bound=True)
    sysfs.add_device("1-1.3", bound=True)

    fs_bulk = FullSpeedOnly()  # FS Bulk at lowest busid -> spills to Lane 1
    hs_loop = Loopback()  # HS Bulk -> Lane 0
    mouse = HidMouse()  # FS Interrupt -> Lane 0 (mixes cleanly with HS)
    devices: dict[str, DeviceModel] = {
        "1-1.1": fs_bulk,
        "1-1.2": hs_loop,
        "1-1.3": mouse,
    }

    with _multi_lane_rig(
        devices,
        ("1-1#0", "1-1#1"),
        psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rigs, _tlsd, _usbipd):
        rig0, rig1 = rigs
        rig0.wait_state("presenting", "attached", timeout=10.0)
        rig1.wait_state("presenting", "attached", timeout=10.0)

        rig0.host.attach()
        seen0 = rig0.host.enumerate("linux")
        rig0.wait_state("configured", timeout=10.0)

        rig1.host.attach()
        seen1 = rig1.host.enumerate("linux")
        rig1.wait_state("configured", timeout=10.0)

        # Lane 0 runs at High Speed (Loopback + HidMouse),
        # Lane 1 runs at Full Speed (FS Bulk).
        assert rig0.status().device.get("presented_speed") == "high-speed"
        assert rig1.status().device.get("presented_speed") == "full-speed"

        cfg0 = parse_configuration(seen0.configurations[0])
        cfg1 = parse_configuration(seen1.configurations[0])
        assert len(cfg0.interfaces) == 2
        assert len(cfg1.interfaces) == 1

        # Verify data transfers on both lanes simultaneously.
        hs_in = next(e.address for e in cfg0.interfaces[0][0].endpoints if e.is_in)
        hs_out = next(e.address for e in cfg0.interfaces[0][0].endpoints if not e.is_in)
        mouse_ep = cfg0.interfaces[1][0].endpoints[0].address
        rig0.host.transfer_out(hs_out, b"high-speed-lane0")
        assert rig0.host.transfer_in(hs_in, 512) == b"high-speed-lane0"
        assert mouse.move(3, -4, buttons=1)
        assert rig0.host.transfer_in(mouse_ep, 4) == mouse.report

        fs_in = next(e.address for e in cfg1.interfaces[0][0].endpoints if e.is_in)
        fs_out = next(e.address for e in cfg1.interfaces[0][0].endpoints if not e.is_in)
        rig1.host.transfer_out(fs_out, b"full-speed-lane1")
        assert rig1.host.transfer_in(fs_in, 64) == b"full-speed-lane1"

        doc = _read_status(status_path)
        assert doc["roots"]["1-1#0"]["active"] is True
        assert doc["roots"]["1-1#0"]["omitted"] == 0
        assert doc["roots"]["1-1#0"]["speed"] == "high"
        assert doc["roots"]["1-1#1"]["active"] is True
        assert doc["roots"]["1-1#1"]["omitted"] == 0
        assert doc["roots"]["1-1#1"]["speed"] == "full"
        assert doc["hubs"]["1-1"]["lanes_needed"] == 2
        by_id = {ch["busid"]: ch for ch in doc["hubs"]["1-1"]["children"]}
        assert by_id["1-1.1"]["lane"] == 1
        assert by_id["1-1.2"]["lane"] == 0
        assert by_id["1-1.3"]["lane"] == 0


def test_sharded_empty_standby_overflow_hotplug_and_affinity(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")

    d1 = _make_int_device(vid=0x1209, pid=0x4601, n_in=3, n_out=0)
    d2 = _make_int_device(vid=0x1209, pid=0x4602, n_in=3, n_out=0)
    d3 = _make_int_device(vid=0x1209, pid=0x4603, n_in=3, n_out=0)
    d4 = _make_int_device(vid=0x1209, pid=0x4604, n_in=3, n_out=0)
    devices: dict[str, DeviceModel] = {
        "1-1.1": d1,
        "1-1.2": d2,
        "1-1.3": d3,
        "1-1.4": d4,
    }
    # Initially only d1 and d2 are plugged (6 IN EPs -> fit on Lane 0; Lane 1 standby).
    sysfs.add_device("1-1.1", bound=True, device=d1, devnum=2)
    sysfs.add_device("1-1.2", bound=True, device=d2, devnum=3)

    with _multi_lane_rig(
        devices,
        ("1-1#0", "1-1#1"),
        psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rigs, _tlsd, _usbipd):
        rig0, rig1 = rigs
        rig0.wait_state("presenting", "attached", timeout=10.0)
        rig0.host.attach()
        seen0 = rig0.host.enumerate("linux")
        rig0.wait_state("configured", timeout=10.0)
        cfg0 = parse_configuration(seen0.configurations[0])
        assert len(cfg0.interfaces) == 2

        # Lane 1 must sit in healthy standby connecting state (status 2, no err_code).
        wait_for(
            lambda: "is empty" in rig1.status().detail,
            timeout=10.0,
            describe=lambda: f"rig1 status={rig1.status()}",
        )
        st1 = rig1.status()
        assert st1.state == "connecting"
        assert "awaiting devices" in st1.detail
        assert st1.usb is None or st1.usb.get("err_code") is None
        wait_for(
            lambda: (
                _read_status(status_path).get("roots", {}).get("1-1#1", {}).get("mode")
                == "empty"
            ),
            timeout=5.0,
        )
        assert _read_status(status_path)["roots"]["1-1#1"]["err_code"] is None

        # Hot-plug d3 and d4 overflowing to Lane 1; Lane 0 must stay connected.
        sysfs.add_device("1-1.3", bound=True, device=d3, devnum=4)
        sysfs.add_device("1-1.4", bound=True, device=d4, devnum=5)

        rig1.wait_state("presenting", "attached", timeout=10.0)
        rig1.host.attach()
        seen1 = rig1.host.enumerate("linux")
        rig1.wait_state("configured", timeout=10.0)
        cfg1 = parse_configuration(seen1.configurations[0])
        assert len(cfg1.interfaces) == 2

        # Wait past hub debounce ticks and confirm Lane 0 never disconnected.
        time.sleep(0.8)
        assert rig0.status().state == "configured"
        assert rig0.status().reconnects == 0
        ep0_a = cfg0.interfaces[0][0].endpoints[0].address
        _emit_int(d1, 0x81, b"still-up")
        assert rig0.host.transfer_in(ep0_a, 8) == b"still-up"

        # Unplug d1 from Lane 0 -> Lane 0 downgrades to single d2; Lane 1 stays up.
        d1.unplug()
        sysfs.remove_device("1-1.1")
        wait_for(
            lambda: (
                _read_status(status_path).get("roots", {}).get("1-1#0", {}).get("mode")
                == "single"
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1#0", {})
                .get("active")
                is True
            ),
            timeout=10.0,
            describe=lambda: f"status={_read_status(status_path)}",
        )
        # Wait past debounce ticks to confirm Lane 1 keeps its pinned children.
        time.sleep(0.8)
        assert rig1.status().state == "configured"
        assert rig1.status().reconnects == 0
        ep1_a = cfg1.interfaces[0][0].endpoints[0].address
        ep1_b = cfg1.interfaces[1][0].endpoints[0].address
        _emit_int(d3, 0x81, b"pin-d3!!")
        _emit_int(d4, 0x81, b"pin-d4!!")
        assert rig1.host.transfer_in(ep1_a, 8) == b"pin-d3!!"
        assert rig1.host.transfer_in(ep1_b, 8) == b"pin-d4!!"


def test_sharded_duplicate_concurrent_import_refused(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    sysfs.add_hub("1-1")
    kbd = HidKeyboard()
    mouse = HidMouse()
    sysfs.add_device("1-1.1", bound=True, device=kbd, devnum=2)
    sysfs.add_device("1-1.2", bound=True, device=mouse, devnum=3)

    devices: dict[str, DeviceModel] = {"1-1.1": kbd, "1-1.2": mouse}
    usbipd = FakeUsbipd(devices)
    up_addr = usbipd.listen()
    tlsd = _TlsdProc(
        up_addr,
        psk_file=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    )
    worker_bin = build("sim")
    k0, k1 = FakeRawGadgetKernel(), FakeRawGadgetKernel()
    k0.gadget_name = k1.gadget_name = "dwc3-gadget"
    rig0 = NativeRig(
        device=kbd,
        usbipd=usbipd,
        kernel=k0,
        host=UsbHost(k0, max_speed=Speed.HIGH),
        binary=worker_bin,
        options=("--psk-file", str(psk)),
    )
    rig_dup = NativeRig(
        device=kbd,
        usbipd=usbipd,
        kernel=k1,
        host=UsbHost(k1, max_speed=Speed.HIGH),
        binary=worker_bin,
        options=("--psk-file", str(psk)),
    )
    try:
        rig0.start()
        rig0.route(Target(tlsd.address[0], tlsd.address[1], "1-1#0", None))
        rig0.wait_state("presenting", "attached", timeout=10.0)
        rig0.host.attach()
        seen0 = rig0.host.enumerate("linux")
        rig0.wait_state("configured", timeout=10.0)

        # Second concurrent worker requesting the SAME shard lane 1-1#0 must be refused.
        rig_dup.start()
        rig_dup.route(Target(tlsd.address[0], tlsd.address[1], "1-1#0", None))
        wait_for(
            lambda: "refusing duplicate import" in tlsd.output(),
            timeout=10.0,
            describe=lambda: tlsd.output()[-1000:],
        )
        wait_for(
            lambda: "refused" in rig_dup.status().detail,
            timeout=5.0,
            describe=lambda: f"dup={rig_dup.status()}",
        )
        assert rig_dup.status().state == "connecting"
        assert not rig_dup.kernel.bound

        # Original Lane 0 remains undisturbed and functional.
        assert rig0.status().state == "configured"
        assert rig0.status().reconnects == 0
        cfg0 = parse_configuration(seen0.configurations[0])
        kbd_ep = cfg0.interfaces[0][0].endpoints[0].address
        assert kbd.press(0x09)
        assert rig0.host.transfer_in(kbd_ep, 8) == kbd.report
    finally:
        for r in (rig_dup, rig0):
            with contextlib.suppress(BaseException):
                r.stop()
        for r in (rig_dup, rig0):
            r.close()
        tlsd.stop()


def test_sharded_direct_non_hub_lane0_and_empty_lane1(tmp_path: Path) -> None:
    psk = _write_psk(tmp_path / "psk", PSK_A)
    status_path = tmp_path / "status.json"
    sysfs = _FakeSysfs(tmp_path / "sysfs")
    kbd = HidKeyboard()
    sysfs.add_device("1-1", bound=True, cls="00", device=kbd, devnum=2)

    with _multi_lane_rig(
        {"1-1": kbd},
        ("1-1#0", "1-1#1"),
        psk=psk,
        sysfs=sysfs.root,
        status_file=status_path,
    ) as (rigs, _tlsd, _usbipd):
        rig0, rig1 = rigs
        rig0.wait_state("presenting", "attached", timeout=10.0)
        rig0.host.attach()
        seen0 = rig0.host.enumerate("linux")
        rig0.wait_state("configured", timeout=10.0)

        # Lane 0 preserves exact direct keyboard identity and transfers reports.
        dev0 = parse_device(seen0.device)
        orig = parse_device(kbd.device_descriptor)
        assert (dev0.vendor, dev0.product) == (orig.vendor, orig.product)
        hid = HidHost(rig0.host)
        assert kbd.press(0x0B)
        assert hid.read_report(8) == kbd.report

        # Lane 1 gets status 2 (empty standby) with no err_code.
        wait_for(
            lambda: "is empty" in rig1.status().detail,
            timeout=10.0,
            describe=lambda: f"rig1={rig1.status()}",
        )
        st1 = rig1.status()
        assert st1.state == "connecting"
        assert st1.usb is None or st1.usb.get("err_code") is None
        assert not rig1.kernel.bound

        wait_for(
            lambda: (
                status_path.is_file()
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1#0", {})
                .get("active")
                is True
                and _read_status(status_path)
                .get("roots", {})
                .get("1-1#1", {})
                .get("mode")
                == "empty"
            ),
            timeout=5.0,
        )
        doc = _read_status(status_path)
        r0 = doc["roots"]["1-1#0"]
        r1 = doc["roots"]["1-1#1"]
        assert r0["mode"] == "direct" and r0["root_busid"] == "1-1" and r0["lane"] == 0
        assert r0["devices"] == 1 and r0["devices_max"] == 1 and r0["err_code"] is None
        assert r1["mode"] == "empty" and r1["root_busid"] == "1-1" and r1["lane"] == 1
        assert r1["active"] is False and r1["devices"] == 0 and r1["devices_max"] == 8
        assert r1["err_code"] is None
