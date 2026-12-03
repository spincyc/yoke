"""LAN HTTP administration, decoupled auth, signed OTA, and setup (ADRs 0032, 0036).

Provides a stdlib-only root maintenance daemon (``yoke-admin``, default TCP 9755)
and matching streaming HTTP client supporting three decoupled trust planes:
1. Cryptographically signed RAUC A/B ``.raucb`` firmware upgrades with monotonic
   anti-rollback (no site PSK required when a RAUC keyring is configured).
2. Household passphrase sessions (``scrypt`` + ``HttpOnly; SameSite=Strict``
   cookie / Bearer token), physical-presence unlock windows, and ADR 0032
   site-PSK HMAC authentication for config, enrollment, release, and reboot.
3. First-boot setup and box-to-box mesh PSK enrollment over RFC 9383 SPAKE2+
   (P-256) authenticated by a short-lived 8-digit setup PIN.

All operations stay outside YWP/1 multicast, never touch ``yoke.core``, and
keep ``/opt/yoke/updater.py`` isolated from ``/etc/yoke`` and ``/var/lib/yoke``.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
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
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from yoke import __version__, admin_auth, admin_ui, discover, pake, statefile
from yoke import config as config_mod
from yoke import rename as rename_mod
from yoke.core.types import NODE_ID_RE
from yoke.drivers.base import DriverError
from yoke.drivers.factory import build_driver
from yoke.drivers.usbip import MAX_SHARDS, expand_lane_busids
from yoke.net.notify import SystemdNotifier
from yoke.net.runner import commission_state
from yoke.update import (
    DIGEST,
    MAX_ARCHIVE,
    CommandRunner,
    SubprocessRunner,
    UpdateError,
    verify_bundle,
)
from yoke.usb.control import DEFAULT_SOCKET
from yoke.usb_topology import (
    DEFAULT_SYSFS_UDC,
    DEFAULT_SYSFS_USB,
    DEFAULT_TLSD_STATUS,
    build_computer_usb_topology,
    build_device_usb_topology,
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
MAX_MANIFEST_BYTES = 256 * 1024
STREAM_CHUNK_BYTES = 64 * 1024

STATUS_DEADLINE_SECONDS = 15.0
UPLOAD_DEADLINE_SECONDS = 300.0
CLIENT_TIMEOUT_SECONDS = 30.0
CLIENT_UPLOAD_TIMEOUT_SECONDS = 300.0

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
HTML_CSP = admin_ui.HTML_CSP
JS_CONTENT_TYPE = admin_ui.JS_CONTENT_TYPE
OCTET_CONTENT_TYPE = "application/octet-stream"
render_admin_status_html = admin_ui.render_admin_status_html

_NONCE_RE = re.compile(r"[0-9a-fA-F]{16,64}\Z")
_HOSTNAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_BUSID_RE = re.compile(r"[0-9]+-[0-9]+(?:\.[0-9]+)*(?:#[0-7])?\Z")
_PHYSICAL_BUSID_RE = re.compile(r"[0-9]+-[0-9]+(?:\.[0-9]+)*\Z")
_MODE_VALUES = frozenset({"auto", "rauc", "updater"})
_SIGNED_POLICY_VALUES = frozenset({"auto", "open", "session", "psk"})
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


def _validate_http_url(url: str, *, field_name: str = "URL") -> str:
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or "\x00" in cleaned:
        raise AdminError(f"invalid {field_name}: {url!r}")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AdminError(f"{field_name} must be an http:// or https:// URL: {url!r}")
    return cleaned


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _default_url_fetch(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"yoke-admin/{__version__}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_MANIFEST_BYTES + 1)
    except (OSError, urllib.error.URLError) as exc:
        raise AdminError(f"failed to fetch {url}: {exc}") from exc
    if len(data) > MAX_MANIFEST_BYTES:
        raise AdminError(
            f"release manifest from {url} exceeds {MAX_MANIFEST_BYTES} bytes"
        )
    return bytes(data)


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
    auth_file: Path | None = None
    presence_file: Path | None = None
    setup_pin_file: Path | None = None
    min_version_file: Path = admin_auth.DEFAULT_MIN_VERSION_FILE
    local_ca_file: Path = admin_auth.DEFAULT_LOCAL_CA_FILE
    signed_firmware_policy: str = "auto"
    release_channel_url: str | None = None
    firmware_cooldown_seconds: float = 15.0
    usb_sysfs_root: Path = DEFAULT_SYSFS_USB
    state_file: Path = Path("/var/lib/yoke/state.json")
    scrypt_n: int = admin_auth._SCRYPT_N
    tlsd_status_path: Path = DEFAULT_TLSD_STATUS
    gadget_socket_path: str = DEFAULT_SOCKET
    udc_sysfs_root: Path = DEFAULT_SYSFS_UDC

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
        if self.signed_firmware_policy not in _SIGNED_POLICY_VALUES:
            raise AdminError(
                f"signed_firmware_policy must be one of {sorted(_SIGNED_POLICY_VALUES)}"
            )
        if self.reboot_delay < 0:
            raise AdminError("reboot_delay must be non-negative")
        if self.firmware_cooldown_seconds < 0:
            raise AdminError("firmware_cooldown_seconds must be non-negative")
        if self.release_channel_url is not None:
            _validate_http_url(
                self.release_channel_url, field_name="release_channel_url"
            )

    @property
    def effective_auth_file(self) -> Path:
        if self.auth_file is not None:
            return self.auth_file
        if self.config_path != rename_mod.DEFAULT_CONFIG:
            return self.config_path.parent / "admin-auth.json"
        return admin_auth.DEFAULT_AUTH_FILE

    @property
    def effective_presence_file(self) -> Path:
        if self.presence_file is not None:
            return self.presence_file
        if self.staging_dir == Path("/run/yoke-admin"):
            return admin_auth.DEFAULT_PRESENCE_FILE
        return (
            self.staging_dir.with_name(self.staging_dir.name + "-auth")
            / "presence-until"
        )

    @property
    def effective_setup_pin_file(self) -> Path:
        if self.setup_pin_file is not None:
            return self.setup_pin_file
        if self.staging_dir == Path("/run/yoke-admin"):
            return admin_auth.DEFAULT_SETUP_PIN_FILE
        return self.staging_dir.with_name(self.staging_dir.name + "-auth") / "setup-pin"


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
        discover_fn: Callable[[], list[discover.DiscoveredAppliance]] | None = None,
        url_fetch_fn: Callable[[str, float], bytes] | None = None,
    ) -> None:
        self.cfg = cfg
        self.runner: CommandRunner = SubprocessRunner() if runner is None else runner
        self._service_factory = service_factory
        self._reboot_fn = reboot_fn
        self.clock = clock
        self._hostname_fn = hostname_fn
        self._discover_fn = discover_fn
        self._url_fetch_fn: Callable[[str, float], bytes] = (
            _default_url_fetch if url_fetch_fn is None else url_fetch_fn
        )
        self.nonces = NonceCache()
        self.auth_store = admin_auth.AdminAuthStore(
            cfg.effective_auth_file,
            boot_id=cfg.boot_id,
            scrypt_n=cfg.scrypt_n,
        )
        self.pin_manager = admin_auth.SetupPinManager(
            cfg.effective_setup_pin_file,
            boot_id=cfg.boot_id,
            scrypt_n=cfg.scrypt_n,
        )
        self.login_limiter = admin_auth.SlidingWindowLimiter(
            max_events=10, window_seconds=300.0
        )
        self.firmware_limiter = admin_auth.SlidingWindowLimiter(
            max_events=1, window_seconds=cfg.firmware_cooldown_seconds
        )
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

    def is_setup_mode(self) -> bool:
        if self.cfg.open_mode:
            return not self.cfg.config_path.exists()
        if not self.cfg.config_path.exists():
            return True
        return bool(self.cfg.psk_file is None or not self.cfg.psk_file.exists())

    def rauc_keyring_path(self) -> Path | None:
        candidate = admin_auth.read_rauc_keyring_path(self.cfg.rauc_config)
        if candidate is not None and candidate.is_file():
            return candidate
        return None

    def signed_firmware_open(self) -> bool:
        if self.effective_mode() != "rauc":
            return False
        if self.cfg.signed_firmware_policy == "open":
            return True
        if self.cfg.signed_firmware_policy == "auto":
            return self.rauc_keyring_path() is not None
        return False

    def presence_status(self) -> tuple[bool, int]:
        return admin_auth.check_presence_unlock(
            self.cfg.effective_presence_file, now=self.clock()
        )

    def current_firmware_version(self) -> str | None:
        return _read_optional_text(self.cfg.firmware_version_file)

    def current_min_version(self) -> str | None:
        return admin_auth.effective_version_floor(
            self.cfg.min_version_file, self.current_firmware_version()
        )

    def verify_rauc_bundle(
        self,
        bundle_path: Path,
        *,
        allow_downgrade: bool,
        is_operator: bool,
    ) -> dict[str, Any] | None:
        """Verify bundle signature via ``rauc info`` and enforce anti-rollback."""
        base_keyring = self.rauc_keyring_path()
        if base_keyring is None:
            if not is_operator:
                raise _HttpRejectError(
                    503,
                    "RAUC keyring is not configured; cannot verify signed firmware",
                )
            return None
        keyring_path, cleanup_keyring = admin_auth.prepare_effective_keyring(
            base_keyring, self.cfg.local_ca_file, self.cfg.staging_dir
        )
        try:
            res = self.runner.run(
                [
                    self.cfg.rauc_bin,
                    "info",
                    f"--keyring={keyring_path}",
                    "--output-format=json",
                    str(bundle_path),
                ],
                timeout=60.0,
            )
        finally:
            if cleanup_keyring:
                with contextlib.suppress(FileNotFoundError):
                    keyring_path.unlink()
        if res.returncode != 0:
            detail = res.output[-512:].strip()
            raise _HttpRejectError(
                400, f"RAUC bundle signature/metadata verification failed: {detail}"
            )
        try:
            info = admin_auth.parse_rauc_bundle_info(res.output)
        except admin_auth.AuthError as exc:
            raise _HttpRejectError(400, str(exc)) from exc
        bundle_ver = info.get("version")
        floor = self.current_min_version()
        if (
            isinstance(bundle_ver, str)
            and bundle_ver.strip()
            and floor is not None
            and admin_auth.compare_versions(bundle_ver, floor) <= 0
            and not (allow_downgrade and is_operator)
        ):
            raise _HttpRejectError(
                409,
                f"bundle version {bundle_ver!r} is not newer than anti-rollback "
                f"floor {floor!r}; operator auth with allow_downgrade=1 required",
                extra={"bundle_version": bundle_ver, "min_version": floor},
            )
        return info

    def list_usb_devices(self) -> list[dict[str, str]]:
        root = self.cfg.usb_sysfs_root
        if not root.is_dir():
            return []
        devices: list[dict[str, str]] = []
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            name = entry.name
            if not _PHYSICAL_BUSID_RE.fullmatch(name) or not entry.is_dir():
                continue
            dev_class = _read_optional_text(entry / "bDeviceClass") or ""
            if dev_class.lower() == "09":
                continue
            vid = _read_optional_text(entry / "idVendor")
            pid = _read_optional_text(entry / "idProduct")
            if vid is None or pid is None:
                continue
            devices.append(
                {
                    "busid": name,
                    "vendor": vid,
                    "product": pid,
                    "manufacturer": _read_optional_text(entry / "manufacturer") or "",
                    "product_name": _read_optional_text(entry / "product") or "",
                    "device_class": dev_class,
                }
            )
        return devices

    def _detect_auto_usb_busids(self) -> list[str]:
        root = self.cfg.usb_sysfs_root
        if root.is_dir():
            try:
                entries = sorted(root.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            valid_names = [
                entry.name
                for entry in entries
                if _PHYSICAL_BUSID_RE.fullmatch(entry.name) and entry.is_dir()
            ]
            top_hubs: list[str] = []
            for entry in entries:
                name = entry.name
                if (
                    "." in name
                    or not _PHYSICAL_BUSID_RE.fullmatch(name)
                    or not entry.is_dir()
                ):
                    continue
                dev_class = (_read_optional_text(entry / "bDeviceClass") or "").lower()
                if dev_class == "09":
                    top_hubs.append(name)
            if top_hubs:
                populated = [
                    hub
                    for hub in top_hubs
                    if any(n.startswith(f"{hub}.") for n in valid_names)
                ]
                return populated if populated else top_hubs
        detected = [dev["busid"] for dev in self.list_usb_devices()]
        return detected if detected else ["1-1"]

    def usb_topology(self) -> dict[str, Any]:
        """Return live USB resource usage, hub/device chain, and errors (ADR 0038)."""
        agent_cfg: config_mod.AgentConfig | None = None
        if self.cfg.config_path.exists():
            with contextlib.suppress(config_mod.ConfigError, OSError):
                agent_cfg = config_mod.load(self.cfg.config_path)

        node_id: str | None = agent_cfg.node.node_id if agent_cfg is not None else None
        role = self._appliance_role()
        if role is None and agent_cfg is not None:
            driver_type = agent_cfg.driver.get("type")
            if driver_type == "usb-gadget":
                role = "computer"
            elif driver_type == "usbip":
                role = "device"
            elif agent_cfg.node.role.value == "consumer":
                role = "computer"
            elif agent_cfg.node.role.value == "producer":
                role = "device"

        if role == "computer":
            udc = ""
            socket_path = self.cfg.gadget_socket_path
            if agent_cfg is not None:
                raw_udc = agent_cfg.driver.get("udc")
                if isinstance(raw_udc, str) and raw_udc.strip():
                    udc = raw_udc.strip()
                raw_sock = agent_cfg.driver.get("socket")
                if (
                    socket_path == DEFAULT_SOCKET
                    and isinstance(raw_sock, str)
                    and raw_sock.strip()
                ):
                    socket_path = raw_sock.strip()
            return build_computer_usb_topology(
                udc=udc,
                socket_path=socket_path,
                sysfs_udc=self.cfg.udc_sysfs_root,
                node_id=node_id,
            )

        configured_busids: list[str] | None = None
        if agent_cfg is not None:
            raw_busids = agent_cfg.driver.get("busids")
            raw_lanes = agent_cfg.driver.get("lanes")
            if isinstance(raw_busids, list):
                cleaned = [
                    b.strip() for b in raw_busids if isinstance(b, str) and b.strip()
                ]
                if cleaned:
                    lanes_val = raw_lanes if type(raw_lanes) is int else None
                    try:
                        configured_busids = expand_lane_busids(cleaned, lanes_val)
                    except DriverError:
                        configured_busids = cleaned
        return build_device_usb_topology(
            sysfs_dir=self.cfg.usb_sysfs_root,
            tlsd_status_path=self.cfg.tlsd_status_path,
            configured_busids=configured_busids,
            node_id=node_id,
        )

    def discover_fleet(self) -> list[dict[str, Any]]:
        if self._discover_fn is not None:
            found = self._discover_fn()
        else:
            found = discover.discover_mdns(timeout=1.5, probe_status=False)
        return [item.to_dict() for item in found]

    def provision_endpoint(
        self,
        *,
        role: str,
        node_id: str,
        name: str | None,
        psk_hex: str,
        busids: list[str] | None = None,
        lanes: int | None = None,
        lane: int | None = None,
        host: str = "auto",
        interface: str = "0.0.0.0",
        udc: str = "fcc00000.usb",
        port: int = 3240,
        passphrase: str | None = None,
        auth_verifier: dict[str, Any] | None = None,
        new_hostname: str | None = None,
        restart: bool = False,
    ) -> dict[str, Any]:
        """Atomically provision PSK, household auth, agent.toml, role, and state."""
        if role not in {"computer", "device"}:
            raise AdminError(f"role must be 'computer' or 'device', got {role!r}")
        if not isinstance(node_id, str) or not NODE_ID_RE.fullmatch(node_id):
            raise AdminError(f"invalid node_id: {node_id!r}")
        display_name = (
            name.strip() if isinstance(name, str) and name.strip() else node_id
        )
        if len(display_name) > 64 or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F for ch in display_name
        ):
            raise AdminError("name must be 1 to 64 printable characters")
        cleaned_psk = psk_hex.strip()
        if (
            len(cleaned_psk) < 64
            or len(cleaned_psk) > 4096
            or any(ch not in "0123456789abcdefABCDEF" for ch in cleaned_psk)
        ):
            raise AdminError("psk must be at least 64 hex characters")
        try:
            ipaddress.IPv4Address(interface)
        except ValueError as exc:
            raise AdminError(f"invalid interface IPv4: {interface!r}") from exc
        if new_hostname is not None:
            validate_hostname(new_hostname)

        resolved_busids: list[str] = []
        if role == "device":
            if lanes is not None and (
                type(lanes) is not int or not 1 <= lanes <= MAX_SHARDS
            ):
                raise AdminError(f"lanes must be an integer 1..{MAX_SHARDS}: {lanes!r}")
            raw_busids = busids or ["auto"]
            if raw_busids == ["auto"]:
                resolved_busids = self._detect_auto_usb_busids()
            else:
                for bid in raw_busids:
                    if not isinstance(bid, str) or not _BUSID_RE.fullmatch(bid):
                        raise AdminError(f"invalid USB busid: {bid!r}")
                    if bid not in resolved_busids:
                        resolved_busids.append(bid)
            if lanes is not None and lanes > 1:
                try:
                    expand_lane_busids(resolved_busids, lanes)
                except DriverError as exc:
                    raise AdminError(str(exc)) from exc
            if host != "auto":
                try:
                    ipaddress.IPv4Address(host)
                except ValueError as exc:
                    raise AdminError(
                        f"device driver host must be 'auto' or IPv4: {host!r}"
                    ) from exc
        elif lane is not None and (type(lane) is not int or not 0 <= lane < 64):
            raise AdminError(f"lane must be an integer 0..63: {lane!r}")

        psk_path = self.cfg.psk_file or config_mod.DEFAULT_PSK_PATH
        admin_auth._atomic_write_text(psk_path, f"{cleaned_psk}\n", mode=0o600)

        if passphrase is not None:
            self.auth_store.set_password(passphrase)
        elif auth_verifier is not None:
            self.auth_store.import_verifier(auth_verifier)

        if self.cfg.role_dir.is_dir():
            for marker in ("role-computer", "role-device"):
                with contextlib.suppress(FileNotFoundError):
                    (self.cfg.role_dir / marker).unlink()
            (self.cfg.role_dir / f"role-{role}").write_text("", encoding="utf-8")

        if role == "device":
            bus_list = ", ".join(_toml_quote(b) for b in resolved_busids)
            lanes_line = f"lanes = {lanes}\n" if lanes is not None and lanes > 1 else ""
            toml_text = (
                f"node_id = {_toml_quote(node_id)}\n"
                'role = "producer"\n'
                'kind = "usb"\n'
                f"name = {_toml_quote(display_name)}\n"
                f"psk_file = {_toml_quote(str(psk_path))}\n"
                f"state_file = {_toml_quote(str(self.cfg.state_file))}\n"
                f"interface = {_toml_quote(interface)}\n\n"
                "[driver]\n"
                'type = "usbip"\n'
                f"host = {_toml_quote(host)}\n"
                f"port = {int(port)}\n"
                f"busids = [{bus_list}]\n"
                f"{lanes_line}"
                'bindings = "external"\n'
                'admission = "nftables"\n'
            )
        else:
            lane_line = f"lane = {lane}\n" if lane is not None else ""
            toml_text = (
                f"node_id = {_toml_quote(node_id)}\n"
                'role = "consumer"\n'
                'kind = "usb"\n'
                f"name = {_toml_quote(display_name)}\n"
                f"psk_file = {_toml_quote(str(psk_path))}\n"
                f"state_file = {_toml_quote(str(self.cfg.state_file))}\n"
                f"interface = {_toml_quote(interface)}\n\n"
                "[driver]\n"
                'type = "usb-gadget"\n'
                f"udc = {_toml_quote(udc)}\n"
                f"{lane_line}"
            )

        # Validate generated agent.toml + driver contract before replacing config_path
        admin_auth._atomic_write_text(self.cfg.config_path, toml_text, mode=0o640)
        loaded_cfg = config_mod.load(self.cfg.config_path)
        build_driver(loaded_cfg)
        commission_msg = commission_state(loaded_cfg, wall_clock=self.clock)

        if new_hostname is not None:
            self.apply_hostname(new_hostname)
        self.pin_manager.clear_pin()

        if restart:
            with contextlib.suppress(Exception):
                svc = self.make_service_controller()
                svc.start()

        out: dict[str, Any] = {
            "status": "provisioned",
            "role": role,
            "node_id": node_id,
            "name": display_name,
            "interface": interface,
            "host": host if role == "device" else None,
            "busids": resolved_busids if role == "device" else None,
            "commissioned": commission_msg,
        }
        if role == "device" and lanes is not None and lanes > 1:
            out["lanes"] = lanes
        if role == "computer" and lane is not None:
            out["lane"] = lane
        return out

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
        presence_active, presence_remaining = self.presence_status()
        setup_mode = self.is_setup_mode()
        if setup_mode:
            with contextlib.suppress(OSError, admin_auth.AuthError):
                self.pin_manager.ensure_pin()
        payload: dict[str, Any] = {
            "schema_version": 1,
            "api_version": 1,
            "yoke_version": __version__,
            "mode": mode,
            "authentication": auth_mode,
            "setup_mode": setup_mode,
            "signed_firmware_policy": self.cfg.signed_firmware_policy,
            "signed_firmware_open": self.signed_firmware_open(),
            "password_configured": self.auth_store.is_configured(),
            "presence_active": presence_active,
            "presence_remaining": presence_remaining,
            "release_channel_configured": self.cfg.release_channel_url is not None,
            "min_firmware_version": self.current_min_version(),
            "boot_id": self.cfg.boot_id,
            "busy": operation is not None or reboot_pending,
            "operation": "pending-reboot" if reboot_pending else operation,
            "hostname": self._hostname_fn(),
            "firmware_version": self.current_firmware_version(),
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
        extra_headers: dict[str, str] | None = None,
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
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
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

    def _send_js(self, status: int, body: bytes) -> None:
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.connection.settimeout(5.0)
        self.send_response_only(status)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Type", JS_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        with contextlib.suppress(OSError):
            self.wfile.flush()

    def _check_host_header(self) -> None:
        host_header = self.headers.get("Host")
        if host_header is not None and not admin_auth.is_allowed_host_header(
            host_header, local_hostname=self._backend._hostname_fn()
        ):
            raise _HttpRejectError(
                403, "Host header rejected (DNS-rebinding protection)"
            )

    def _has_csrf_header(self) -> bool:
        return self.headers.get("X-Yoke-CSRF", "").strip() == "1"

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
        self,
        method: str,
        target: str,
        *,
        require_sha256: bool,
        allow_signed_firmware: bool = False,
    ) -> tuple[str | None, str]:
        """Verify request authorization BEFORE reading any request body bytes.

        Returns ``(expected_sha256, auth_kind)`` where ``auth_kind`` is one of
        ``"open"``, ``"psk"``, ``"session"``, ``"presence"``, or
        ``"signed-firmware"``. Explicit credentials that fail verification
        always return HTTP 401 and never downgrade to unauthenticated access.
        """
        self._check_host_header()

        raw_sha = self.headers.get("X-Yoke-SHA256")
        if raw_sha is not None:
            raw_sha = raw_sha.strip().lower()
            if not DIGEST.fullmatch(raw_sha):
                raise _HttpRejectError(
                    400, "X-Yoke-SHA256 must be 64 lowercase hex chars"
                )

        auth_mode, psk, auth_error = self._backend.resolve_auth()
        if auth_mode == "open-unauthenticated":
            if require_sha256 and raw_sha is None:
                raise _HttpRejectError(400, "X-Yoke-SHA256 header is required")
            return raw_sha, "open"

        # 1. Explicit ADR 0032 site-PSK HMAC headers
        has_psk_headers = any(
            self.headers.get(h) is not None
            for h in (
                "X-Yoke-Auth",
                "X-Yoke-Boot-ID",
                "X-Yoke-Timestamp",
                "X-Yoke-Nonce",
            )
        )
        if has_psk_headers:
            if psk is None:
                raise _HttpRejectError(
                    503, auth_error or f"admin authentication is {auth_mode}"
                )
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
            return raw_sha, "psk"

        # 2. Household Bearer session token
        raw_authz = self.headers.get("Authorization")
        if raw_authz is not None:
            parts = raw_authz.strip().split(None, 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                raise _HttpRejectError(
                    401, "Authorization header must use Bearer token"
                )
            if not self._backend.auth_store.verify_session(
                parts[1].strip(), self._backend.clock()
            ):
                raise _HttpRejectError(401, "invalid or expired session token")
            if require_sha256 and raw_sha is None:
                raise _HttpRejectError(400, "X-Yoke-SHA256 header is required")
            return raw_sha, "session"

        # 3. Household HttpOnly session cookie (requires X-Yoke-CSRF: 1)
        cookie_token = admin_auth.extract_session_cookie(self.headers.get("Cookie"))
        if cookie_token is not None:
            if not self._has_csrf_header():
                raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
            if not self._backend.auth_store.verify_session(
                cookie_token, self._backend.clock()
            ):
                raise _HttpRejectError(401, "invalid or expired session cookie")
            if require_sha256 and raw_sha is None:
                raise _HttpRejectError(400, "X-Yoke-SHA256 header is required")
            return raw_sha, "session"

        # 4. Physical-presence unlock window (requires X-Yoke-CSRF: 1)
        presence_active, _ = self._backend.presence_status()
        if presence_active and self._has_csrf_header():
            if require_sha256 and raw_sha is None:
                raise _HttpRejectError(400, "X-Yoke-SHA256 header is required")
            return raw_sha, "presence"

        # 5. Unauthenticated signed RAUC firmware path (ADR 0036 Trust Plane A)
        if allow_signed_firmware and self._backend.signed_firmware_open():
            if not self._has_csrf_header():
                raise _HttpRejectError(
                    403, "missing X-Yoke-CSRF: 1 header for signed firmware upgrade"
                )
            allowed, retry = self._backend.firmware_limiter.check_and_record(
                self._backend.clock()
            )
            if not allowed:
                raise _HttpRejectError(
                    429,
                    f"signed firmware upgrade rate-limited; retry after {retry}s",
                    extra={"retry_after": retry},
                )
            return raw_sha, "signed-firmware"

        # 6. No valid auth supplied -> fail closed
        has_any_auth = psk is not None or self._backend.auth_store.is_configured()
        if not has_any_auth:
            raise _HttpRejectError(
                503, auth_error or f"admin authentication is {auth_mode}"
            )
        if raw_sha is None:
            raise _HttpRejectError(401, "X-Yoke-SHA256 header is required")
        raise _HttpRejectError(
            401,
            "missing authentication headers "
            "(X-Yoke-Boot-ID, X-Yoke-Timestamp, X-Yoke-Nonce, X-Yoke-Auth) "
            "or operator session",
        )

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
        except (
            AdminError,
            admin_auth.AuthError,
            pake.PakeError,
            rename_mod.RenameError,
            UpdateError,
        ) as exc:
            self._send_json(400, {"error": str(exc)})
        except TimeoutError:
            self._send_json(408, {"error": "request timed out"})
        except OSError as exc:
            self._send_json(500, {"error": f"I/O failure: {exc}"})

    def _read_json_body(
        self, *, max_bytes: int = MAX_CONFIG_BYTES, expected_sha256: str | None = None
    ) -> dict[str, Any]:
        self._require_content_type("application/json")
        length = self._parse_content_length(max_bytes=max_bytes, allow_zero=False)
        raw_body, _ = self._read_bounded_bytes(
            length,
            expected_sha256=expected_sha256,
            deadline_seconds=STATUS_DEADLINE_SECONDS,
        )
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _HttpRejectError(400, f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise _HttpRejectError(400, "JSON body must be an object")
        return body

    # -- GET / HEAD ----------------------------------------------------------

    def do_GET(self) -> None:
        def _run() -> None:
            self._parse_content_length(max_bytes=0, allow_zero=True)
            path, query = self._parse_request_target()
            if path == "/" and not query:
                self._send_html(
                    200,
                    render_admin_status_html(
                        self._backend.status_payload(),
                        usb_topology=self._backend.usb_topology(),
                    ),
                )
                return
            if path == "/assets/admin.js" and not query:
                self._send_js(200, admin_ui.ADMIN_JS)
                return
            if path == "/v1/status" and not query:
                self._send_json(200, self._backend.status_payload())
                return
            if path == "/v1/usb/devices" and not query:
                self._send_json(200, {"devices": self._backend.list_usb_devices()})
                return
            if path == "/v1/usb/topology" and not query:
                self._send_json(200, self._backend.usb_topology())
                return
            if path == "/v1/fleet" and not query:
                self._send_json(200, {"devices": self._backend.discover_fleet()})
                return
            if path == "/v1/pake/params" and not query:
                if not self._backend.is_setup_mode():
                    raise _HttpRejectError(
                        409, "endpoint is already provisioned (not in setup mode)"
                    )
                self._send_json(200, self._backend.pin_manager.get_salt_info())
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
        params = _parse_query(
            raw_query, allowed=frozenset({"reboot", "allow_downgrade"})
        )
        reboot = _parse_bool_flag(params.get("reboot"), default=True)
        allow_downgrade = _parse_bool_flag(params.get("allow_downgrade"), default=False)
        self._require_content_type(OCTET_CONTENT_TYPE)
        length = self._parse_content_length(
            max_bytes=MAX_FIRMWARE_BYTES, allow_zero=False
        )
        expected_sha, auth_kind = self._authenticate_mutation(
            "PUT",
            self.path,
            require_sha256=False,
            allow_signed_firmware=True,
        )
        is_operator = auth_kind in {"open", "psk", "session", "presence"}
        if allow_downgrade and not is_operator:
            raise _HttpRejectError(
                401, "allow_downgrade=1 requires operator authentication"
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
            bundle_info: dict[str, Any] | None = None
            try:
                bundle_info = self._backend.verify_rauc_bundle(
                    tmp_path,
                    allow_downgrade=allow_downgrade,
                    is_operator=is_operator,
                )
                install_cmd = [self._backend.cfg.rauc_bin, "install"]
                base_kr = self._backend.rauc_keyring_path()
                eff_kr: Path | None = None
                cleanup_kr = False
                if base_kr is not None and self._backend.cfg.local_ca_file.is_file():
                    eff_kr, cleanup_kr = admin_auth.prepare_effective_keyring(
                        base_kr,
                        self._backend.cfg.local_ca_file,
                        self._backend.cfg.staging_dir,
                    )
                    install_cmd.append(f"--keyring={eff_kr}")
                install_cmd.append(str(tmp_path))
                try:
                    res = self._backend.runner.run(install_cmd, timeout=300.0)
                finally:
                    if cleanup_kr and eff_kr is not None:
                        with contextlib.suppress(FileNotFoundError):
                            eff_kr.unlink()
            finally:
                with contextlib.suppress(FileNotFoundError):
                    tmp_path.unlink()
            if res.returncode != 0:
                detail = res.output[-1024:].strip()
                raise _HttpRejectError(
                    400,
                    f"rauc install failed ({res.returncode}): {detail}",
                )
            if (
                bundle_info is not None
                and isinstance(bundle_info.get("version"), str)
                and bundle_info["version"].strip()
            ):
                admin_auth.advance_version_floor(
                    self._backend.cfg.min_version_file, bundle_info["version"]
                )
            rauc_after = self._backend._rauc_status()
            resp_base: dict[str, Any] = {
                "action": "firmware",
                "sha256": digest,
                "bytes": length,
                "reboot": reboot,
                "auth_kind": auth_kind,
                "rauc": rauc_after,
            }
            if bundle_info is not None:
                resp_base["bundle_version"] = bundle_info.get("version")
            if reboot:
                self._backend.mark_reboot_pending()
                try:
                    self._send_json(
                        202,
                        {**resp_base, "status": "pending-reboot"},
                    )
                finally:
                    self._backend.start_reboot_timer()
            else:
                self._send_json(
                    200,
                    {**resp_base, "status": "installed"},
                )

    def _handle_put_release(self, raw_query: str) -> None:
        params = _parse_query(raw_query, allowed=frozenset({"dry_run"}))
        dry_run = _parse_bool_flag(params.get("dry_run"), default=False)
        self._require_content_type(OCTET_CONTENT_TYPE)
        length = self._parse_content_length(
            max_bytes=MAX_RELEASE_BYTES, allow_zero=False
        )
        expected_sha, _auth_kind = self._authenticate_mutation(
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
        expected_sha, _auth_kind = self._authenticate_mutation(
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
            if path == "/v1/reboot" and not query:
                self._handle_post_reboot()
                return
            if path == "/v1/firmware/pull":
                self._handle_post_firmware_pull(query)
                return
            if path == "/v1/auth/login" and not query:
                self._handle_post_auth_login()
                return
            if path == "/v1/auth/logout" and not query:
                self._handle_post_auth_logout()
                return
            if path == "/v1/auth/password" and not query:
                self._handle_post_auth_password()
                return
            if path == "/v1/pake/start" and not query:
                self._handle_post_pake_start()
                return
            if path == "/v1/pake/finish" and not query:
                self._handle_post_pake_finish()
                return
            if path == "/v1/setup/init" and not query:
                self._handle_post_setup_init()
                return
            if path == "/v1/setup/join" and not query:
                self._handle_post_setup_join()
                return
            if path == "/v1/enroll" and not query:
                self._handle_post_enroll()
                return
            self._send_json(404, {"error": "not found"})

        self._dispatch_guarded(_run)

    def _handle_post_reboot(self) -> None:
        length = self._parse_content_length(max_bytes=MAX_REBOOT_BYTES, allow_zero=True)
        expected_sha, _auth_kind = self._authenticate_mutation(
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

    def _handle_post_firmware_pull(self, raw_query: str) -> None:
        params = _parse_query(
            raw_query, allowed=frozenset({"reboot", "allow_downgrade", "dry_run"})
        )
        reboot = _parse_bool_flag(params.get("reboot"), default=True)
        allow_downgrade = _parse_bool_flag(params.get("allow_downgrade"), default=False)
        dry_run = _parse_bool_flag(params.get("dry_run"), default=False)
        length = self._parse_content_length(max_bytes=MAX_REBOOT_BYTES, allow_zero=True)
        expected_sha, auth_kind = self._authenticate_mutation(
            "POST",
            self.path,
            require_sha256=False,
            allow_signed_firmware=True,
        )
        is_operator = auth_kind in {"open", "psk", "session", "presence"}
        if allow_downgrade and not is_operator:
            raise _HttpRejectError(
                401, "allow_downgrade=1 requires operator authentication"
            )
        raw_body, _ = self._read_bounded_bytes(
            length,
            expected_sha256=expected_sha,
            deadline_seconds=STATUS_DEADLINE_SECONDS,
        )
        if raw_body.strip():
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise _HttpRejectError(400, f"invalid JSON body: {exc}") from exc
            if not isinstance(parsed_body, dict) or parsed_body:
                raise _HttpRejectError(
                    400,
                    "POST /v1/firmware/pull uses only the configured "
                    "release_channel_url and accepts no URL overrides",
                )
        if self._backend.effective_mode() != "rauc":
            raise _HttpRejectError(
                409, "POST /v1/firmware/pull requires a RAUC appliance"
            )
        channel_url = self._backend.cfg.release_channel_url
        if not channel_url:
            raise _HttpRejectError(
                409, "no release_channel_url is configured on this appliance"
            )

        with self._acquire_mutation("firmware-pull"):
            raw_manifest = self._backend._url_fetch_fn(
                channel_url, CLIENT_TIMEOUT_SECONDS
            )
            try:
                manifest = json.loads(raw_manifest.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise _HttpRejectError(
                    502, f"invalid release manifest JSON: {exc}"
                ) from exc
            if not isinstance(manifest, dict):
                raise _HttpRejectError(502, "release manifest must be a JSON object")
            rel_version = manifest.get("version")
            bundle_url = manifest.get("bundle_url")
            if not isinstance(rel_version, str) or not rel_version.strip():
                raise _HttpRejectError(502, "release manifest missing 'version'")
            if not isinstance(bundle_url, str) or not bundle_url.strip():
                raise _HttpRejectError(502, "release manifest missing 'bundle_url'")
            safe_bundle_url = _validate_http_url(
                bundle_url, field_name="manifest bundle_url"
            )
            floor = self._backend.current_min_version()
            if (
                floor is not None
                and admin_auth.compare_versions(rel_version, floor) <= 0
                and not (allow_downgrade and is_operator)
            ):
                self._send_json(
                    200,
                    {
                        "action": "firmware-pull",
                        "status": "up-to-date",
                        "current_version": self._backend.current_firmware_version(),
                        "min_version": floor,
                        "channel_version": rel_version,
                    },
                )
                return
            if dry_run:
                self._send_json(
                    200,
                    {
                        "action": "firmware-pull",
                        "status": "update-available",
                        "dry_run": True,
                        "current_version": self._backend.current_firmware_version(),
                        "channel_version": rel_version,
                        "bundle_url": safe_bundle_url,
                    },
                )
                return
            res = self._backend.runner.run(
                [self._backend.cfg.rauc_bin, "install", safe_bundle_url],
                timeout=300.0,
            )
            if res.returncode != 0:
                detail = res.output[-1024:].strip()
                raise _HttpRejectError(
                    400, f"rauc streaming install failed ({res.returncode}): {detail}"
                )
            admin_auth.advance_version_floor(
                self._backend.cfg.min_version_file, rel_version
            )
            rauc_after = self._backend._rauc_status()
            resp_base: dict[str, Any] = {
                "action": "firmware-pull",
                "channel_version": rel_version,
                "bundle_url": safe_bundle_url,
                "reboot": reboot,
                "rauc": rauc_after,
            }
            if reboot:
                self._backend.mark_reboot_pending()
                try:
                    self._send_json(202, {**resp_base, "status": "pending-reboot"})
                finally:
                    self._backend.start_reboot_timer()
            else:
                self._send_json(200, {**resp_base, "status": "installed"})

    def _handle_post_auth_login(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        now = self._backend.clock()
        limited, retry = self._backend.login_limiter.is_limited(now)
        if limited:
            raise _HttpRejectError(
                429,
                f"too many failed login attempts; retry after {retry}s",
                extra={"retry_after": retry},
            )
        body = self._read_json_body(max_bytes=4096)
        passphrase = body.get("passphrase")
        if not isinstance(passphrase, str) or not passphrase:
            raise _HttpRejectError(400, "passphrase is required")
        if not self._backend.auth_store.is_configured():
            raise _HttpRejectError(
                503, "household passphrase is not configured on this appliance"
            )
        if not self._backend.auth_store.verify_password(passphrase):
            self._backend.login_limiter.record(now)
            raise _HttpRejectError(401, "invalid household passphrase")
        token, expires_at = self._backend.auth_store.issue_session(now)
        ttl = max(0, expires_at - int(now))
        cookie = admin_auth.build_session_cookie(token, max_age=ttl)
        self._send_json(
            200,
            {
                "action": "login",
                "authenticated": True,
                "token": token,
                "expires_at": expires_at,
            },
            extra_headers={"Set-Cookie": cookie},
        )

    def _handle_post_auth_logout(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        length = self._parse_content_length(max_bytes=1024, allow_zero=True)
        if length:
            self._read_bounded_bytes(
                length, expected_sha256=None, deadline_seconds=STATUS_DEADLINE_SECONDS
            )
        cookie_tok = admin_auth.extract_session_cookie(self.headers.get("Cookie"))
        if cookie_tok:
            self._backend.auth_store.revoke_session(cookie_tok)
        raw_authz = self.headers.get("Authorization")
        if raw_authz and raw_authz.lower().startswith("bearer "):
            self._backend.auth_store.revoke_session(raw_authz.split(None, 1)[1].strip())
        self._send_json(
            200,
            {"action": "logout", "authenticated": False},
            extra_headers={"Set-Cookie": admin_auth.build_clear_cookie()},
        )

    def _handle_post_auth_password(self) -> None:
        expected_sha, _auth_kind = self._authenticate_mutation(
            "POST", self.path, require_sha256=False
        )
        body = self._read_json_body(max_bytes=4096, expected_sha256=expected_sha)
        passphrase = body.get("passphrase")
        if not isinstance(passphrase, str):
            raise _HttpRejectError(400, "passphrase must be a string")
        with self._acquire_mutation("auth-password"):
            self._backend.auth_store.set_password(passphrase)
        self._send_json(
            200,
            {"action": "auth-password", "status": "updated"},
            extra_headers={"Set-Cookie": admin_auth.build_clear_cookie()},
        )

    def _handle_post_pake_start(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        if not self._backend.is_setup_mode():
            raise _HttpRejectError(
                409, "endpoint is already provisioned (not in setup mode)"
            )
        body = self._read_json_body(max_bytes=4096)
        raw_share_p = body.get("share_p")
        if not isinstance(raw_share_p, str):
            raise _HttpRejectError(400, "share_p base64 string is required")
        share_p = pake.b64d(raw_share_p, field_name="share_p")
        result = self._backend.pin_manager.start_handshake(
            share_p, now=self._backend.clock()
        )
        self._send_json(200, result)

    def _handle_post_pake_finish(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        if not self._backend.is_setup_mode():
            raise _HttpRejectError(
                409, "endpoint is already provisioned (not in setup mode)"
            )
        body = self._read_json_body(max_bytes=4096)
        session_id = body.get("session_id")
        raw_confirm = body.get("confirm_p")
        if not isinstance(session_id, str) or not session_id:
            raise _HttpRejectError(400, "session_id is required")
        if not isinstance(raw_confirm, str):
            raise _HttpRejectError(400, "confirm_p base64 string is required")
        confirm_p = pake.b64d(raw_confirm, field_name="confirm_p")
        try:
            result = self._backend.pin_manager.finish_handshake(
                session_id, confirm_p, now=self._backend.clock()
            )
        except admin_auth.AuthError as exc:
            raise _HttpRejectError(401, str(exc)) from exc
        self._send_json(200, result)

    def _handle_post_setup_init(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        if not self._backend.is_setup_mode():
            raise _HttpRejectError(
                409, "endpoint is already provisioned (not in setup mode)"
            )
        envelope = self._read_json_body(max_bytes=MAX_CONFIG_BYTES)
        if "session_id" in envelope and "sealed" in envelope:
            session_id = envelope.get("session_id")
            sealed_b64 = envelope.get("sealed")
            if not isinstance(session_id, str) or not isinstance(sealed_b64, str):
                raise _HttpRejectError(400, "invalid sealed setup envelope")
            try:
                key = self._backend.pin_manager.consume_session_key(
                    session_id, now=self._backend.clock()
                )
                raw_plain = pake.open_payload(
                    key,
                    pake.b64d(sealed_b64, field_name="sealed"),
                    aad=b"/v1/setup/init",
                )
                params = json.loads(raw_plain.decode("utf-8"))
            except (admin_auth.AuthError, pake.PakeError, ValueError) as exc:
                raise _HttpRejectError(
                    401, f"setup authentication failed: {exc}"
                ) from exc
            if not isinstance(params, dict):
                raise _HttpRejectError(400, "decrypted setup payload must be an object")
        else:
            presence_ok, _ = self._backend.presence_status()
            if not (presence_ok or self._backend.cfg.open_mode):
                raise _HttpRejectError(
                    401,
                    "POST /v1/setup/init requires a verified SPAKE2+ session or "
                    "active physical-presence unlock (yoke admin unlock)",
                )
            params = envelope

        passphrase = params.get("passphrase")
        if not isinstance(passphrase, str) or not passphrase:
            raise _HttpRejectError(
                400, "passphrase (min 8 chars) is required to initialize a new site"
            )
        role = str(params.get("role", "computer"))
        node_id = str(params.get("node_id", ""))
        name = params.get("name")
        busids = params.get("busids")
        if busids is not None and not isinstance(busids, list):
            raise _HttpRejectError(400, "busids must be a list of strings")
        lanes = params.get("lanes")
        lane = params.get("lane")
        host = str(params.get("host", "auto"))
        interface = str(params.get("interface", "0.0.0.0"))
        new_hostname = params.get("hostname")
        if new_hostname is not None and not isinstance(new_hostname, str):
            raise _HttpRejectError(400, "hostname must be a string")
        restart = bool(params.get("restart", False))
        # Generate a fresh 256-bit mesh PSK on-device (never exported to client)
        fresh_psk_hex = secrets.token_hex(32)
        with self._acquire_mutation("setup-init"):
            res = self._backend.provision_endpoint(
                role=role,
                node_id=node_id,
                name=name if isinstance(name, str) else None,
                psk_hex=fresh_psk_hex,
                busids=busids,
                lanes=lanes,
                lane=lane,
                host=host,
                interface=interface,
                passphrase=passphrase,
                new_hostname=new_hostname,
                restart=restart,
            )
        self._send_json(200, {"action": "setup-init", **res})

    def _handle_post_setup_join(self) -> None:
        self._check_host_header()
        if not self._has_csrf_header():
            raise _HttpRejectError(403, "missing X-Yoke-CSRF: 1 header")
        if not self._backend.is_setup_mode():
            raise _HttpRejectError(
                409, "endpoint is already provisioned (not in setup mode)"
            )
        envelope = self._read_json_body(max_bytes=MAX_CONFIG_BYTES)
        session_id = envelope.get("session_id")
        sealed_b64 = envelope.get("sealed")
        if not isinstance(session_id, str) or not isinstance(sealed_b64, str):
            raise _HttpRejectError(
                400,
                "POST /v1/setup/join requires SPAKE2+ session_id and sealed payload",
            )
        try:
            key = self._backend.pin_manager.consume_session_key(
                session_id, now=self._backend.clock()
            )
            raw_plain = pake.open_payload(
                key,
                pake.b64d(sealed_b64, field_name="sealed"),
                aad=b"/v1/setup/join",
            )
            params = json.loads(raw_plain.decode("utf-8"))
        except (admin_auth.AuthError, pake.PakeError, ValueError) as exc:
            raise _HttpRejectError(401, f"join authentication failed: {exc}") from exc
        if not isinstance(params, dict):
            raise _HttpRejectError(400, "decrypted join payload must be an object")
        psk_hex = params.get("psk")
        if not isinstance(psk_hex, str) or not psk_hex:
            raise _HttpRejectError(400, "join payload missing site PSK")
        role = str(params.get("role", "computer"))
        node_id = str(params.get("node_id", ""))
        name = params.get("name")
        busids = params.get("busids")
        if busids is not None and not isinstance(busids, list):
            raise _HttpRejectError(400, "busids must be a list of strings")
        lanes = params.get("lanes")
        lane = params.get("lane")
        host = str(params.get("host", "auto"))
        interface = str(params.get("interface", "0.0.0.0"))
        new_hostname = params.get("hostname")
        if new_hostname is not None and not isinstance(new_hostname, str):
            raise _HttpRejectError(400, "hostname must be a string")
        auth_verifier = params.get("auth_verifier")
        if auth_verifier is not None and not isinstance(auth_verifier, dict):
            raise _HttpRejectError(400, "auth_verifier must be an object")
        passphrase = params.get("passphrase")
        if passphrase is not None and not isinstance(passphrase, str):
            raise _HttpRejectError(400, "passphrase must be a string")
        restart = bool(params.get("restart", False))
        with self._acquire_mutation("setup-join"):
            res = self._backend.provision_endpoint(
                role=role,
                node_id=node_id,
                name=name if isinstance(name, str) else None,
                psk_hex=psk_hex,
                busids=busids,
                lanes=lanes,
                lane=lane,
                host=host,
                interface=interface,
                passphrase=passphrase,
                auth_verifier=auth_verifier,
                new_hostname=new_hostname,
                restart=restart,
            )
        self._send_json(200, {"action": "setup-join", **res})

    def _handle_post_enroll(self) -> None:
        expected_sha, _auth_kind = self._authenticate_mutation(
            "POST", self.path, require_sha256=False
        )
        body = self._read_json_body(
            max_bytes=MAX_CONFIG_BYTES, expected_sha256=expected_sha
        )
        auth_mode, psk, _ = self._backend.resolve_auth()
        if not psk or auth_mode != "site-psk":
            raise _HttpRejectError(
                409, "this box must hold a configured site PSK to enroll another box"
            )
        target = body.get("target")
        pin = body.get("pin")
        role = body.get("role", "computer")
        node_id = body.get("node_id")
        if not isinstance(target, str) or not target.strip():
            raise _HttpRejectError(400, "target is required")
        if not isinstance(pin, str) or not pin.strip():
            raise _HttpRejectError(400, "8-digit setup pin is required")
        if not isinstance(node_id, str) or not node_id.strip():
            raise _HttpRejectError(400, "node_id is required")
        name = body.get("name")
        busids = body.get("busids")
        if busids is not None and not isinstance(busids, list):
            raise _HttpRejectError(400, "busids must be a list of strings")
        lanes = body.get("lanes")
        lane = body.get("lane")
        host = str(body.get("host", "auto"))
        interface = str(body.get("interface", "0.0.0.0"))
        new_hostname = body.get("hostname")
        restart = bool(body.get("restart", False))
        verifier = self._backend.auth_store.export_verifier()
        with self._acquire_mutation("enroll"):
            res = http_join_box_spake2(
                target,
                pin=pin,
                psk_hex=psk.decode("ascii"),
                role=str(role),
                node_id=node_id,
                name=name if isinstance(name, str) else None,
                busids=busids,
                lanes=lanes,
                lane=lane,
                host=host,
                interface=interface,
                auth_verifier=verifier,
                hostname=new_hostname if isinstance(new_hostname, str) else None,
                restart=restart,
            )
        self._send_json(200, {"action": "enroll", **res})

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
        discover_fn: Callable[[], list[discover.DiscoveredAppliance]] | None = None,
        url_fetch_fn: Callable[[str, float], bytes] | None = None,
    ) -> None:
        self._cfg = cfg
        self._backend = _AdminBackend(
            cfg,
            runner=runner,
            service_factory=service_factory,
            reboot_fn=reboot_fn,
            clock=clock,
            hostname_fn=hostname_fn,
            discover_fn=discover_fn,
            url_fetch_fn=url_fetch_fn,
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


def http_login(
    target: str,
    passphrase: str,
    *,
    port: int = DEFAULT_ADMIN_PORT,
    timeout: float = CLIENT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Authenticate with the household passphrase and obtain a Bearer session token."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    raw = json.dumps({"passphrase": passphrase}, separators=(",", ":")).encode("utf-8")
    code, resp = _request_json(
        host,
        resolved_port,
        "POST",
        "/v1/auth/login",
        headers={
            "Content-Type": JSON_CONTENT_TYPE,
            "X-Yoke-CSRF": "1",
        },
        body=raw,
        timeout=timeout,
    )
    if code != 200 or not isinstance(resp.get("token"), str):
        raise AdminError(
            f"login failed on {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return resp


def _preflight_mutation(
    host: str,
    port: int,
    before: dict[str, Any],
    *,
    psk: bytes,
    bearer_token: str | None = None,
    passphrase: str | None = None,
    allow_signed_firmware: bool = False,
) -> str:
    """Validate target auth/busy state and return its verified boot_id."""
    auth_mode = before.get("authentication")
    signed_open = bool(allow_signed_firmware and before.get("signed_firmware_open"))
    presence_ok = bool(before.get("presence_active"))
    has_operator_cred = bool(psk or bearer_token or passphrase or presence_ok)
    if (
        auth_mode in {"unconfigured", "invalid-psk"}
        and not signed_open
        and not has_operator_cred
    ):
        detail = before.get("authentication_detail", auth_mode)
        raise AdminError(f"{host}:{port} cannot accept writes: {detail}")
    if auth_mode == "site-psk" and not has_operator_cred and not signed_open:
        raise AdminError(
            f"{host}:{port} requires credentials; pass --passphrase, --psk-file FILE, "
            "or unlock presence locally"
        )
    if before.get("busy"):
        op = before.get("operation", "unknown")
        raise AdminError(f"{host}:{port} is busy (409): operation={op!r}")
    boot_id = before.get("boot_id")
    if not isinstance(boot_id, str) or not boot_id:
        raise AdminError(f"{host}:{port} status response missing boot_id")
    return boot_id


def _build_client_headers(
    host: str,
    port: int,
    before: dict[str, Any],
    method: str,
    url_target: str,
    digest: str,
    *,
    boot_id: str,
    psk: bytes,
    bearer_token: str | None = None,
    passphrase: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, str]:
    if psk:
        ts = _pick_timestamp(before, clock)
        return {
            "X-Yoke-CSRF": "1",
            **build_auth_headers(
                method, url_target, digest, psk, boot_id=boot_id, timestamp=ts
            ),
        }
    token = bearer_token
    if token is None and passphrase is not None:
        login = http_login(f"{host}:{port}", passphrase)
        token = str(login["token"])
    if token is not None:
        return {
            "X-Yoke-SHA256": digest,
            "X-Yoke-CSRF": "1",
            "Authorization": f"Bearer {token}",
        }
    return {"X-Yoke-SHA256": digest, "X-Yoke-CSRF": "1"}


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


def _wait_for_reboot_health(
    host: str,
    resolved_port: int,
    *,
    before_boot_id: str,
    slot_before: str | None,
    result: dict[str, Any],
    wait_timeout: float,
    poll_interval: float,
    monotonic: Callable[[], float],
    pause: Callable[[float], None],
) -> tuple[int, dict[str, Any]]:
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


def http_flash(
    target: str,
    bundle: Path,
    *,
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
    port: int = DEFAULT_ADMIN_PORT,
    expected_sha256: str | None = None,
    reboot: bool = True,
    wait: bool = True,
    dry_run: bool = False,
    allow_downgrade: bool = False,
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
    before_boot_id = _preflight_mutation(
        host,
        resolved_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        allow_signed_firmware=not allow_downgrade,
    )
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

    qparts: list[str] = []
    if not reboot:
        qparts.append("reboot=0")
    if allow_downgrade:
        qparts.append("allow_downgrade=1")
    url_target = "/v1/firmware" + (f"?{'&'.join(qparts)}" if qparts else "")
    headers = _build_client_headers(
        host,
        resolved_port,
        before,
        "PUT",
        url_target,
        digest,
        boot_id=before_boot_id,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        clock=clock,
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

    return _wait_for_reboot_health(
        host,
        resolved_port,
        before_boot_id=before_boot_id,
        slot_before=slot_before,
        result=result,
        wait_timeout=wait_timeout,
        poll_interval=poll_interval,
        monotonic=monotonic,
        pause=pause,
    )


def http_pull_firmware(
    target: str,
    *,
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
    port: int = DEFAULT_ADMIN_PORT,
    reboot: bool = True,
    wait: bool = True,
    dry_run: bool = False,
    allow_downgrade: bool = False,
    wait_timeout: float = 150.0,
    poll_interval: float = 2.0,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, Any]]:
    """Trigger an SSRF-safe signed firmware pull from the target's release channel."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    before_boot_id = _preflight_mutation(
        host,
        resolved_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        allow_signed_firmware=not allow_downgrade,
    )
    slot_before, _ = _booted_slot_status(before)
    qparts: list[str] = []
    if not reboot:
        qparts.append("reboot=0")
    if dry_run:
        qparts.append("dry_run=1")
    if allow_downgrade:
        qparts.append("allow_downgrade=1")
    url_target = "/v1/firmware/pull" + (f"?{'&'.join(qparts)}" if qparts else "")
    empty_sha = hashlib.sha256(b"").hexdigest()
    headers = _build_client_headers(
        host,
        resolved_port,
        before,
        "POST",
        url_target,
        empty_sha,
        boot_id=before_boot_id,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        clock=clock,
    )
    code, resp = _request_json(
        host,
        resolved_port,
        "POST",
        url_target,
        headers=headers,
        body=b"",
        timeout=CLIENT_UPLOAD_TIMEOUT_SECONDS,
    )
    if code not in (200, 202):
        raise AdminError(
            f"firmware pull rejected by {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    result: dict[str, Any] = {
        **resp,
        "target": f"{host}:{resolved_port}",
        "version_before": before.get("firmware_version"),
        "slot_before": slot_before,
    }
    if resp.get("status") != "pending-reboot" or not reboot or not wait:
        return 0, result
    return _wait_for_reboot_health(
        host,
        resolved_port,
        before_boot_id=before_boot_id,
        slot_before=slot_before,
        result=result,
        wait_timeout=wait_timeout,
        poll_interval=poll_interval,
        monotonic=monotonic,
        pause=pause,
    )


def _spake2_handshake(host: str, port: int, pin: str) -> tuple[str, bytes]:
    """Execute RFC 9383 SPAKE2+ handshake against ``host:port`` -> ``(sid, key)``."""
    code, params = _request_json(host, port, "GET", "/v1/pake/params")
    if code != 200:
        raise AdminError(
            f"target {host}:{port} refused SPAKE2+ setup (HTTP {code}): "
            f"{params.get('error', 'unknown error')}"
        )
    salt = pake.b64d(str(params["salt"]), field_name="salt")
    scrypt_n = int(params.get("scrypt_n", pake.SCRYPT_N))
    context = str(params["context"]).encode("utf-8")
    prover = pake.Spake2PlusProver(pin, salt=salt, context=context, scrypt_n=scrypt_n)
    start_body = json.dumps(
        {"share_p": pake.b64e(prover.share_bytes)}, separators=(",", ":")
    ).encode("utf-8")
    code, start_resp = _request_json(
        host,
        port,
        "POST",
        "/v1/pake/start",
        headers={"Content-Type": JSON_CONTENT_TYPE, "X-Yoke-CSRF": "1"},
        body=start_body,
    )
    if code != 200:
        raise AdminError(
            f"SPAKE2+ start failed on {host}:{port} (HTTP {code}): "
            f"{start_resp.get('error', 'unknown error')}"
        )
    sid = str(start_resp["session_id"])
    share_v = pake.b64d(str(start_resp["share_v"]), field_name="share_v")
    confirm_p, _ = prover.process_verifier_share(share_v)
    finish_body = json.dumps(
        {"session_id": sid, "confirm_p": pake.b64e(confirm_p)}, separators=(",", ":")
    ).encode("utf-8")
    code, finish_resp = _request_json(
        host,
        port,
        "POST",
        "/v1/pake/finish",
        headers={"Content-Type": JSON_CONTENT_TYPE, "X-Yoke-CSRF": "1"},
        body=finish_body,
    )
    if code != 200:
        raise AdminError(
            f"SPAKE2+ verification failed on {host}:{port} (HTTP {code}): "
            f"{finish_resp.get('error', 'unknown error')}"
        )
    confirm_v = pake.b64d(str(finish_resp["confirm_v"]), field_name="confirm_v")
    shared_key = prover.verify_verifier_confirmation(confirm_v)
    return sid, shared_key


def http_setup_init_spake2(
    target: str,
    *,
    pin: str,
    role: str,
    node_id: str,
    passphrase: str,
    name: str | None = None,
    busids: list[str] | None = None,
    host_addr: str = "auto",
    interface: str = "0.0.0.0",
    hostname: str | None = None,
    restart: bool = False,
    port: int = DEFAULT_ADMIN_PORT,
) -> dict[str, Any]:
    """Initialize a brand-new Yoke site on an unprovisioned box over SPAKE2+."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    sid, shared_key = _spake2_handshake(host, resolved_port, pin)
    payload: dict[str, Any] = {
        "role": role,
        "node_id": node_id,
        "passphrase": passphrase,
        "host": host_addr,
        "interface": interface,
        "restart": restart,
    }
    if name is not None:
        payload["name"] = name
    if busids is not None:
        payload["busids"] = busids
    if hostname is not None:
        payload["hostname"] = hostname
    sealed = pake.seal_payload(
        shared_key,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        aad=b"/v1/setup/init",
    )
    envelope = json.dumps(
        {"session_id": sid, "sealed": pake.b64e(sealed)}, separators=(",", ":")
    ).encode("utf-8")
    code, resp = _request_json(
        host,
        resolved_port,
        "POST",
        "/v1/setup/init",
        headers={"Content-Type": JSON_CONTENT_TYPE, "X-Yoke-CSRF": "1"},
        body=envelope,
    )
    if code != 200:
        raise AdminError(
            f"setup init failed on {host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return {**resp, "target": f"{host}:{resolved_port}"}


def http_join_box_spake2(
    target: str,
    *,
    pin: str,
    psk_hex: str,
    role: str,
    node_id: str,
    name: str | None = None,
    busids: list[str] | None = None,
    lanes: int | None = None,
    lane: int | None = None,
    host: str = "auto",
    interface: str = "0.0.0.0",
    auth_verifier: dict[str, Any] | None = None,
    passphrase: str | None = None,
    hostname: str | None = None,
    restart: bool = False,
    port: int = DEFAULT_ADMIN_PORT,
) -> dict[str, Any]:
    """Join an unprovisioned box to an existing site using SPAKE2+."""
    target_host, resolved_port = parse_admin_target(target, default_port=port)
    sid, shared_key = _spake2_handshake(target_host, resolved_port, pin)
    payload: dict[str, Any] = {
        "psk": psk_hex,
        "role": role,
        "node_id": node_id,
        "host": host,
        "interface": interface,
        "restart": restart,
    }
    if name is not None:
        payload["name"] = name
    if busids is not None:
        payload["busids"] = busids
    if lanes is not None:
        payload["lanes"] = lanes
    if lane is not None:
        payload["lane"] = lane
    if auth_verifier is not None:
        payload["auth_verifier"] = auth_verifier
    if passphrase is not None:
        payload["passphrase"] = passphrase
    if hostname is not None:
        payload["hostname"] = hostname
    sealed = pake.seal_payload(
        shared_key,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        aad=b"/v1/setup/join",
    )
    envelope = json.dumps(
        {"session_id": sid, "sealed": pake.b64e(sealed)}, separators=(",", ":")
    ).encode("utf-8")
    code, resp = _request_json(
        target_host,
        resolved_port,
        "POST",
        "/v1/setup/join",
        headers={"Content-Type": JSON_CONTENT_TYPE, "X-Yoke-CSRF": "1"},
        body=envelope,
    )
    if code != 200:
        raise AdminError(
            f"setup join failed on {target_host}:{resolved_port} (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return {**resp, "target": f"{target_host}:{resolved_port}"}


def http_enroll_from_box(
    enroller: str,
    target: str,
    *,
    pin: str,
    role: str,
    node_id: str,
    name: str | None = None,
    busids: list[str] | None = None,
    host_addr: str = "auto",
    interface: str = "0.0.0.0",
    hostname: str | None = None,
    restart: bool = False,
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
    port: int = DEFAULT_ADMIN_PORT,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Instruct an existing box to enroll ``target`` directly box-to-box."""
    src_host, src_port = parse_admin_target(enroller, default_port=port)
    before = http_status(f"{src_host}:{src_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    boot_id = _preflight_mutation(
        src_host,
        src_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
    )
    body_obj: dict[str, Any] = {
        "target": target,
        "pin": pin,
        "role": role,
        "node_id": node_id,
        "host": host_addr,
        "interface": interface,
        "restart": restart,
    }
    if name is not None:
        body_obj["name"] = name
    if busids is not None:
        body_obj["busids"] = busids
    if hostname is not None:
        body_obj["hostname"] = hostname
    raw_body = json.dumps(body_obj, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    digest = hashlib.sha256(raw_body).hexdigest()
    headers = {
        "Content-Type": JSON_CONTENT_TYPE,
        **_build_client_headers(
            src_host,
            src_port,
            before,
            "POST",
            "/v1/enroll",
            digest,
            boot_id=boot_id,
            psk=psk,
            bearer_token=bearer_token,
            passphrase=passphrase,
            clock=clock,
        ),
    }
    code, resp = _request_json(
        src_host,
        src_port,
        "POST",
        "/v1/enroll",
        headers=headers,
        body=raw_body,
        timeout=60.0,
    )
    if code != 200:
        raise AdminError(
            f"enrollment via {src_host}:{src_port} failed (HTTP {code}): "
            f"{resp.get('error', 'unknown error')}"
        )
    return resp


def http_upgrade_release(
    target: str,
    artifact: Path,
    sha256: str,
    *,
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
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
    boot_id = _preflight_mutation(
        host,
        resolved_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
    )
    url_target = "/v1/release?dry_run=1" if dry_run else "/v1/release"
    headers = _build_client_headers(
        host,
        resolved_port,
        before,
        "PUT",
        url_target,
        digest,
        boot_id=boot_id,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        clock=clock,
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
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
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
    boot_id = _preflight_mutation(
        host,
        resolved_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
    )
    raw_body = json.dumps(body_obj, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    digest = hashlib.sha256(raw_body).hexdigest()
    headers = {
        "Content-Type": JSON_CONTENT_TYPE,
        **_build_client_headers(
            host,
            resolved_port,
            before,
            "PUT",
            "/v1/config",
            digest,
            boot_id=boot_id,
            psk=psk,
            bearer_token=bearer_token,
            passphrase=passphrase,
            clock=clock,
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
    psk: bytes = b"",
    bearer_token: str | None = None,
    passphrase: str | None = None,
    port: int = DEFAULT_ADMIN_PORT,
    clock: Callable[[], float] = time.time,
) -> tuple[int, dict[str, Any]]:
    """Request an orderly reboot over LAN HTTP."""
    host, resolved_port = parse_admin_target(target, default_port=port)
    before = http_status(f"{host}:{resolved_port}", timeout=CLIENT_TIMEOUT_SECONDS)
    boot_id = _preflight_mutation(
        host,
        resolved_port,
        before,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
    )
    empty_sha = hashlib.sha256(b"").hexdigest()
    headers = _build_client_headers(
        host,
        resolved_port,
        before,
        "POST",
        "/v1/reboot",
        empty_sha,
        boot_id=boot_id,
        psk=psk,
        bearer_token=bearer_token,
        passphrase=passphrase,
        clock=clock,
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
    if payload.get("setup_mode"):
        lines.append("  setup:      required (unprovisioned)")
    if payload.get("signed_firmware_open"):
        lines.append("  signed-ota: open (no PSK required)")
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
    if status == "up-to-date":
        return (
            f"flash {target}: up-to-date "
            f"(current={result.get('current_version')}, "
            f"channel={result.get('channel_version')})"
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
