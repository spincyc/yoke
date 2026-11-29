"""Operator-controlled endpoint rename and over-SSH upgrade helpers (ADR 0018).

Keeps the Linux trust boundary intact: local renames run with host
administration permission (never over YWP/1 multicast) and preserve
``/opt/yoke/updater.py``'s isolation from ``/etc/yoke`` and ``/var/lib/yoke``.
Remote operations compose standard OpenSSH/SFTP (``scp`` and ``ssh``) with
bounded argv-only subprocesses and no shell interpolation.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import stat
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from yoke import config, statefile
from yoke.core.types import (
    CONTROL_GROUP,
    CONTROL_PORT,
    NODE_ID_RE,
    VERSION_ZERO,
    Pairing,
    PersistedState,
    Role,
)
from yoke.drivers.factory import build_driver
from yoke.net.mcast import validate_multicast
from yoke.update import (
    CommandRunner,
    RunResult,
    SubprocessRunner,
    UpdateError,
    verify_bundle,
)

MAX_CONFIG_BYTES = 64 * 1024
DEFAULT_CONFIG = Path("/etc/yoke/agent.toml")
DEFAULT_ROOT = Path("/opt/yoke")
DEFAULT_SERVICE = "yoked.service"
DEFAULT_SYSTEMCTL = "/usr/bin/systemctl"
_SERVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\.service\Z")
_HOST_RE = re.compile(r"[A-Za-z0-9._:%\[\]-]{1,253}\Z")
_TARGET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:%\[\]-]{0,255}\Z")
_KEY_LINE_RE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$")
_TABLE_HEADER_RE = re.compile(r"^\s*\[{1,2}\s*([^\[\]]+?)\s*\]{1,2}\s*(?:#.*)?$")
_TRIPLE_QUOTE = ('"""', "'''")


class RenameError(ValueError):
    """A rejected or failed rename or remote-administration operation."""


@dataclass(frozen=True)
class RenameSpec:
    """Validated set of fields to update on an endpoint."""

    node_id: str | None = None
    name: str | None = None
    interface: str | None = None
    host: str | None = None
    clear_pairing: bool = False

    def __post_init__(self) -> None:
        if (
            self.node_id is None
            and self.name is None
            and self.interface is None
            and self.host is None
            and not self.clear_pairing
        ):
            raise RenameError(
                "specify at least one of --node-id, --name, --interface, "
                "--host, or --clear-pairing"
            )
        if self.node_id is not None and not NODE_ID_RE.fullmatch(self.node_id):
            raise RenameError(f"invalid node_id: {self.node_id!r}")
        if self.name is not None and (
            not self.name
            or len(self.name) > 64
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in self.name)
        ):
            raise RenameError(
                "name must be 1 to 64 printable characters without control chars"
            )
        if self.interface is not None:
            try:
                addr = ipaddress.IPv4Address(self.interface)
            except ValueError as exc:
                raise RenameError(
                    f"interface must be an IPv4 address: {self.interface!r}"
                ) from exc
            if addr.is_multicast:
                raise RenameError(
                    f"interface must not be a multicast address: {self.interface!r}"
                )
            try:
                validate_multicast(CONTROL_GROUP, CONTROL_PORT, interface=str(addr))
            except ValueError as exc:
                raise RenameError(f"invalid interface: {exc}") from exc
        if self.host is not None and (
            not _HOST_RE.fullmatch(self.host) or self.host.startswith("-")
        ):
            raise RenameError(f"invalid driver host: {self.host!r}")


class ServiceController(Protocol):
    def is_active(self) -> bool: ...
    def stop(self) -> None: ...
    def start(self) -> None: ...
    def healthy(self) -> None: ...


@dataclass
class SystemdRenameService:
    """Bounded systemd controller for stopping, restarting, and checking yoked."""

    runner: CommandRunner
    unit: str = DEFAULT_SERVICE
    systemctl: str = DEFAULT_SYSTEMCTL
    pause: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if not _SERVICE_RE.fullmatch(self.unit):
            raise RenameError(f"invalid systemd service name: {self.unit!r}")

    def _run(self, args: Sequence[str], *, timeout: float) -> RunResult:
        try:
            return self.runner.run([self.systemctl, *args], timeout=timeout)
        except UpdateError as exc:
            raise RenameError(str(exc)) from exc

    def _checked(self, args: Sequence[str], *, timeout: float) -> str:
        result = self._run(args, timeout=timeout)
        if result.returncode != 0:
            raise RenameError(
                f"systemctl {args[0]} failed ({result.returncode}): "
                f"{result.output[-1024:].strip()}"
            )
        return result.output

    def is_active(self) -> bool:
        return (
            self._run(["is-active", "--quiet", self.unit], timeout=10).returncode == 0
        )

    def stop(self) -> None:
        self._checked(["stop", self.unit], timeout=100)

    def start(self) -> None:
        self._checked(["start", self.unit], timeout=100)

    def healthy(self) -> None:
        for index in range(3):
            if index:
                self.pause(1)
            self._checked(["is-active", "--quiet", self.unit], timeout=10)


@dataclass(frozen=True)
class _FileSnapshot:
    data: bytes
    mode: int
    uid: int
    gid: int


def _read_regular(path: Path, *, max_bytes: int) -> _FileSnapshot:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise RenameError(f"cannot read regular file {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RenameError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise RenameError(f"file exceeds {max_bytes} bytes: {path}")
        return _FileSnapshot(
            data=data,
            mode=stat.S_IMODE(info.st_mode),
            uid=info.st_uid,
            gid=info.st_gid,
        )
    finally:
        os.close(fd)


def _sync_directory(path: Path) -> None:
    # Allow a symlinked config directory (e.g. /etc/yoke -> /data/etc/yoke on
    # read-only A/B appliances); the target regular file itself is still checked
    # with O_NOFOLLOW.
    resolved = path.resolve(strict=True)
    fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes, *, mode: int, uid: int, gid: int) -> None:
    try:
        existing = path.lstat()
    except FileNotFoundError as exc:
        raise RenameError(f"refusing to create absent file: {path}") from exc
    if not stat.S_ISREG(existing.st_mode):
        raise RenameError(f"not a regular file: {path}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        try:
            os.fchmod(fd, mode)
            if os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            written = 0
            while written < len(data):
                count = os.write(fd, data[written:])
                if count <= 0:
                    raise OSError("short write")
                written += count
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, path)
        _sync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _split_inline_comment(raw_value: str) -> tuple[str, str]:
    """Separate a single-line TOML value from any trailing comment."""
    in_double = False
    in_single = False
    escaped = False
    for index, ch in enumerate(raw_value):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            value = raw_value[:index].rstrip()
            spacer = raw_value[len(value) : index]
            return value, spacer + raw_value[index:]
    return raw_value.rstrip(), ""


def rewrite_agent_toml(text: str, spec: RenameSpec) -> str:
    """Update targeted keys in an agent TOML document while preserving layout.

    Round-trips through :mod:`tomllib` so only the requested keys may change.
    """
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RenameError(f"invalid TOML configuration: {exc}") from exc

    top_updates: dict[str, str] = {}
    if spec.node_id is not None:
        top_updates["node_id"] = spec.node_id
    if spec.name is not None:
        top_updates["name"] = spec.name
    if spec.interface is not None:
        top_updates["interface"] = spec.interface

    driver_updates: dict[str, str] = {}
    if spec.host is not None:
        raw_driver = before.get("driver")
        if not isinstance(raw_driver, dict):
            raise RenameError("configuration has no [driver] table for --host")
        if "host" not in raw_driver and not (
            before.get("role") == Role.PRODUCER.value
            and raw_driver.get("type") == "usbip"
        ):
            raise RenameError(
                "--host applies only to a driver that uses driver.host "
                "(such as a usbip producer)"
            )
        driver_updates["host"] = spec.host

    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_newline = text.endswith("\n")
    lines = text.splitlines()

    section: str | None = None
    first_table_index: int | None = None
    driver_table_end: int | None = None
    replaced_top: set[str] = set()
    replaced_driver: set[str] = set()
    updated_lines: list[str] = []

    for line in lines:
        header = _TABLE_HEADER_RE.match(line)
        if header is not None:
            if section == "driver" and driver_table_end is None:
                driver_table_end = len(updated_lines)
            section = header.group(1).strip()
            if first_table_index is None:
                first_table_index = len(updated_lines)
            updated_lines.append(line)
            continue

        match = _KEY_LINE_RE.match(line)
        if match is not None and section in (None, "driver"):
            indent, key, eq, raw_rhs = match.groups()
            target_map = top_updates if section is None else driver_updates
            seen_set = replaced_top if section is None else replaced_driver
            if key in target_map:
                value_part, comment = _split_inline_comment(raw_rhs)
                if any(value_part.startswith(q) for q in _TRIPLE_QUOTE):
                    raise RenameError(
                        f"cannot safely rewrite multiline string for key {key!r}"
                    )
                updated_lines.append(
                    f"{indent}{key}{eq}{_toml_string(target_map[key])}{comment}"
                )
                seen_set.add(key)
                continue

        updated_lines.append(line)

    if section == "driver" and driver_table_end is None:
        driver_table_end = len(updated_lines)

    missing_top = [
        f"{key} = {_toml_string(value)}"
        for key, value in top_updates.items()
        if key not in replaced_top
    ]
    if missing_top:
        insert_at = (
            first_table_index if first_table_index is not None else len(updated_lines)
        )
        while insert_at > 0 and updated_lines[insert_at - 1].strip() == "":
            insert_at -= 1
        updated_lines[insert_at:insert_at] = missing_top
        if driver_table_end is not None and insert_at <= driver_table_end:
            driver_table_end += len(missing_top)

    missing_driver = [
        f"{key} = {_toml_string(value)}"
        for key, value in driver_updates.items()
        if key not in replaced_driver
    ]
    if missing_driver:
        if driver_table_end is None:
            raise RenameError("configuration has no [driver] table for --host")
        insert_at = driver_table_end
        while insert_at > 0 and updated_lines[insert_at - 1].strip() == "":
            insert_at -= 1
        updated_lines[insert_at:insert_at] = missing_driver

    rewritten = newline.join(updated_lines) + (newline if trailing_newline else "")
    try:
        after = tomllib.loads(rewritten)
    except tomllib.TOMLDecodeError as exc:
        raise RenameError(f"rewritten TOML failed validation: {exc}") from exc

    expected = dict(before)
    for key, value in top_updates.items():
        expected[key] = value
    if driver_updates:
        driver_copy = dict(before["driver"])
        for key, value in driver_updates.items():
            driver_copy[key] = value
        expected["driver"] = driver_copy
    if after != expected:
        raise RenameError("rewritten TOML changed unexpected keys")
    return rewritten


def _load_validated_config(rewritten_text: str) -> config.AgentConfig:
    """Validate rewritten TOML through ``yoke.config.load`` and ``build_driver``."""
    fd, tmp_name = tempfile.mkstemp(prefix=".yoke-rename-check-", suffix=".toml")
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, rewritten_text.encode("utf-8"))
        finally:
            os.close(fd)
        cfg = config.load(tmp_path)
        build_driver(cfg)
        return cfg
    except config.ConfigError as exc:
        raise RenameError(f"resulting configuration is invalid: {exc}") from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp_path.unlink()


@contextlib.contextmanager
def _lock_state(state_path: Path, snapshot: _FileSnapshot) -> Iterator[None]:
    """Acquire ``statefile.lock`` without leaving a root-owned sidecar lock file."""
    lock_path = state_path.with_name(state_path.name + ".lock")
    existed_before = lock_path.exists() or lock_path.is_symlink()
    with statefile.lock(state_path):
        if not existed_before and os.geteuid() == 0:
            os.chown(
                lock_path,
                snapshot.uid,
                snapshot.gid,
                follow_symlinks=False,
            )
        yield


def _new_author() -> str:
    return "op-" + secrets.token_hex(14)


def _plan_state_update(
    old_cfg: config.AgentConfig,
    new_cfg: config.AgentConfig,
    state: PersistedState,
    *,
    clear_pairing: bool,
    author_factory: Callable[[], str] = _new_author,
) -> PersistedState | None:
    """Return a replacement :class:`PersistedState`, or ``None`` if unchanged."""
    id_changed = new_cfg.node.node_id != old_cfg.node.node_id
    if clear_pairing and old_cfg.node.role is not Role.CONSUMER:
        raise RenameError("--clear-pairing applies only to a consumer endpoint")
    if clear_pairing:
        if id_changed:
            # Fresh node_id has no peer anti-entropy history; keep seq monotonic.
            return PersistedState(seq=state.seq, pairing=Pairing(None, VERSION_ZERO))
        next_count = state.pairing.version[0] + 1
        return PersistedState(
            seq=state.seq,
            pairing=Pairing(None, (next_count, author_factory())),
        )
    if (
        old_cfg.node.role is Role.CONSUMER
        and state.pairing.producer == new_cfg.node.node_id
    ):
        raise RenameError(
            f"new node_id {new_cfg.node.node_id!r} matches the consumer's "
            "currently paired producer (self-pair); pass --clear-pairing"
        )
    return None


def _summary(cfg: config.AgentConfig, state: PersistedState | None) -> dict[str, Any]:
    driver_host = cfg.driver.get("host")
    return {
        "node_id": cfg.node.node_id,
        "name": cfg.node.name,
        "role": cfg.node.role.value,
        "kind": cfg.node.kind.value,
        "interface": cfg.interface,
        "host": driver_host if isinstance(driver_host, str) else None,
        "pairing": (
            None
            if state is None
            else {
                "producer": state.pairing.producer,
                "version": list(state.pairing.version),
            }
        ),
    }


def rename_local(
    config_path: Path,
    spec: RenameSpec,
    *,
    service: ServiceController | None = None,
    restart: bool = True,
    dry_run: bool = False,
    author_factory: Callable[[], str] = _new_author,
) -> tuple[int, dict[str, Any]]:
    """Atomically update an endpoint's identity/address config and restart it.

    Returns ``(exit_code, result_dict)``:
      - ``0``: applied and healthy (or dry-run validated)
      - ``3``: start/health failed and original config/state were rolled back
      - ``4``: rollback itself failed; operator recovery required
    """
    config_path = config_path.absolute()
    if config_path.is_symlink():
        raise RenameError(f"config must not be a symbolic link: {config_path}")
    snapshot = _read_regular(config_path, max_bytes=MAX_CONFIG_BYTES)
    try:
        original_text = snapshot.data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RenameError(f"config must be UTF-8: {config_path}") from exc

    try:
        old_cfg = config.load(config_path)
    except config.ConfigError as exc:
        raise RenameError(str(exc)) from exc

    rewritten_text = rewrite_agent_toml(original_text, spec)
    new_cfg = _load_validated_config(rewritten_text)

    state_path = old_cfg.state_file
    state_snapshot: _FileSnapshot | None = None
    old_state: PersistedState | None = None
    new_state: PersistedState | None = None
    if state_path.exists() or state_path.is_symlink():
        try:
            old_state = statefile.load(state_path, allow_missing=False)
        except statefile.StateError as exc:
            raise RenameError(str(exc)) from exc
        state_snapshot = _read_regular(state_path, max_bytes=statefile.MAX_STATE_BYTES)
        new_state = _plan_state_update(
            old_cfg,
            new_cfg,
            old_state,
            clear_pairing=spec.clear_pairing,
            author_factory=author_factory,
        )
    elif spec.clear_pairing:
        raise RenameError(
            f"cannot clear pairing: state file does not exist ({state_path})"
        )

    before_info = _summary(old_cfg, old_state)
    after_info = _summary(new_cfg, new_state if new_state is not None else old_state)
    changed_fields = sorted(
        key for key in before_info if before_info[key] != after_info[key]
    )

    if dry_run:
        return 0, {
            "schema_version": 1,
            "action": "rename",
            "dry_run": True,
            "config": str(config_path),
            "before": before_info,
            "after": after_info,
            "changed": changed_fields,
            "restarted": False,
        }

    if restart and service is None:
        raise RenameError("service controller is required when restart is enabled")

    was_active = False
    if restart and service is not None:
        was_active = service.is_active()
        if was_active:
            service.stop()

    rewritten_bytes = rewritten_text.encode("utf-8")
    new_state_bytes = (
        json.dumps(new_state.to_json(), sort_keys=True).encode("utf-8")
        if new_state is not None
        else None
    )

    # Hold the agent state lock while replacing files on disk, then release it
    # before starting yoked so the restarted agent can acquire its own lease.
    lock_cm = (
        _lock_state(state_path, state_snapshot)
        if state_snapshot is not None
        else contextlib.nullcontext()
    )
    wrote_config = False
    wrote_state = False
    try:
        with lock_cm:
            _atomic_write(
                config_path,
                rewritten_bytes,
                mode=snapshot.mode,
                uid=snapshot.uid,
                gid=snapshot.gid,
            )
            wrote_config = True
            if new_state_bytes is not None and state_snapshot is not None:
                _atomic_write(
                    state_path,
                    new_state_bytes,
                    mode=state_snapshot.mode,
                    uid=state_snapshot.uid,
                    gid=state_snapshot.gid,
                )
                wrote_state = True
    except Exception as exc:
        if wrote_config:
            with contextlib.suppress(Exception):
                _atomic_write(
                    config_path,
                    snapshot.data,
                    mode=snapshot.mode,
                    uid=snapshot.uid,
                    gid=snapshot.gid,
                )
        if was_active and restart and service is not None:
            with contextlib.suppress(Exception):
                service.start()
        raise RenameError(f"failed to write updated configuration: {exc}") from exc

    if restart and service is not None:
        try:
            service.start()
            service.healthy()
        except Exception as exc:
            # Automatic rollback: stop candidate, restore original config/state,
            # and restart if the unit had been running beforehand.
            try:
                with contextlib.suppress(Exception):
                    service.stop()
                rollback_lock = (
                    _lock_state(state_path, state_snapshot)
                    if state_snapshot is not None
                    else contextlib.nullcontext()
                )
                with rollback_lock:
                    _atomic_write(
                        config_path,
                        snapshot.data,
                        mode=snapshot.mode,
                        uid=snapshot.uid,
                        gid=snapshot.gid,
                    )
                    if wrote_state and state_snapshot is not None:
                        _atomic_write(
                            state_path,
                            state_snapshot.data,
                            mode=state_snapshot.mode,
                            uid=state_snapshot.uid,
                            gid=state_snapshot.gid,
                        )
                if was_active:
                    service.start()
                    service.healthy()
            except Exception as rb_exc:
                return 4, {
                    "schema_version": 1,
                    "action": "rename",
                    "dry_run": False,
                    "config": str(config_path),
                    "before": before_info,
                    "after": after_info,
                    "changed": changed_fields,
                    "rolled_back": False,
                    "recovery_required": True,
                    "error": f"restart failed ({exc}); rollback failed ({rb_exc})",
                }
            return 3, {
                "schema_version": 1,
                "action": "rename",
                "dry_run": False,
                "config": str(config_path),
                "before": before_info,
                "after": after_info,
                "changed": changed_fields,
                "rolled_back": True,
                "error": f"restarted service failed health check: {exc}",
            }

    return 0, {
        "schema_version": 1,
        "action": "rename",
        "dry_run": False,
        "config": str(config_path),
        "before": before_info,
        "after": after_info,
        "changed": changed_fields,
        "restarted": restart,
    }


# -- over-SSH operator wrappers (ADR 0018) -----------------------------------


def _validate_target(target: str) -> str:
    if not _TARGET_RE.fullmatch(target) or target.startswith("-"):
        raise RenameError(f"invalid SSH target: {target!r}")
    return target


def _validate_ssh_options(options: Sequence[str]) -> list[str]:
    args: list[str] = []
    for option in options:
        if not option or "\x00" in option or "\n" in option or "\r" in option:
            raise RenameError(f"invalid SSH option: {option!r}")
        args.extend(["-o", option])
    return args


def _validate_remote_path(path: Path, label: str) -> str:
    text = str(path)
    if (
        not text.startswith("/")
        or "\x00" in text
        or "\n" in text
        or "\r" in text
        or ".." in path.parts
    ):
        raise RenameError(f"invalid remote {label} path: {text!r}")
    return text


def _parse_remote_json(output: str) -> dict[str, Any] | None:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _run_remote(
    runner: CommandRunner, argv: Sequence[str], *, timeout: float
) -> RunResult:
    try:
        return runner.run(argv, timeout=timeout)
    except UpdateError as exc:
        raise RenameError(str(exc)) from exc


def remote_rename(
    target: str,
    spec: RenameSpec,
    *,
    config_path: Path = DEFAULT_CONFIG,
    root: Path = DEFAULT_ROOT,
    service: str = DEFAULT_SERVICE,
    restart: bool = True,
    dry_run: bool = False,
    use_sudo: bool = True,
    ssh: str = "ssh",
    ssh_options: Sequence[str] = (),
    runner: CommandRunner | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke ``yoke rename --json`` on a Linux endpoint over OpenSSH."""
    target = _validate_target(target)
    if not _SERVICE_RE.fullmatch(service):
        raise RenameError(f"invalid systemd service name: {service!r}")
    root_text = _validate_remote_path(root, "root")
    config_text = _validate_remote_path(config_path, "config")
    opt_args = _validate_ssh_options(ssh_options)
    exec_runner = SubprocessRunner() if runner is None else runner

    remote_argv: list[str] = []
    if use_sudo:
        remote_argv.append("sudo")
    remote_argv.extend(
        [
            f"{root_text}/current/venv/bin/python",
            "-m",
            "yoke.cli",
            "rename",
            "--config",
            config_text,
            "--service",
            service,
            "--json",
        ]
    )
    if spec.node_id is not None:
        remote_argv.extend(["--node-id", spec.node_id])
    if spec.name is not None:
        remote_argv.extend(["--name", spec.name])
    if spec.interface is not None:
        remote_argv.extend(["--interface", spec.interface])
    if spec.host is not None:
        remote_argv.extend(["--host", spec.host])
    if spec.clear_pairing:
        remote_argv.append("--clear-pairing")
    if not restart:
        remote_argv.append("--no-restart")
    if dry_run:
        remote_argv.append("--dry-run")

    remote_cmd = " ".join(shlex.quote(part) for part in remote_argv)
    result = _run_remote(
        exec_runner,
        [ssh, *opt_args, "--", target, remote_cmd],
        timeout=240,
    )
    parsed = _parse_remote_json(result.output)
    if parsed is not None:
        parsed = {**parsed, "target": target}
        return result.returncode, parsed
    if result.returncode == 0:
        raise RenameError("remote rename returned non-JSON output")
    raise RenameError(
        f"remote rename failed ({result.returncode}): {result.output[-1024:].strip()}"
    )


def remote_upgrade(
    target: str,
    artifact: Path,
    sha256: str,
    *,
    root: Path = DEFAULT_ROOT,
    service: str = DEFAULT_SERVICE,
    dry_run: bool = False,
    use_sudo: bool = True,
    ssh: str = "ssh",
    scp: str = "scp",
    ssh_options: Sequence[str] = (),
    runner: CommandRunner | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify, transfer, stage, and activate a Linux release over OpenSSH (ADR 0018)."""
    target = _validate_target(target)
    if not _SERVICE_RE.fullmatch(service):
        raise RenameError(f"invalid systemd service name: {service!r}")
    root_text = _validate_remote_path(root, "root")
    opt_args = _validate_ssh_options(ssh_options)
    try:
        bundle = verify_bundle(artifact, sha256)
    except UpdateError as exc:
        raise RenameError(str(exc)) from exc

    exec_runner = SubprocessRunner() if runner is None else runner
    prefix = ["sudo"] if use_sudo else []
    updater_base = [
        *prefix,
        "/usr/bin/python3",
        f"{root_text}/updater.py",
        "--root",
        root_text,
        "--service",
        service,
    ]

    def ssh_run(remote_argv: Sequence[str], *, timeout: float) -> RunResult:
        cmd = " ".join(shlex.quote(part) for part in remote_argv)
        return _run_remote(
            exec_runner, [ssh, *opt_args, "--", target, cmd], timeout=timeout
        )

    if dry_run:
        status_res = ssh_run([*updater_base, "status"], timeout=30)
        parsed = _parse_remote_json(status_res.output)
        if status_res.returncode != 0 or parsed is None:
            raise RenameError(
                f"remote status failed ({status_res.returncode}): "
                f"{status_res.output[-1024:].strip()}"
            )
        return 0, {
            "schema_version": 1,
            "action": "upgrade",
            "dry_run": True,
            "target": target,
            "release": bundle.release,
            "sha256": bundle.sha256,
            "remote_status": parsed,
        }

    remote_tmp = f"/var/tmp/yoke-{bundle.release}-{bundle.sha256[:12]}.tar"
    scp_res = _run_remote(
        exec_runner,
        [scp, *opt_args, "--", str(artifact.absolute()), f"{target}:{remote_tmp}"],
        timeout=120,
    )
    if scp_res.returncode != 0:
        raise RenameError(
            f"scp upload failed ({scp_res.returncode}): "
            f"{scp_res.output[-1024:].strip()}"
        )

    try:
        stage_res = ssh_run(
            [*updater_base, "stage", remote_tmp, "--sha256", bundle.sha256],
            timeout=300,
        )
        stage_json = _parse_remote_json(stage_res.output)
        if stage_res.returncode != 0:
            if stage_json is not None:
                return stage_res.returncode, {
                    "schema_version": 1,
                    "action": "upgrade",
                    "step": "stage",
                    "target": target,
                    "release": bundle.release,
                    "sha256": bundle.sha256,
                    "remote": stage_json,
                }
            raise RenameError(
                f"remote stage failed ({stage_res.returncode}): "
                f"{stage_res.output[-1024:].strip()}"
            )

        act_res = ssh_run([*updater_base, "activate", bundle.release], timeout=300)
        act_json = _parse_remote_json(act_res.output)
        if act_json is not None:
            return act_res.returncode, {
                "schema_version": 1,
                "action": "upgrade",
                "step": "activate",
                "target": target,
                "release": bundle.release,
                "sha256": bundle.sha256,
                "remote": act_json,
            }
        if act_res.returncode != 0:
            raise RenameError(
                f"remote activate failed ({act_res.returncode}): "
                f"{act_res.output[-1024:].strip()}"
            )
        raise RenameError("remote activate returned non-JSON output")
    finally:
        with contextlib.suppress(RenameError):
            ssh_run(["rm", "-f", "--", remote_tmp], timeout=30)


def format_rename_text(result: dict[str, Any]) -> str:
    """Human-readable summary for ``yoke rename``."""
    prefix = "dry-run: " if result.get("dry_run") else ""
    before = result.get("before", {})
    after = result.get("after", {})
    changed = result.get("changed", [])
    target = result.get("target")
    where = f" on {target}" if isinstance(target, str) else ""
    if result.get("recovery_required"):
        return f"rename{where} failed and rollback failed: {result.get('error', '')}"
    if result.get("rolled_back"):
        return f"rename{where} rolled back: {result.get('error', '')}"
    if not changed:
        return f"{prefix}no changes for {after.get('node_id', '?')}{where}"
    parts = [
        f"{field}: {before.get(field)!r} -> {after.get(field)!r}" for field in changed
    ]
    suffix = " (restarted yoked)" if result.get("restarted") else ""
    return f"{prefix}renamed{where}: " + ", ".join(parts) + suffix


def format_upgrade_text(result: dict[str, Any]) -> str:
    """Human-readable summary for ``yoke upgrade``."""
    target = result.get("target", "?")
    release = result.get("release", "?")
    if result.get("dry_run"):
        remote = result.get("remote_status", {})
        current = remote.get("current") if isinstance(remote, dict) else None
        return f"dry-run: would upgrade {target} from {current!r} to {release}"
    remote = result.get("remote", {})
    state = remote.get("state", {}) if isinstance(remote, dict) else {}
    phase = state.get("phase", "unknown") if isinstance(state, dict) else "unknown"
    detail = state.get("detail", "") if isinstance(state, dict) else ""
    extra = f" ({detail})" if detail else ""
    return f"upgrade {target} -> {release}: {phase}{extra}"
