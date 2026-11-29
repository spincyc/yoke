"""Offline tests for ``yoke rename`` and ``yoke upgrade`` (ADR 0018)."""

from __future__ import annotations

import json
import stat
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from yoke import cli, statefile
from yoke.core.types import VERSION_ZERO, Pairing, PersistedState
from yoke.rename import (
    RenameError,
    RenameSpec,
    SystemdRenameService,
    format_rename_text,
    format_upgrade_text,
    remote_rename,
    remote_upgrade,
    rename_local,
    rewrite_agent_toml,
)
from yoke.update import RunResult, UpdateError, build_bundle

from .test_update import make_wheel

CONSUMER_TOML = """\
# Computer-side USB gadget endpoint
node_id = "old-computer"  # identity comment
role = "consumer"
kind = "usb"
name = "Old Computer"
psk_file = "{psk}"
state_file = "{state}"
interface = "10.20.30.10"

[driver]
type = "usb-gadget"
udc = "fcc00000.usb"
socket = "/run/yoke-gadget/control.sock"
"""

PRODUCER_TOML = """\
# Device-side USB/IP producer
node_id = "old-device"
role = "producer"
kind = "usb"
name = "Old Device"
psk_file = "{psk}"
state_file = "{state}"
interface = "10.20.30.20"

[driver]
type = "usbip"
host = "10.20.30.20"  # advertised host
port = 3240
busids = ["1-1"]
bindings = "external"
admission = "nftables"
"""


def _write_psk(path: Path) -> Path:
    path.write_text("0123456789abcdef" * 4 + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _make_endpoint(
    tmp_path: Path,
    *,
    role: str = "consumer",
    with_state: bool = True,
    paired_producer: str | None = "old-device",
    seq: int = 1_700_000_000_000,
    version: tuple[int, str] = (2, "op-existing"),
) -> tuple[Path, Path]:
    etc_dir = tmp_path / "etc"
    var_dir = tmp_path / "var"
    etc_dir.mkdir(parents=True, exist_ok=True)
    var_dir.mkdir(parents=True, exist_ok=True)
    psk = _write_psk(etc_dir / "psk")
    state_path = var_dir / "state.json"
    cfg_path = etc_dir / "agent.toml"
    template = CONSUMER_TOML if role == "consumer" else PRODUCER_TOML
    cfg_path.write_text(
        template.format(psk=psk, state=state_path),
        encoding="utf-8",
    )
    cfg_path.chmod(0o640)
    if with_state:
        pairing = (
            Pairing(paired_producer, version)
            if role == "consumer"
            else Pairing(None, VERSION_ZERO)
        )
        statefile.save(state_path, PersistedState(seq=seq, pairing=pairing))
    return cfg_path, state_path


@dataclass
class FakeRenameService:
    active: bool = True
    fail_starts: list[bool] = field(default_factory=list)
    fail_healths: list[bool] = field(default_factory=list)
    fail_stop: bool = False
    calls: list[str] = field(default_factory=list)

    def is_active(self) -> bool:
        self.calls.append("is_active")
        return self.active

    def stop(self) -> None:
        self.calls.append("stop")
        if self.fail_stop:
            raise RenameError("scripted stop failure")
        self.active = False

    def start(self) -> None:
        self.calls.append("start")
        if self.fail_starts and self.fail_starts.pop(0):
            raise RenameError("scripted start failure")
        self.active = True

    def healthy(self) -> None:
        self.calls.append("healthy")
        if self.fail_healths and self.fail_healths.pop(0):
            raise RenameError("scripted health failure")


@dataclass
class FakeCommandRunner:
    responses: list[RunResult | Exception]
    calls: list[tuple[list[str], float]] = field(default_factory=list)

    def run(self, argv: Sequence[str], *, timeout: float) -> RunResult:
        self.calls.append((list(argv), timeout))
        if not self.responses:
            raise AssertionError(f"unexpected command: {argv!r}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


# -- RenameSpec validation ---------------------------------------------------


def test_rename_spec_rejects_empty_and_invalid_fields() -> None:
    with pytest.raises(RenameError, match="specify at least one"):
        RenameSpec()
    for bad_id in ("", "BadID", "has space", "under_score", "-lead", "a" * 33):
        with pytest.raises(RenameError, match="invalid node_id"):
            RenameSpec(node_id=bad_id)
    for bad_name in ("", "x" * 65, "line1\nline2", "esc\x1bseq", "del\x7f"):
        with pytest.raises(RenameError, match="name must be"):
            RenameSpec(name=bad_name)
    for bad_iface in ("not-an-ip", "239.121.111.107", "::1", "10.20.30.999"):
        with pytest.raises(RenameError, match="interface"):
            RenameSpec(interface=bad_iface)
    for bad_host in ("", "-oProxyCommand=id", "10.20.30.1;rm", "host name"):
        with pytest.raises(RenameError, match="invalid driver host"):
            RenameSpec(host=bad_host)


def test_rename_spec_accepts_valid_values() -> None:
    spec = RenameSpec(
        node_id="usb-lounge-1",
        name='Lounge "USB" #1',
        interface="0.0.0.0",
        host="10.20.30.2",
        clear_pairing=True,
    )
    assert spec.node_id == "usb-lounge-1"
    assert spec.interface == "0.0.0.0"


# -- rewrite_agent_toml ------------------------------------------------------


def test_rewrite_agent_toml_preserves_comments_and_other_sections() -> None:
    raw = (
        "# header\n"
        'node_id = "old-dev"  # id comment\n'
        'role = "producer"\n'
        'kind = "usb"\n'
        'name = "Old"\n'
        "open_mode = true\n"
        'state_file = "/var/lib/yoke/state.json"\n'
        "\n"
        "[driver]\n"
        'type = "usbip"\n'
        'host = "10.20.30.1"  # host comment\n'
        "port = 3240\n"
        'busids = ["1-1"]\n'
        "\n"
        "[[extra]]\n"
        'host = "do-not-touch"\n'
    )
    spec = RenameSpec(
        node_id="new-dev",
        name='New "Desk" \\ USB',
        interface="10.20.30.9",
        host="10.20.30.9",
    )
    rewritten = rewrite_agent_toml(raw, spec)
    assert "# header" in rewritten
    assert "# id comment" in rewritten
    assert "# host comment" in rewritten
    assert 'host = "do-not-touch"' in rewritten
    parsed = tomllib.loads(rewritten)
    assert parsed["node_id"] == "new-dev"
    assert parsed["name"] == 'New "Desk" \\ USB'
    assert parsed["interface"] == "10.20.30.9"
    assert parsed["driver"]["host"] == "10.20.30.9"
    assert parsed["extra"] == [{"host": "do-not-touch"}]


def test_rewrite_agent_toml_inserts_missing_top_and_driver_keys() -> None:
    raw = (
        'node_id = "dev-a"\r\n'
        'role = "producer"\r\n'
        'kind = "usb"\r\n'
        "open_mode = true\r\n"
        'state_file = "/var/lib/yoke/state.json"\r\n'
        "\r\n"
        "[driver]\r\n"
        'type = "usbip"\r\n'
        "port = 3240\r\n"
        'busids = ["1-1"]\r\n'
    )
    rewritten = rewrite_agent_toml(
        raw,
        RenameSpec(name="Desk USB", interface="10.20.30.5", host="10.20.30.5"),
    )
    assert "\r\n" in rewritten
    parsed = tomllib.loads(rewritten)
    assert parsed["name"] == "Desk USB"
    assert parsed["interface"] == "10.20.30.5"
    assert parsed["driver"]["host"] == "10.20.30.5"


def test_rewrite_agent_toml_refuses_host_on_non_host_driver() -> None:
    raw = (
        'node_id = "comp-a"\n'
        'role = "consumer"\n'
        'kind = "usb"\n'
        "open_mode = true\n"
        'state_file = "/var/lib/yoke/state.json"\n'
        "\n"
        "[driver]\n"
        'type = "usb-gadget"\n'
        'socket = "/run/yoke-gadget/control.sock"\n'
    )
    with pytest.raises(RenameError, match="--host applies only"):
        rewrite_agent_toml(raw, RenameSpec(host="10.20.30.2"))


def test_rewrite_agent_toml_refuses_inline_driver_multiline_and_bad_toml() -> None:
    inline = (
        'node_id = "dev-a"\n'
        'role = "producer"\n'
        'kind = "usb"\n'
        "open_mode = true\n"
        'state_file = "/var/lib/yoke/state.json"\n'
        'driver = { type = "usbip", host = "10.20.30.1", '
        'port = 3240, busids = ["1-1"] }\n'
    )
    with pytest.raises(RenameError, match="no \\[driver\\] table"):
        rewrite_agent_toml(inline, RenameSpec(host="10.20.30.2"))

    multiline = 'node_id = "a"\nname = """\nmulti\n"""\n'
    with pytest.raises(RenameError, match="multiline"):
        rewrite_agent_toml(multiline, RenameSpec(name="Single"))

    with pytest.raises(RenameError, match="invalid TOML"):
        rewrite_agent_toml("not = [valid\n", RenameSpec(name="Ok"))


# -- rename_local ------------------------------------------------------------


def test_rename_local_consumer_preserves_state_and_restarts(tmp_path: Path) -> None:
    cfg_path, state_path = _make_endpoint(tmp_path, role="consumer")
    svc = FakeRenameService(active=True)

    code, result = rename_local(
        cfg_path,
        RenameSpec(
            node_id="new-computer",
            name="New Computer",
            interface="10.20.30.11",
        ),
        service=svc,
    )

    assert code == 0
    assert result["restarted"] is True
    assert result["changed"] == ["interface", "name", "node_id"]
    assert result["before"]["node_id"] == "old-computer"
    assert result["after"]["node_id"] == "new-computer"
    assert svc.calls == ["is_active", "stop", "start", "healthy"]

    loaded = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert loaded["node_id"] == "new-computer"
    assert loaded["name"] == "New Computer"
    assert loaded["interface"] == "10.20.30.11"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640

    persisted = statefile.load(state_path)
    assert persisted.seq == 1_700_000_000_000
    assert persisted.pairing == Pairing("old-device", (2, "op-existing"))


def test_rename_local_producer_updates_host_and_starts_stopped_service(
    tmp_path: Path,
) -> None:
    cfg_path, _ = _make_endpoint(tmp_path, role="producer")
    svc = FakeRenameService(active=False)

    code, result = rename_local(
        cfg_path,
        RenameSpec(
            node_id="new-device",
            name="New Device",
            interface="10.20.30.25",
            host="10.20.30.25",
        ),
        service=svc,
    )

    assert code == 0
    assert result["after"]["host"] == "10.20.30.25"
    assert result["after"]["interface"] == "10.20.30.25"
    assert svc.calls == ["is_active", "start", "healthy"]


def test_rename_local_supports_symlinked_etc_yoke_parent_dir(tmp_path: Path) -> None:
    """ZERO 3E Buildroot appliances mount /etc/yoke as a symlink to /data/etc/yoke."""
    data_etc = tmp_path / "data" / "etc" / "yoke"
    var_dir = tmp_path / "var"
    data_etc.mkdir(parents=True)
    var_dir.mkdir(parents=True)
    etc_link = tmp_path / "etc-yoke"
    etc_link.symlink_to(data_etc)

    psk = _write_psk(data_etc / "psk")
    state_path = var_dir / "state.json"
    cfg_real = data_etc / "agent.toml"
    cfg_real.write_text(
        CONSUMER_TOML.format(psk=psk, state=state_path), encoding="utf-8"
    )
    cfg_real.chmod(0o640)
    statefile.save(
        state_path,
        PersistedState(
            seq=1_700_000_000_000, pairing=Pairing("old-device", (1, "op-a"))
        ),
    )

    code, result = rename_local(
        etc_link / "agent.toml",
        RenameSpec(node_id="appliance-renamed", name="Appliance Renamed"),
        restart=False,
    )
    assert code == 0
    assert result["after"]["node_id"] == "appliance-renamed"
    assert tomllib.loads(cfg_real.read_text(encoding="utf-8"))["node_id"] == (
        "appliance-renamed"
    )


def test_rename_local_clear_pairing_with_and_without_node_id_change(
    tmp_path: Path,
) -> None:
    cfg_path, state_path = _make_endpoint(
        tmp_path, role="consumer", seq=1_700_000_123_456, version=(4, "op-prev")
    )

    # Same node_id: version count must advance with a fresh author so anti-entropy wins.
    code, result = rename_local(
        cfg_path,
        RenameSpec(clear_pairing=True),
        restart=False,
        author_factory=lambda: "op-fresh-author",
    )
    assert code == 0
    assert result["changed"] == ["pairing"]
    persisted = statefile.load(state_path)
    assert persisted.seq == 1_700_000_123_456
    assert persisted.pairing == Pairing(None, (5, "op-fresh-author"))

    # New node_id: fresh identity resets pairing version to VERSION_ZERO, keeps seq.
    statefile.save(
        state_path,
        PersistedState(
            seq=1_700_000_999_000, pairing=Pairing("old-device", (7, "op-a"))
        ),
    )
    code, result = rename_local(
        cfg_path,
        RenameSpec(node_id="fresh-computer", clear_pairing=True),
        restart=False,
    )
    assert code == 0
    persisted = statefile.load(state_path)
    assert persisted.seq == 1_700_000_999_000
    assert persisted.pairing == Pairing(None, VERSION_ZERO)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600


def test_rename_local_guards_self_pair_producer_clear_missing_state_and_symlinks(
    tmp_path: Path,
) -> None:
    cfg_path, state_path = _make_endpoint(
        tmp_path, role="consumer", paired_producer="target-id"
    )
    with pytest.raises(RenameError, match="self-pair"):
        rename_local(cfg_path, RenameSpec(node_id="target-id"), restart=False)

    prod_cfg, _ = _make_endpoint(tmp_path / "prod", role="producer")
    with pytest.raises(RenameError, match="consumer endpoint"):
        rename_local(prod_cfg, RenameSpec(clear_pairing=True), restart=False)

    no_state_cfg, no_state_path = _make_endpoint(
        tmp_path / "nostate", role="consumer", with_state=False
    )
    with pytest.raises(RenameError, match="state file does not exist"):
        rename_local(no_state_cfg, RenameSpec(clear_pairing=True), restart=False)
    code, result = rename_local(
        no_state_cfg, RenameSpec(node_id="renamed-nostate"), restart=False
    )
    assert code == 0
    assert result["after"]["pairing"] is None
    assert not no_state_path.exists()

    link_cfg = tmp_path / "link.toml"
    link_cfg.symlink_to(cfg_path)
    with pytest.raises(RenameError, match="symbolic link"):
        rename_local(link_cfg, RenameSpec(name="Nope"), restart=False)

    state_path.unlink()
    other = tmp_path / "other.json"
    other.write_text("{}", encoding="utf-8")
    state_path.symlink_to(other)
    with pytest.raises(RenameError):
        rename_local(cfg_path, RenameSpec(name="Nope"), restart=False)


def test_rename_local_dry_run_makes_no_writes_and_touches_no_service(
    tmp_path: Path,
) -> None:
    cfg_path, state_path = _make_endpoint(tmp_path, role="consumer")
    original_cfg = cfg_path.read_bytes()
    original_state = state_path.read_bytes()
    etc_entries = sorted(p.name for p in cfg_path.parent.iterdir())
    svc = FakeRenameService(active=True)

    code, result = rename_local(
        cfg_path,
        RenameSpec(node_id="dry-computer", clear_pairing=True),
        service=svc,
        dry_run=True,
    )

    assert code == 0
    assert result["dry_run"] is True
    assert result["restarted"] is False
    assert result["after"]["node_id"] == "dry-computer"
    assert result["after"]["pairing"]["producer"] is None
    assert svc.calls == []
    assert cfg_path.read_bytes() == original_cfg
    assert state_path.read_bytes() == original_state
    assert sorted(p.name for p in cfg_path.parent.iterdir()) == etc_entries


def test_rename_local_no_restart_refuses_locked_running_agent(tmp_path: Path) -> None:
    cfg_path, state_path = _make_endpoint(tmp_path, role="consumer")
    with statefile.lock(state_path), pytest.raises(RenameError, match="already in use"):
        rename_local(cfg_path, RenameSpec(name="Blocked"), restart=False)


def test_rename_local_rolls_back_config_and_state_on_health_failure(
    tmp_path: Path,
) -> None:
    cfg_path, state_path = _make_endpoint(tmp_path, role="consumer")
    original_cfg = cfg_path.read_bytes()
    original_state = state_path.read_bytes()
    svc = FakeRenameService(active=True, fail_healths=[True, False])

    code, result = rename_local(
        cfg_path,
        RenameSpec(node_id="bad-computer", clear_pairing=True),
        service=svc,
    )

    assert code == 3
    assert result["rolled_back"] is True
    assert cfg_path.read_bytes() == original_cfg
    assert state_path.read_bytes() == original_state
    assert svc.calls == [
        "is_active",
        "stop",
        "start",
        "healthy",
        "stop",
        "start",
        "healthy",
    ]


def test_rename_local_rollback_does_not_start_previously_stopped_service(
    tmp_path: Path,
) -> None:
    cfg_path, _ = _make_endpoint(tmp_path, role="producer")
    original_cfg = cfg_path.read_bytes()
    svc = FakeRenameService(active=False, fail_starts=[True])

    code, result = rename_local(cfg_path, RenameSpec(node_id="bad-dev"), service=svc)

    assert code == 3
    assert result["rolled_back"] is True
    assert cfg_path.read_bytes() == original_cfg
    assert svc.calls == ["is_active", "start", "stop"]


def test_rename_local_reports_recovery_required_when_rollback_fails(
    tmp_path: Path,
) -> None:
    cfg_path, _ = _make_endpoint(tmp_path, role="consumer")
    svc = FakeRenameService(active=True, fail_starts=[True, True])

    code, result = rename_local(
        cfg_path, RenameSpec(node_id="broken-computer"), service=svc
    )

    assert code == 4
    assert result["rolled_back"] is False
    assert result["recovery_required"] is True


def test_systemd_rename_service_contract() -> None:
    with pytest.raises(RenameError, match="invalid systemd service"):
        SystemdRenameService(FakeCommandRunner([]), unit="not-a-service")

    pauses: list[float] = []
    runner = FakeCommandRunner(
        [
            RunResult(0, ""),
            RunResult(0, ""),
            RunResult(0, ""),
            RunResult(0, ""),
            RunResult(0, ""),
            RunResult(0, ""),
        ]
    )
    svc = SystemdRenameService(runner, unit="yoked.service", pause=pauses.append)
    assert svc.is_active() is True
    svc.stop()
    svc.start()
    svc.healthy()
    assert pauses == [1, 1]
    assert [call[0][1] for call in runner.calls] == [
        "is-active",
        "stop",
        "start",
        "is-active",
        "is-active",
        "is-active",
    ]


# -- remote_rename and remote_upgrade ----------------------------------------


def test_remote_rename_invokes_ssh_with_quoted_args_and_propagates_code() -> None:
    payload = {
        "schema_version": 1,
        "action": "rename",
        "dry_run": False,
        "before": {"node_id": "old-dev"},
        "after": {"node_id": "new-dev"},
        "changed": ["name", "node_id"],
        "restarted": True,
    }
    runner = FakeCommandRunner([RunResult(0, json.dumps(payload) + "\n")])
    code, result = remote_rename(
        "operator@10.20.30.2",
        RenameSpec(
            node_id="new-dev",
            name="Lounge USB (Main)",
            interface="10.20.30.2",
            host="10.20.30.2",
            clear_pairing=True,
        ),
        ssh_options=["BatchMode=yes", "ConnectTimeout=5"],
        runner=runner,
    )
    assert code == 0
    assert result["target"] == "operator@10.20.30.2"
    assert len(runner.calls) == 1
    argv, _ = runner.calls[0]
    assert argv[:7] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "--",
        "operator@10.20.30.2",
    ]
    remote_cmd = argv[7]
    assert remote_cmd.startswith(
        "sudo /opt/yoke/current/venv/bin/python -m yoke.cli rename "
    )
    assert "'Lounge USB (Main)'" in remote_cmd
    assert "--clear-pairing" in remote_cmd
    assert "--host 10.20.30.2" in remote_cmd


def test_remote_rename_rejects_bad_targets_options_and_paths() -> None:
    spec = RenameSpec(node_id="valid-id")
    for bad_target in ("-oProxyCommand=id", "user@host;id", "", "a b"):
        with pytest.raises(RenameError, match="invalid SSH target"):
            remote_rename(bad_target, spec, runner=FakeCommandRunner([]))
    with pytest.raises(RenameError, match="invalid SSH option"):
        remote_rename(
            "operator@10.20.30.2",
            spec,
            ssh_options=["BatchMode=yes\nBad=1"],
            runner=FakeCommandRunner([]),
        )
    with pytest.raises(RenameError, match="invalid remote config path"):
        remote_rename(
            "operator@10.20.30.2",
            spec,
            config_path=Path("relative/agent.toml"),
            runner=FakeCommandRunner([]),
        )
    with pytest.raises(RenameError, match="invalid remote root path"):
        remote_rename(
            "operator@10.20.30.2",
            spec,
            root=Path("/opt/yoke/../etc"),
            runner=FakeCommandRunner([]),
        )


def test_remote_upgrade_verifies_bundle_before_touching_network(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r1.tar"
    build_bundle(wheel, "2026.11.28-r1", artifact)
    runner = FakeCommandRunner([])

    with pytest.raises(RenameError, match="SHA-256"):
        remote_upgrade(
            "operator@10.20.30.2",
            artifact,
            "0" * 64,
            runner=runner,
        )
    assert runner.calls == []


def test_remote_upgrade_dry_run_checks_status_without_uploading(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r1.tar"
    built = build_bundle(wheel, "2026.11.28-r1", artifact)
    digest = str(built["sha256"])
    runner = FakeCommandRunner(
        [
            RunResult(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "current": "initial",
                        "releases": ["initial"],
                        "state": {"phase": "idle"},
                    }
                ),
            )
        ]
    )

    code, result = remote_upgrade(
        "operator@10.20.30.2",
        artifact,
        digest,
        dry_run=True,
        use_sudo=False,
        runner=runner,
    )
    assert code == 0
    assert result["dry_run"] is True
    assert result["release"] == "2026.11.28-r1"
    assert len(runner.calls) == 1
    assert runner.calls[0][0][0] == "ssh"
    assert "sudo" not in runner.calls[0][0][-1]
    assert "status" in runner.calls[0][0][-1]


def test_remote_upgrade_transfers_stages_activates_and_cleans_up(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r1.tar"
    built = build_bundle(wheel, "2026.11.28-r1", artifact)
    digest = str(built["sha256"])

    stage_out = json.dumps(
        {"schema_version": 1, "current": "initial", "state": {"phase": "staged"}}
    )
    act_out = json.dumps(
        {
            "schema_version": 1,
            "current": "2026.11.28-r1",
            "state": {"phase": "healthy", "detail": ""},
        }
    )
    runner = FakeCommandRunner(
        [
            RunResult(0, ""),
            RunResult(0, stage_out),
            RunResult(0, act_out),
            RunResult(0, ""),
        ]
    )

    code, result = remote_upgrade(
        "operator@10.20.30.2",
        artifact,
        digest,
        ssh_options=["BatchMode=yes"],
        runner=runner,
    )
    assert code == 0
    assert result["step"] == "activate"
    assert result["remote"]["state"]["phase"] == "healthy"
    assert [c[0][0] for c in runner.calls] == ["scp", "ssh", "ssh", "ssh"]
    remote_tmp = f"/var/tmp/yoke-2026.11.28-r1-{digest[:12]}.tar"
    assert runner.calls[0][0][-1] == f"operator@10.20.30.2:{remote_tmp}"
    assert f"stage {remote_tmp} --sha256 {digest}" in runner.calls[1][0][-1]
    assert "activate 2026.11.28-r1" in runner.calls[2][0][-1]
    assert runner.calls[3][0][-1] == f"rm -f -- {remote_tmp}"


def test_remote_upgrade_propagates_rollback_and_still_cleans_up(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r2.tar"
    built = build_bundle(wheel, "2026.11.28-r2", artifact)
    digest = str(built["sha256"])

    stage_out = json.dumps({"schema_version": 1, "state": {"phase": "staged"}})
    act_out = json.dumps(
        {
            "schema_version": 1,
            "current": "initial",
            "state": {"phase": "rolled-back", "detail": "activation failed"},
        }
    )
    runner = FakeCommandRunner(
        [
            RunResult(0, ""),
            RunResult(0, stage_out),
            RunResult(3, act_out),
            RunResult(0, ""),
        ]
    )

    code, result = remote_upgrade(
        "operator@10.20.30.2", artifact, digest, runner=runner
    )
    assert code == 3
    assert result["remote"]["state"]["phase"] == "rolled-back"
    assert runner.calls[-1][0][-1].startswith("rm -f -- /var/tmp/yoke-")


def test_remote_upgrade_cleans_up_even_when_stage_raises(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "build")
    artifact = tmp_path / "yoke-2026.11.28-r3.tar"
    built = build_bundle(wheel, "2026.11.28-r3", artifact)
    digest = str(built["sha256"])

    runner = FakeCommandRunner(
        [
            RunResult(0, ""),
            UpdateError("ssh timed out"),
            RunResult(0, ""),
        ]
    )
    with pytest.raises(RenameError, match="ssh timed out"):
        remote_upgrade("operator@10.20.30.2", artifact, digest, runner=runner)
    assert len(runner.calls) == 3
    assert runner.calls[2][0][-1].startswith("rm -f -- /var/tmp/yoke-")


# -- CLI integration and formatting ------------------------------------------


def test_cli_rename_local_and_json_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path, _ = _make_endpoint(tmp_path, role="consumer")

    rc = cli.main(
        [
            "rename",
            "--config",
            str(cfg_path),
            "--node-id",
            "cli-renamed",
            "--name",
            "CLI Renamed",
            "--no-restart",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["after"]["node_id"] == "cli-renamed"
    assert out["restarted"] is False

    rc = cli.main(["rename", "--config", str(cfg_path), "--json"])
    assert rc == 2
    captured = capsys.readouterr()
    err_payload = json.loads(captured.out)
    assert err_payload["exit_code"] == 2
    assert "specify at least one" in captured.err


def test_cli_rename_ssh_and_upgrade_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from yoke import rename as rename_mod

    seen: list[tuple[str, object]] = []

    def fake_remote_rename(target: str, spec: RenameSpec, **kwargs: object):
        seen.append(("rename", (target, spec, kwargs)))
        return 0, {
            "schema_version": 1,
            "action": "rename",
            "dry_run": True,
            "target": target,
            "before": {"node_id": "a"},
            "after": {"node_id": spec.node_id},
            "changed": ["node_id"],
            "restarted": False,
        }

    def fake_remote_upgrade(target: str, artifact: Path, sha256: str, **kwargs: object):
        seen.append(("upgrade", (target, artifact, sha256, kwargs)))
        return 0, {
            "schema_version": 1,
            "action": "upgrade",
            "dry_run": False,
            "target": target,
            "release": "2026.11.28-r1",
            "remote": {"state": {"phase": "healthy", "detail": ""}},
        }

    monkeypatch.setattr(rename_mod, "remote_rename", fake_remote_rename)
    monkeypatch.setattr(rename_mod, "remote_upgrade", fake_remote_upgrade)

    rc = cli.main(
        [
            "rename",
            "--ssh",
            "operator@10.20.30.2",
            "--node-id",
            "usb-a",
            "--dry-run",
        ]
    )
    assert rc == 0
    assert "dry-run: renamed on operator@10.20.30.2" in capsys.readouterr().out

    artifact = tmp_path / "rel.tar"
    rc = cli.main(
        [
            "upgrade",
            "operator@10.20.30.2",
            "--artifact",
            str(artifact),
            "--sha256",
            "a" * 64,
        ]
    )
    assert rc == 0
    assert "upgrade operator@10.20.30.2 -> 2026.11.28-r1: healthy" in (
        capsys.readouterr().out
    )
    assert [kind for kind, _ in seen] == ["rename", "upgrade"]


def test_formatters_cover_all_outcomes() -> None:
    assert "no changes" in format_rename_text(
        {"dry_run": True, "after": {"node_id": "a"}, "changed": []}
    )
    assert "rolled back" in format_rename_text(
        {"rolled_back": True, "error": "boom", "target": "op@10.20.30.2"}
    )
    assert "rollback failed" in format_rename_text(
        {"recovery_required": True, "error": "double boom"}
    )
    assert "would upgrade" in format_upgrade_text(
        {
            "dry_run": True,
            "target": "op@10.20.30.2",
            "release": "v2",
            "remote_status": {"current": "v1"},
        }
    )
    assert "rolled-back (failed)" in format_upgrade_text(
        {
            "dry_run": False,
            "target": "op@10.20.30.2",
            "release": "v2",
            "remote": {"state": {"phase": "rolled-back", "detail": "failed"}},
        }
    )
