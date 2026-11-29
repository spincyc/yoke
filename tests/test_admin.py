"""Offline tests for the LAN HTTP admin daemon, client, and CLI (ADR 0032)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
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
