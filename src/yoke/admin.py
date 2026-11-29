"""LAN HTTP administration and firmware/release flashing service and client (ADR 0032).

Provides a stdlib-only root maintenance daemon (``yoke-admin``, default TCP 9755)
and matching streaming HTTP client so any LAN host holding the Yoke site PSK
(or targeting an explicit ``--open`` lab endpoint) can inspect status, flash
signed RAUC A/B ``.raucb`` images, install ADR 0018 ``.tar`` releases, and
rename/re-address endpoints without requiring SSH access.

All operations stay outside YWP/1 multicast, never touch ``yoke.core``, and
keep ``/opt/yoke/updater.py`` isolated from ``/etc/yoke`` and ``/var/lib/yoke``.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from yoke import __version__, statefile
from yoke import config as config_mod
from yoke import rename as rename_mod
from yoke.net.notify import SystemdNotifier
from yoke.update import (
    DIGEST,
    MAX_ARCHIVE,
    CommandRunner,
    SubprocessRunner,
    UpdateError,
    verify_bundle,
)

DEFAULT_ADMIN_PORT = 9755
ADMIN_AUTH_DOMAIN = "yoke-admin-v1"
TIMESTAMP_SKEW_SECONDS = 300
MAX_NONCE_CACHE = 4096
MAX_CONCURRENT_REQUESTS = 4

MAX_FIRMWARE_BYTES = 128 * 1024 * 1024
MAX_RELEASE_BYTES = MAX_ARCHIVE
MAX_CONFIG_BYTES = 64 * 1024
MAX_REBOOT_BYTES = 1024
STREAM_CHUNK_BYTES = 64 * 1024

STATUS_DEADLINE_SECONDS = 15.0
UPLOAD_DEADLINE_SECONDS = 300.0
CLIENT_TIMEOUT_SECONDS = 30.0
CLIENT_UPLOAD_TIMEOUT_SECONDS = 300.0

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
)
OCTET_CONTENT_TYPE = "application/octet-stream"

_NONCE_RE = re.compile(r"[0-9a-fA-F]{16,64}\Z")
_HOSTNAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_MODE_VALUES = frozenset({"auto", "rauc", "updater"})
_CONFIG_FIELDS = frozenset(
    {
        "node_id",
        "name",
        "interface",
        "host",
        "clear_pairing",
        "hostname",
        "restart",
        "dry_run",
    }
)


class AdminError(ValueError):
    """A rejected or failed admin daemon or client operation."""


class _HttpRejectError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


# -- Authentication and signing ----------------------------------------------


def validate_hostname(value: str) -> str:
    if not isinstance(value, str) or not _HOSTNAME_RE.fullmatch(value):
        raise AdminError(
            f"invalid hostname {value!r} (must match [a-z0-9][a-z0-9-]{{0,62}})"
        )
    return value


def canonical_signing_bytes(
    method: str,
    target: str,
    boot_id: str,
    timestamp: int,
    nonce: str,
    body_sha256: str,
) -> bytes:
    """Domain-separated canonical string signed by HMAC-SHA256."""
    if not DIGEST.fullmatch(body_sha256):
        raise AdminError("body_sha256 must be 64 lowercase hex characters")
    if not _NONCE_RE.fullmatch(nonce):
        raise AdminError("nonce must be 16 to 64 hex characters")
    if (
        not boot_id
        or not boot_id.isascii()
        or len(boot_id) > 128
        or any(ch.isspace() for ch in boot_id)
    ):
        raise AdminError(f"invalid boot_id: {boot_id!r}")
    if (
        not target.startswith("/")
        or not target.isascii()
        or "\n" in target
        or "\r" in target
    ):
        raise AdminError(f"invalid request target: {target!r}")
    return (
        f"{ADMIN_AUTH_DOMAIN}\n"
        f"{method.upper()}\n"
        f"{target}\n"
        f"{boot_id}\n"
        f"{timestamp}\n"
        f"{nonce}\n"
        f"{body_sha256}\n"
    ).encode("ascii")


def sign_request(
    method: str,
    target: str,
    body_sha256: str,
    psk: bytes,
    *,
    boot_id: str,
    timestamp: int,
    nonce: str,
) -> str:
    """Compute the lowercase hex HMAC-SHA256 signature for an admin request."""
    if not psk:
        raise AdminError("non-empty PSK is required to sign requests")
    payload = canonical_signing_bytes(
        method, target, boot_id, timestamp, nonce, body_sha256
    )
    return hmac.new(psk, payload, hashlib.sha256).hexdigest()


def build_auth_headers(
    method: str,
    target: str,
    body_sha256: str,
    psk: bytes,
    *,
    boot_id: str,
    timestamp: int,
    nonce: str | None = None,
) -> dict[str, str]:
    """Build authentication headers for a mutating admin HTTP request."""
    headers: dict[str, str] = {"X-Yoke-SHA256": body_sha256}
    if psk:
        chosen_nonce = secrets.token_hex(16) if nonce is None else nonce
        sig = sign_request(
            method,
            target,
            body_sha256,
            psk,
            boot_id=boot_id,
            timestamp=timestamp,
            nonce=chosen_nonce,
        )
        headers["X-Yoke-Boot-ID"] = boot_id
        headers["X-Yoke-Timestamp"] = str(timestamp)
        headers["X-Yoke-Nonce"] = chosen_nonce
        headers["X-Yoke-Auth"] = sig
    return headers


class NonceCache:
    """Bounded in-memory replay cache keyed by request nonce."""

    def __init__(
        self,
        *,
        skew_seconds: int = TIMESTAMP_SKEW_SECONDS,
        max_entries: int = MAX_NONCE_CACHE,
    ) -> None:
        self._skew = skew_seconds
        self._max = max_entries
        self._lock = threading.Lock()
        self._seen: dict[str, int] = {}

    def record(self, nonce: str, timestamp: int, now: float) -> bool:
        """Record a verified nonce; return False if already seen in window."""
        with self._lock:
            expired = [
                key for key, ts in self._seen.items() if abs(now - ts) > self._skew
            ]
            for key in expired:
                del self._seen[key]
            if nonce in self._seen:
                return False
            if len(self._seen) >= self._max:
                oldest = min(self._seen.items(), key=lambda item: item[1])[0]
                del self._seen[oldest]
            self._seen[nonce] = timestamp
            return True


# -- Helpers for system/RAUC inspection --------------------------------------


def _extract_json_object(output: str) -> dict[str, Any] | None:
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


def parse_rauc_status(output: str) -> dict[str, Any]:
    """Normalize ``rauc status --output-format=json`` output."""
    raw = _extract_json_object(output)
    if raw is None:
        raise AdminError(f"cannot parse rauc status JSON: {output[-256:].strip()}")
    slots_out: dict[str, dict[str, Any]] = {}
    raw_slots = raw.get("slots")
    if isinstance(raw_slots, list):
        for entry in raw_slots:
            if not isinstance(entry, dict):
                continue
            for slot_name, info in entry.items():
                if not isinstance(info, dict):
                    continue
                bootname = str(info.get("bootname") or slot_name)
                slots_out[bootname] = {
                    "slot": str(slot_name),
                    "device": info.get("device"),
                    "state": info.get("state"),
                    "boot_status": info.get("boot_status"),
                    "class": info.get("class"),
                }
    return {
        "compatible": raw.get("compatible"),
        "booted": raw.get("booted"),
        "boot_primary": raw.get("boot_primary"),
        "slots": slots_out,
    }


def _read_boot_id() -> str:
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8")
        cleaned = text.strip()
        if cleaned:
            return cleaned
    except OSError:
        pass
    return secrets.token_hex(16)


def _read_optional_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _ensure_staging_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AdminError(
            f"staging path is not a safe directory: {path}: {exc}"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise AdminError(f"staging path is not a directory: {path}")
        if info.st_uid != os.geteuid():
            raise AdminError(
                f"staging directory {path} is owned by uid {info.st_uid}, "
                f"expected {os.geteuid()}"
            )
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _write_hostname_file(path: Path, hostname: str) -> None:
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink():
        raise AdminError(f"hostname parent directory is absent: {parent}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
    )
    try:
        try:
            os.fchmod(fd, 0o644)
            data = f"{hostname}\n".encode("ascii")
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
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def _parse_query(raw_query: str, *, allowed: frozenset[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    if not raw_query:
        return params
    for key, value in parse_qsl(raw_query, keep_blank_values=True):
        if key not in allowed or key in params:
            raise _HttpRejectError(400, f"unexpected query parameter: {key!r}")
        params[key] = value
    return params


def _parse_bool_flag(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes"}:
        return True
    if lowered in {"0", "false", "no"}:
        return False
    raise _HttpRejectError(400, f"invalid boolean parameter: {value!r}")


# -- Server configuration and implementation ---------------------------------


@dataclass(frozen=True)
class AdminConfig:
    listen: str = "127.0.0.1"
    port: int = DEFAULT_ADMIN_PORT
    expose: bool = False
    psk_file: Path | None = config_mod.DEFAULT_PSK_PATH
    open_mode: bool = False
    config_path: Path = rename_mod.DEFAULT_CONFIG
    root: Path = rename_mod.DEFAULT_ROOT
    service: str = rename_mod.DEFAULT_SERVICE
    staging_dir: Path = Path("/run/yoke-admin")
    mode: str = "auto"
    rauc_bin: str = "/usr/bin/rauc"
    rauc_config: Path = Path("/etc/rauc/system.conf")
    systemctl: str = rename_mod.DEFAULT_SYSTEMCTL
    python_bin: str = "/usr/bin/python3"
    hostname_bin: str = "hostname"
    hostname_file: Path = Path("/data/etc/hostname")
    firmware_version_file: Path = Path("/etc/yoke-firmware-version")
    role_dir: Path = Path("/data/etc/yoke")
    reboot_delay: float = 1.5
    boot_id: str = field(default_factory=_read_boot_id)

    def __post_init__(self) -> None:
        try:
            address = ipaddress.IPv4Address(self.listen)
        except ipaddress.AddressValueError as exc:
            raise AdminError("admin listen address must be an IPv4 literal") from exc
        if not address.is_loopback and not self.expose:
            raise AdminError("non-loopback admin listen requires explicit --expose")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise AdminError("admin port must be between 0 and 65535")
        if self.mode not in _MODE_VALUES:
            raise AdminError(f"mode must be one of {sorted(_MODE_VALUES)}")
        if self.reboot_delay < 0:
            raise AdminError("reboot_delay must be non-negative")


class _AdminBackend:
    """Stateful execution backend shared by all request handlers."""

    def __init__(
        self,
        cfg: AdminConfig,
        *,
        runner: CommandRunner | None = None,
        service_factory: Callable[[], rename_mod.ServiceController] | None = None,
        reboot_fn: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
        hostname_fn: Callable[[], str] = socket.gethostname,
    ) -> None:
        self.cfg = cfg
        self.runner: CommandRunner = SubprocessRunner() if runner is None else runner
        self._service_factory = service_factory
        self._reboot_fn = reboot_fn
        self.clock = clock
        self._hostname_fn = hostname_fn
        self.nonces = NonceCache()
        self.write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._operation: str | None = None
        self._reboot_pending = False
        self._reboot_timer: threading.Timer | None = None
        self.conn_slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)

    def close(self) -> None:
        with self._state_lock:
            timer = self._reboot_timer
            self._reboot_timer = None
        if timer is not None:
            timer.cancel()

    def effective_mode(self) -> str:
        if self.cfg.mode != "auto":
            return self.cfg.mode
        if self.cfg.rauc_config.is_file():
            return "rauc"
        if (self.cfg.root / "updater.py").is_file():
            return "updater"
        return "config-only"

    def resolve_auth(self) -> tuple[str, bytes | None, str | None]:
        if self.cfg.open_mode:
            return "open-unauthenticated", b"", None
        if self.cfg.psk_file is None:
            return "unconfigured", None, "no PSK file configured"
        try:
            psk = config_mod.read_psk(self.cfg.psk_file)
        except FileNotFoundError:
            return (
                "unconfigured",
                None,
                f"PSK file not found ({self.cfg.psk_file}); provision it or use --open",
            )
        except (OSError, ValueError) as exc:
            return "invalid-psk", None, f"PSK unreadable ({self.cfg.psk_file}): {exc}"
        return "site-psk", psk, None

    def _endpoint_summary(self) -> dict[str, Any] | None:
        if not self.cfg.config_path.exists():
            return None
        try:
            agent_cfg = config_mod.load(self.cfg.config_path)
        except config_mod.ConfigError as exc:
            return {"error": str(exc)}
        state = None
        if agent_cfg.state_file.exists():
            with contextlib.suppress(statefile.StateError):
                state = statefile.load(agent_cfg.state_file, allow_missing=False)
        driver_host = agent_cfg.driver.get("host")
        return {
            "node_id": agent_cfg.node.node_id,
            "name": agent_cfg.node.name,
            "role": agent_cfg.node.role.value,
            "kind": agent_cfg.node.kind.value,
            "interface": agent_cfg.interface,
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

    def _appliance_role(self) -> str | None:
        if (self.cfg.role_dir / "role-computer").exists():
            return "computer"
        if (self.cfg.role_dir / "role-device").exists():
            return "device"
        return None

    def _rauc_status(self) -> dict[str, Any] | None:
        if self.effective_mode() != "rauc":
            return None
        try:
            res = self.runner.run(
                [self.cfg.rauc_bin, "status", "--output-format=json"],
                timeout=15.0,
            )
        except UpdateError as exc:
            return {"error": str(exc)}
        if res.returncode != 0:
            detail = res.output[-256:].strip()
            return {"error": f"rauc status failed ({res.returncode}): {detail}"}
        try:
            return parse_rauc_status(res.output)
        except AdminError as exc:
            return {"error": str(exc)}

    def _updater_status(self) -> dict[str, Any] | None:
        if self.effective_mode() != "updater":
            return None
        try:
            res = self.runner.run(
                [
                    self.cfg.python_bin,
                    str(self.cfg.root / "updater.py"),
                    "--root",
                    str(self.cfg.root),
                    "--service",
                    self.cfg.service,
                    "status",
                ],
                timeout=15.0,
            )
        except UpdateError as exc:
            return {"error": str(exc)}
        parsed = _extract_json_object(res.output)
        if parsed is not None:
            return parsed
        detail = res.output[-256:].strip()
        return {"error": f"updater status failed ({res.returncode}): {detail}"}

    def _health_confirmed(self) -> bool | None:
        if self.effective_mode() != "rauc":
            return None
        try:
            res = self.runner.run(
                [self.cfg.systemctl, "is-active", "--quiet", "yoke-rauc-good.service"],
                timeout=5.0,
            )
        except UpdateError:
            return None
        return res.returncode == 0

    def status_payload(self) -> dict[str, Any]:
        auth_mode, _, auth_error = self.resolve_auth()
        with self._state_lock:
            operation = self._operation
            reboot_pending = self._reboot_pending
        mode = self.effective_mode()
        payload: dict[str, Any] = {
            "schema_version": 1,
            "api_version": 1,
            "yoke_version": __version__,
            "mode": mode,
            "authentication": auth_mode,
            "boot_id": self.cfg.boot_id,
            "busy": operation is not None or reboot_pending,
            "operation": "pending-reboot" if reboot_pending else operation,
            "hostname": self._hostname_fn(),
            "firmware_version": _read_optional_text(self.cfg.firmware_version_file),
            "role": self._appliance_role(),
            "server_time": int(self.clock()),
            "endpoint": self._endpoint_summary(),
            "health_confirmed": self._health_confirmed(),
            "rauc": self._rauc_status(),
            "updater": self._updater_status(),
        }
        if auth_error is not None:
            payload["authentication_detail"] = auth_error
        return payload

    def set_operation(self, name: str | None) -> None:
        with self._state_lock:
            self._operation = name

    def is_reboot_pending(self) -> bool:
        with self._state_lock:
            return self._reboot_pending

    def mark_reboot_pending(self) -> None:
        with self._state_lock:
            self._reboot_pending = True

    def start_reboot_timer(self) -> None:
        def _do_reboot() -> None:
            failed = False
            try:
                if self._reboot_fn is not None:
                    self._reboot_fn()
                else:
                    res = self.runner.run([self.cfg.systemctl, "reboot"], timeout=30.0)
                    if res.returncode != 0:
                        failed = True
            except Exception:
                failed = True
            if failed:
                with self._state_lock:
                    self._reboot_pending = False
                    self._reboot_timer = None

        with self._state_lock:
            self._reboot_pending = True
            timer = threading.Timer(self.cfg.reboot_delay, _do_reboot)
            timer.daemon = True
            self._reboot_timer = timer
            timer.start()

    def make_service_controller(self) -> rename_mod.ServiceController:
        if self._service_factory is not None:
            return self._service_factory()
        return rename_mod.SystemdRenameService(
            self.runner,
            unit=self.cfg.service,
            systemctl=self.cfg.systemctl,
        )

    def apply_hostname(self, hostname: str) -> None:
        validate_hostname(hostname)
        if self.cfg.hostname_file.parent.is_dir():
            _write_hostname_file(self.cfg.hostname_file, hostname)
        res = self.runner.run([self.cfg.hostname_bin, hostname], timeout=10.0)
        if res.returncode != 0:
            detail = res.output[-256:].strip()
            raise AdminError(f"hostname command failed ({res.returncode}): {detail}")


class _AdminHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 8

    def __init__(self, address: tuple[str, int], backend: _AdminBackend) -> None:
        self.backend = backend
        super().__init__(address, _AdminHandler)


class _AdminHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, message_format: str, *args: object) -> None:
        """Keep stdout/stderr free of noisy per-request access logs."""

    @property
    def _backend(self) -> _AdminBackend:
        assert isinstance(self.server, _AdminHTTPServer)
        return self.server.backend

    def handle(self) -> None:
        if not self._backend.conn_slots.acquire(blocking=False):
            body = b'{"error":"too many concurrent connections","schema_version":1}'
            response = (
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            with contextlib.suppress(OSError):
                self.connection.settimeout(2.0)
                self.connection.sendall(response)
            self.close_connection = True
            return
        try:
            self.connection.settimeout(STATUS_DEADLINE_SECONDS)
            super().handle()
        except OSError:
            self.close_connection = True
        finally:
            self._backend.conn_slots.release()

    def handle_expect_100(self) -> bool:
        self._send_json(417, {"error": "Expect: 100-continue is not supported"})
        return False

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        self._send_json(code, {"error": message or "HTTP request rejected"})

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        allow: str | None = None,
    ) -> None:
        self.close_connection = True
        body_obj = {"schema_version": 1, **payload}
        body = json.dumps(body_obj, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        with contextlib.suppress(OSError):
            self.connection.settimeout(5.0)
        self.send_response_only(status)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Type", JSON_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        if allow is not None:
            self.send_header("Allow", allow)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        with contextlib.suppress(OSError):
            self.wfile.flush()
        if status >= 400:
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_WR)

    def _send_html(self, status: int, body: bytes) -> None:
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.connection.settimeout(5.0)
        self.send_response_only(status)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Type", HTML_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", HTML_CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        with contextlib.suppress(OSError):
            self.wfile.flush()

    def _parse_content_length(self, *, max_bytes: int, allow_zero: bool) -> int:
        if self.headers.get("Transfer-Encoding") is not None:
            raise _HttpRejectError(
                400, "Transfer-Encoding is not supported; send Content-Length"
            )
        values = self.headers.get_all("Content-Length", [])
        if not values:
            if allow_zero:
                return 0
            raise _HttpRejectError(411, "Content-Length header is required")
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            raise _HttpRejectError(400, "invalid Content-Length header")
        length = int(values[0])
        if length == 0 and not allow_zero:
            raise _HttpRejectError(400, "request body must be non-empty")
        if length > max_bytes:
            raise _HttpRejectError(413, f"request body exceeds {max_bytes} bytes")
        return length

    def _authenticate_mutation(
        self, method: str, target: str, *, require_sha256: bool
    ) -> str | None:
        """Verify PSK HMAC headers BEFORE reading any request body bytes.

        Returns the expected lowercase SHA-256 hex digest (if present/required).
        """
        auth_mode, psk, auth_error = self._backend.resolve_auth()
        if psk is None:
            raise _HttpRejectError(
                503,
                auth_error or f"admin authentication is {auth_mode}",
            )

        raw_sha = self.headers.get("X-Yoke-SHA256")
        if raw_sha is not None:
            raw_sha = raw_sha.strip().lower()
            if not DIGEST.fullmatch(raw_sha):
                raise _HttpRejectError(
                    400, "X-Yoke-SHA256 must be 64 lowercase hex chars"
                )

        if auth_mode == "open-unauthenticated":
            if require_sha256 and raw_sha is None:
                raise _HttpRejectError(400, "X-Yoke-SHA256 header is required")
            return raw_sha

        # Site-PSK HMAC authentication (bound to server boot_id + timestamp + nonce)
        if raw_sha is None:
            raise _HttpRejectError(401, "X-Yoke-SHA256 header is required")
        raw_boot_id = self.headers.get("X-Yoke-Boot-ID")
        raw_ts = self.headers.get("X-Yoke-Timestamp")
        raw_nonce = self.headers.get("X-Yoke-Nonce")
        raw_auth = self.headers.get("X-Yoke-Auth")
        if not raw_boot_id or not raw_ts or not raw_nonce or not raw_auth:
            raise _HttpRejectError(
                401,
                "missing authentication headers "
                "(X-Yoke-Boot-ID, X-Yoke-Timestamp, X-Yoke-Nonce, X-Yoke-Auth)",
            )
        raw_boot_id = raw_boot_id.strip()
        raw_ts = raw_ts.strip()
        raw_nonce = raw_nonce.strip()
        raw_auth = raw_auth.strip().lower()
        if not hmac.compare_digest(raw_boot_id, self._backend.cfg.boot_id):
            raise _HttpRejectError(
                401,
                "X-Yoke-Boot-ID does not match this endpoint boot",
                extra={"boot_id": self._backend.cfg.boot_id},
            )
        if not raw_ts.isascii() or not re.fullmatch(r"-?\d+", raw_ts):
            raise _HttpRejectError(401, "invalid X-Yoke-Timestamp")
        timestamp = int(raw_ts)
        now = self._backend.clock()
        if abs(now - timestamp) > TIMESTAMP_SKEW_SECONDS:
            raise _HttpRejectError(
                401,
                "request timestamp outside allowed skew window",
                extra={"server_time": int(now)},
            )
        if not _NONCE_RE.fullmatch(raw_nonce):
            raise _HttpRejectError(401, "invalid X-Yoke-Nonce")
        if not DIGEST.fullmatch(raw_auth):
            raise _HttpRejectError(401, "invalid X-Yoke-Auth")

        expected = sign_request(
            method,
            target,
            raw_sha,
            psk,
            boot_id=raw_boot_id,
            timestamp=timestamp,
            nonce=raw_nonce,
        )
        if not hmac.compare_digest(raw_auth, expected):
            raise _HttpRejectError(401, "invalid request signature")
        if not self._backend.nonces.record(raw_nonce, timestamp, now):
            raise _HttpRejectError(401, "replayed request nonce")
        return raw_sha

    def _read_bounded_bytes(
        self, length: int, *, expected_sha256: str | None, deadline_seconds: float
    ) -> tuple[bytes, str]:
        deadline = time.monotonic() + deadline_seconds
        chunks: list[bytes] = []
        hasher = hashlib.sha256()
        remaining = length
        while remaining > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _HttpRejectError(408, "request body read timed out")
            self.connection.settimeout(min(left, 30.0))
            try:
                chunk = self.rfile.read1(min(remaining, STREAM_CHUNK_BYTES))
            except TimeoutError as exc:
                raise _HttpRejectError(408, "request body read timed out") from exc
            if not chunk:
                raise _HttpRejectError(400, "truncated request body")
            chunks.append(chunk)
            hasher.update(chunk)
            remaining -= len(chunk)
        digest = hasher.hexdigest()
        if expected_sha256 is not None and not hmac.compare_digest(
            digest, expected_sha256
        ):
            raise _HttpRejectError(400, "request body SHA-256 mismatch")
        return b"".join(chunks), digest

    def _stream_to_staging(
        self,
        length: int,
        *,
        suffix: str,
        expected_sha256: str | None,
        deadline_seconds: float,
    ) -> tuple[Path, str]:
        _ensure_staging_dir(self._backend.cfg.staging_dir)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".upload-",
            suffix=suffix,
            dir=str(self._backend.cfg.staging_dir),
        )
        tmp_path = Path(tmp_name)
        deadline = time.monotonic() + deadline_seconds
        hasher = hashlib.sha256()
        remaining = length
        try:
            try:
                os.fchmod(fd, 0o600)
                while remaining > 0:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise _HttpRejectError(408, "upload timed out")
                    self.connection.settimeout(min(left, 30.0))
                    try:
                        chunk = self.rfile.read1(min(remaining, STREAM_CHUNK_BYTES))
                    except TimeoutError as exc:
                        raise _HttpRejectError(408, "upload timed out") from exc
                    if not chunk:
                        raise _HttpRejectError(400, "truncated upload body")
                    hasher.update(chunk)
                    view = memoryview(chunk)
                    written = 0
                    while written < len(view):
                        count = os.write(fd, view[written:])
                        if count <= 0:
                            raise OSError("short write to staging file")
                        written += count
                    remaining -= len(chunk)
                os.fsync(fd)
            finally:
                os.close(fd)
            digest = hasher.hexdigest()
            if expected_sha256 is not None and not hmac.compare_digest(
                digest, expected_sha256
            ):
                raise _HttpRejectError(400, "uploaded payload SHA-256 mismatch")
            return tmp_path, digest
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()
            raise

    @contextlib.contextmanager
    def _acquire_mutation(self, op_name: str) -> Iterator[None]:
        if self._backend.is_reboot_pending():
            raise _HttpRejectError(409, "reboot already pending")
        if not self._backend.write_lock.acquire(blocking=False):
            raise _HttpRejectError(
                409, "another admin operation is already in progress"
            )
        self._backend.set_operation(op_name)
        try:
            if self._backend.is_reboot_pending():
                raise _HttpRejectError(409, "reboot already pending")
            yield
        finally:
            self._backend.set_operation(None)
            self._backend.write_lock.release()

    def _require_content_type(self, expected: str) -> None:
        raw = self.headers.get("Content-Type", "")
        media_type = raw.split(";", 1)[0].strip().lower()
        if media_type != expected:
            raise _HttpRejectError(415, f"Content-Type must be {expected}")

    def _parse_request_target(self) -> tuple[str, str]:
        if not self.path.isascii():
            raise _HttpRejectError(400, "request target must be ASCII")
        split = urlsplit(self.path)
        if split.fragment:
            raise _HttpRejectError(400, "request target must not contain a fragment")
        return split.path, split.query

    def _dispatch_guarded(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except _HttpRejectError as exc:
            self._send_json(exc.status, {"error": exc.message, **exc.extra})
        except (AdminError, rename_mod.RenameError, UpdateError) as exc:
            self._send_json(400, {"error": str(exc)})
        except TimeoutError:
            self._send_json(408, {"error": "request timed out"})
        except OSError as exc:
            self._send_json(500, {"error": f"I/O failure: {exc}"})

    # -- GET / HEAD ----------------------------------------------------------

    def do_GET(self) -> None:
        def _run() -> None:
            self._parse_content_length(max_bytes=0, allow_zero=True)
            path, query = self._parse_request_target()
            if path == "/" and not query:
                self._send_html(
                    200, render_admin_status_html(self._backend.status_payload())
                )
                return
            if path == "/v1/status" and not query:
                self._send_json(200, self._backend.status_payload())
                return
            self._send_json(404, {"error": "not found"})

        self._dispatch_guarded(_run)

    def do_HEAD(self) -> None:
        self.do_GET()

    # -- PUT -----------------------------------------------------------------

    def do_PUT(self) -> None:
        def _run() -> None:
            path, query = self._parse_request_target()
            if path == "/v1/firmware":
                self._handle_put_firmware(query)
            elif path == "/v1/release":
                self._handle_put_release(query)
            elif path == "/v1/config":
                self._handle_put_config(query)
            else:
                self._send_json(404, {"error": "not found"})

        self._dispatch_guarded(_run)

    def _handle_put_firmware(self, raw_query: str) -> None:
        params = _parse_query(raw_query, allowed=frozenset({"reboot"}))
        reboot = _parse_bool_flag(params.get("reboot"), default=True)
        self._require_content_type(OCTET_CONTENT_TYPE)
        length = self._parse_content_length(
            max_bytes=MAX_FIRMWARE_BYTES, allow_zero=False
        )
        expected_sha = self._authenticate_mutation(
            "PUT", self.path, require_sha256=False
        )
        if self._backend.effective_mode() != "rauc":
            raise _HttpRejectError(
                409,
                "PUT /v1/firmware requires a RAUC appliance; "
                "use PUT /v1/release on mutable hosts",
            )
        with self._acquire_mutation("firmware"):
            tmp_path, digest = self._stream_to_staging(
                length,
                suffix=".raucb",
                expected_sha256=expected_sha,
                deadline_seconds=UPLOAD_DEADLINE_SECONDS,
            )
            try:
                res = self._backend.runner.run(
                    [self._backend.cfg.rauc_bin, "install", str(tmp_path)],
                    timeout=300.0,
                )
            finally:
                with contextlib.suppress(FileNotFoundError):
                    tmp_path.unlink()
            if res.returncode != 0:
                detail = res.output[-1024:].strip()
                raise _HttpRejectError(
                    400,
                    f"rauc install failed ({res.returncode}): {detail}",
                )
            rauc_after = self._backend._rauc_status()
            if reboot:
                self._backend.mark_reboot_pending()
                try:
                    self._send_json(
                        202,
                        {
                            "action": "firmware",
                            "status": "pending-reboot",
                            "sha256": digest,
                            "bytes": length,
                            "reboot": True,
                            "rauc": rauc_after,
                        },
                    )
                finally:
                    self._backend.start_reboot_timer()
            else:
                self._send_json(
                    200,
                    {
                        "action": "firmware",
                        "status": "installed",
                        "sha256": digest,
                        "bytes": length,
                        "reboot": False,
                        "rauc": rauc_after,
                    },
                )

    def _handle_put_release(self, raw_query: str) -> None:
        params = _parse_query(raw_query, allowed=frozenset({"dry_run"}))
        dry_run = _parse_bool_flag(params.get("dry_run"), default=False)
        self._require_content_type(OCTET_CONTENT_TYPE)
        length = self._parse_content_length(
            max_bytes=MAX_RELEASE_BYTES, allow_zero=False
        )
        expected_sha = self._authenticate_mutation(
            "PUT", self.path, require_sha256=True
        )
        assert expected_sha is not None
        if self._backend.effective_mode() != "updater":
            raise _HttpRejectError(
                409,
                "PUT /v1/release requires a mutable host with /opt/yoke/updater.py; "
                "use PUT /v1/firmware on RAUC appliances",
            )
        with self._acquire_mutation("release"):
            tmp_path, digest = self._stream_to_staging(
                length,
                suffix=".tar",
                expected_sha256=expected_sha,
                deadline_seconds=UPLOAD_DEADLINE_SECONDS,
            )
            try:
                bundle = verify_bundle(tmp_path, digest)
                updater_base = [
                    self._backend.cfg.python_bin,
                    str(self._backend.cfg.root / "updater.py"),
                    "--root",
                    str(self._backend.cfg.root),
                    "--service",
                    self._backend.cfg.service,
                ]
                stage_cmd = [
                    *updater_base,
                    "stage",
                    str(tmp_path),
                    "--sha256",
                    bundle.sha256,
                ]
                if dry_run:
                    stage_cmd.append("--dry-run")
                stage_res = self._backend.runner.run(stage_cmd, timeout=300.0)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    tmp_path.unlink()
            stage_json = _extract_json_object(stage_res.output)
            if stage_res.returncode != 0:
                self._send_json(
                    400,
                    {
                        "action": "release",
                        "step": "stage",
                        "exit_code": stage_res.returncode,
                        "release": bundle.release,
                        "sha256": bundle.sha256,
                        "remote": stage_json,
                        "error": (
                            stage_json.get("error")
                            if isinstance(stage_json, dict) and stage_json.get("error")
                            else f"updater stage failed ({stage_res.returncode})"
                        ),
                    },
                )
                return
            if dry_run:
                self._send_json(
                    200,
                    {
                        "action": "release",
                        "step": "stage",
                        "dry_run": True,
                        "exit_code": 0,
                        "release": bundle.release,
                        "sha256": bundle.sha256,
                        "remote": stage_json,
                        "remote_status": self._backend._updater_status(),
                    },
                )
                return
            act_res = self._backend.runner.run(
                [*updater_base, "activate", bundle.release], timeout=300.0
            )
            act_json = _extract_json_object(act_res.output)
            status_code = (
                200
                if act_res.returncode == 0
                else (400 if act_res.returncode == 2 else 500)
            )
            act_payload: dict[str, Any] = {
                "action": "release",
                "step": "activate",
                "dry_run": False,
                "exit_code": act_res.returncode,
                "release": bundle.release,
                "sha256": bundle.sha256,
                "remote": act_json,
            }
            if act_res.returncode != 0 and act_json is None:
                act_payload["error"] = (
                    f"updater activate failed ({act_res.returncode}): "
                    f"{act_res.output[-512:].strip()}"
                )
            self._send_json(status_code, act_payload)

    def _handle_put_config(self, raw_query: str) -> None:
        if raw_query:
            raise _HttpRejectError(400, "PUT /v1/config accepts no query parameters")
        self._require_content_type("application/json")
        length = self._parse_content_length(
            max_bytes=MAX_CONFIG_BYTES, allow_zero=False
        )
        expected_sha = self._authenticate_mutation(
            "PUT", self.path, require_sha256=False
        )
        raw_body, _ = self._read_bounded_bytes(
            length,
            expected_sha256=expected_sha,
            deadline_seconds=STATUS_DEADLINE_SECONDS,
        )
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _HttpRejectError(400, f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise _HttpRejectError(400, "JSON body must be an object")
        unknown = sorted(set(body) - _CONFIG_FIELDS)
        if unknown:
            raise _HttpRejectError(
                400, f"unknown config field(s): {', '.join(unknown)}"
            )

        node_id = body.get("node_id")
        name = body.get("name")
        interface = body.get("interface")
        host = body.get("host")
        clear_pairing = body.get("clear_pairing", False)
        new_hostname = body.get("hostname")
        restart = body.get("restart", True)
        dry_run = body.get("dry_run", False)

        for field_name, value in (
            ("node_id", node_id),
            ("name", name),
            ("interface", interface),
            ("host", host),
            ("hostname", new_hostname),
        ):
            if value is not None and not isinstance(value, str):
                raise _HttpRejectError(400, f"{field_name!r} must be a string")
        for flag_name, value in (
            ("clear_pairing", clear_pairing),
            ("restart", restart),
            ("dry_run", dry_run),
        ):
            if type(value) is not bool:
                raise _HttpRejectError(400, f"{flag_name!r} must be a boolean")

        if new_hostname is not None:
            validate_hostname(new_hostname)

        has_rename = any(
            x is not None for x in (node_id, name, interface, host)
        ) or bool(clear_pairing)
        if not has_rename and new_hostname is None:
            raise _HttpRejectError(
                400,
                "specify at least one of node_id, name, interface, host, "
                "clear_pairing, or hostname",
            )
        spec = (
            rename_mod.RenameSpec(
                node_id=node_id,
                name=name,
                interface=interface,
                host=host,
                clear_pairing=clear_pairing,
            )
            if has_rename
            else None
        )

        with self._acquire_mutation("config"):
            old_hostname = self._backend._hostname_fn()
            if spec is not None:
                svc = (
                    self._backend.make_service_controller()
                    if (restart and not dry_run)
                    else None
                )
                exit_code, result = rename_mod.rename_local(
                    self._backend.cfg.config_path,
                    spec,
                    service=svc,
                    restart=restart,
                    dry_run=dry_run,
                )
            else:
                exit_code = 0
                result = {
                    "schema_version": 1,
                    "action": "rename",
                    "dry_run": dry_run,
                    "before": {},
                    "after": {},
                    "changed": [],
                    "restarted": False,
                }

            if new_hostname is not None:
                before = dict(result.get("before", {}))
                after = dict(result.get("after", {}))
                changed = list(result.get("changed", []))
                before["hostname"] = old_hostname
                after["hostname"] = new_hostname
                if old_hostname != new_hostname and "hostname" not in changed:
                    changed.append("hostname")
                    changed.sort()
                if exit_code == 0 and not dry_run and old_hostname != new_hostname:
                    self._backend.apply_hostname(new_hostname)
                result = {
                    **result,
                    "before": before,
                    "after": after,
                    "changed": changed,
                }

            result["exit_code"] = exit_code
            status_code = 200 if exit_code == 0 else (400 if exit_code == 2 else 500)
            self._send_json(status_code, result)

    # -- POST ----------------------------------------------------------------

    def do_POST(self) -> None:
        def _run() -> None:
            path, query = self._parse_request_target()
            if path != "/v1/reboot" or query:
                self._send_json(404, {"error": "not found"})
                return
            length = self._parse_content_length(
                max_bytes=MAX_REBOOT_BYTES, allow_zero=True
            )
            expected_sha = self._authenticate_mutation(
                "POST", self.path, require_sha256=False
            )
            self._read_bounded_bytes(
                length,
                expected_sha256=expected_sha,
                deadline_seconds=STATUS_DEADLINE_SECONDS,
            )
            with self._acquire_mutation("reboot"):
                self._backend.mark_reboot_pending()
                try:
                    self._send_json(
                        202,
                        {"action": "reboot", "status": "pending-reboot"},
                    )
                finally:
                    self._backend.start_reboot_timer()

        self._dispatch_guarded(_run)

    def _unsupported(self) -> None:
        self._send_json(
            405,
            {"error": "method not allowed"},
            allow="GET, HEAD, PUT, POST",
        )

    do_DELETE = _unsupported  # noqa: N815
    do_PATCH = _unsupported  # noqa: N815
    do_OPTIONS = _unsupported  # noqa: N815
    do_TRACE = _unsupported  # noqa: N815
    do_CONNECT = _unsupported  # noqa: N815


class AdminServer:
    """Lifecycle wrapper around the threaded LAN HTTP admin server."""

    def __init__(
        self,
        cfg: AdminConfig,
        *,
        runner: CommandRunner | None = None,
        service_factory: Callable[[], rename_mod.ServiceController] | None = None,
        reboot_fn: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
        hostname_fn: Callable[[], str] = socket.gethostname,
    ) -> None:
        self._cfg = cfg
        self._backend = _AdminBackend(
            cfg,
            runner=runner,
            service_factory=service_factory,
            reboot_fn=reboot_fn,
            clock=clock,
            hostname_fn=hostname_fn,
        )
        self._lock = threading.Lock()
        self._server: _AdminHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        with self._lock:
            if self._server is None:
                raise RuntimeError("admin HTTP server is not running")
            host, port = self._server.server_address[:2]
            return str(host), int(port)

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    def start(self) -> AdminServer:
        with self._lock:
            if self._server is not None:
                return self
            server = _AdminHTTPServer((self._cfg.listen, self._cfg.port), self._backend)
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="yoke-admin-http",
                daemon=True,
            )
            try:
                thread.start()
            except BaseException:
                server.server_close()
                raise
            self._server = server
            self._thread = thread
            return self

    def close(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        self._backend.close()
        if server is not None:
            server.shutdown()
            if thread is not None:
                thread.join(timeout=5.0)
            server.server_close()

    def __enter__(self) -> AdminServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def run_admin_server(
    cfg: AdminConfig,
    *,
    emit_err: Callable[[str], None] | None = None,
) -> int:
    """Run ``yoke-admin`` until SIGINT/SIGTERM, notifying systemd once bound."""
    notifier = SystemdNotifier.capture()
    if cfg.open_mode and emit_err is not None:
        emit_err(config_mod.OPEN_MODE_WARNING)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    try:
        with AdminServer(cfg):
            notifier.ready()
            while not stop_event.is_set():
                stop_event.wait(0.5)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return 0


# -- LAN HTTP Client ---------------------------------------------------------


def parse_admin_target(
    target: str, *, default_port: int = DEFAULT_ADMIN_PORT
) -> tuple[str, int]:
    """Parse ``HOST``, ``HOST:PORT``, or ``http://HOST[:PORT]``."""
    raw = target.strip()
    if not raw or any(ch.isspace() for ch in raw) or "\x00" in raw:
        raise AdminError(f"invalid admin target: {target!r}")
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.scheme != "http":
            raise AdminError(f"admin target must use http:// scheme: {target!r}")
        if parsed.username is not None or parsed.password is not None:
            raise AdminError(f"admin target must not contain credentials: {target!r}")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise AdminError(f"admin target must not include a URL path: {target!r}")
        host = parsed.hostname
        try:
            port = parsed.port if parsed.port is not None else default_port
        except ValueError as exc:
            raise AdminError(f"invalid port in admin target: {target!r}") from exc
    else:
        if "@" in raw or "/" in raw:
            raise AdminError(
                f"invalid HTTP admin target (did you mean --ssh?): {target!r}"
            )
        parsed = urlsplit(f"http://{raw}")
        host = parsed.hostname
        try:
            port = parsed.port if parsed.port is not None else default_port
        except ValueError as exc:
            raise AdminError(f"invalid port in admin target: {target!r}") from exc
    if not host or not 1 <= port <= 65535:
        raise AdminError(f"invalid admin target: {target!r}")
    return host, port


def _sha256_file(path: Path, *, max_bytes: int) -> tuple[str, int]:
    try:
        info = path.stat()
    except OSError as exc:
        raise AdminError(f"cannot read {path}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise AdminError(f"not a regular file: {path}")
    if info.st_size <= 0:
        raise AdminError(f"file is empty: {path}")
    if info.st_size > max_bytes:
        raise AdminError(f"file exceeds {max_bytes} bytes: {path}")
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _request_json(
    host: str,
    port: int,
    method: str,
    target: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = CLIENT_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        req_headers = {"Connection": "close", **(headers or {})}
        if body is not None:
            req_headers["Content-Length"] = str(len(body))
        conn.request(method, target, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read(256 * 1024)
        status = resp.status
    except (OSError, http.client.HTTPException) as exc:
        raise AdminError(
            f"HTTP {method} http://{host}:{port}{target} failed: {exc}"
        ) from exc
    finally:
        conn.close()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdminError(
            f"HTTP {status} from http://{host}:{port}{target} returned non-JSON: "
            f"{raw[:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise AdminError(f"HTTP {status} returned non-object JSON")
    return status, parsed


def _stream_file_put(
    host: str,
    port: int,
    target: str,
    path: Path,
    length: int,
    *,
    headers: dict[str, str],
    timeout: float = CLIENT_UPLOAD_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest("PUT", target)
        conn.putheader("Connection", "close")
        conn.putheader("Content-Type", OCTET_CONTENT_TYPE)
        conn.putheader("Content-Length", str(length))
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.endheaders()
        sent = 0
        early_send_error: OSError | None = None
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                try:
                    conn.send(chunk)
                except (BrokenPipeError, ConnectionResetError) as exc:
                    # Server may reject pre-body (401/409/413/503) and close;
                    # read the HTTP error response if one was sent.
                    early_send_error = exc
                    break
                sent += len(chunk)
        if early_send_error is None and sent != length:
            raise AdminError(f"file size changed while uploading {path}")
        try:
            resp = conn.getresponse()
            raw = resp.read(256 * 1024)
            status = resp.status
        except (OSError, http.client.HTTPException) as resp_exc:
            if early_send_error is not None:
                raise early_send_error from resp_exc
            raise
    except (OSError, http.client.HTTPException) as exc:
        raise AdminError(
            f"HTTP PUT http://{host}:{port}{target} failed: {exc}"
        ) from exc
    finally:
        conn.close()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdminError(
            f"HTTP {status} from http://{host}:{port}{target} returned non-JSON: "
            f"{raw[:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise AdminError(f"HTTP {status} returned non-object JSON")
    return status, parsed


def _pick_timestamp(
    status_payload: dict[str, Any] | None, clock: Callable[[], float]
) -> int:
    local_now = int(clock())
    if status_payload is not None:
        server_time = status_payload.get("server_time")
        # Step backward only (RTC-less box behind wall clock); never let an
        # unauthenticated status response forge a future-dated signature.
        if type(server_time) is int and 0 <= server_time < local_now - 60:
            return server_time
    return local_now


def _preflight_mutation(
    host: str,
    port: int,
    before: dict[str, Any],
    *,
    psk: bytes,
) -> str:
    """Validate target auth/busy state and return its verified boot_id."""
    auth_mode = before.get("authentication")
    if auth_mode in {"unconfigured", "invalid-psk"}:
        detail = before.get("authentication_detail", auth_mode)
        raise AdminError(f"{host}:{port} cannot accept writes: {detail}")
    if auth_mode == "site-psk" and not psk:
        raise AdminError(f"{host}:{port} requires a site PSK; pass --psk-file FILE")
    if before.get("busy"):
        op = before.get("operation", "unknown")
        raise AdminError(f"{host}:{port} is busy (409): operation={op!r}")
    boot_id = before.get("boot_id")
    if not isinstance(boot_id, str) or not boot_id:
        raise AdminError(f"{host}:{port} status response missing boot_id")
    return boot_id


def http_status(
    target: str,
    *,
    port: int = DEFAULT_ADMIN_PORT,
    timeout: float = CLIENT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Fetch ``GET /v1/status`` from a Linux endpoint over LAN HTTP."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    code, payload = _request_json(
        host, resolved_port, "GET", "/v1/status", timeout=timeout
    )
    if code != 200:
        raise AdminError(
            f"status failed on {host}:{resolved_port} (HTTP {code}): "
            f"{payload.get('error', 'unknown error')}"
        )
    return {**payload, "target": f"{host}:{resolved_port}"}


def _booted_slot_status(
    status_payload: dict[str, Any],
) -> tuple[str | None, str | None]:
    rauc = status_payload.get("rauc")
    if not isinstance(rauc, dict):
        return None, None
    booted = rauc.get("booted")
    if not isinstance(booted, str):
        return None, None
    slots = rauc.get("slots")
    if not isinstance(slots, dict):
        return booted, None
    slot_info = slots.get(booted)
    if not isinstance(slot_info, dict):
        return booted, None
    boot_status = slot_info.get("boot_status")
    return booted, boot_status if isinstance(boot_status, str) else None


def http_flash(
    target: str,
    bundle: Path,
    *,
    psk: bytes,
    port: int = DEFAULT_ADMIN_PORT,
    expected_sha256: str | None = None,
    reboot: bool = True,
    wait: bool = True,
    dry_run: bool = False,
    wait_timeout: float = 150.0,
    poll_interval: float = 2.0,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """Flash a signed RAUC ``.raucb`` bundle over LAN HTTP and verify reboot."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    digest, size = _sha256_file(bundle, max_bytes=MAX_FIRMWARE_BYTES)
    if expected_sha256 is not None:
        normalized = expected_sha256.strip().lower()
        if not DIGEST.fullmatch(normalized):
            raise AdminError("expected --sha256 must be 64 lowercase hex characters")
        if not hmac.compare_digest(digest, normalized):
            raise AdminError(
                f"bundle SHA-256 mismatch: expected {normalized}, got {digest}"
            )

    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    if before.get("mode") != "rauc":
        raise AdminError(
            f"{host}:{resolved_port} is in mode {before.get('mode')!r}, not 'rauc'"
        )
    before_boot_id = _preflight_mutation(host, resolved_port, before, psk=psk)
    slot_before, _ = _booted_slot_status(before)
    version_before = before.get("firmware_version")
    if reboot and wait and slot_before is None:
        raise AdminError(
            f"{host}:{resolved_port} did not report a booted RAUC slot; "
            "refusing unverified reboot wait"
        )
    if dry_run:
        return 0, {
            "schema_version": 1,
            "action": "flash",
            "status": "dry-run",
            "dry_run": True,
            "target": f"{host}:{resolved_port}",
            "bundle": str(bundle),
            "sha256": digest,
            "bytes": size,
            "reboot": reboot,
            "version_before": version_before,
            "slot_before": slot_before,
            "before": before,
        }

    url_target = "/v1/firmware" if reboot else "/v1/firmware?reboot=0"
    ts = _pick_timestamp(before, clock)
    headers = build_auth_headers(
        "PUT", url_target, digest, psk, boot_id=before_boot_id, timestamp=ts
    )
    code, resp = _stream_file_put(
        host, resolved_port, url_target, bundle, size, headers=headers
    )
    if code not in (200, 202):
        raise AdminError(
            f"flash rejected by {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )

    result: dict[str, Any] = {
        "schema_version": 1,
        "action": "flash",
        "target": f"{host}:{resolved_port}",
        "bundle": str(bundle),
        "sha256": digest,
        "bytes": size,
        "reboot": reboot,
        "version_before": version_before,
        "slot_before": slot_before,
        "response": resp,
    }
    if not reboot or not wait:
        result["status"] = resp.get("status", "installed")
        return 0, result

    # Wait for the device to reboot into the newly flashed slot and mark it good.
    deadline = monotonic() + wait_timeout
    pause(min(3.0, poll_interval))
    saw_reboot = False
    last_status: dict[str, Any] | None = None
    while monotonic() < deadline:
        try:
            current = http_status(f"{host}:{resolved_port}", timeout=3.0)
        except AdminError:
            pause(poll_interval)
            continue
        last_status = current
        cur_boot_id = current.get("boot_id")
        if not isinstance(cur_boot_id, str) or not cur_boot_id:
            pause(poll_interval)
            continue
        if cur_boot_id == before_boot_id:
            pause(poll_interval)
            continue
        saw_reboot = True
        cur_slot, cur_boot_status = _booted_slot_status(current)
        if cur_slot == slot_before:
            result.update(
                {
                    "status": "rolled-back",
                    "rolled_back": True,
                    "version_after": current.get("firmware_version"),
                    "slot_after": cur_slot,
                    "boot_status": cur_boot_status,
                    "after": current,
                    "error": f"device rolled back to previous slot {cur_slot}",
                }
            )
            return 3, result
        health_confirmed = current.get("health_confirmed")
        if (
            cur_slot is not None
            and cur_boot_status == "good"
            and health_confirmed is True
        ):
            result.update(
                {
                    "status": "healthy",
                    "rolled_back": False,
                    "version_after": current.get("firmware_version"),
                    "slot_after": cur_slot,
                    "boot_status": cur_boot_status,
                    "health_confirmed": True,
                    "after": current,
                }
            )
            return 0, result
        pause(poll_interval)

    result.update(
        {
            "status": "timeout",
            "saw_reboot": saw_reboot,
            "after": last_status,
            "error": (
                f"{host}:{resolved_port} did not confirm new slot health within "
                f"{wait_timeout:g}s"
            ),
        }
    )
    return 1, result


def http_upgrade_release(
    target: str,
    artifact: Path,
    sha256: str,
    *,
    psk: bytes,
    port: int = DEFAULT_ADMIN_PORT,
    dry_run: bool = False,
    clock: Callable[[], float] = time.time,
) -> tuple[int, dict[str, Any]]:
    """Upload and activate an ADR 0018 ``.tar`` release bundle over LAN HTTP."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    try:
        bundle = verify_bundle(artifact, sha256)
    except UpdateError as exc:
        raise AdminError(str(exc)) from exc
    digest, size = _sha256_file(artifact, max_bytes=MAX_RELEASE_BYTES)
    assert digest == bundle.sha256
    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    boot_id = _preflight_mutation(host, resolved_port, before, psk=psk)
    url_target = "/v1/release?dry_run=1" if dry_run else "/v1/release"
    ts = _pick_timestamp(before, clock)
    headers = build_auth_headers(
        "PUT", url_target, digest, psk, boot_id=boot_id, timestamp=ts
    )
    code, resp = _stream_file_put(
        host, resolved_port, url_target, artifact, size, headers=headers
    )
    if "exit_code" in resp and isinstance(resp["exit_code"], int):
        return resp["exit_code"], {
            **resp,
            "action": "upgrade",
            "target": f"{host}:{resolved_port}",
            "dry_run": dry_run,
        }
    if code != 200:
        raise AdminError(
            f"release upgrade failed on {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return 0, {
        **resp,
        "action": "upgrade",
        "target": f"{host}:{resolved_port}",
        "dry_run": dry_run,
    }


def http_rename(
    target: str,
    spec: rename_mod.RenameSpec | None,
    *,
    hostname: str | None = None,
    psk: bytes,
    port: int = DEFAULT_ADMIN_PORT,
    restart: bool = True,
    dry_run: bool = False,
    clock: Callable[[], float] = time.time,
) -> tuple[int, dict[str, Any]]:
    """Update endpoint config and/or hostname over LAN HTTP."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    body_obj: dict[str, Any] = {"restart": restart, "dry_run": dry_run}
    if spec is not None:
        if spec.node_id is not None:
            body_obj["node_id"] = spec.node_id
        if spec.name is not None:
            body_obj["name"] = spec.name
        if spec.interface is not None:
            body_obj["interface"] = spec.interface
        if spec.host is not None:
            body_obj["host"] = spec.host
        if spec.clear_pairing:
            body_obj["clear_pairing"] = True
    if hostname is not None:
        validate_hostname(hostname)
        body_obj["hostname"] = hostname
    if spec is None and hostname is None:
        raise AdminError("specify at least one config field or --hostname")

    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    boot_id = _preflight_mutation(host, resolved_port, before, psk=psk)
    raw_body = json.dumps(body_obj, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    digest = hashlib.sha256(raw_body).hexdigest()
    ts = _pick_timestamp(before, clock)
    headers = {
        "Content-Type": JSON_CONTENT_TYPE,
        **build_auth_headers(
            "PUT", "/v1/config", digest, psk, boot_id=boot_id, timestamp=ts
        ),
    }
    code, resp = _request_json(
        host,
        resolved_port,
        "PUT",
        "/v1/config",
        headers=headers,
        body=raw_body,
        timeout=240.0,
    )
    if "exit_code" in resp and isinstance(resp["exit_code"], int):
        return resp["exit_code"], {**resp, "target": f"{host}:{resolved_port}"}
    if code != 200:
        raise AdminError(
            f"rename failed on {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return 0, {**resp, "target": f"{host}:{resolved_port}"}


def http_reboot(
    target: str,
    *,
    psk: bytes,
    port: int = DEFAULT_ADMIN_PORT,
    clock: Callable[[], float] = time.time,
) -> tuple[int, dict[str, Any]]:
    """Request an orderly reboot over LAN HTTP."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    boot_id = _preflight_mutation(host, resolved_port, before, psk=psk)
    empty_sha = hashlib.sha256(b"").hexdigest()
    ts = _pick_timestamp(before, clock)
    headers = build_auth_headers(
        "POST", "/v1/reboot", empty_sha, psk, boot_id=boot_id, timestamp=ts
    )
    code, resp = _request_json(
        host, resolved_port, "POST", "/v1/reboot", headers=headers, body=b""
    )
    if code not in (200, 202):
        raise AdminError(
            f"reboot failed on {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return 0, {**resp, "target": f"{host}:{resolved_port}"}


# -- Human-readable formatting -----------------------------------------------


def format_admin_status_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    target = payload.get("target")
    header = f"target: {target}" if isinstance(target, str) else "yoke-admin status"
    lines.append(header)
    lines.append(f"  hostname:   {payload.get('hostname', '?')}")
    if payload.get("yoke_version"):
        lines.append(f"  yoke:       {payload['yoke_version']}")
    lines.append(f"  mode:       {payload.get('mode', '?')}")
    lines.append(f"  auth:       {payload.get('authentication', '?')}")
    if payload.get("firmware_version"):
        lines.append(f"  firmware:   {payload['firmware_version']}")
    if payload.get("role"):
        lines.append(f"  role:       {payload['role']}")
    if payload.get("health_confirmed") is not None:
        lines.append(f"  confirmed:  {payload['health_confirmed']}")
    if payload.get("busy"):
        lines.append(f"  busy:       {payload.get('operation', True)}")
    endpoint = payload.get("endpoint")
    if isinstance(endpoint, dict):
        if "error" in endpoint:
            lines.append(f"  endpoint:   error: {endpoint['error']}")
        else:
            lines.append(
                f"  endpoint:   {endpoint.get('node_id', '?')} "
                f"({endpoint.get('role', '?')}/{endpoint.get('kind', '?')}, "
                f"name={endpoint.get('name', '?')!r}, "
                f"interface={endpoint.get('interface', '?')})"
            )
    rauc = payload.get("rauc")
    if isinstance(rauc, dict):
        if "error" in rauc:
            lines.append(f"  rauc:       error: {rauc['error']}")
        else:
            lines.append(
                f"  rauc:       booted={rauc.get('booted', '?')} "
                f"primary={rauc.get('boot_primary', '?')}"
            )
            slots = rauc.get("slots")
            if isinstance(slots, dict):
                for name in sorted(slots):
                    info = slots[name]
                    if isinstance(info, dict):
                        lines.append(
                            f"    slot {name}:   {info.get('slot', '?')} "
                            f"state={info.get('state', '?')} "
                            f"boot_status={info.get('boot_status', '?')}"
                        )
    updater = payload.get("updater")
    if isinstance(updater, dict):
        if "error" in updater:
            lines.append(f"  updater:    error: {updater['error']}")
        else:
            state = updater.get("state", {})
            phase = state.get("phase", "?") if isinstance(state, dict) else "?"
            lines.append(
                f"  updater:    current={updater.get('current', '?')} phase={phase}"
            )
    return "\n".join(lines)


def format_flash_text(result: dict[str, Any]) -> str:
    target = result.get("target", "?")
    status = result.get("status", "?")
    if status == "dry-run":
        return (
            f"dry-run: would flash {target} "
            f"({result.get('version_before')} [slot {result.get('slot_before')}], "
            f"{result.get('bytes', 0)} bytes)"
        )
    if result.get("rolled_back"):
        return f"flash {target}: ROLLED BACK ({result.get('error', '')})"
    if status == "healthy":
        return (
            f"flash {target}: healthy "
            f"({result.get('version_before')} [slot {result.get('slot_before')}] -> "
            f"{result.get('version_after')} [slot {result.get('slot_after')}], "
            f"boot_status={result.get('boot_status')})"
        )
    if status in {"installed", "pending-reboot"}:
        return f"flash {target}: {status} ({result.get('bytes', 0)} bytes)"
    return f"flash {target}: {status} ({result.get('error', '')})"


def render_admin_status_html(payload: dict[str, Any]) -> bytes:
    """Render a strictly read-only, CSP-locked HTML status page for ``GET /``.

    Every dynamic field is HTML-escaped; secrets and PSK bytes are never shown.
    """

    def esc(value: object) -> str:
        return html.escape(str(value), quote=True)

    hostname = esc(payload.get("hostname") or "yoke-endpoint")
    yoke_ver = esc(payload.get("yoke_version") or __version__)
    fw_ver_raw = payload.get("firmware_version")
    fw_ver = esc(fw_ver_raw) if fw_ver_raw else "n/a"
    mode = esc(payload.get("mode") or "unknown")
    role = esc(payload.get("role") or "unprovisioned")
    auth = esc(payload.get("authentication") or "unknown")
    health = payload.get("health_confirmed")
    health_label = (
        "confirmed" if health is True else ("pending" if health is False else "n/a")
    )
    busy_label = (
        esc(payload.get("operation") or "busy") if payload.get("busy") else "idle"
    )

    def row(label: str, value_html: str) -> str:
        return f"<tr><th>{label}</th><td>{value_html}</td></tr>"

    endpoint = payload.get("endpoint")
    if isinstance(endpoint, dict):
        if "error" in endpoint:
            endpoint_rows = row("Status", f"Error: {esc(endpoint['error'])}")
        else:
            pairing = endpoint.get("pairing")
            pair_text = "unpaired"
            if isinstance(pairing, dict) and pairing.get("producer"):
                pair_text = str(pairing["producer"])
            role_kind = (
                f"{esc(endpoint.get('role', '?'))} / {esc(endpoint.get('kind', '?'))}"
            )
            endpoint_rows = "".join(
                [
                    row("Node ID", f"<code>{esc(endpoint.get('node_id', '?'))}</code>"),
                    row("Name", esc(endpoint.get("name", "?"))),
                    row("Role / Kind", role_kind),
                    row(
                        "Interface",
                        f"<code>{esc(endpoint.get('interface', '?'))}</code>",
                    ),
                    row("Pairing", f"<code>{esc(pair_text)}</code>"),
                ]
            )
    else:
        endpoint_rows = row("Status", "Not configured")

    update_rows: list[str] = []
    rauc = payload.get("rauc")
    if isinstance(rauc, dict):
        if "error" in rauc:
            update_rows.append(row("RAUC", f"Error: {esc(rauc['error'])}"))
        else:
            booted = esc(rauc.get("booted", "?"))
            primary = esc(rauc.get("boot_primary", "?"))
            update_rows.append(
                row(
                    "Booted / Primary",
                    f"<code>{booted}</code> / <code>{primary}</code>",
                )
            )
            slots = rauc.get("slots")
            if isinstance(slots, dict):
                for name in sorted(slots):
                    info = slots[name]
                    if isinstance(info, dict):
                        slot_dev = esc(info.get("slot", "?"))
                        slot_st = esc(info.get("state", "?"))
                        boot_st = esc(info.get("boot_status", "?"))
                        update_rows.append(
                            row(
                                f"Slot {esc(name)}",
                                f"<code>{slot_dev}</code> ({slot_st}, boot={boot_st})",
                            )
                        )
    updater = payload.get("updater")
    if isinstance(updater, dict):
        if "error" in updater:
            update_rows.append(row("Updater", f"Error: {esc(updater['error'])}"))
        else:
            state = updater.get("state")
            phase = state.get("phase", "?") if isinstance(state, dict) else "?"
            current_rel = esc(updater.get("current", "?"))
            update_rows.append(
                row(
                    "Current release",
                    f"<code>{current_rel}</code> (phase: {esc(phase)})",
                )
            )
    if not update_rows:
        update_rows.append(row("Updater", "No slot/release status reported"))

    slots_html = "".join(update_rows)
    doc = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{hostname} · Yoke v{yoke_ver}</title>\n"
        "<style>"
        ":root{color-scheme:light dark;--bg:#f8f7f4;--fg:#17202a;--muted:#5b6470;"
        "--card:#ffffff;--line:#d9dce0;--pill:#e8eefc;--pill-fg:#244d9d;}"
        "@media(prefers-color-scheme:dark){:root{--bg:#15191f;--fg:#f3f4f6;"
        "--muted:#9aa4b2;--card:#1b2028;--line:#353d49;--pill:#223354;"
        "--pill-fg:#c6d6ff;}}"
        "body{margin:0;padding:24px;background:var(--bg);color:var(--fg);"
        "font:15px/1.5 system-ui,-apple-system,sans-serif;}"
        "main{max-width:720px;margin:0 auto;}"
        "header{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px 14px;"
        "margin-bottom:20px;border-bottom:1px solid var(--line);padding-bottom:14px;}"
        "h1{margin:0;font-size:22px;}"
        ".pill{display:inline-block;padding:2px 9px;border-radius:999px;"
        "background:var(--pill);color:var(--pill-fg);font-size:12px;font-weight:600;}"
        "section{background:var(--card);border:1px solid var(--line);"
        "border-radius:8px;padding:14px 18px;margin-bottom:16px;}"
        "h2{margin:0 0 10px;font-size:13px;text-transform:uppercase;"
        "letter-spacing:.06em;color:var(--muted);}"
        "table{width:100%;border-collapse:collapse;}"
        "th,td{text-align:left;padding:6px 0;border-top:1px solid var(--line);"
        "vertical-align:top;}"
        "tr:first-child th,tr:first-child td{border-top:0;}"
        "th{width:34%;color:var(--muted);font-weight:500;padding-right:12px;}"
        "code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:13px;}"
        "footer{font-size:12px;color:var(--muted);margin-top:18px;}"
        "a{color:var(--pill-fg);}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "<main>\n"
        "<header>"
        f"<h1>{hostname}</h1>"
        f'<span class="pill">Yoke v{yoke_ver}</span>'
        f'<span class="pill">Firmware {fw_ver}</span>'
        f'<span class="pill">{role}</span>'
        "</header>\n"
        "<section><h2>System</h2><table>"
        f"{row('Yoke version', f'<code>v{yoke_ver}</code>')}"
        f"{row('Firmware version', f'<code>{fw_ver}</code>')}"
        f"{row('Update mode', f'<code>{mode}</code>')}"
        f"{row('Health', f'{health_label} ({busy_label})')}"
        f"{row('Admin auth', f'<code>{auth}</code>')}"
        "</table></section>\n"
        f"<section><h2>Endpoint</h2><table>{endpoint_rows}</table></section>\n"
        f"<section><h2>Firmware / Slots</h2><table>{slots_html}</table></section>\n"
        "<footer>Read-only LAN status · "
        '<a href="/v1/status">JSON (/v1/status)</a></footer>\n'
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )
    return doc.encode("utf-8")
