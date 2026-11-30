"""Offline tests for the LAN HTTP admin daemon, client, and CLI (ADR 0032)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from yoke import admin, cli, statefile
from yoke.core.types import VERSION_ZERO, Pairing, PersistedState
from yoke.rename import RenameSpec
from yoke.update import RunResult, build_bundle
from yoke.usb import control as usb_control

ROOT = Path(__file__).resolve().parents[1]
VALID_PSK = b"a" * 64


class FakeRunner:
    """Scripted command runner recording every subprocess invocation."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[list[str]] = []

    def run(self, argv: Sequence[str], *, timeout: float) -> RunResult:
        cmd = list(argv)
        self.calls.append(cmd)
        return self._handler(cmd, timeout)


class FakeService:
    def __init__(
        self, *, active: bool = True, healthy_errors: Sequence[str | None] = ()
    ) -> None:
        self.active = active
        self.healthy_errors: list[str | None] = list(healthy_errors)
        self.events: list[str] = []

    def is_active(self) -> bool:
        self.events.append("is_active")
        return self.active

    def stop(self) -> None:
        self.events.append("stop")
        self.active = False

    def start(self) -> None:
        self.events.append("start")
        self.active = True

    def healthy(self) -> None:
        self.events.append("healthy")
        if self.healthy_errors:
            err = self.healthy_errors.pop(0)
            if err is not None:
                raise RuntimeError(err)


def _rauc_json(
    booted: str = "A",
    *,
    a_status: str = "good",
    b_status: str = "good",
    primary: str = "rootfs.0",
) -> str:
    payload = {
        "compatible": "yoke-radxa-zero-3e",
        "variant": None,
        "booted": booted,
        "boot_primary": primary,
        "slots": [
            {
                "rootfs.0": {
                    "class": "rootfs",
                    "device": "/dev/disk/by-partlabel/yoke-a",
                    "type": "raw",
                    "bootname": "A",
                    "state": "booted" if booted == "A" else "inactive",
                    "boot_status": a_status,
                }
            },
            {
                "rootfs.1": {
                    "class": "rootfs",
                    "device": "/dev/disk/by-partlabel/yoke-b",
                    "type": "raw",
                    "bootname": "B",
                    "state": "booted" if booted == "B" else "inactive",
                    "boot_status": b_status,
                }
            },
        ],
    }
    return (
        "rauc-Message: Using central status file /data/rauc/status.ini\n"
        + json.dumps(payload)
        + "\n"
    )


def _make_psk(tmp_path: Path, content: bytes = VALID_PSK) -> Path:
    psk = tmp_path / "psk"
    psk.write_bytes(content + b"\n")
    psk.chmod(0o600)
    return psk


def _make_endpoint_files(tmp_path: Path, psk_path: Path) -> tuple[Path, Path]:
    cfg = tmp_path / "agent.toml"
    state = tmp_path / "state.json"
    cfg.write_text(
        'node_id = "desk-usb"\n'
        'role = "consumer"\n'
        'kind = "usb"\n'
        'name = "Desk USB"\n'
        f'psk_file = "{psk_path}"\n'
        f'state_file = "{state}"\n'
        'interface = "10.0.7.31"\n\n'
        "[driver]\n"
        'type = "sim"\n',
        encoding="utf-8",
    )
    cfg.chmod(0o640)
    statefile.save(
        state,
        PersistedState(seq=42, pairing=Pairing("rack-usb", (2, "op-1234"))),
    )
    state.chmod(0o600)
    return cfg, state


def _make_wheel(directory: Path) -> Path:
    import zipfile

    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "yoke-0.1.0-py3-none-any.whl"
    metadata = "Metadata-Version: 2.1\nName: yoke\nVersion: 0.1.0\n"
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: test\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("yoke/__init__.py", "__version__ = '0.1.0'\n")
        zf.writestr("yoke/cli.py", "def main(): return 0\n")
        zf.writestr("yoke-0.1.0.dist-info/METADATA", metadata)
        zf.writestr("yoke-0.1.0.dist-info/WHEEL", wheel_meta)
        zf.writestr("yoke-0.1.0.dist-info/RECORD", "")
    return wheel


# -- Unit validation tests ---------------------------------------------------


def test_config_and_target_validation() -> None:
    with pytest.raises(admin.AdminError, match="--expose"):
        admin.AdminConfig(listen="0.0.0.0", expose=False)
    with pytest.raises(admin.AdminError, match="IPv4"):
        admin.AdminConfig(listen="not-an-ip")
    with pytest.raises(admin.AdminError, match="port"):
        admin.AdminConfig(port=70000)
    with pytest.raises(admin.AdminError, match="mode"):
        admin.AdminConfig(mode="bogus")

    assert admin.parse_admin_target("10.0.7.31") == ("10.0.7.31", 9755)
    assert admin.parse_admin_target("10.0.7.31:9800") == ("10.0.7.31", 9800)
    assert admin.parse_admin_target("http://yoke-computer.local:9755") == (
        "yoke-computer.local",
        9755,
    )
    for bad in (
        "https://10.0.7.31",
        "root@10.0.7.31",
        "http://user:pass@10.0.7.31",
        "http://10.0.7.31/v1/status",
        "",
    ):
        with pytest.raises(admin.AdminError):
            admin.parse_admin_target(bad)


def test_parse_rauc_status_handles_stderr_messages() -> None:
    parsed = admin.parse_rauc_status(_rauc_json("B", a_status="bad", b_status="good"))
    assert parsed["booted"] == "B"
    assert parsed["slots"]["A"]["boot_status"] == "bad"
    assert parsed["slots"]["B"]["state"] == "booted"


# -- Server security and endpoint tests --------------------------------------


def test_status_is_readonly_and_never_exposes_psk(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\ncompatible=yoke-radxa-zero-3e\n")
    fw_ver = tmp_path / "fw-version"
    fw_ver.write_text("2026.11.28-test1\n")
    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    (role_dir / "role-computer").touch()

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "systemctl" in cmd[0] and "yoke-rauc-good.service" in cmd:
            return RunResult(0, "")
        raise AssertionError(f"unexpected cmd: {cmd}")

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        firmware_version_file=fw_ver,
        role_dir=role_dir,
        staging_dir=tmp_path / "staging",
        boot_id="boot-1",
    )
    with admin.AdminServer(
        srv_cfg, runner=FakeRunner(handle_cmd), hostname_fn=lambda: "yoke-computer"
    ) as server:
        status = admin.http_status(server.url)
        assert status["mode"] == "rauc"
        assert status["authentication"] == "site-psk"
        assert status["hostname"] == "yoke-computer"
        assert status["yoke_version"] == admin.__version__
        assert status["firmware_version"] == "2026.11.28-test1"
        assert status["role"] == "computer"
        assert status["health_confirmed"] is True
        assert status["rauc"]["booted"] == "A"
        assert status["endpoint"]["node_id"] == "desk-usb"
        assert VALID_PSK.decode() not in json.dumps(status)

        rendered_text = admin.format_admin_status_text(status)
        assert f"yoke:       {admin.__version__}" in rendered_text
        assert "firmware:   2026.11.28-test1" in rendered_text

        # Read-only browser web status UI at GET / and HEAD /
        host, port = server.address
        conn = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            conn.request("GET", "/")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.getheader("Content-Type") == admin.HTML_CONTENT_TYPE
            assert resp.getheader("Content-Security-Policy") == admin.HTML_CSP
            assert f"Yoke v{admin.__version__}" in body
            assert "2026.11.28-test1" in body
            assert "yoke-computer" in body
            assert "desk-usb" in body
            assert "/v1/status" in body
            assert VALID_PSK.decode() not in body

            conn.request("HEAD", "/")
            head_resp = conn.getresponse()
            assert head_resp.status == 200
            assert head_resp.read() == b""
            assert int(head_resp.getheader("Content-Length") or "0") == len(
                body.encode("utf-8")
            )
        finally:
            conn.close()


def test_admin_html_escapes_untrusted_fields() -> None:
    rendered = admin.render_admin_status_html(
        {
            "hostname": '<script>alert("x")</script>',
            "yoke_version": "0.1.0",
            "firmware_version": "2026.11.29&<b>",
            "mode": "rauc",
            "role": "device",
            "authentication": "site-psk",
            "health_confirmed": True,
            "busy": False,
            "endpoint": {
                "node_id": "usb-1",
                "name": '<img src=x onerror="1">',
                "role": "producer",
                "kind": "usb",
                "interface": "0.0.0.0",
            },
            "rauc": None,
            "updater": None,
        }
    ).decode("utf-8")
    assert "<script>" not in rendered
    assert "<img " not in rendered
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in rendered
    assert "2026.11.29&amp;&lt;b&gt;" in rendered
    assert "Yoke v0.1.0" in rendered


def test_auth_failures_clock_skew_replay_and_fail_closed(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    now = [1_795_900_000.0]

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            return RunResult(0, "installed")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
        reboot_delay=0.05,
        boot_id="boot-auth-1",
    )
    payload = b"signed-rauc-bundle-bytes"
    digest = hashlib.sha256(payload).hexdigest()

    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        reboot_fn=lambda: None,
        clock=lambda: now[0],
    ) as server:
        host, port = server.address

        # Missing auth headers -> 401
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers={"Content-Type": admin.OCTET_CONTENT_TYPE},
            body=payload,
        )
        assert code == 401
        assert "X-Yoke-SHA256" in body["error"]

        # Wrong boot_id (cross-host / cross-reboot replay) -> 401
        wrong_boot_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware?reboot=0",
                digest,
                VALID_PSK,
                boot_id="other-host-boot",
                timestamp=int(now[0]),
                nonce="00" * 16,
            ),
        }
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=wrong_boot_headers,
            body=payload,
        )
        assert code == 401
        assert body["boot_id"] == "boot-auth-1"

        # Bad signature -> 401
        bad_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware?reboot=0",
                digest,
                b"b" * 64,
                boot_id="boot-auth-1",
                timestamp=int(now[0]),
                nonce="11" * 16,
            ),
        }
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=bad_headers,
            body=payload,
        )
        assert code == 401
        assert "signature" in body["error"]

        # Clock skew -> 401 with server_time
        skew_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware?reboot=0",
                digest,
                VALID_PSK,
                boot_id="boot-auth-1",
                timestamp=int(now[0]) - 1000,
                nonce="22" * 16,
            ),
        }
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=skew_headers,
            body=payload,
        )
        assert code == 401
        assert body["server_time"] == int(now[0])

        # Tampered query param fails HMAC (signed without ?reboot=0, sent with it)
        tamper_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware",
                digest,
                VALID_PSK,
                boot_id="boot-auth-1",
                timestamp=int(now[0]),
                nonce="33" * 16,
            ),
        }
        code, _ = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=tamper_headers,
            body=payload,
        )
        assert code == 401

        # Valid request succeeds, then replaying same nonce -> 401
        good_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware?reboot=0",
                digest,
                VALID_PSK,
                boot_id="boot-auth-1",
                timestamp=int(now[0]),
                nonce="44" * 16,
            ),
        }
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=good_headers,
            body=payload,
        )
        assert code == 200
        assert body["status"] == "installed"

        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=good_headers,
            body=payload,
        )
        assert code == 401
        assert "replayed" in body["error"]

        # Body tampered after signing -> 400 SHA-256 mismatch, staging cleaned
        tampered_body_headers = {
            "Content-Type": admin.OCTET_CONTENT_TYPE,
            **admin.build_auth_headers(
                "PUT",
                "/v1/firmware?reboot=0",
                digest,
                VALID_PSK,
                boot_id="boot-auth-1",
                timestamp=int(now[0]),
                nonce="55" * 16,
            ),
        }
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers=tampered_body_headers,
            body=b"different-bytes-same-len",
        )
        assert code == 400
        assert "SHA-256 mismatch" in body["error"]
        assert list((tmp_path / "staging").iterdir()) == []

    # Missing PSK without open_mode -> fail closed (503)
    absent_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=tmp_path / "missing-psk",
        config_path=cfg_path,
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging2",
    )
    with admin.AdminServer(absent_cfg, runner=FakeRunner(handle_cmd)) as server:
        status = admin.http_status(server.url)
        assert status["authentication"] == "unconfigured"
        host, port = server.address
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers={"Content-Type": admin.OCTET_CONTENT_TYPE},
            body=payload,
        )
        assert code == 503


def test_firmware_flash_reboot_verification_and_clock_skew_recovery(
    tmp_path: Path,
) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    fw_ver = tmp_path / "fw-version"
    fw_ver.write_text("2026.11.25-old\n")
    bundle = tmp_path / "yoke-zero3e.raucb"
    bundle_bytes = b"RAUC-SQUASHFS-TEST-PAYLOAD" * 1024
    bundle.write_bytes(bundle_bytes)

    state = {"booted": "A", "confirmed": True, "reboots": 0, "installed_bytes": b""}
    server_clock = 1_773_400_000.0  # simulated RTC-less box months behind client
    client_clock = 1_795_913_600.0

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json(state["booted"]))
        if "rauc" in cmd[0] and cmd[1] == "install":
            state["installed_bytes"] = Path(cmd[2]).read_bytes()
            return RunResult(0, "installing bundle ok")
        if "systemctl" in cmd[0] and "yoke-rauc-good.service" in cmd:
            return RunResult(0 if state["confirmed"] else 3, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        firmware_version_file=fw_ver,
        staging_dir=tmp_path / "staging",
        reboot_delay=0.05,
        boot_id="boot-A",
    )

    server_ref: list[admin.AdminServer] = []

    def simulate_reboot() -> None:
        state["reboots"] += 1
        state["booted"] = "B"
        fw_ver.write_text("2026.11.28-new\n")
        # Swap boot_id and clear pending flag as a fresh boot would
        srv = server_ref[0]
        object.__setattr__(srv._backend.cfg, "boot_id", "boot-B")
        with srv._backend._state_lock:
            srv._backend._reboot_pending = False

    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        reboot_fn=simulate_reboot,
        clock=lambda: server_clock,
    ) as server:
        server_ref.append(server)
        rc, res = admin.http_flash(
            server.url,
            bundle,
            psk=VALID_PSK,
            wait_timeout=10.0,
            poll_interval=0.05,
            clock=lambda: client_clock,
            pause=time.sleep,
        )
        assert rc == 0
        assert res["status"] == "healthy"
        assert res["slot_before"] == "A"
        assert res["slot_after"] == "B"
        assert res["version_before"] == "2026.11.25-old"
        assert res["version_after"] == "2026.11.28-new"
        assert state["installed_bytes"] == bundle_bytes
        assert state["reboots"] == 1
        assert list((tmp_path / "staging").iterdir()) == []


def test_firmware_flash_detects_rauc_rollback(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    bundle = tmp_path / "bad.raucb"
    bundle.write_bytes(b"bad-slot-payload")

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            return RunResult(0, "ok")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
        reboot_delay=0.02,
        boot_id="boot-1",
    )
    server_ref: list[admin.AdminServer] = []

    def simulate_rollback_reboot() -> None:
        srv = server_ref[0]
        object.__setattr__(srv._backend.cfg, "boot_id", "boot-2")
        with srv._backend._state_lock:
            srv._backend._reboot_pending = False

    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        reboot_fn=simulate_rollback_reboot,
    ) as server:
        server_ref.append(server)
        rc, res = admin.http_flash(
            server.url,
            bundle,
            psk=VALID_PSK,
            wait_timeout=5.0,
            poll_interval=0.05,
            pause=time.sleep,
        )
        assert rc == 3
        assert res["rolled_back"] is True
        assert res["slot_after"] == "A"


def test_http_rename_config_and_hostname_and_rollback(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, state_path = _make_endpoint_files(tmp_path, psk_path)
    hostname_file = tmp_path / "data-etc" / "hostname"
    hostname_file.parent.mkdir()
    cur_host = ["yoke-old"]
    svc = FakeService(active=True)

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if cmd[0] == "hostname":
            cur_host[0] = cmd[1]
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        root=tmp_path / "no-updater",
        hostname_file=hostname_file,
        staging_dir=tmp_path / "staging",
        mode="auto",
    )
    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        service_factory=lambda: svc,
        hostname_fn=lambda: cur_host[0],
    ) as server:
        rc, res = admin.http_rename(
            server.url,
            RenameSpec(
                node_id="isidore-usb",
                name="Isidore USB",
                interface="0.0.0.0",
                clear_pairing=True,
            ),
            hostname="yoke-computer",
            psk=VALID_PSK,
        )
        assert rc == 0
        assert res["after"]["node_id"] == "isidore-usb"
        assert res["after"]["interface"] == "0.0.0.0"
        assert res["after"]["hostname"] == "yoke-computer"
        assert hostname_file.read_text() == "yoke-computer\n"
        assert cur_host[0] == "yoke-computer"
        persisted = statefile.load(state_path, allow_missing=False)
        assert persisted.seq == 42
        assert persisted.pairing == Pairing(None, VERSION_ZERO)

        # Hostname-only dry-run does not mutate
        rc, res = admin.http_rename(
            server.url, None, hostname="yoke-next", psk=VALID_PSK, dry_run=True
        )
        assert rc == 0
        assert res["changed"] == ["hostname"]
        assert cur_host[0] == "yoke-computer"

        # Health failure on candidate triggers rename_local rollback (exit 3)
        svc.healthy_errors = ["unit failed", None]
        rc, res = admin.http_rename(
            server.url, RenameSpec(name="Broken Name"), psk=VALID_PSK
        )
        assert rc == 3
        assert res["rolled_back"] is True

        # Double health failure returns recovery-required (exit 4)
        svc.healthy_errors = ["unit failed", "still broken"]
        rc, res = admin.http_rename(
            server.url, RenameSpec(name="Double Broken"), psk=VALID_PSK
        )
        assert rc == 4
        assert res["recovery_required"] is True


def test_http_release_upload_on_mutable_updater_host(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    install_root = tmp_path / "opt-yoke"
    install_root.mkdir()
    (install_root / "updater.py").write_text("# stub\n")

    wheel = _make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r1.tar"
    built = build_bundle(wheel, "2026.11.28-r1", artifact)
    digest = str(built["sha256"])

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "status" in cmd:
            return RunResult(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "current": "initial",
                        "releases": ["initial"],
                        "state": {"phase": "idle", "detail": ""},
                    }
                ),
            )
        if "stage" in cmd:
            return RunResult(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "action": "stage",
                        "release": "2026.11.28-r1",
                        "state": {"phase": "staged", "detail": ""},
                    }
                ),
            )
        if "activate" in cmd:
            return RunResult(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "current": "2026.11.28-r1",
                        "state": {"phase": "healthy", "detail": ""},
                    }
                ),
            )
        raise AssertionError(cmd)

    runner = FakeRunner(handle_cmd)
    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        root=install_root,
        staging_dir=tmp_path / "staging",
        mode="auto",
    )
    with admin.AdminServer(srv_cfg, runner=runner) as server:
        status = admin.http_status(server.url)
        assert status["mode"] == "updater"
        assert status["updater"]["current"] == "initial"

        rc, res = admin.http_upgrade_release(
            server.url, artifact, digest, psk=VALID_PSK, dry_run=True
        )
        assert rc == 0
        assert res["dry_run"] is True

        rc, res = admin.http_upgrade_release(
            server.url, artifact, digest, psk=VALID_PSK
        )
        assert rc == 0
        assert res["step"] == "activate"
        assert res["remote"]["state"]["phase"] == "healthy"
        assert list((tmp_path / "staging").iterdir()) == []


def test_open_mode_allows_unauthenticated_lab_writes_and_reboot_conflict(
    tmp_path: Path,
) -> None:
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    reboots = [0]

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=None,
        open_mode=True,
        config_path=tmp_path / "absent.toml",
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
        reboot_delay=5.0,
    )
    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        reboot_fn=lambda: reboots.__setitem__(0, reboots[0] + 1),
    ) as server:
        status = admin.http_status(server.url)
        assert status["authentication"] == "open-unauthenticated"
        rc, res = admin.http_reboot(server.url, psk=b"")
        assert rc == 0
        assert res["status"] == "pending-reboot"
        # Second mutating request while reboot pending -> 409
        with pytest.raises(admin.AdminError, match="409"):
            admin.http_reboot(server.url, psk=b"")


def test_concurrent_write_returns_409(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    entered = threading.Event()
    release = threading.Event()

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            entered.set()
            release.wait(timeout=5.0)
            return RunResult(0, "ok")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=tmp_path / "absent.toml",
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
    )
    bundle = tmp_path / "test.raucb"
    bundle.write_bytes(b"payload-data")

    with admin.AdminServer(srv_cfg, runner=FakeRunner(handle_cmd)) as server:
        first_rc: list[int] = []

        def run_first() -> None:
            rc, _ = admin.http_flash(server.url, bundle, psk=VALID_PSK, reboot=False)
            first_rc.append(rc)

        thread = threading.Thread(target=run_first)
        thread.start()
        assert entered.wait(timeout=5.0)

        # GET /v1/status still responds promptly and reports busy=True
        status = admin.http_status(server.url)
        assert status["busy"] is True
        assert status["operation"] == "firmware"

        # Second concurrent write gets 409 Conflict
        with pytest.raises(admin.AdminError, match="409"):
            admin.http_flash(server.url, bundle, psk=VALID_PSK, reboot=False)

        release.set()
        thread.join(timeout=5.0)
        assert first_rc == [0]


def test_http_rejects_bad_methods_and_chunked_encoding(tmp_path: Path) -> None:
    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        open_mode=True,
        psk_file=None,
        config_path=tmp_path / "absent.toml",
        staging_dir=tmp_path / "staging",
    )
    with admin.AdminServer(srv_cfg) as server:
        host, port = server.address
        code, _ = admin._request_json(host, port, "DELETE", "/v1/status")
        assert code == 405

        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "PUT",
                "/v1/config",
                body=b"2\r\n{}\r\n0\r\n\r\n",
                headers={
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",
                },
            )
            resp = conn.getresponse()
            assert resp.status == 400
        finally:
            conn.close()


# -- CLI dispatch tests ------------------------------------------------------


def test_cli_flash_admin_and_http_rename(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    bundle = tmp_path / "fw.raucb"
    bundle.write_bytes(b"rauc-content")
    svc = FakeService(active=True)

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            return RunResult(0, "ok")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
    )
    with admin.AdminServer(
        srv_cfg, runner=FakeRunner(handle_cmd), service_factory=lambda: svc
    ) as server:
        host, port = server.address
        target = f"{host}:{port}"

        # yoke admin status
        rc = cli.main(["admin", "status", target, "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["mode"] == "rauc"

        # yoke flash with subcommand --psk-file and --no-reboot
        rc = cli.main(
            [
                "flash",
                target,
                "--bundle",
                str(bundle),
                "--psk-file",
                str(psk_path),
                "--no-reboot",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "installed"

        # yoke upgrade --bundle works with global --psk-file too
        rc = cli.main(
            [
                "--psk-file",
                str(psk_path),
                "upgrade",
                target,
                "--bundle",
                str(bundle),
                "--no-reboot",
            ]
        )
        assert rc == 0
        assert "installed" in capsys.readouterr().out

        # yoke rename --http works without SSH
        rc = cli.main(
            [
                "rename",
                "--http",
                target,
                "--psk-file",
                str(psk_path),
                "--name",
                "Renamed Over HTTP",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["after"]["name"] == "Renamed Over HTTP"


def test_cold_review_hardening_regressions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Future-timestamp oracle is refused (_pick_timestamp steps backward only)
    assert (
        admin._pick_timestamp({"server_time": 2_000_000_000}, lambda: 1_795_000_000.0)
        == 1_795_000_000
    )
    assert (
        admin._pick_timestamp({"server_time": 1_773_000_000}, lambda: 1_795_000_000.0)
        == 1_773_000_000
    )

    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    install_calls = [0]
    reboot_fail = [True]

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            install_calls[0] += 1
            return RunResult(0, "ok")
        if "systemctl" in cmd[0] and "reboot" in cmd:
            return RunResult(1 if reboot_fail[0] else 0, "reboot refused")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
        reboot_delay=0.02,
        boot_id="boot-hardening-1",
    )
    large_bundle = tmp_path / "large.raucb"
    large_bundle.write_bytes(b"X" * (8 * 1024 * 1024))

    with admin.AdminServer(srv_cfg, runner=FakeRunner(handle_cmd)) as server:
        host, port = server.address
        target = f"{host}:{port}"

        # 2. Large (8 MiB) streaming rejection preserves HTTP 401 JSON diagnostic
        with pytest.raises(admin.AdminError, match=r"HTTP 401.*signature"):
            admin.http_flash(target, large_bundle, psk=b"z" * 64, reboot=False)
        assert install_calls[0] == 0

        # 3. yoke upgrade --bundle --dry-run does NOT flash or reboot
        rc = cli.main(
            [
                "upgrade",
                target,
                "--bundle",
                str(large_bundle),
                "--psk-file",
                str(psk_path),
                "--dry-run",
                "--json",
            ]
        )
        assert rc == 0
        dry_out = json.loads(capsys.readouterr().out)
        assert dry_out["status"] == "dry-run"
        assert install_calls[0] == 0

        # 4. Non-ASCII Content-Length and non-ASCII/fragment path return clean 400
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.putrequest("PUT", "/v1/config")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", "\xb2")
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 400
            resp.read()
        finally:
            conn.close()

        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware#frag",
            headers={"Content-Type": admin.OCTET_CONTENT_TYPE},
            body=b"abc",
        )
        assert code == 400
        assert "fragment" in body["error"]

        # 5. Failed systemctl reboot clears _reboot_pending (no permanent 409 wedge)
        rc, _ = admin.http_reboot(target, psk=VALID_PSK)
        assert rc == 0
        time.sleep(0.15)
        assert admin.http_status(target)["busy"] is False
        reboot_fail[0] = False
        rc, _ = admin.http_reboot(target, psk=VALID_PSK)
        assert rc == 0


def test_http_flash_requires_health_confirmed_true(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text("[system]\n")
    bundle = tmp_path / "fw.raucb"
    bundle.write_bytes(b"payload")
    state = {"booted": "A"}

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json(state["booted"]))
        if "rauc" in cmd[0] and cmd[1] == "install":
            return RunResult(0, "ok")
        if "systemctl" in cmd[0] and "yoke-rauc-good.service" in cmd:
            # Simulate transient systemctl failure -> health_confirmed is None
            raise admin.UpdateError("systemctl timed out")
        raise AssertionError(cmd)

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=tmp_path / "absent.toml",
        rauc_config=rauc_conf,
        staging_dir=tmp_path / "staging",
        reboot_delay=0.02,
        boot_id="boot-1",
    )
    server_ref: list[admin.AdminServer] = []

    def sim_reboot() -> None:
        state["booted"] = "B"
        srv = server_ref[0]
        object.__setattr__(srv._backend.cfg, "boot_id", "boot-2")
        with srv._backend._state_lock:
            srv._backend._reboot_pending = False

    with admin.AdminServer(
        srv_cfg, runner=FakeRunner(handle_cmd), reboot_fn=sim_reboot
    ) as server:
        server_ref.append(server)
        rc, res = admin.http_flash(
            server.url,
            bundle,
            psk=VALID_PSK,
            wait_timeout=0.35,
            poll_interval=0.05,
            pause=time.sleep,
        )
        # Must NOT fail open as healthy when health_confirmed is None
        assert rc == 1
        assert res["status"] == "timeout"


# -- ZERO 3E firmware & systemd unit regression checks -----------------------


def test_zero3e_firmware_units_and_mark_good_invariants() -> None:
    admin_unit = (ROOT / "examples/yoke-admin.service").read_text(encoding="utf-8")
    assert "Type=notify" in admin_unit
    assert "RuntimeDirectory=yoke-admin" in admin_unit
    assert "RuntimeDirectoryMode=0700" in admin_unit
    assert "yoke.cli admin serve" in admin_unit
    assert "--staging-dir /run/yoke-admin" in admin_unit
    assert "--expose" in admin_unit

    rauc_conf = (
        ROOT / "firmware/zero3e/board/yoke-zero3e/rootfs_overlay/etc/rauc/system.conf"
    ).read_text(encoding="utf-8")
    assert "use-bundle-signing-time=true" in rauc_conf

    mark_good = (
        ROOT
        / "firmware/zero3e/board/yoke-zero3e/rootfs_overlay"
        / "usr/local/sbin/yoke-zero3e-mark-good"
    ).read_text(encoding="utf-8")
    assert "wait_active sshd.service" in mark_good
    assert "wait_active yoke-admin.service" in mark_good
    # Regression guard: yoke-usbip-admission.service is Type=oneshot without
    # RemainAfterExit=yes, so waiting for it to stay active always times out.
    assert "wait_active yoke-usbip-admission.service" not in mark_good
    assert "wait_active yoke-usbip-admission.path" in mark_good
    assert "/run/yoke-admission/status.json" in mark_good
    assert "rauc status mark-bad" in mark_good
    assert "rollback_if_fallback_bootable" in mark_good

    post_build = (ROOT / "firmware/zero3e/board/yoke-zero3e/post-build.sh").read_text(
        encoding="utf-8"
    )
    assert "yoke-admin.service" in post_build
    assert "/usr/bin/yoke-zero3e-provision" in post_build
    assert "/usr/bin/yoke" in post_build

    ota_push = (ROOT / "firmware/zero3e/ota-push.sh").read_text(encoding="utf-8")
    assert os.access(ROOT / "firmware/zero3e/ota-push.sh", os.X_OK)
    assert 'TRANSPORT="http"' in ota_push
    assert "--ssh" in ota_push


# -- ADR 0036: Decoupled auth, signed no-PSK OTA, anti-rollback & SPAKE2+ ----


def test_signed_firmware_upgrade_without_psk_anti_rollback_and_cooldown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ca_cert = tmp_path / "ca.cert.pem"
    ca_cert.write_text("-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n")
    local_ca = tmp_path / "local-ca.cert.pem"
    local_ca.write_text(
        "-----BEGIN CERTIFICATE-----\nLOCAL\n-----END CERTIFICATE-----\n"
    )
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text(f"[system]\n[keyring]\npath={ca_cert}\n")
    fw_ver = tmp_path / "fw-version"
    fw_ver.write_text("2026.11.28-r1\n")
    min_ver = tmp_path / "min-version"
    bundle = tmp_path / "fw-new.raucb"
    bundle.write_bytes(b"signed-rauc-v2")

    info_version = ["2026.11.29-r1"]
    now = [1_800_000_000.0]
    seen_keyrings: list[str] = []

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "info":
            for arg in cmd:
                if arg.startswith("--keyring="):
                    seen_keyrings.append(Path(arg.split("=", 1)[1]).read_text())
            return RunResult(
                0,
                json.dumps(
                    {
                        "compatible": "yoke-radxa-zero-3e",
                        "version": info_version[0],
                    }
                ),
            )
        if "rauc" in cmd[0] and cmd[1] == "install":
            return RunResult(0, "ok")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    # Notice: NO PSK file exists yet (brand-new unprovisioned appliance!)
    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=tmp_path / "absent-psk",
        config_path=tmp_path / "absent.toml",
        rauc_config=rauc_conf,
        local_ca_file=local_ca,
        firmware_version_file=fw_ver,
        min_version_file=min_ver,
        staging_dir=tmp_path / "staging",
        firmware_cooldown_seconds=10.0,
        scrypt_n=1024,
    )
    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        clock=lambda: now[0],
        hostname_fn=lambda: "yoke-a3f1",
    ) as server:
        status = admin.http_status(server.url)
        assert status["signed_firmware_open"] is True
        assert status["setup_mode"] is True

        # 1. Host header DNS-rebinding attack rejected with 403
        host, port = server.address
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers={
                "Host": "evil.example:9755",
                "Content-Type": admin.OCTET_CONTENT_TYPE,
                "X-Yoke-CSRF": "1",
            },
            body=b"signed-rauc-v2",
        )
        assert code == 403
        assert "DNS-rebinding" in body["error"]

        # 2. Missing X-Yoke-CSRF rejected with 403 on keyless signed firmware path
        code, body = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/firmware?reboot=0",
            headers={"Content-Type": admin.OCTET_CONTENT_TYPE},
            body=b"signed-rauc-v2",
        )
        assert code == 403
        assert "X-Yoke-CSRF" in body["error"]

        # 3. Valid newer signed bundle flashes WITHOUT PSK and uses combined CA keyring!
        rc, res = admin.http_flash(server.url, bundle, psk=b"", reboot=False)
        assert rc == 0
        assert res["status"] == "installed"
        assert res["response"]["auth_kind"] == "signed-firmware"
        assert (
            seen_keyrings and "LOCAL" in seen_keyrings[0] and "FAKE" in seen_keyrings[0]
        )
        assert min_ver.read_text().strip() == "2026.11.29-r1"

        # 4. Immediate second unauthenticated attempt is rate-limited (429)
        with pytest.raises(admin.AdminError, match="HTTP 429"):
            admin.http_flash(server.url, bundle, psk=b"", reboot=False)

        # 5. After cooldown, re-flashing equal/older version hits anti-rollback (409)
        now[0] += 15.0
        info_version[0] = "2026.11.28-r1"
        with pytest.raises(admin.AdminError, match="HTTP 409"):
            admin.http_flash(server.url, bundle, psk=b"", reboot=False)

        # 6. CLI `yoke flash` succeeds WITHOUT --psk-file when bundle is newer!
        now[0] += 15.0
        info_version[0] = "2026.11.30-r1"
        rc = cli.main(
            [
                "flash",
                f"{host}:{port}",
                "--bundle",
                str(bundle),
                "--no-reboot",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "installed"


def test_household_passphrase_session_presence_pull_and_webui_js(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    psk_path = _make_psk(tmp_path)
    cfg_path, _ = _make_endpoint_files(tmp_path, psk_path)
    ca_cert = tmp_path / "ca.cert.pem"
    ca_cert.write_text("-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----\n")
    rauc_conf = tmp_path / "system.conf"
    rauc_conf.write_text(f"[system]\n[keyring]\npath={ca_cert}\n")
    fw_ver = tmp_path / "fw-version"
    fw_ver.write_text("2026.11.28-r1\n")
    auth_file = tmp_path / "admin-auth.json"
    presence_file = tmp_path / "presence-until"
    svc = FakeService(active=True)

    pulled_urls: list[str] = []

    def handle_cmd(cmd: list[str], _timeout: float) -> RunResult:
        if "rauc" in cmd[0] and cmd[1] == "status":
            return RunResult(0, _rauc_json("A"))
        if "rauc" in cmd[0] and cmd[1] == "install":
            pulled_urls.append(cmd[-1])
            return RunResult(0, "streamed ok")
        if "systemctl" in cmd[0]:
            return RunResult(0, "")
        raise AssertionError(cmd)

    # Set password via CLI
    assert (
        cli.main(
            [
                "admin",
                "set-password",
                "--auth-file",
                str(auth_file),
                "--passphrase",
                "correct-horse-battery",
            ]
        )
        == 0
    )
    capsys.readouterr()

    now = [1_800_000_000.0]
    manifest = json.dumps(
        {
            "version": "2026.11.30-r1",
            "bundle_url": "https://releases.example.test/yoke-zero3e-2026.11.30-r1.raucb",
        }
    ).encode("utf-8")

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        rauc_config=rauc_conf,
        firmware_version_file=fw_ver,
        min_version_file=tmp_path / "min-version",
        auth_file=auth_file,
        presence_file=presence_file,
        release_channel_url="https://releases.example.test/latest.json",
        staging_dir=tmp_path / "staging",
        firmware_cooldown_seconds=0.0,
        scrypt_n=1024,
    )
    with admin.AdminServer(
        srv_cfg,
        runner=FakeRunner(handle_cmd),
        service_factory=lambda: svc,
        clock=lambda: now[0],
        url_fetch_fn=lambda _url, _t: manifest,
    ) as server:
        host, port = server.address

        # 1. Static /assets/admin.js is served with JS content-type
        conn = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            conn.request("GET", "/assets/admin.js")
            resp = conn.getresponse()
            js_body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.getheader("Content-Type") == admin.JS_CONTENT_TYPE
            assert "X-Yoke-CSRF" in js_body
        finally:
            conn.close()

        # 2. Login via passphrase sets HttpOnly SameSite=Strict cookie + returns Bearer
        conn = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            body_bytes = json.dumps({"passphrase": "correct-horse-battery"}).encode()
            conn.request(
                "POST",
                "/v1/auth/login",
                body=body_bytes,
                headers={
                    "Content-Type": admin.JSON_CONTENT_TYPE,
                    "X-Yoke-CSRF": "1",
                },
            )
            resp = conn.getresponse()
            login_data = json.loads(resp.read().decode("utf-8"))
            cookie = resp.getheader("Set-Cookie") or ""
            assert resp.status == 200
            assert login_data["authenticated"] is True
            assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
            token = login_data["token"]
        finally:
            conn.close()

        # Cookie auth without X-Yoke-CSRF is rejected (403)
        cookie_pair = cookie.split(";", 1)[0]
        code, _ = admin._request_json(
            host,
            port,
            "PUT",
            "/v1/config",
            headers={"Content-Type": "application/json", "Cookie": cookie_pair},
            body=json.dumps({"name": "No CSRF"}).encode(),
        )
        assert code == 403

        # Rename using household passphrase (NO workstation PSK!)
        rc, res = admin.http_rename(
            server.url,
            RenameSpec(name="Household Renamed"),
            passphrase="correct-horse-battery",
        )
        assert rc == 0
        assert res["after"]["name"] == "Household Renamed"

        # Logout revokes Bearer token
        code, _ = admin._request_json(
            host,
            port,
            "POST",
            "/v1/auth/logout",
            headers={"Authorization": f"Bearer {token}", "X-Yoke-CSRF": "1"},
            body=b"",
        )
        assert code == 200
        with pytest.raises(admin.AdminError, match="HTTP 401"):
            admin.http_rename(
                server.url, RenameSpec(name="After Logout"), bearer_token=token
            )

        # 3. Physical-presence unlock allows config update without password/PSK
        assert (
            cli.main(
                [
                    "admin",
                    "unlock",
                    "--seconds",
                    "120",
                    "--presence-file",
                    str(presence_file),
                ]
            )
            == 0
        )
        capsys.readouterr()
        now[0] = time.time()
        rc, res = admin.http_rename(server.url, RenameSpec(name="Presence Renamed"))
        assert rc == 0
        assert res["after"]["name"] == "Presence Renamed"

        # 4. SSRF-safe signed firmware pull refuses attacker URL overrides (400)
        code, body = admin._request_json(
            host,
            port,
            "POST",
            "/v1/firmware/pull?reboot=0",
            headers={"Content-Type": "application/json", "X-Yoke-CSRF": "1"},
            body=json.dumps({"url": "http://169.254.169.254/evil.raucb"}).encode(),
        )
        assert code == 400
        assert "no URL overrides" in body["error"]

        # Valid pull streams from configured channel URL
        rc, pull_res = admin.http_pull_firmware(server.url, reboot=False)
        assert rc == 0
        assert pull_res["status"] == "installed"
        assert pulled_urls == [
            "https://releases.example.test/yoke-zero3e-2026.11.30-r1.raucb"
        ]
        # Second pull is now up-to-date due to advanced anti-rollback floor
        rc, pull_again = admin.http_pull_firmware(server.url, reboot=False)
        assert rc == 0
        assert pull_again["status"] == "up-to-date"


def test_spake2_first_box_init_and_box_to_box_enrollment(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Box A: brand-new unprovisioned appliance
    box_a_dir = tmp_path / "box-a"
    box_a_dir.mkdir()
    (box_a_dir / "roles").mkdir()
    box_a_pin_file = box_a_dir / "setup-pin"
    cfg_a = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=box_a_dir / "psk",
        config_path=box_a_dir / "agent.toml",
        state_file=box_a_dir / "state.json",
        auth_file=box_a_dir / "admin-auth.json",
        setup_pin_file=box_a_pin_file,
        role_dir=box_a_dir / "roles",
        staging_dir=box_a_dir / "staging",
        scrypt_n=1024,
    )

    # Box B: second brand-new unprovisioned appliance (device role with fake sysfs USB)
    box_b_dir = tmp_path / "box-b"
    box_b_dir.mkdir()
    (box_b_dir / "roles").mkdir()
    usb_sysfs = box_b_dir / "usb-sysfs"
    (usb_sysfs / "1-1.2").mkdir(parents=True)
    (usb_sysfs / "1-1.2" / "idVendor").write_text("046d\n")
    (usb_sysfs / "1-1.2" / "idProduct").write_text("c52b\n")
    (usb_sysfs / "1-1.2" / "bDeviceClass").write_text("00\n")
    box_b_pin_file = box_b_dir / "setup-pin"
    cfg_b = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=box_b_dir / "psk",
        config_path=box_b_dir / "agent.toml",
        state_file=box_b_dir / "state.json",
        auth_file=box_b_dir / "admin-auth.json",
        setup_pin_file=box_b_pin_file,
        role_dir=box_b_dir / "roles",
        usb_sysfs_root=usb_sysfs,
        staging_dir=box_b_dir / "staging",
        scrypt_n=1024,
    )

    with admin.AdminServer(cfg_a) as srv_a, admin.AdminServer(cfg_b) as srv_b:
        # Step 1: Status shows setup_mode=True and generates 8-digit setup PIN
        st_a = admin.http_status(srv_a.url)
        assert st_a["setup_mode"] is True
        pin_a = box_a_pin_file.read_text(encoding="utf-8").strip()
        assert len(pin_a) == 9 and pin_a[4] == "-"

        # Wrong PIN fails 5 times -> auto-rotates setup PIN!
        for _ in range(5):
            with pytest.raises(admin.AdminError, match="HTTP 401"):
                admin.http_setup_init_spake2(
                    srv_a.url,
                    pin="0000-0000" if pin_a != "0000-0000" else "9999-9999",
                    role="computer",
                    node_id="desk-usb",
                    passphrase="shared-household-pass",
                )
        rotated_pin_a = box_a_pin_file.read_text(encoding="utf-8").strip()
        assert rotated_pin_a != pin_a

        # Step 2: Init Box A via CLI `yoke enroll` (generates PSK strictly on-device)
        rc = cli.main(
            [
                "enroll",
                srv_a.url,
                "--pin",
                rotated_pin_a,
                "--role",
                "computer",
                "--node-id",
                "desk-usb",
                "--name",
                "Desk Computer",
                "--passphrase",
                "shared-household-pass",
                "--json",
            ]
        )
        assert rc == 0
        init_out = json.loads(capsys.readouterr().out)
        assert init_out["status"] == "provisioned"
        assert "psk" not in json.dumps(init_out)
        assert not box_a_pin_file.exists()
        assert (box_a_dir / "state.json").is_file()
        psk_a = (box_a_dir / "psk").read_text(encoding="utf-8").strip()
        assert len(psk_a) == 64

        # Step 3: Box A enrolls Box B directly box-to-box via household passphrase
        st_b = admin.http_status(srv_b.url)
        assert st_b["setup_mode"] is True
        pin_b = box_b_pin_file.read_text(encoding="utf-8").strip()

        # GET /v1/usb/devices on Box B discovers 1-1.2
        hb, pb = srv_b.address
        code, usb_resp = admin._request_json(hb, pb, "GET", "/v1/usb/devices")
        assert code == 200
        assert [d["busid"] for d in usb_resp["devices"]] == ["1-1.2"]

        rc = cli.main(
            [
                "enroll",
                srv_b.url,
                "--from",
                srv_a.url,
                "--pin",
                pin_b,
                "--role",
                "device",
                "--node-id",
                "lounge-usb",
                "--name",
                "Lounge USB",
                "--passphrase",
                "shared-household-pass",
                "--json",
            ]
        )
        assert rc == 0
        join_out = json.loads(capsys.readouterr().out)
        assert join_out["status"] == "provisioned"
        assert join_out["busids"] == ["1-1.2"]
        assert join_out["host"] == "auto"
        assert "psk" not in json.dumps(join_out)

        # Box B now holds the same site PSK as Box A and accepts the same passphrase
        psk_b = (box_b_dir / "psk").read_text(encoding="utf-8").strip()
        assert psk_b == psk_a
        assert (box_b_dir / "state.json").is_file()
        login_b = admin.http_login(srv_b.url, "shared-household-pass")
        assert login_b["authenticated"] is True


def test_cli_agent_commission_only_creates_and_preserves_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    psk_path = _make_psk(tmp_path)
    state_path = tmp_path / "state.json"
    cfg_path = tmp_path / "agent.toml"
    cfg_path.write_text(
        'node_id = "comm-only"\n'
        'role = "consumer"\n'
        'kind = "usb"\n'
        f'psk_file = "{psk_path}"\n'
        f'state_file = "{state_path}"\n'
        'interface = "0.0.0.0"\n\n'
        "[driver]\n"
        'type = "sim"\n',
        encoding="utf-8",
    )
    assert not state_path.exists()
    assert cli.main(["agent", "--config", str(cfg_path), "--commission-only"]) == 0
    out1 = capsys.readouterr().out
    assert "commissioned" in out1
    first_state = statefile.load(state_path, allow_missing=False)
    assert first_state.seq > 0

    # Running a second time preserves existing state unchanged
    assert cli.main(["agent", "--config", str(cfg_path), "--commission-only"]) == 0
    out2 = capsys.readouterr().out
    assert "unchanged" in out2
    second_state = statefile.load(state_path, allow_missing=False)
    assert second_state == first_state


# -- ADR 0038: USB topology API, hub auto-detect, and Web UI parity ----------


def _write_usb_sysfs_node(
    root: Path,
    busid: str,
    *,
    dev_class: str,
    vendor: str,
    product: str,
    manufacturer: str = "",
    product_name: str = "",
    speed: str = "12",
    driver_dir: Path | None = None,
    ep_in: int = 0,
    ep_out: int = 0,
    ifaces: int = 1,
) -> None:
    dev_dir = root / busid
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / "bDeviceClass").write_text(f"{dev_class}\n", encoding="utf-8")
    (dev_dir / "idVendor").write_text(f"{vendor}\n", encoding="utf-8")
    (dev_dir / "idProduct").write_text(f"{product}\n", encoding="utf-8")
    if manufacturer:
        (dev_dir / "manufacturer").write_text(f"{manufacturer}\n", encoding="utf-8")
    if product_name:
        (dev_dir / "product").write_text(f"{product_name}\n", encoding="utf-8")
    (dev_dir / "speed").write_text(f"{speed}\n", encoding="utf-8")
    (dev_dir / "bNumInterfaces").write_text(f"{ifaces}\n", encoding="utf-8")
    if driver_dir is not None:
        (dev_dir / "driver").symlink_to(driver_dir)
    if ep_in or ep_out:
        iface_dir = dev_dir / f"{busid}:1.0"
        iface_dir.mkdir(exist_ok=True)
        for idx in range(1, ep_in + 1):
            addr = 0x80 | idx
            ep_dir = iface_dir / f"ep_{addr:02x}"
            ep_dir.mkdir(exist_ok=True)
            (ep_dir / "bEndpointAddress").write_text(f"{addr:02x}\n", encoding="utf-8")
            (ep_dir / "bmAttributes").write_text("03\n", encoding="utf-8")
            (ep_dir / "wMaxPacketSize").write_text("0040\n", encoding="utf-8")
        for idx in range(1, ep_out + 1):
            addr = idx
            ep_dir = iface_dir / f"ep_{addr:02x}"
            ep_dir.mkdir(exist_ok=True)
            (ep_dir / "bEndpointAddress").write_text(f"{addr:02x}\n", encoding="utf-8")
            (ep_dir / "bmAttributes").write_text("02\n", encoding="utf-8")
            (ep_dir / "wMaxPacketSize").write_text("0040\n", encoding="utf-8")


def test_usb_topology_device_nested_hub_tlsd_and_webui(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    (role_dir / "role-device").touch()
    usbip_driver = tmp_path / "drivers" / "usbip-host"
    usbip_driver.mkdir(parents=True)

    usb_sysfs = tmp_path / "usb-sysfs"
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1",
        dev_class="09",
        vendor="1a40",
        product="0101",
        manufacturer="Terminus",
        product_name='Root Hub <script>alert("h")</script>',
        speed="480",
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.1",
        dev_class="00",
        vendor="046d",
        product="c52b",
        manufacturer="Logitech",
        product_name="Unifying Receiver",
        speed="12",
        driver_dir=usbip_driver,
        ep_in=4,
        ep_out=1,
        ifaces=3,
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.2",
        dev_class="09",
        vendor="05e3",
        product="0608",
        manufacturer="Genesys",
        product_name="Sub Hub",
        speed="480",
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.2.1",
        dev_class="00",
        vendor="3434",
        product="0101",
        manufacturer="Keychron",
        product_name="Keyboard",
        speed="12",
        driver_dir=usbip_driver,
        ep_in=3,
        ep_out=1,
        ifaces=3,
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.2.2",
        dev_class="00",
        vendor="0d8c",
        product="0014",
        manufacturer="C-Media",
        product_name='<img src=x onerror="1"> Headset',
        speed="12",
        driver_dir=usbip_driver,
        ep_in=2,
        ep_out=1,
        ifaces=3,
    )

    tlsd_status = tmp_path / "tlsd-status.json"
    tlsd_status.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roots": {
                    "1-1": {
                        "mode": "composite",
                        "devices": 2,
                        "devices_max": 8,
                        "omitted": 1,
                        "ep_in": 7,
                        "ep_in_max": 7,
                        "ep_out": 2,
                        "ep_out_max": 7,
                        "ifaces": 6,
                        "ifaces_max": 32,
                        "config_bytes": 2048,
                        "config_bytes_max": 4096,
                        "err_code": "ep_in_full",
                        "error": "omitted 1-1.2.2: exceeds 7 IN endpoints",
                        "children": [
                            {
                                "busid": "1-1.1",
                                "status": "included",
                                "ifaces": 3,
                                "ep_in": 4,
                                "ep_out": 1,
                                "speed": "full",
                            },
                            {
                                "busid": "1-1.2.1",
                                "status": "included",
                                "ifaces": 3,
                                "ep_in": 3,
                                "ep_out": 1,
                                "speed": "full",
                            },
                            {
                                "busid": "1-1.2.2",
                                "status": "omitted",
                                "ifaces": 3,
                                "ep_in": 2,
                                "ep_out": 1,
                                "speed": "full",
                                "err_code": "ep_in_full",
                                "reason": "exceeds 7 IN endpoints (<script>e</script>)",
                            },
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "agent.toml"
    state_path = tmp_path / "state.json"
    cfg_path.write_text(
        'node_id = "lounge-usb"\n'
        'role = "producer"\n'
        'kind = "usb"\n'
        'name = "Lounge USB"\n'
        f'psk_file = "{psk_path}"\n'
        f'state_file = "{state_path}"\n'
        'interface = "0.0.0.0"\n\n'
        "[driver]\n"
        'type = "usbip"\n'
        'host = "auto"\n'
        "port = 3240\n"
        'busids = ["1-1"]\n'
        'bindings = "external"\n'
        'admission = "nftables"\n',
        encoding="utf-8",
    )

    srv_cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=psk_path,
        config_path=cfg_path,
        role_dir=role_dir,
        usb_sysfs_root=usb_sysfs,
        tlsd_status_path=tlsd_status,
        staging_dir=tmp_path / "staging",
    )
    with admin.AdminServer(srv_cfg, hostname_fn=lambda: "yoke-device") as server:
        host, port = server.address

        # 1. GET /v1/usb/topology returns merged nested tree, summary, and errors
        code, topo = admin._request_json(host, port, "GET", "/v1/usb/topology")
        assert code == 200
        assert topo["schema_version"] == 1
        assert topo["role"] == "device"
        assert topo["node_id"] == "lounge-usb"
        assert VALID_PSK.decode() not in json.dumps(topo)

        summary = topo["summary"]
        assert summary["devices"] == 2
        assert summary["devices_max"] == 8
        assert summary["omitted"] == 1
        assert summary["ep_in"] == 7
        assert summary["ep_in_max"] == 7
        assert summary["ep_out"] == 2
        assert summary["ep_out_max"] == 7
        assert summary["ifaces"] == 6
        assert summary["ifaces_max"] == 32
        assert summary["err_code"] == "ep_in_full"

        assert len(topo["roots"]) == 1
        root = topo["roots"][0]
        assert root["busid"] == "1-1"
        assert root["is_hub"] is True
        assert root["mode"] == "composite"
        by_child = {c["busid"]: c for c in root["children"]}
        assert by_child["1-1.1"]["status"] == "included"
        sub_hub = by_child["1-1.2"]
        assert sub_hub["is_hub"] is True
        by_grand = {c["busid"]: c for c in sub_hub["children"]}
        assert by_grand["1-1.2.1"]["status"] == "included"
        assert by_grand["1-1.2.2"]["status"] == "omitted"
        assert by_grand["1-1.2.2"]["err_code"] == "ep_in_full"

        assert any(
            e["busid"] == "1-1.2.2" and e["err_code"] == "ep_in_full"
            for e in topo["errors"]
        )

        # 2. HEAD /v1/usb/topology returns matching Content-Length with empty body
        conn = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            conn.request("GET", "/v1/usb/topology")
            get_resp = conn.getresponse()
            raw_topo = get_resp.read()
            assert get_resp.status == 200

            conn.request("HEAD", "/v1/usb/topology")
            head_resp = conn.getresponse()
            assert head_resp.status == 200
            assert head_resp.read() == b""
            assert int(head_resp.getheader("Content-Length") or "0") == len(raw_topo)
        finally:
            conn.close()

        # 3. GET /v1/usb/devices stays backward-compatible (non-hub leaves only)
        code, devs = admin._request_json(host, port, "GET", "/v1/usb/devices")
        assert code == 200
        assert [d["busid"] for d in devs["devices"]] == ["1-1.1", "1-1.2.1", "1-1.2.2"]

        # 4. GET / renders USB Resources & Device Chain card, escaped labels,
        #    <details> dropdown, strict CSP, and zero inline <script>
        conn = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            conn.request("GET", "/")
            resp = conn.getresponse()
            html_body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.getheader("Content-Security-Policy") == admin.HTML_CSP
            assert '<section class="card" id="usb-topology-card">' in html_body
            assert "USB Resources &amp; Device Chain" in html_body
            assert 'id="btn-refresh-usb"' in html_body
            assert "Devices 2/8" in html_body
            assert '<span class="pill err">IN EP 7/7</span>' in html_body
            assert "OUT EP 2/7" in html_body
            assert "Ifaces 6/32" in html_body
            assert '<span class="pill err">Omitted: 1</span>' in html_body
            assert "Active USB Errors" in html_body
            assert '<details class="usb-tree" open>' in html_body
            assert "[HUB]" in html_body
            assert "[INCLUDED]" in html_body
            assert "[OMITTED]" in html_body
            assert "1-1.2.2" in html_body
            assert "ep_in_full" in html_body
            assert VALID_PSK.decode() not in html_body
            # Strict XSS escaping & zero inline <script>
            assert "<script>" not in html_body
            assert "<img " not in html_body
            assert "&lt;script&gt;alert(&quot;h&quot;)&lt;/script&gt;" in html_body
            assert "&lt;img src=x onerror=&quot;1&quot;&gt;" in html_body
            assert "&lt;script&gt;e&lt;/script&gt;" in html_body
            scripts = re.findall(r"<script\b[^>]*>", html_body, flags=re.IGNORECASE)
            assert scripts == ['<script src="/assets/admin.js" defer>']

            # Static JS wires btn-refresh-usb cleanly without innerHTML
            conn.request("GET", "/assets/admin.js")
            js_resp = conn.getresponse()
            js_text = js_resp.read().decode("utf-8")
            assert js_resp.status == 200
            assert "btn-refresh-usb" in js_text
            assert "/v1/usb/topology" in js_text
            assert "innerHTML" not in js_text
            assert "outerHTML" not in js_text
            assert "insertAdjacentHTML" not in js_text
        finally:
            conn.close()


def test_usb_topology_computer_box_with_mock_gadget_socket(tmp_path: Path) -> None:
    psk_path = _make_psk(tmp_path)
    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    (role_dir / "role-computer").touch()

    udc_root = tmp_path / "udc"
    udc_dir = udc_root / "fcc00000.usb"
    udc_dir.mkdir(parents=True)
    (udc_dir / "state").write_text("configured\n", encoding="utf-8")
    (udc_dir / "current_speed").write_text("high-speed\n", encoding="utf-8")

    worker_status = usb_control.WorkerStatus(
        generation=3,
        state="configured",
        detail="",
        target=usb_control.Target("10.0.7.32", 3240, "1-1"),
        udc="fcc00000.usb",
        link_speed="high",
        device={"vendor": "1d6b", "product": "0104", "presented_speed": "high"},
        usb={
            "devices": 1,
            "devices_max": 1,
            "ep_in": 6,
            "ep_in_max": 7,
            "ep_out": 2,
            "ep_out_max": 7,
            "ifaces": 7,
            "ifaces_max": 32,
        },
    )

    with tempfile.TemporaryDirectory(prefix="yoke-g-", dir="/tmp") as sock_dir:
        sock_path = str(Path(sock_dir) / "c.sock")
        stop = threading.Event()
        srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_sock.bind(sock_path)
        srv_sock.listen(4)
        srv_sock.settimeout(0.1)

        def serve_control() -> None:
            while not stop.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    raw = usb_control.read_line(conn)
                    req = usb_control.decode(raw)
                    assert usb_control.parse_request(req) is None
                    conn.sendall(
                        usb_control.encode(
                            {"ok": True, "status": worker_status.to_json()}
                        )
                    )

        thread = threading.Thread(target=serve_control, daemon=True)
        thread.start()
        try:
            cfg_path = tmp_path / "agent.toml"
            state_path = tmp_path / "state.json"
            cfg_path.write_text(
                'node_id = "desk-usb"\n'
                'role = "consumer"\n'
                'kind = "usb"\n'
                'name = "Desk Computer"\n'
                f'psk_file = "{psk_path}"\n'
                f'state_file = "{state_path}"\n'
                'interface = "0.0.0.0"\n\n'
                "[driver]\n"
                'type = "usb-gadget"\n'
                'udc = "fcc00000.usb"\n',
                encoding="utf-8",
            )
            srv_cfg = admin.AdminConfig(
                listen="127.0.0.1",
                port=0,
                psk_file=psk_path,
                config_path=cfg_path,
                role_dir=role_dir,
                gadget_socket_path=sock_path,
                udc_sysfs_root=udc_root,
                staging_dir=tmp_path / "staging",
            )
            with admin.AdminServer(srv_cfg, hostname_fn=lambda: "yoke-comp") as server:
                host, port = server.address
                code, topo = admin._request_json(host, port, "GET", "/v1/usb/topology")
                assert code == 200
                assert topo["schema_version"] == 1
                assert topo["role"] == "computer"
                assert topo["node_id"] == "desk-usb"
                assert topo["errors"] == []
                assert topo["summary"]["devices"] == 1
                assert topo["summary"]["ep_in"] == 6
                assert topo["summary"]["ep_in_max"] == 7
                assert topo["summary"]["ep_out"] == 2
                assert topo["summary"]["ifaces"] == 7
                assert len(topo["roots"]) == 1
                udc_node = topo["roots"][0]
                assert udc_node["busid"] == "fcc00000.usb"
                assert udc_node["status"] == "configured"
                assert len(udc_node["children"]) == 1
                child = udc_node["children"][0]
                assert child["busid"] == "1-1"
                assert child["product_name"] == "Yoke Composite Hub"
                assert child["status"] == "configured"

                # GET / renders warning pill for 6/7 (>=80%) IN EPs and UDC chain
                conn = http.client.HTTPConnection(host, port, timeout=5.0)
                try:
                    conn.request("GET", "/")
                    resp = conn.getresponse()
                    html_body = resp.read().decode("utf-8")
                    assert resp.status == 200
                    assert '<span class="pill ok">Devices 1/1</span>' in html_body
                    assert '<span class="pill warn">IN EP 6/7</span>' in html_body
                    assert "fcc00000.usb" in html_body
                    assert "[CONFIGURED]" in html_body
                    assert "Yoke Composite Hub" in html_body
                    assert "Active USB Errors" not in html_body
                finally:
                    conn.close()

            # Role inferred from agent.toml driver.type + driver.socket (no role file)
            cfg_with_sock = tmp_path / "agent-sock.toml"
            cfg_with_sock.write_text(
                'node_id = "desk-sock"\n'
                'role = "consumer"\n'
                'kind = "usb"\n'
                'name = "Desk Sock"\n'
                f'psk_file = "{psk_path}"\n'
                f'state_file = "{state_path}"\n'
                'interface = "0.0.0.0"\n\n'
                "[driver]\n"
                'type = "usb-gadget"\n'
                'udc = "fcc00000.usb"\n'
                f'socket = "{sock_path}"\n',
                encoding="utf-8",
            )
            empty_roles = tmp_path / "empty-roles"
            empty_roles.mkdir()
            inferred_cfg = admin.AdminConfig(
                listen="127.0.0.1",
                port=0,
                psk_file=psk_path,
                config_path=cfg_with_sock,
                role_dir=empty_roles,
                udc_sysfs_root=udc_root,
                staging_dir=tmp_path / "staging-sock",
            )
            with admin.AdminServer(inferred_cfg) as server2:
                h2, p2 = server2.address
                code2, topo2 = admin._request_json(h2, p2, "GET", "/v1/usb/topology")
                assert code2 == 200
                assert topo2["role"] == "computer"
                assert topo2["node_id"] == "desk-sock"
                assert topo2["summary"]["ep_in"] == 6
        finally:
            stop.set()
            srv_sock.close()
            thread.join(timeout=2.0)


def test_provision_endpoint_auto_busids_selects_root_hub(tmp_path: Path) -> None:
    usb_sysfs = tmp_path / "usb-sysfs"
    # Root USB 2.0 hub with downstream leaves and a nested sub-hub
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1",
        dev_class="09",
        vendor="1a40",
        product="0101",
        speed="480",
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.1",
        dev_class="00",
        vendor="046d",
        product="c52b",
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.2",
        dev_class="09",
        vendor="05e3",
        product="0608",
        speed="480",
    )
    _write_usb_sysfs_node(
        usb_sysfs,
        "1-1.2.1",
        dev_class="00",
        vendor="3434",
        product="0101",
    )
    # Empty USB 3.0 companion hub on port 2-1 should not displace populated 1-1
    _write_usb_sysfs_node(
        usb_sysfs,
        "2-1",
        dev_class="09",
        vendor="1a40",
        product="0201",
        speed="5000",
    )

    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    cfg = admin.AdminConfig(
        listen="127.0.0.1",
        port=0,
        psk_file=tmp_path / "psk",
        config_path=tmp_path / "agent.toml",
        state_file=tmp_path / "state.json",
        auth_file=tmp_path / "admin-auth.json",
        role_dir=role_dir,
        usb_sysfs_root=usb_sysfs,
        staging_dir=tmp_path / "staging",
        scrypt_n=1024,
    )
    backend = admin._AdminBackend(cfg)
    res = backend.provision_endpoint(
        role="device",
        node_id="hub-box",
        name="Hub Box",
        psk_hex="a" * 64,
        busids=["auto"],
        passphrase="household-passphrase",
    )
    assert res["busids"] == ["1-1"]
    toml_text = (tmp_path / "agent.toml").read_text(encoding="utf-8")
    assert 'busids = ["1-1"]' in toml_text

    # Fallback when no hubs are attached -> selects direct non-hub leaf
    direct_sysfs = tmp_path / "direct-sysfs"
    _write_usb_sysfs_node(
        direct_sysfs,
        "3-1",
        dev_class="00",
        vendor="046d",
        product="c52b",
    )
    direct_backend = admin._AdminBackend(
        admin.AdminConfig(
            listen="127.0.0.1",
            port=0,
            usb_sysfs_root=direct_sysfs,
            staging_dir=tmp_path / "staging-direct",
            scrypt_n=1024,
        )
    )
    assert direct_backend._detect_auto_usb_busids() == ["3-1"]

    # Empty sysfs -> falls back to ["1-1"]
    empty_backend = admin._AdminBackend(
        admin.AdminConfig(
            listen="127.0.0.1",
            port=0,
            usb_sysfs_root=tmp_path / "missing-sysfs",
            staging_dir=tmp_path / "staging-empty",
            scrypt_n=1024,
        )
    )
    assert empty_backend._detect_auto_usb_busids() == ["1-1"]
