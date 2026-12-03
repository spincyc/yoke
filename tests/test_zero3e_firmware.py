"""Offline verification of Radxa ZERO 3E firmware scripts, units, and Buildroot wiring.

Exercises shell syntax checks, Buildroot package dependencies, systemd unit and
drop-in contracts (ADR 0024, ADR 0034), coldplug hub-aware udev generation, and
``yoke-zero3e-provision`` TOML/udev output without mutating host state.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from yoke.config import AgentConfig
from yoke.core.types import Kind, NodeConfig, Role
from yoke.drivers.factory import build_driver
from yoke.drivers.usbip import UsbipBindDriver

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "zero3e"
BOARD = FW / "board" / "yoke-zero3e"
OVERLAY = BOARD / "rootfs_overlay"
SYSTEMD = OVERLAY / "etc" / "systemd" / "system"
SBIN = OVERLAY / "usr" / "local" / "sbin"

SH_SCRIPTS = (
    BOARD / "post-build.sh",
    BOARD / "post-image.sh",
    SBIN / "yoke-zero3e-clock-floor",
    SBIN / "yoke-zero3e-init-data",
    SBIN / "yoke-zero3e-mark-good",
    SBIN / "yoke-zero3e-provision",
    SBIN / "yoke-zero3e-usbip-coldplug",
)

BASH_SCRIPTS = (
    FW / "build.sh",
    FW / "flash-maskrom.sh",
    FW / "ota-push.sh",
)


def directives(path: Path) -> dict[str, list[str]]:
    """Parse ``Section.Key`` -> ordered values from a systemd unit/drop-in."""
    section = ""
    found: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("["):
            section = text.strip("[]")
            continue
        key, _, value = text.partition("=")
        found.setdefault(f"{section}.{key}", []).append(value)
    return found


@pytest.mark.parametrize("script", SH_SCRIPTS, ids=lambda p: p.name)
def test_zero3e_posix_sh_scripts_pass_syntax_and_executable(script: Path) -> None:
    assert script.is_file()
    assert os.access(script, os.X_OK), f"{script} must be executable"
    result = subprocess.run(
        ["sh", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("script", BASH_SCRIPTS, ids=lambda p: p.name)
def test_zero3e_bash_scripts_pass_syntax_and_executable(script: Path) -> None:
    assert script.is_file()
    assert os.access(script, os.X_OK), f"{script} must be executable"
    result = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_buildroot_openssl_dual_binaries_and_udev_precedence() -> None:
    defconfig = (FW / "configs" / "yoke_zero3e_defconfig").read_text(encoding="utf-8")
    assert "BR2_PACKAGE_OPENSSL=y" in defconfig.splitlines()
    assert "BR2_PACKAGE_YOKE_GADGET_WORKER=y" in defconfig.splitlines()
    assert "BR2_PACKAGE_YOKE_APP=y" in defconfig.splitlines()

    worker_cfg = (FW / "package" / "yoke-gadget-worker" / "Config.in").read_text(
        encoding="utf-8"
    )
    assert "select BR2_PACKAGE_OPENSSL" in worker_cfg

    worker_mk = (
        FW / "package" / "yoke-gadget-worker" / "yoke-gadget-worker.mk"
    ).read_text(encoding="utf-8")
    assert "YOKE_GADGET_WORKER_DEPENDENCIES = openssl" in worker_mk
    assert "$(TARGET_DIR)/usr/local/libexec/yoke/yoke-gadget-worker" in worker_mk
    assert "$(TARGET_DIR)/usr/local/libexec/yoke/yoke-usbip-tlsd" in worker_mk

    # Regression guard: /etc/udev/rules.d/ shadows /run/udev/rules.d/ in udevd.
    # Link the persistent /data fallback under /usr/lib/udev/rules.d/ so runtime
    # hub-aware rules generated in /run/udev/rules.d/ take precedence after OTA.
    app_mk = (FW / "package" / "yoke-app" / "yoke-app.mk").read_text(encoding="utf-8")
    assert "$(TARGET_DIR)/usr/lib/udev/rules.d/70-yoke-usbip-bind.rules" in app_mk
    assert "rm -f $(TARGET_DIR)/etc/udev/rules.d/70-yoke-usbip-bind.rules" in app_mk


def test_systemd_units_dropins_and_post_build_wiring() -> None:
    coldplug = directives(SYSTEMD / "yoke-usbip-coldplug.service")
    assert coldplug["Unit.ConditionPathExists"] == ["/data/etc/yoke/role-device"]
    assert set(coldplug["Unit.Requires"][0].split()) >= {
        "data.mount",
        "yoke-data-init.service",
    }
    assert set(coldplug["Unit.After"][0].split()) >= {
        "data.mount",
        "yoke-data-init.service",
        "systemd-udevd.service",
        "systemd-modules-load.service",
    }
    assert set(coldplug["Unit.Before"][0].split()) >= {
        "yoke-usbipd.service",
        "yoke-usbip-tlsd.service",
        "yoked.service",
    }
    assert coldplug["Service.Type"] == ["oneshot"]
    assert coldplug["Service.RemainAfterExit"] == ["yes"]
    assert coldplug["Service.ExecStart"] == [
        "/usr/local/sbin/yoke-zero3e-usbip-coldplug"
    ]
    assert coldplug["Install.WantedBy"] == ["multi-user.target"]

    tlsd = directives(SYSTEMD / "yoke-usbip-tlsd.service")
    assert set(tlsd["Unit.ConditionPathExists"]) == {
        "/data/etc/yoke/role-device",
        "/data/etc/yoke/psk",
    }
    assert set(tlsd["Unit.Requires"][0].split()) >= {
        "yoke-usbipd.service",
        "yoke-usbip-admission.service",
    }
    assert set(tlsd["Unit.After"][0].split()) >= {
        "data.mount",
        "yoke-data-init.service",
        "yoke-usbip-coldplug.service",
        "yoke-usbip-admission.service",
        "yoke-usbipd.service",
        "network.target",
    }
    assert tlsd["Service.User"] == ["yoke"]
    assert tlsd["Service.Group"] == ["yoke"]
    assert tlsd["Service.RuntimeDirectory"] == ["yoke-usbip-tlsd"]
    assert tlsd["Service.RuntimeDirectoryMode"] == ["0755"]
    assert tlsd["Service.LoadCredential"] == ["psk:/etc/yoke/psk"]
    assert tlsd["Service.ExecStart"] == [
        "/usr/local/libexec/yoke/yoke-usbip-tlsd "
        "--listen 0.0.0.0:3240 --upstream 127.0.0.1:3241 "
        "--status-file /run/yoke-usbip-tlsd/status.json"
    ]
    assert tlsd["Service.NoNewPrivileges"] == ["true"]
    assert tlsd["Service.ProtectSystem"] == ["strict"]
    assert tlsd["Service.ProtectHome"] == ["true"]
    assert tlsd["Service.PrivateTmp"] == ["true"]
    assert tlsd["Service.CapabilityBoundingSet"] == [""]
    assert tlsd["Service.RestrictAddressFamilies"] == ["AF_UNIX AF_INET AF_INET6"]
    assert tlsd["Service.Restart"] == ["always"]
    assert tlsd["Service.RestartSec"] == ["1"]
    assert tlsd["Service.RestartPreventExitStatus"] == ["78"]
    assert tlsd["Install.WantedBy"] == ["multi-user.target"]

    usbipd_dropin = directives(
        SYSTEMD / "yoke-usbipd.service.d" / "05-zero3e-appliance.conf"
    )
    assert usbipd_dropin["Service.ExecStart"] == [
        "",
        "/usr/sbin/usbipd --tcp-port 3241",
    ]

    admission_dropin = directives(
        SYSTEMD / "yoke-usbip-admission.service.d" / "05-zero3e-appliance.conf"
    )
    assert admission_dropin["Service.ExecStart"] == [
        "",
        "/opt/yoke/current/venv/bin/python -m yoke.cli usbip-admission apply "
        "--port 3240 --local-port 3241",
    ]

    yoked_dropin = directives(SYSTEMD / "yoked.service.d" / "05-zero3e-appliance.conf")
    assert "YOKE_USBIPD_LOCAL_PORT=3241" in yoked_dropin["Service.Environment"]

    gadget_dropin = directives(
        SYSTEMD / "yoke-gadget.service.d" / "05-zero3e-appliance.conf"
    )
    assert set(gadget_dropin["Unit.ConditionPathExists"]) == {
        "/data/etc/yoke/role-computer",
        "/data/etc/yoke/psk",
    }
    assert gadget_dropin["Service.LoadCredential"] == ["psk:/etc/yoke/psk"]

    post_build = (BOARD / "post-build.sh").read_text(encoding="utf-8")
    assert "yoke-zero3e-usbip-coldplug" in post_build
    assert "yoke-usbip-coldplug.service" in post_build
    assert "yoke-usbip-tlsd.service" in post_build

    mark_good = (SBIN / "yoke-zero3e-mark-good").read_text(encoding="utf-8")
    assert "wait_active yoke-usbip-tlsd.service" in mark_good

    provision = (SBIN / "yoke-zero3e-provision").read_text(encoding="utf-8")
    assert "yoke-usbip-coldplug.service" in provision
    assert "yoke-usbip-tlsd.service" in provision


def test_zero3e_units_pass_systemd_analyze_verify(tmp_path: Path) -> None:
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze is not installed")
    units_dst = tmp_path / "etc" / "systemd" / "system"
    shutil.copytree(SYSTEMD, units_dst)
    for example in ("yoked.service", "yoke-admin.service", "yoke-gadget.service"):
        shutil.copy2(ROOT / "examples" / example, units_dst / example)
    for unit_name in (
        "yoke-usbipd.service",
        "yoke-usbip-bind@.service",
        "yoke-usbip-admission.service",
        "yoke-usbip-admission.path",
    ):
        text = (ROOT / "packaging" / "zero3e" / "device" / unit_name).read_text(
            encoding="utf-8"
        )
        (units_dst / unit_name).write_text(
            text.replace("@PORT@", "3240"), encoding="utf-8"
        )
    shutil.copy2(
        ROOT
        / "packaging"
        / "zero3e"
        / "device"
        / "yoked.service.d"
        / "10-zero3e-device.conf",
        units_dst / "yoked.service.d" / "10-zero3e-device.conf",
    )
    shutil.copy2(
        ROOT
        / "packaging"
        / "zero3e"
        / "computer"
        / "yoke-gadget.service.d"
        / "20-native-worker.conf",
        units_dst / "yoke-gadget.service.d" / "20-native-worker.conf",
    )
    for stub in (
        "opt/yoke/current/venv/bin/python",
        "usr/sbin/usbipd",
        "usr/sbin/usbip",
        "usr/bin/sh",
        "usr/local/sbin/yoke-zero3e-init-data",
        "usr/local/sbin/yoke-zero3e-mark-good",
        "usr/local/sbin/yoke-zero3e-usbip-coldplug",
        "usr/local/libexec/yoke/yoke-usbip-tlsd",
    ):
        path = tmp_path / stub
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
    (tmp_path / "bin").symlink_to("usr/bin")

    result = subprocess.run(
        [
            analyze,
            f"--root={tmp_path}",
            "verify",
            "yoke-usbip-coldplug.service",
            "yoke-usbip-tlsd.service",
            "yoke-usbipd.service",
            "yoke-usbip-admission.service",
            "yoke-usbip-admission.path",
            "yoke-gadget.service",
            "yoked.service",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        cwd=units_dst,
    )
    if "--root" in result.stderr and "not supported" in result.stderr:
        pytest.skip("this systemd-analyze cannot verify an alternate root")
    problems = [
        line
        for line in result.stderr.splitlines()
        if "Unknown key" in line
        or "Failed to parse" in line
        or "Unknown section" in line
        or "is not executable" in line
        or "Ordering cycle" in line
    ]
    assert not problems, result.stderr


def test_coldplug_script_generates_hub_aware_rules_and_triggers_udev(
    tmp_path: Path,
) -> None:
    agent_toml = tmp_path / "agent.toml"
    agent_toml.write_text(
        'node_id = "fireplace-lounge-usb"\n'
        'role = "producer"\n'
        'kind = "usb"\n'
        "[driver]\n"
        'type = "usbip"\n'
        'host = "10.0.5.246"\n'
        "port = 3240\n"
        'busids = ["1-1", "2-1.3"]\n',
        encoding="utf-8",
    )
    run_rules_dir = tmp_path / "run-udev"
    udev_log = tmp_path / "udevadm.log"
    fake_udevadm = tmp_path / "fake-udevadm"
    fake_udevadm.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{udev_log}"\n', encoding="utf-8"
    )
    fake_udevadm.chmod(0o755)

    env = {
        **os.environ,
        "YOKE_AGENT_TOML": str(agent_toml),
        "YOKE_UDEV_RUN_DIR": str(run_rules_dir),
        "YOKE_PYTHON": sys.executable,
        "YOKE_UDEVADM": str(fake_udevadm),
    }
    res = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-usbip-coldplug")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr

    rule_file = run_rules_dir / "70-yoke-usbip-bind.rules"
    assert rule_file.stat().st_mode & 0o777 == 0o644
    rules = rule_file.read_text(encoding="utf-8")
    for busid in ("1-1", "2-1.3"):
        expected = (
            'ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
            f'KERNEL=="{busid}|{busid}.*", ATTR{{bDeviceClass}}!="09", '
            'TAG+="systemd", ENV{SYSTEMD_WANTS}+="yoke-usbip-bind@%k.service"'
        )
        assert expected in rules

    calls = udev_log.read_text(encoding="utf-8").splitlines()
    assert calls == [
        "control --reload-rules",
        "trigger --subsystem-match=usb --action=add",
        "settle --timeout=10",
    ]


def test_coldplug_script_handles_missing_and_rejects_bad_busids(tmp_path: Path) -> None:
    run_rules_dir = tmp_path / "run-udev"
    fake_udevadm = tmp_path / "fake-udevadm"
    fake_udevadm.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_udevadm.chmod(0o755)
    base_env = {
        **os.environ,
        "YOKE_UDEV_RUN_DIR": str(run_rules_dir),
        "YOKE_PYTHON": sys.executable,
        "YOKE_UDEVADM": str(fake_udevadm),
    }

    # Missing agent.toml exits 0 without invoking udevadm.
    missing = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-usbip-coldplug")],
        env={**base_env, "YOKE_AGENT_TOML": str(tmp_path / "missing.toml")},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert missing.returncode == 0

    # Malicious busid fails closed and leaves no partial rules file.
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text(
        '[driver]\nbusids = ["1-1\\", RUN+=\\"/bin/sh"]\n', encoding="utf-8"
    )
    bad = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-usbip-coldplug")],
        env={**base_env, "YOKE_AGENT_TOML": str(bad_toml)},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert bad.returncode != 0
    assert not (run_rules_dir / "70-yoke-usbip-bind.rules").exists()


def _run_provision(
    stage: Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "YOKE_PROVISION_ROOT": str(stage)}
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-provision"), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def test_provision_device_honors_name_interface_and_hub_udev_rules(
    tmp_path: Path,
) -> None:
    psk = "a" * 64
    res = _run_provision(
        tmp_path,
        "device",
        "--node-id",
        "fireplace-lounge-usb",
        "--name",
        'Fireplace "Lounge" \\ USB',
        "--host",
        "10.0.5.246",
        "--interface",
        "0.0.0.0",
        "--busid",
        "1-1",
        "--busid",
        "2-1",
        "--psk",
        psk,
    )
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "data/etc/yoke/role-device").is_file()
    assert not (tmp_path / "data/etc/yoke/role-computer").exists()
    psk_path = tmp_path / "data/etc/yoke/psk"
    assert psk_path.read_text(encoding="utf-8").strip() == psk
    assert psk_path.stat().st_mode & 0o777 == 0o600

    toml_path = tmp_path / "data/etc/yoke/agent.toml"
    assert toml_path.stat().st_mode & 0o777 == 0o640
    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert data["node_id"] == "fireplace-lounge-usb"
    assert data["role"] == "producer"
    assert data["kind"] == "usb"
    assert data["name"] == 'Fireplace "Lounge" \\ USB'
    assert data["interface"] == "0.0.0.0"
    assert data["driver"] == {
        "type": "usbip",
        "host": "10.0.5.246",
        "port": 3240,
        "busids": ["1-1", "2-1"],
        "bindings": "external",
        "admission": "nftables",
    }

    cfg = AgentConfig(
        node=NodeConfig(
            data["node_id"], Role(data["role"]), Kind(data["kind"]), data["name"]
        ),
        state_file=Path(data["state_file"]),
        psk=b"k" * 32,
        interface=data["interface"],
        driver=data["driver"],
    )
    driver = build_driver(cfg)
    assert isinstance(driver, UsbipBindDriver)
    assert driver.describe() == {
        "host": "10.0.5.246",
        "port": 3240,
        "busids": ["1-1", "2-1"],
    }

    rules = (tmp_path / "data/etc/udev/70-yoke-usbip-bind.rules").read_text(
        encoding="utf-8"
    )
    for busid in ("1-1", "2-1"):
        assert (
            f'KERNEL=="{busid}|{busid}.*", ATTR{{bDeviceClass}}!="09", '
            'TAG+="systemd", ENV{SYSTEMD_WANTS}+="yoke-usbip-bind@%k.service"'
        ) in rules


def test_provision_device_defaults_interface_to_wildcard_and_computer_clears_device(
    tmp_path: Path,
) -> None:
    res = _run_provision(
        tmp_path,
        "device",
        "--node-id",
        "eligius-usb",
        "--host",
        "10.0.7.31",
        "--busid",
        "1-1",
    )
    assert res.returncode == 0, res.stderr
    data = tomllib.loads(
        (tmp_path / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert data["name"] == "eligius-usb"
    assert data["interface"] == "0.0.0.0"

    # Simulate a runtime rule left by coldplug, then switch role to computer.
    run_rule = tmp_path / "run/udev/rules.d/70-yoke-usbip-bind.rules"
    run_rule.parent.mkdir(parents=True)
    run_rule.write_text("# stale device rule\n", encoding="utf-8")

    comp = _run_provision(
        tmp_path,
        "computer",
        "--node-id",
        "desk-usb",
        "--name",
        "Desk Computer",
        "--interface",
        "0.0.0.0",
    )
    assert comp.returncode == 0, comp.stderr
    assert (tmp_path / "data/etc/yoke/role-computer").is_file()
    assert not (tmp_path / "data/etc/yoke/role-device").exists()
    assert not run_rule.exists()
    comp_data = tomllib.loads(
        (tmp_path / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert comp_data["role"] == "consumer"
    assert comp_data["name"] == "Desk Computer"
    assert comp_data["interface"] == "0.0.0.0"
    assert comp_data["driver"] == {"type": "usb-gadget", "udc": "fcc00000.usb"}


def test_provision_supports_auto_host_busid_and_commission_only(tmp_path: Path) -> None:
    res = _run_provision(
        tmp_path,
        "device",
        "--node-id",
        "auto-usb",
        "--host",
        "auto",
        "--busid",
        "auto",
    )
    assert res.returncode == 0, res.stderr
    data = tomllib.loads(
        (tmp_path / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert data["interface"] == "0.0.0.0"
    assert data["driver"]["host"] == "auto"
    assert isinstance(data["driver"]["busids"], list)
    assert len(data["driver"]["busids"]) >= 1
    provision_text = (SBIN / "yoke-zero3e-provision").read_text(encoding="utf-8")
    assert "--commission-only" in provision_text


def test_provision_auto_busid_selects_root_hub_port(tmp_path: Path) -> None:
    """--busid auto must select the root hub port (1-1) instead of pinning one leaf."""
    sysfs = tmp_path / "sys-usb"
    sysfs.mkdir()

    def _add_usb(busid: str, dev_class: str, vendor: str = "1d6b") -> None:
        d = sysfs / busid
        d.mkdir()
        (d / "idVendor").write_text(f"{vendor}\n", encoding="utf-8")
        (d / "bDeviceClass").write_text(f"{dev_class}\n", encoding="utf-8")

    # Root hub 1-1 with leaves 1-1.1, 1-1.2, nested hub 1-1.3 and leaf 1-1.3.1.
    _add_usb("1-1", "09", "05e3")
    _add_usb("1-1.1", "00", "046d")
    _add_usb("1-1.2", "00", "046d")
    _add_usb("1-1.3", "09", "05e3")
    _add_usb("1-1.3.1", "00", "1209")
    # Also an interface symlink/dir that must be ignored.
    (sysfs / "1-1:1.0").mkdir()

    stage1 = tmp_path / "stage1"
    res1 = _run_provision(
        stage1,
        "device",
        "--node-id",
        "hub-auto",
        "--host",
        "auto",
        "--busid",
        "auto",
        env_extra={"YOKE_USB_SYSFS": str(sysfs)},
    )
    assert res1.returncode == 0, res1.stderr
    data1 = tomllib.loads(
        (stage1 / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert data1["driver"]["busids"] == ["1-1"]

    # Add a direct non-hub device on root port 2-1 -> both top-level ports selected.
    _add_usb("2-1", "00", "1209")
    stage2 = tmp_path / "stage2"
    res2 = _run_provision(
        stage2,
        "device",
        "--node-id",
        "hub-plus-direct",
        "--host",
        "auto",
        "--busid",
        "auto",
        env_extra={"YOKE_USB_SYSFS": str(sysfs)},
    )
    assert res2.returncode == 0, res2.stderr
    data2 = tomllib.loads(
        (stage2 / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert data2["driver"]["busids"] == ["1-1", "2-1"]

    # Empty sysfs falls back to ["1-1"].
    empty_sysfs = tmp_path / "sys-empty"
    empty_sysfs.mkdir()
    stage3 = tmp_path / "stage3"
    res3 = _run_provision(
        stage3,
        "device",
        "--node-id",
        "empty-auto",
        "--host",
        "auto",
        "--busid",
        "auto",
        env_extra={"YOKE_USB_SYSFS": str(empty_sysfs)},
    )
    assert res3.returncode == 0, res3.stderr
    data3 = tomllib.loads(
        (stage3 / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert data3["driver"]["busids"] == ["1-1"]


def test_adr0036_mdns_hostname_clock_floor_and_persistent_keys(tmp_path: Path) -> None:
    # 1. Disable DHCP hostname overwrite + advertise _yoke._tcp via DNS-SD
    net_cfg = (OVERLAY / "etc/systemd/network/10-eth0.network").read_text(
        encoding="utf-8"
    )
    assert "MulticastDNS=yes" in net_cfg
    assert "UseHostname=no" in net_cfg
    dnssd_yoke = (OVERLAY / "etc/systemd/dnssd/yoke-admin.dnssd").read_text(
        encoding="utf-8"
    )
    assert "Type=_yoke._tcp" in dnssd_yoke
    assert "Port=9755" in dnssd_yoke
    dnssd_http = (OVERLAY / "etc/systemd/dnssd/yoke-http.dnssd").read_text(
        encoding="utf-8"
    )
    assert "Type=_http._tcp" in dnssd_http

    # 2. Persistent signing key dir defaults outside .scratch/
    build_sh = (FW / "build.sh").read_text(encoding="utf-8")
    assert "XDG_DATA_HOME" in build_sh
    assert "yoke/zero3e-keys" in build_sh

    # 3. Post-build enables clock-floor timer
    post_build = (BOARD / "post-build.sh").read_text(encoding="utf-8")
    assert "yoke-zero3e-clock-floor" in post_build
    assert "yoke-clock-floor.timer" in post_build

    # 4. Offline test of yoke-zero3e-init-data MAC-derived hostname + headless setup
    stage = tmp_path / "root"
    net_sysfs = tmp_path / "sys-net"
    (net_sysfs / "eth0").mkdir(parents=True)
    (net_sysfs / "eth0" / "address").write_text("02:42:ac:11:a3:f1\n", encoding="utf-8")
    boot_dir = tmp_path / "boot"
    boot_dir.mkdir()
    (boot_dir / "yoke-setup.toml").write_text(
        'role = "computer"\n'
        'node_id = "sd-desk"\n'
        'name = "SD Card Desk"\n'
        f'psk = "{"b" * 64}"\n'
        'passphrase = "my-household-pass"\n',
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "YOKE_INIT_ROOT": str(stage),
        "YOKE_NET_SYSFS": str(net_sysfs),
        "YOKE_BOOT_DIR": str(boot_dir),
        "YOKE_PYTHON": sys.executable,
        "YOKE_PROVISION_BIN": str(SBIN / "yoke-zero3e-provision"),
        "YOKE_CLOCK_FLOOR_BIN": str(SBIN / "yoke-zero3e-clock-floor"),
        "PYTHONPATH": str(ROOT / "src"),
    }
    res = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-init-data")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert res.returncode == 0, res.stderr
    assert (stage / "data/etc/hostname").read_text(
        encoding="utf-8"
    ).strip() == "yoke-a3f1"
    agent_cfg = tomllib.loads(
        (stage / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert agent_cfg["node_id"] == "sd-desk"
    assert agent_cfg["name"] == "SD Card Desk"
    assert (stage / "data/etc/yoke/psk").read_text(encoding="utf-8").strip() == "b" * 64
    assert (stage / "data/etc/yoke/admin-auth.json").is_file()

    # 5. Clock floor save creates monotonic epoch file
    floor_file = tmp_path / "clock-floor"
    cf_res = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-clock-floor"), "save"],
        env={**os.environ, "YOKE_CLOCK_FLOOR_FILE": str(floor_file)},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert cf_res.returncode == 0, cf_res.stderr
    saved = int(floor_file.read_text(encoding="utf-8").strip())
    assert saved >= 1700000000


@pytest.mark.parametrize(
    "args",
    [
        ["device", "--node-id", "Bad_ID", "--host", "10.0.0.1", "--busid", "1-1"],
        ["device", "--node-id", "ok", "--host", "10.0.0.300", "--busid", "1-1"],
        [
            "device",
            "--node-id",
            "ok",
            "--host",
            "10.0.0.1",
            "--interface",
            "bad-ip",
            "--busid",
            "1-1",
        ],
        [
            "device",
            "--node-id",
            "ok",
            "--host",
            "10.0.0.1",
            "--port",
            "0",
            "--busid",
            "1-1",
        ],
        ["device", "--node-id", "ok", "--host", "10.0.0.1", "--busid", "1-1;rm"],
        ["device", "--node-id", "ok", "--host", "10.0.0.1"],
        [
            "device",
            "--node-id",
            "ok",
            "--host",
            "10.0.0.1",
            "--busid",
            "1-1",
            "--name",
            "line1\nline2",
        ],
        [
            "device",
            "--node-id",
            "ok",
            "--host",
            "10.0.0.1",
            "--busid",
            "1-1",
            "--lanes",
            "9",
        ],
        [
            "device",
            "--node-id",
            "ok",
            "--host",
            "10.0.0.1",
            "--busid",
            "1-1#0",
            "--lanes",
            "2",
        ],
        [
            "computer",
            "--node-id",
            "ok",
            "--lane",
            "0",
            "--busid",
            "1-1#0",
        ],
        [
            "computer",
            "--node-id",
            "ok",
            "--lanes",
            "2",
        ],
    ],
)
def test_provision_rejects_invalid_inputs(tmp_path: Path, args: list[str]) -> None:
    res = _run_provision(tmp_path, *args)
    assert res.returncode == 2
    assert not (tmp_path / "data/etc/yoke/agent.toml").exists()


def test_provision_and_coldplug_multi_lane_sharding(tmp_path: Path) -> None:
    # 1. Device provisioned with --lanes 2 writes valid agent.toml + one udev rule
    dev_root = tmp_path / "dev-root"
    dev_root.mkdir()
    res = _run_provision(
        dev_root,
        "device",
        "--node-id",
        "room-living",
        "--host",
        "10.0.0.50",
        "--busid",
        "1-1",
        "--lanes",
        "2",
        "--psk",
        "a" * 64,
    )
    assert res.returncode == 0, res.stderr
    toml_data = tomllib.loads(
        (dev_root / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert toml_data["driver"]["busids"] == ["1-1"]
    assert toml_data["driver"]["lanes"] == 2
    cfg = AgentConfig(
        node=NodeConfig("room-living", Role.PRODUCER, Kind.USB, "room-living"),
        state_file=tmp_path / "dev.state",
        psk=b"a" * 64,
        driver=toml_data["driver"],
    )
    drv = build_driver(cfg)
    assert isinstance(drv, UsbipBindDriver)
    assert drv.describe() == {
        "host": "10.0.0.50",
        "port": 3240,
        "busids": ["1-1#0", "1-1#1"],
    }

    # 2. Explicit sharded busids deduplicate physical udev rule in provision & coldplug
    shard_root = tmp_path / "shard-root"
    shard_root.mkdir()
    res2 = _run_provision(
        shard_root,
        "device",
        "--node-id",
        "room-office",
        "--host",
        "10.0.0.51",
        "--busid",
        "1-1#0",
        "--busid",
        "1-1#1",
        "--psk",
        "a" * 64,
    )
    assert res2.returncode == 0, res2.stderr
    udev_text = (shard_root / "data/etc/udev/70-yoke-usbip-bind.rules").read_text(
        encoding="utf-8"
    )
    assert udev_text.count('KERNEL=="1-1|1-1.*"') == 1
    assert "#" not in udev_text.replace("# Managed by", "")

    run_udev = tmp_path / "run-udev"
    fake_udevadm = tmp_path / "udevadm"
    fake_udevadm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_udevadm.chmod(0o755)
    cp_res = subprocess.run(
        ["sh", str(SBIN / "yoke-zero3e-usbip-coldplug")],
        env={
            **os.environ,
            "YOKE_AGENT_TOML": str(shard_root / "data/etc/yoke/agent.toml"),
            "YOKE_UDEV_RUN_DIR": str(run_udev),
            "YOKE_PYTHON": sys.executable,
            "YOKE_UDEVADM": str(fake_udevadm),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert cp_res.returncode == 0, cp_res.stderr
    cp_rules = (run_udev / "70-yoke-usbip-bind.rules").read_text(encoding="utf-8")
    assert cp_rules.count('KERNEL=="1-1|1-1.*"') == 1

    # 3. Computer provisioned with --lane 1 writes valid agent.toml
    comp_root = tmp_path / "comp-root"
    comp_root.mkdir()
    res3 = _run_provision(
        comp_root,
        "computer",
        "--node-id",
        "pc-lane-1",
        "--lane",
        "1",
        "--psk",
        "a" * 64,
    )
    assert res3.returncode == 0, res3.stderr
    comp_data = tomllib.loads(
        (comp_root / "data/etc/yoke/agent.toml").read_text(encoding="utf-8")
    )
    assert comp_data["driver"]["lane"] == 1
    build_driver(
        AgentConfig(
            node=NodeConfig("pc-lane-1", Role.CONSUMER, Kind.USB, "pc-lane-1"),
            state_file=tmp_path / "comp.state",
            psk=b"a" * 64,
            driver=comp_data["driver"],
        )
    )
