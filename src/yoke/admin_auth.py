"""Auth, session, anti-rollback, and SPAKE2+ helpers for ``yoke-admin`` (ADR 0036).

Pure-stdlib implementation (ADR 0008):
- Household passphrase store using salted ``hashlib.scrypt`` (mode 0600).
- Stateless HMAC-SHA256 expiring session tokens (``HttpOnly; SameSite=Strict``
  cookies or ``Authorization: Bearer`` headers) with explicit logout revocation.
- Local physical-presence unlock window (``/run/yoke-admin/presence-until``).
- Ephemeral 8-digit setup PIN + RFC 9383 SPAKE2+ session manager with automatic
  PIN rotation after 5 failed attempts.
- Anti-DNS-rebinding ``Host`` header validation and sliding-window rate limits.
- RAUC keyring resolution, bundle metadata parsing, and monotonic version floor.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import tempfile
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from yoke import pake

DEFAULT_AUTH_FILE = Path("/etc/yoke/admin-auth.json")
DEFAULT_PRESENCE_FILE = Path("/run/yoke-admin/presence-until")
DEFAULT_SETUP_PIN_FILE = Path("/run/yoke-admin/setup-pin")
DEFAULT_MIN_VERSION_FILE = Path("/data/rauc/min-version")
DEFAULT_LOCAL_CA_FILE = Path("/data/rauc/local-ca.cert.pem")

SESSION_COOKIE_NAME = "yoke_session"
DEFAULT_SESSION_TTL_SECONDS = 24 * 3600
MAX_PIN_FAILURES = 5
PAKE_SESSION_TTL_SECONDS = 120.0
MAX_PAKE_SESSIONS = 16
MAX_REVOKED_TOKENS = 1024

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_MIN_PASSPHRASE_LEN = 8
_MAX_PASSPHRASE_LEN = 256
_TOKEN_RE = re.compile(r"^v1\.(\d+)\.([0-9a-f]{32})\.([0-9a-f]{64})\Z")
_VERSION_PART_RE = re.compile(r"(\d+|[a-zA-Z]+)")


class AuthError(ValueError):
    """Raised on invalid credentials, auth store corruption, or policy rejection."""


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise AuthError(f"refusing to write non-regular file: {path}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
    )
    try:
        try:
            os.fchmod(fd, mode)
            raw = text.encode("utf-8")
            written = 0
            while written < len(raw):
                count = os.write(fd, raw[written:])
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


def _read_regular_text(path: Path, *, max_bytes: int = 16384) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AuthError(f"cannot read {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AuthError(f"not a regular file: {path}")
        if info.st_size > max_bytes:
            raise AuthError(f"file exceeds {max_bytes} bytes: {path}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read(max_bytes + 1).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthError(f"invalid UTF-8 in {path}: {exc}") from exc
    finally:
        os.close(fd)


# -- Household passphrase & session store ------------------------------------


def hash_passphrase(
    passphrase: str,
    *,
    salt: bytes | None = None,
    n: int = _SCRYPT_N,
    r: int = _SCRYPT_R,
    p: int = _SCRYPT_P,
) -> dict[str, Any]:
    """Derive a salted ``scrypt`` verifier record for a household passphrase."""
    if not isinstance(passphrase, str):
        raise AuthError("passphrase must be a string")
    if len(passphrase) < _MIN_PASSPHRASE_LEN:
        raise AuthError(f"passphrase must be at least {_MIN_PASSPHRASE_LEN} characters")
    if len(passphrase) > _MAX_PASSPHRASE_LEN:
        raise AuthError(f"passphrase must be at most {_MAX_PASSPHRASE_LEN} characters")
    chosen_salt = secrets.token_bytes(16) if salt is None else salt
    digest = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=chosen_salt,
        n=n,
        r=r,
        p=p,
        dklen=_SCRYPT_DKLEN,
    )
    return {
        "kdf": "scrypt",
        "n": n,
        "r": r,
        "p": p,
        "salt": chosen_salt.hex(),
        "hash": digest.hex(),
    }


def verify_passphrase_record(record: dict[str, Any], passphrase: str) -> bool:
    """Verify ``passphrase`` against a stored ``scrypt`` verifier record."""
    if not isinstance(passphrase, str) or len(passphrase) > _MAX_PASSPHRASE_LEN:
        return False
    if record.get("kdf") != "scrypt":
        return False
    try:
        n = int(record["n"])
        r = int(record["r"])
        p = int(record["p"])
        salt = bytes.fromhex(str(record["salt"]))
        expected = bytes.fromhex(str(record["hash"]))
    except (KeyError, TypeError, ValueError):
        return False
    if n < 1024 or r < 1 or p < 1 or len(salt) < 16 or len(expected) != _SCRYPT_DKLEN:
        return False
    actual = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=_SCRYPT_DKLEN,
    )
    return hmac.compare_digest(actual, expected)


class AdminAuthStore:
    """Persistent household passphrase verifier and stateless session signer."""

    def __init__(
        self,
        path: Path,
        *,
        boot_id: str,
        session_ttl: int = DEFAULT_SESSION_TTL_SECONDS,
        scrypt_n: int = _SCRYPT_N,
    ) -> None:
        self._path = path
        self._boot_id = boot_id
        self._session_ttl = session_ttl
        self._scrypt_n = scrypt_n
        self._lock = threading.Lock()
        self._revoked: deque[str] = deque(maxlen=MAX_REVOKED_TOKENS)
        self._revoked_set: set[str] = set()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any] | None:
        raw = _read_regular_text(self._path)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise AuthError(f"invalid JSON in {self._path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise AuthError(f"unsupported auth store schema in {self._path}")
        return data

    def is_configured(self) -> bool:
        try:
            data = self._load()
        except AuthError:
            return False
        return data is not None and bool(data.get("hash"))

    def set_password(self, passphrase: str) -> None:
        with self._lock:
            existing: dict[str, Any] | None = None
            with contextlib.suppress(AuthError):
                existing = self._load()
            # Rotate session_secret whenever password changes so old sessions expire.
            verifier = hash_passphrase(passphrase, n=self._scrypt_n)
            payload = {
                "schema": 1,
                **verifier,
                "session_secret": secrets.token_hex(32),
            }
            if existing is not None and isinstance(existing.get("created_at"), int):
                payload["created_at"] = existing["created_at"]
            _atomic_write_text(
                self._path,
                json.dumps(payload, sort_keys=True, indent=2) + "\n",
                mode=0o600,
            )
            self._revoked.clear()
            self._revoked_set.clear()

    def export_verifier(self) -> dict[str, Any] | None:
        """Export the scrypt verifier (without local session_secret) for peer join."""
        with self._lock:
            data = self._load()
            if data is None or not data.get("hash"):
                return None
            return {
                "kdf": data["kdf"],
                "n": data["n"],
                "r": data["r"],
                "p": data["p"],
                "salt": data["salt"],
                "hash": data["hash"],
            }

    def import_verifier(self, verifier: dict[str, Any]) -> None:
        """Install a verified scrypt record received from an enrolling peer."""
        if not isinstance(verifier, dict) or verifier.get("kdf") != "scrypt":
            raise AuthError("invalid household auth verifier")
        try:
            n = int(verifier["n"])
            r = int(verifier["r"])
            p = int(verifier["p"])
            salt = bytes.fromhex(str(verifier["salt"]))
            digest = bytes.fromhex(str(verifier["hash"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthError(f"malformed household auth verifier: {exc}") from exc
        if n < 1024 or r < 1 or p < 1 or len(salt) < 16 or len(digest) != _SCRYPT_DKLEN:
            raise AuthError("invalid household auth verifier parameters")
        with self._lock:
            payload = {
                "schema": 1,
                "kdf": "scrypt",
                "n": n,
                "r": r,
                "p": p,
                "salt": salt.hex(),
                "hash": digest.hex(),
                "session_secret": secrets.token_hex(32),
            }
            _atomic_write_text(
                self._path,
                json.dumps(payload, sort_keys=True, indent=2) + "\n",
                mode=0o600,
            )
            self._revoked.clear()
            self._revoked_set.clear()

    def verify_password(self, passphrase: str) -> bool:
        with self._lock:
            try:
                data = self._load()
            except AuthError:
                return False
            if data is None:
                return False
            return verify_passphrase_record(data, passphrase)

    def _session_key(self, data: dict[str, Any]) -> bytes:
        raw_secret = data.get("session_secret")
        if not isinstance(raw_secret, str) or len(raw_secret) < 32:
            raise AuthError("missing session_secret in auth store")
        return hashlib.sha256(
            bytes.fromhex(raw_secret) + b"\x00" + self._boot_id.encode("utf-8")
        ).digest()

    def issue_session(
        self, now: float, *, ttl_seconds: int | None = None
    ) -> tuple[str, int]:
        """Issue an HMAC-signed expiring session token ``(token, expires_at)``."""
        with self._lock:
            data = self._load()
            if data is None:
                raise AuthError("household passphrase is not configured")
            key = self._session_key(data)
        ttl = self._session_ttl if ttl_seconds is None else max(60, int(ttl_seconds))
        expires_at = int(now) + ttl
        nonce = secrets.token_hex(16)
        body = f"v1.{expires_at}.{nonce}"
        sig = hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}", expires_at

    def verify_session(self, token: str, now: float) -> bool:
        if not isinstance(token, str):
            return False
        match = _TOKEN_RE.fullmatch(token.strip())
        if match is None:
            return False
        expires_at = int(match.group(1))
        if expires_at < int(now):
            return False
        nonce = match.group(2)
        sig = match.group(3)
        with self._lock:
            if nonce in self._revoked_set:
                return False
            try:
                data = self._load()
                if data is None:
                    return False
                key = self._session_key(data)
            except (AuthError, ValueError):
                return False
        body = f"v1.{expires_at}.{nonce}"
        expected = hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def revoke_session(self, token: str) -> None:
        match = _TOKEN_RE.fullmatch(token.strip())
        if match is None:
            return
        nonce = match.group(2)
        with self._lock:
            if nonce in self._revoked_set:
                return
            if len(self._revoked) == MAX_REVOKED_TOKENS:
                evicted = self._revoked.popleft()
                self._revoked_set.discard(evicted)
            self._revoked.append(nonce)
            self._revoked_set.add(nonce)


def extract_session_cookie(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    for chunk in cookie_header.split(";"):
        part = chunk.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        if name.strip() == SESSION_COOKIE_NAME:
            return value.strip() or None
    return None


def build_session_cookie(token: str, *, max_age: int) -> str:
    return (
        f"{SESSION_COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; "
        f"Path=/; Max-Age={max(0, int(max_age))}"
    )


def build_clear_cookie() -> str:
    return f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"


# -- Physical presence unlock window -----------------------------------------


def write_presence_unlock(path: Path, seconds: int, *, now: float) -> int:
    """Write a local physical-presence unlock deadline (Unix timestamp)."""
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise AuthError("presence unlock duration must be between 1 and 3600 seconds")
    until = int(now) + seconds
    _atomic_write_text(path, f"{until}\n", mode=0o600)
    return until


def check_presence_unlock(path: Path, *, now: float) -> tuple[bool, int]:
    """Return ``(active, remaining_seconds)`` for the physical-presence window."""
    try:
        raw = _read_regular_text(path, max_bytes=64)
    except AuthError:
        return False, 0
    if raw is None:
        return False, 0
    text = raw.strip()
    if not text.isascii() or not text.isdigit():
        return False, 0
    remaining = int(text) - int(now)
    if remaining <= 0:
        return False, 0
    return True, remaining


# -- Setup PIN & SPAKE2+ handshake manager -----------------------------------


@dataclass
class _PakeSession:
    session_id: str
    verifier: pake.Spake2PlusVerifier
    created_at: float
    expires_at: float
    confirmed: bool = False
    shared_key: bytes | None = None


class SetupPinManager:
    """Manage the ephemeral 8-digit setup PIN and active SPAKE2+ handshakes."""

    def __init__(
        self,
        pin_file: Path,
        *,
        boot_id: str,
        scrypt_n: int = pake.SCRYPT_N,
    ) -> None:
        self._pin_file = pin_file
        self._boot_id = boot_id
        self._scrypt_n = scrypt_n
        self._lock = threading.Lock()
        self._pin: str | None = None
        self._reg: pake.VerifierRegistration | None = None
        self._failures = 0
        self._sessions: dict[str, _PakeSession] = {}

    def _context(self) -> bytes:
        return f"yoke-spake2plus-v1:{self._boot_id}".encode()

    def ensure_pin(self) -> str:
        """Ensure an active 8-digit setup PIN exists on disk and return it."""
        with self._lock:
            if self._pin is not None and self._reg is not None:
                return self._pin
            existing = None
            with contextlib.suppress(AuthError):
                existing = _read_regular_text(self._pin_file, max_bytes=64)
            if existing is not None:
                candidate = existing.strip()
                try:
                    pake.normalize_pin(candidate)
                    self._pin = candidate
                    self._reg = pake.create_registration(
                        candidate, scrypt_n=self._scrypt_n
                    )
                    return self._pin
                except pake.PakeError:
                    pass
            return self._rotate_locked()

    def _rotate_locked(self) -> str:
        pin = pake.generate_setup_pin()
        self._pin = pin
        self._reg = pake.create_registration(pin, scrypt_n=self._scrypt_n)
        self._failures = 0
        self._sessions.clear()
        with contextlib.suppress(OSError, AuthError):
            _atomic_write_text(self._pin_file, f"{pin}\n", mode=0o600)
        return pin

    def clear_pin(self) -> None:
        """Remove setup PIN once commissioning completes."""
        with self._lock:
            self._pin = None
            self._reg = None
            self._failures = 0
            self._sessions.clear()
            with contextlib.suppress(OSError):
                self._pin_file.unlink()

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, s in self._sessions.items() if s.expires_at <= now]
        for sid in expired:
            del self._sessions[sid]

    def start_handshake(self, share_p_bytes: bytes, *, now: float) -> dict[str, Any]:
        """Begin a SPAKE2+ handshake (``POST /v1/pake/start``)."""
        self.ensure_pin()
        with self._lock:
            self._prune_locked(now)
            if len(self._sessions) >= MAX_PAKE_SESSIONS:
                oldest = min(
                    self._sessions.values(), key=lambda s: s.created_at
                ).session_id
                del self._sessions[oldest]
            assert self._reg is not None
            verifier = pake.Spake2PlusVerifier(self._reg, context=self._context())
            share_v = verifier.process_prover_share(share_p_bytes)
            sid = secrets.token_hex(16)
            self._sessions[sid] = _PakeSession(
                session_id=sid,
                verifier=verifier,
                created_at=now,
                expires_at=now + PAKE_SESSION_TTL_SECONDS,
            )
            return {
                "session_id": sid,
                "salt": pake.b64e(self._reg.salt),
                "scrypt_n": self._reg.scrypt_n,
                "context": self._context().decode("utf-8"),
                "share_v": pake.b64e(share_v),
            }

    def get_salt_info(self) -> dict[str, Any]:
        """Return public KDF parameters needed by the prover before share_p."""
        self.ensure_pin()
        with self._lock:
            assert self._reg is not None
            return {
                "salt": pake.b64e(self._reg.salt),
                "scrypt_n": self._reg.scrypt_n,
                "context": self._context().decode("utf-8"),
            }

    def finish_handshake(
        self, session_id: str, confirm_p: bytes, *, now: float
    ) -> dict[str, Any]:
        """Verify prover's key confirmation (``POST /v1/pake/finish``)."""
        with self._lock:
            self._prune_locked(now)
            session = self._sessions.get(session_id)
            if session is None:
                raise AuthError("unknown or expired SPAKE2+ session")
            if session.confirmed:
                raise AuthError("SPAKE2+ session already finalized")
            try:
                confirm_v, shared_key = session.verifier.verify_prover_confirmation(
                    confirm_p
                )
            except pake.PakeError as exc:
                del self._sessions[session_id]
                self._failures += 1
                rotated = False
                if self._failures >= MAX_PIN_FAILURES:
                    self._rotate_locked()
                    rotated = True
                msg = (
                    "wrong setup PIN; maximum attempts reached and setup PIN rotated"
                    if rotated
                    else str(exc)
                )
                raise AuthError(msg) from exc
            self._failures = 0
            session.confirmed = True
            session.shared_key = shared_key
            return {
                "session_id": session_id,
                "confirm_v": pake.b64e(confirm_v),
                "verified": True,
            }

    def consume_session_key(self, session_id: str, *, now: float) -> bytes:
        """Consume a verified single-use SPAKE2+ session key."""
        with self._lock:
            self._prune_locked(now)
            session = self._sessions.pop(session_id, None)
            if session is None or not session.confirmed or session.shared_key is None:
                raise AuthError("unverified or expired SPAKE2+ session")
            return session.shared_key


# -- Host header guard & rate limiting ---------------------------------------


def is_allowed_host_header(
    host_header: str | None,
    *,
    local_hostname: str,
    extra_hosts: Sequence[str] = (),
) -> bool:
    """Reject DNS-rebinding attempts via strict ``Host`` header validation."""
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    if raw.startswith("["):
        # IPv6 literal [::1]:9755
        end = raw.find("]")
        if end < 0:
            return False
        host = raw[1:end]
    else:
        host = raw.split(":", 1)[0]
    host = host.rstrip(".")
    if not host:
        return False
    # Allow any IP literal (loopback, LAN IPv4/IPv6).
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    allowed = {"localhost"}
    cleaned_local = local_hostname.strip().lower().rstrip(".")
    if cleaned_local:
        allowed.add(cleaned_local)
        if not cleaned_local.endswith(".local"):
            allowed.add(f"{cleaned_local}.local")
    for item in extra_hosts:
        c = item.strip().lower().rstrip(".")
        if c:
            allowed.add(c)
    return host in allowed


class SlidingWindowLimiter:
    """Thread-safe sliding-window rate limiter."""

    def __init__(self, *, max_events: int, window_seconds: float) -> None:
        self._max = max_events
        self._window = window_seconds
        self._lock = threading.Lock()
        self._events: deque[float] = deque()

    def check_and_record(self, now: float) -> tuple[bool, int]:
        if self._window <= 0 or self._max <= 0:
            return True, 0
        with self._lock:
            cutoff = now - self._window
            while self._events and self._events[0] <= cutoff:
                self._events.popleft()
            if len(self._events) >= self._max:
                retry_after = max(1, int(self._events[0] + self._window - now) + 1)
                return False, retry_after
            self._events.append(now)
            return True, 0

    def is_limited(self, now: float) -> tuple[bool, int]:
        if self._window <= 0 or self._max <= 0:
            return False, 0
        with self._lock:
            cutoff = now - self._window
            while self._events and self._events[0] <= cutoff:
                self._events.popleft()
            if len(self._events) >= self._max:
                retry_after = max(1, int(self._events[0] + self._window - now) + 1)
                return True, retry_after
            return False, 0

    def record(self, now: float) -> None:
        if self._window <= 0 or self._max <= 0:
            return
        with self._lock:
            cutoff = now - self._window
            while self._events and self._events[0] <= cutoff:
                self._events.popleft()
            self._events.append(now)


# -- Firmware version comparison & RAUC keyring helpers ----------------------


def parse_version_key(version: str) -> tuple[tuple[int, int, str], ...]:
    """Convert a firmware version string into a deterministic sortable key.

    Handles date-stamped versions (``2026.11.29-140233``), revision suffixes
    (``2026.11.29-r2``), and SemVer (``0.2.1``). Numeric components compare
    numerically; lexicographic components compare case-insensitively.
    """
    tokens = _VERSION_PART_RE.findall(version.strip())
    key: list[tuple[int, int, str]] = []
    for token in tokens:
        if token.isdigit():
            key.append((0, int(token), ""))
        else:
            key.append((1, 0, token.lower()))
    return tuple(key)


def compare_versions(a: str, b: str) -> int:
    """Return ``-1`` if ``a < b``, ``0`` if equal, ``+1`` if ``a > b``."""
    ka = parse_version_key(a)
    kb = parse_version_key(b)
    if ka < kb:
        return -1
    if ka > kb:
        return 1
    return 0


def read_rauc_keyring_path(rauc_config: Path) -> Path | None:
    """Extract ``[keyring] path`` from ``/etc/rauc/system.conf``, if present."""
    if not rauc_config.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(rauc_config, encoding="utf-8")
    except (OSError, configparser.Error):
        return None
    if not parser.has_option("keyring", "path"):
        return None
    raw = parser.get("keyring", "path").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = rauc_config.parent / candidate
    return candidate


def prepare_effective_keyring(
    base_keyring: Path, local_ca: Path | None, staging_dir: Path
) -> tuple[Path, bool]:
    """Build an effective RAUC keyring combining base CA and optional local CA.

    Returns ``(keyring_path, should_unlink_after)``.
    """
    if local_ca is None or not local_ca.is_file():
        return base_keyring, False
    base_pem = _read_regular_text(base_keyring, max_bytes=256 * 1024)
    local_pem = _read_regular_text(local_ca, max_bytes=256 * 1024)
    if not base_pem or not local_pem:
        return base_keyring, False
    combined = base_pem.rstrip() + "\n" + local_pem.rstrip() + "\n"
    staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".keyring-", suffix=".pem", dir=str(staging_dir)
    )
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, combined.encode("utf-8"))
    finally:
        os.close(fd)
    return Path(tmp_name), True


def parse_rauc_bundle_info(output: str) -> dict[str, Any]:
    """Extract normalized fields from ``rauc info --output-format=json``."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    parsed: dict[str, Any] | None = None
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                parsed = obj
                break
    if parsed is None:
        raise AuthError(f"cannot parse rauc info JSON: {output[-256:].strip()}")
    return {
        "compatible": parsed.get("compatible"),
        "version": parsed.get("version"),
        "description": parsed.get("description"),
        "build": parsed.get("build"),
    }


def effective_version_floor(
    floor_path: Path, current_version: str | None
) -> str | None:
    """Return the highest monotonic version floor from disk and running firmware."""
    candidates: list[str] = []
    with contextlib.suppress(AuthError):
        stored = _read_regular_text(floor_path, max_bytes=256)
        if stored and stored.strip():
            candidates.append(stored.strip())
    if current_version and current_version.strip():
        candidates.append(current_version.strip())
    if not candidates:
        return None
    best = candidates[0]
    for item in candidates[1:]:
        if compare_versions(item, best) > 0:
            best = item
    return best


def advance_version_floor(floor_path: Path, new_version: str) -> None:
    """Persist ``new_version`` if it advances the monotonic anti-rollback floor."""
    cleaned = new_version.strip()
    if not cleaned:
        return
    current_floor = effective_version_floor(floor_path, None)
    if current_floor is not None and compare_versions(cleaned, current_floor) <= 0:
        return
    with contextlib.suppress(OSError, AuthError):
        _atomic_write_text(floor_path, f"{cleaned}\n", mode=0o644)
