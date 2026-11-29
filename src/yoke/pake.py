"""Pure-stdlib RFC 9383 SPAKE2+ (P-256) and Encrypt-then-MAC session sealing.

Implements password-authenticated key exchange (ADR 0036) with zero external
dependencies (ADR 0008) for first-boot appliance setup and box-to-box mesh PSK
enrollment using a short-lived 8-digit setup PIN.

Cryptographic primitives:
- Group: NIST P-256 (secp256r1) with RFC 9383 Section 4 constants ``M`` and ``N``.
- Password KDF: ``hashlib.scrypt`` (n=16384, r=8, p=1, dklen=80).
- Hash / MAC / KDF: SHA-256, HMAC-SHA256, HKDF-SHA256 (RFC 5869).
- Authenticated payload encryption: Encrypt-then-MAC using independent HKDF-derived
  keys, 128-bit random nonce, SHA-256-CTR keystream, and HMAC-SHA256 tag.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from dataclasses import dataclass

# -- NIST P-256 curve parameters (FIPS 186-4 / SEC 2) ------------------------

P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_A = P256_P - 3
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551

P256_G: tuple[int, int] = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)

# RFC 9383 Section 4 P-256 generator points M and N (uncompressed coordinates)
SPAKE2P_M: tuple[int, int] = (
    0x886E2F97ACE46E55BA9DD7242579F2993B64E16EF3DCAB95AFD497333D8FA12F,
    0x5FF355163E43CE224E0B0E65FF02AC8E5C7BE09419C785E0CA547D55A12E2D20,
)
SPAKE2P_N: tuple[int, int] = (
    0xD8BBD6C639C62937B04D997F38C3770719C629D7014D49A24B4F98BAA1292B49,
    0x07D60AA6BFADE45008A636337F5168C64D9BD36034808CD564490B1E656EDBE7,
)

DEFAULT_CONTEXT = b"yoke-spake2plus-v1"
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
MAX_SEAL_PLAINTEXT = 64 * 1024

Point = tuple[int, int] | None
_Jacobian = tuple[int, int, int]


class PakeError(ValueError):
    """Raised when a SPAKE2+ exchange or sealed payload fails verification."""


# -- P-256 curve arithmetic (Jacobian coordinates) ---------------------------


def is_on_curve(point: Point) -> bool:
    """Return True if ``point`` is a valid non-infinity point on NIST P-256."""
    if point is None:
        return False
    x, y = point
    if not (0 <= x < P256_P and 0 <= y < P256_P):
        return False
    return (y * y - (x * x * x + P256_A * x + P256_B)) % P256_P == 0


def _to_jacobian(point: Point) -> _Jacobian:
    if point is None:
        return (0, 1, 0)
    return (point[0], point[1], 1)


def _from_jacobian(pt: _Jacobian) -> Point:
    x, y, z = pt
    if z == 0:
        return None
    z_inv = pow(z, -1, P256_P)
    z_inv2 = (z_inv * z_inv) % P256_P
    z_inv3 = (z_inv2 * z_inv) % P256_P
    return ((x * z_inv2) % P256_P, (y * z_inv3) % P256_P)


def _j_double(pt: _Jacobian) -> _Jacobian:
    x1, y1, z1 = pt
    if z1 == 0 or y1 == 0:
        return (0, 1, 0)
    p = P256_P
    # A = -3 shortcut: M = 3 * (X1 - Z1^2) * (X1 + Z1^2)
    z1_sq = (z1 * z1) % p
    m = (3 * (x1 - z1_sq) * (x1 + z1_sq)) % p
    y1_sq = (y1 * y1) % p
    s = (4 * x1 * y1_sq) % p
    x3 = (m * m - 2 * s) % p
    y1_4 = (y1_sq * y1_sq) % p
    y3 = (m * (s - x3) - 8 * y1_4) % p
    z3 = (2 * y1 * z1) % p
    return (x3, y3, z3)


def _j_add(p1: _Jacobian, p2: _Jacobian) -> _Jacobian:
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    if z1 == 0:
        return p2
    if z2 == 0:
        return p1
    p = P256_P
    z1_sq = (z1 * z1) % p
    z2_sq = (z2 * z2) % p
    u1 = (x1 * z2_sq) % p
    u2 = (x2 * z1_sq) % p
    s1 = (y1 * z2 * z2_sq) % p
    s2 = (y2 * z1 * z1_sq) % p
    if u1 == u2:
        if s1 != s2:
            return (0, 1, 0)
        return _j_double(p1)
    h = (u2 - u1) % p
    r = (s2 - s1) % p
    h_sq = (h * h) % p
    h_cu = (h_sq * h) % p
    u1_h2 = (u1 * h_sq) % p
    x3 = (r * r - h_cu - 2 * u1_h2) % p
    y3 = (r * (u1_h2 - x3) - s1 * h_cu) % p
    z3 = (h * z1 * z2) % p
    return (x3, y3, z3)


def point_add(p1: Point, p2: Point) -> Point:
    return _from_jacobian(_j_add(_to_jacobian(p1), _to_jacobian(p2)))


def point_neg(point: Point) -> Point:
    if point is None:
        return None
    return (point[0], (-point[1]) % P256_P)


def scalar_mul(k: int, point: Point) -> Point:
    """Compute ``k * point`` on P-256 using a fixed-length Montgomery ladder."""
    k = k % P256_N
    if k == 0 or point is None:
        return None
    r0: _Jacobian = (0, 1, 0)
    r1: _Jacobian = _to_jacobian(point)
    for bit in range(255, -1, -1):
        if (k >> bit) & 1:
            r0 = _j_add(r0, r1)
            r1 = _j_double(r1)
        else:
            r1 = _j_add(r0, r1)
            r0 = _j_double(r0)
    return _from_jacobian(r0)


def encode_point(point: Point) -> bytes:
    """Encode a non-infinity P-256 point in SEC1 uncompressed form (65 bytes)."""
    if point is None:
        raise PakeError("cannot encode point at infinity")
    return b"\x04" + point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def decode_point(data: bytes) -> tuple[int, int]:
    """Decode and validate a 65-byte SEC1 uncompressed P-256 point."""
    if len(data) != 65 or data[0] != 0x04:
        raise PakeError("invalid SEC1 uncompressed P-256 point encoding")
    x = int.from_bytes(data[1:33], "big")
    y = int.from_bytes(data[33:65], "big")
    pt = (x, y)
    if not is_on_curve(pt):
        raise PakeError("point is not on NIST P-256 curve")
    return pt


# -- HKDF-SHA256 & transcript helpers ----------------------------------------


def hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    effective_salt = salt if salt else b"\x00" * 32
    return hmac.new(effective_salt, ikm, hashlib.sha256).digest()


def hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    if length < 0 or length > 255 * 32:
        raise PakeError("invalid HKDF output length")
    out = bytearray()
    prev = b""
    counter = 1
    while len(out) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(prev)
        counter += 1
    return bytes(out[:length])


def _len_prefix(chunk: bytes) -> bytes:
    return struct.pack("<Q", len(chunk)) + chunk


def _build_transcript(
    *,
    context: bytes,
    id_prover: bytes,
    id_verifier: bytes,
    share_p: bytes,
    share_v: bytes,
    z_bytes: bytes,
    v_bytes: bytes,
    w0: int,
) -> bytes:
    w0_bytes = w0.to_bytes(32, "big")
    return b"".join(
        _len_prefix(item)
        for item in (
            context,
            id_prover,
            id_verifier,
            encode_point(SPAKE2P_M),
            encode_point(SPAKE2P_N),
            share_p,
            share_v,
            z_bytes,
            v_bytes,
            w0_bytes,
        )
    )


def _derive_keys(
    transcript: bytes, share_p: bytes, share_v: bytes
) -> tuple[bytes, bytes, bytes]:
    """Return ``(shared_key, confirm_p, confirm_v)`` per RFC 9383 Section 3.4."""
    k_main = hashlib.sha256(transcript).digest()
    prk = hkdf_extract(b"", k_main)
    k_confirm = hkdf_expand(prk, b"ConfirmationKeys", 64)
    k_confirm_p = k_confirm[:32]
    k_confirm_v = k_confirm[32:]
    k_shared = hkdf_expand(prk, b"SharedKey", 32)
    confirm_p = hmac.new(k_confirm_p, share_v, hashlib.sha256).digest()
    confirm_v = hmac.new(k_confirm_v, share_p, hashlib.sha256).digest()
    return k_shared, confirm_p, confirm_v


# -- PIN handling and password verifier derivation ---------------------------


def generate_setup_pin() -> str:
    """Return a fresh cryptographically random 8-digit setup PIN (``XXXX-XXXX``)."""
    digits = "".join(str(secrets.randbelow(10)) for _ in range(8))
    return f"{digits[:4]}-{digits[4:]}"


def normalize_pin(pin: str) -> str:
    """Strip formatting separators and validate an 8-digit setup PIN."""
    if not isinstance(pin, str):
        raise PakeError("setup PIN must be a string")
    cleaned = pin.strip().replace("-", "").replace(" ", "")
    if not cleaned.isascii() or not cleaned.isdigit() or not 6 <= len(cleaned) <= 16:
        raise PakeError("setup PIN must contain 6 to 16 digits (e.g. 1234-5678)")
    return cleaned


def derive_w0_w1(
    pin: str,
    salt: bytes,
    *,
    id_prover: bytes = b"yoke-prover",
    id_verifier: bytes = b"yoke-verifier",
    scrypt_n: int = SCRYPT_N,
) -> tuple[int, int]:
    """Derive RFC 9383 scalars ``(w0, w1)`` from ``pin`` and ``salt``."""
    normalized = normalize_pin(pin)
    if len(salt) < 16:
        raise PakeError("SPAKE2+ salt must be at least 16 bytes")
    password_input = (
        normalized.encode("ascii")
        + b"\x00"
        + _len_prefix(id_prover)
        + _len_prefix(id_verifier)
    )
    dk = hashlib.scrypt(
        password_input,
        salt=salt,
        n=scrypt_n,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=80,
    )
    w0 = int.from_bytes(dk[:40], "big") % P256_N
    w1 = int.from_bytes(dk[40:80], "big") % P256_N
    if w0 == 0:
        w0 = 1
    if w1 == 0:
        w1 = 1
    return w0, w1


@dataclass(frozen=True)
class VerifierRegistration:
    """Verifier-side registration record ``(salt, w0, L)`` for a setup PIN."""

    salt: bytes
    w0: int
    l_point: tuple[int, int]
    id_prover: bytes = b"yoke-prover"
    id_verifier: bytes = b"yoke-verifier"
    scrypt_n: int = SCRYPT_N


def create_registration(
    pin: str,
    *,
    salt: bytes | None = None,
    id_prover: bytes = b"yoke-prover",
    id_verifier: bytes = b"yoke-verifier",
    scrypt_n: int = SCRYPT_N,
) -> VerifierRegistration:
    """Create a verifier registration record from a setup PIN."""
    chosen_salt = secrets.token_bytes(16) if salt is None else salt
    w0, w1 = derive_w0_w1(
        pin,
        chosen_salt,
        id_prover=id_prover,
        id_verifier=id_verifier,
        scrypt_n=scrypt_n,
    )
    l_point = scalar_mul(w1, P256_G)
    assert l_point is not None
    return VerifierRegistration(
        salt=chosen_salt,
        w0=w0,
        l_point=l_point,
        id_prover=id_prover,
        id_verifier=id_verifier,
        scrypt_n=scrypt_n,
    )


# -- Stateful SPAKE2+ Prover and Verifier ------------------------------------


class Spake2PlusProver:
    """Client/enroller side of an RFC 9383 SPAKE2+ exchange."""

    def __init__(
        self,
        pin: str,
        *,
        salt: bytes,
        context: bytes = DEFAULT_CONTEXT,
        id_prover: bytes = b"yoke-prover",
        id_verifier: bytes = b"yoke-verifier",
        scrypt_n: int = SCRYPT_N,
        _scalar_x: int | None = None,
    ) -> None:
        self._context = context
        self._id_prover = id_prover
        self._id_verifier = id_verifier
        self._w0, self._w1 = derive_w0_w1(
            pin,
            salt,
            id_prover=id_prover,
            id_verifier=id_verifier,
            scrypt_n=scrypt_n,
        )
        x = (secrets.randbelow(P256_N - 1) + 1) if _scalar_x is None else _scalar_x
        if not 1 <= x < P256_N:
            raise PakeError("invalid prover scalar")
        self._x = x
        share_pt = point_add(scalar_mul(x, P256_G), scalar_mul(self._w0, SPAKE2P_M))
        if share_pt is None:
            raise PakeError("degenerate prover share")
        self.share_bytes: bytes = encode_point(share_pt)
        self._shared_key: bytes | None = None
        self._confirm_v: bytes | None = None

    def process_verifier_share(self, share_v_bytes: bytes) -> tuple[bytes, bytes]:
        """Consume verifier's ``share_v``, returning ``(confirm_p, shared_key)``."""
        share_v = decode_point(share_v_bytes)
        base = point_add(share_v, point_neg(scalar_mul(self._w0, SPAKE2P_N)))
        if base is None:
            raise PakeError("degenerate verifier share")
        z_pt = scalar_mul(self._x, base)
        v_pt = scalar_mul(self._w1, base)
        if z_pt is None or v_pt is None:
            raise PakeError("degenerate SPAKE2+ secret point")
        transcript = _build_transcript(
            context=self._context,
            id_prover=self._id_prover,
            id_verifier=self._id_verifier,
            share_p=self.share_bytes,
            share_v=share_v_bytes,
            z_bytes=encode_point(z_pt),
            v_bytes=encode_point(v_pt),
            w0=self._w0,
        )
        shared_key, confirm_p, confirm_v = _derive_keys(
            transcript, self.share_bytes, share_v_bytes
        )
        self._shared_key = shared_key
        self._confirm_v = confirm_v
        return confirm_p, shared_key

    def verify_verifier_confirmation(self, confirm_v: bytes) -> bytes:
        """Verify verifier's confirmation MAC and return the authenticated key."""
        if self._confirm_v is None or self._shared_key is None:
            raise PakeError("verifier share has not been processed yet")
        if not hmac.compare_digest(confirm_v, self._confirm_v):
            raise PakeError("verifier key confirmation failed (wrong PIN or MITM)")
        return self._shared_key


class Spake2PlusVerifier:
    """Appliance/target side of an RFC 9383 SPAKE2+ exchange."""

    def __init__(
        self,
        registration: VerifierRegistration,
        *,
        context: bytes = DEFAULT_CONTEXT,
        _scalar_y: int | None = None,
    ) -> None:
        self._reg = registration
        self._context = context
        y = (secrets.randbelow(P256_N - 1) + 1) if _scalar_y is None else _scalar_y
        if not 1 <= y < P256_N:
            raise PakeError("invalid verifier scalar")
        self._y = y
        share_pt = point_add(scalar_mul(y, P256_G), scalar_mul(self._reg.w0, SPAKE2P_N))
        if share_pt is None:
            raise PakeError("degenerate verifier share")
        self.share_bytes: bytes = encode_point(share_pt)
        self._expected_confirm_p: bytes | None = None
        self._confirm_v: bytes | None = None
        self._shared_key: bytes | None = None

    def process_prover_share(self, share_p_bytes: bytes) -> bytes:
        """Consume prover's ``share_p`` and return verifier's ``share_v``."""
        share_p = decode_point(share_p_bytes)
        base = point_add(share_p, point_neg(scalar_mul(self._reg.w0, SPAKE2P_M)))
        if base is None:
            raise PakeError("degenerate prover share")
        z_pt = scalar_mul(self._y, base)
        v_pt = scalar_mul(self._y, self._reg.l_point)
        if z_pt is None or v_pt is None:
            raise PakeError("degenerate SPAKE2+ secret point")
        transcript = _build_transcript(
            context=self._context,
            id_prover=self._reg.id_prover,
            id_verifier=self._reg.id_verifier,
            share_p=share_p_bytes,
            share_v=self.share_bytes,
            z_bytes=encode_point(z_pt),
            v_bytes=encode_point(v_pt),
            w0=self._reg.w0,
        )
        shared_key, confirm_p, confirm_v = _derive_keys(
            transcript, share_p_bytes, self.share_bytes
        )
        self._expected_confirm_p = confirm_p
        self._confirm_v = confirm_v
        self._shared_key = shared_key
        return self.share_bytes

    def verify_prover_confirmation(self, confirm_p: bytes) -> tuple[bytes, bytes]:
        """Verify prover's confirmation MAC; return ``(confirm_v, shared_key)``."""
        if (
            self._expected_confirm_p is None
            or self._confirm_v is None
            or self._shared_key is None
        ):
            raise PakeError("prover share has not been processed yet")
        if not hmac.compare_digest(confirm_p, self._expected_confirm_p):
            raise PakeError("prover key confirmation failed (wrong PIN)")
        return self._confirm_v, self._shared_key


# -- Authenticated encryption over SPAKE2+ shared key ------------------------


def _derive_aead_subkeys(shared_key: bytes) -> tuple[bytes, bytes]:
    if len(shared_key) != 32:
        raise PakeError("shared key must be 32 bytes")
    prk = hkdf_extract(b"yoke-pake-aead-v1", shared_key)
    enc_key = hkdf_expand(prk, b"enc", 32)
    mac_key = hkdf_expand(prk, b"mac", 32)
    return enc_key, mac_key


def _sha256_ctr_xor(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hashlib.sha256(enc_key + nonce + struct.pack(">I", counter)).digest()
        chunk = data[offset : offset + 32]
        for idx, b in enumerate(chunk):
            out[offset + idx] = b ^ block[idx]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def seal_payload(shared_key: bytes, plaintext: bytes, *, aad: bytes = b"") -> bytes:
    """Encrypt and authenticate ``plaintext`` using Encrypt-then-MAC."""
    if len(plaintext) > MAX_SEAL_PLAINTEXT:
        raise PakeError(f"plaintext exceeds {MAX_SEAL_PLAINTEXT} bytes")
    enc_key, mac_key = _derive_aead_subkeys(shared_key)
    nonce = secrets.token_bytes(16)
    ciphertext = _sha256_ctr_xor(enc_key, nonce, plaintext)
    mac_input = struct.pack(">I", len(aad)) + aad + nonce + ciphertext
    tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    return nonce + ciphertext + tag


def open_payload(shared_key: bytes, sealed: bytes, *, aad: bytes = b"") -> bytes:
    """Verify MAC and decrypt a payload produced by :func:`seal_payload`."""
    if len(sealed) < 48 or len(sealed) > MAX_SEAL_PLAINTEXT + 48:
        raise PakeError("invalid sealed payload length")
    enc_key, mac_key = _derive_aead_subkeys(shared_key)
    nonce = sealed[:16]
    ciphertext = sealed[16:-32]
    tag = sealed[-32:]
    mac_input = struct.pack(">I", len(aad)) + aad + nonce + ciphertext
    expected_tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise PakeError("sealed payload authentication failed")
    return _sha256_ctr_xor(enc_key, nonce, ciphertext)


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def b64d(text: str, *, field_name: str = "field") -> bytes:
    if not isinstance(text, str) or not text.isascii():
        raise PakeError(f"{field_name} must be ASCII base64")
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except ValueError as exc:
        raise PakeError(f"invalid base64 in {field_name}: {exc}") from exc
