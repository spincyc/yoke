"""Offline unit tests for RFC 9383 SPAKE2+ (P-256) and session sealing (ADR 0036)."""

from __future__ import annotations

import pytest

from yoke import pake


def test_p256_generator_and_rfc9383_constants_on_curve() -> None:
    assert pake.is_on_curve(pake.P256_G)
    assert pake.is_on_curve(pake.SPAKE2P_M)
    assert pake.is_on_curve(pake.SPAKE2P_N)
    # Order check: N * G == infinity
    assert pake.scalar_mul(pake.P256_N, pake.P256_G) is None
    # Point addition & negation roundtrip
    twice = pake.point_add(pake.P256_G, pake.P256_G)
    assert twice == pake.scalar_mul(2, pake.P256_G)
    assert pake.point_add(twice, pake.point_neg(twice)) is None
    # SEC1 encode/decode roundtrip
    enc = pake.encode_point(pake.SPAKE2P_M)
    assert len(enc) == 65 and enc[0] == 0x04
    assert pake.decode_point(enc) == pake.SPAKE2P_M
    # Off-curve point rejected
    bad = bytearray(enc)
    bad[-1] ^= 0x01
    with pytest.raises(pake.PakeError, match="not on NIST P-256"):
        pake.decode_point(bytes(bad))


def test_spake2plus_handshake_matches_and_seals_payload() -> None:
    pin = pake.generate_setup_pin()
    assert len(pin) == 9 and pin[4] == "-"
    reg = pake.create_registration(pin, scrypt_n=1024)

    prover = pake.Spake2PlusProver(
        pin.replace("-", " "),
        salt=reg.salt,
        context=b"yoke-test-boot-1",
        scrypt_n=1024,
    )
    verifier = pake.Spake2PlusVerifier(reg, context=b"yoke-test-boot-1")

    share_v = verifier.process_prover_share(prover.share_bytes)
    confirm_p, prover_key_unverified = prover.process_verifier_share(share_v)
    confirm_v, verifier_key = verifier.verify_prover_confirmation(confirm_p)
    prover_key = prover.verify_verifier_confirmation(confirm_v)

    assert prover_key == verifier_key == prover_key_unverified
    assert len(prover_key) == 32

    secret_msg = b'{"psk":"' + b"a" * 64 + b'","role":"device"}'
    sealed = pake.seal_payload(prover_key, secret_msg, aad=b"/v1/setup/join")
    assert secret_msg not in sealed
    opened = pake.open_payload(verifier_key, sealed, aad=b"/v1/setup/join")
    assert opened == secret_msg

    # Wrong AAD fails authentication
    with pytest.raises(pake.PakeError, match="authentication failed"):
        pake.open_payload(verifier_key, sealed, aad=b"/v1/setup/init")

    # Tampered ciphertext fails authentication
    corrupted = bytearray(sealed)
    corrupted[20] ^= 0x80
    with pytest.raises(pake.PakeError, match="authentication failed"):
        pake.open_payload(verifier_key, bytes(corrupted), aad=b"/v1/setup/join")


def test_spake2plus_rejects_wrong_pin_and_mismatched_context() -> None:
    reg = pake.create_registration("1234-5678", scrypt_n=1024)

    # Wrong PIN
    bad_prover = pake.Spake2PlusProver("1234-5679", salt=reg.salt, scrypt_n=1024)
    verifier = pake.Spake2PlusVerifier(reg)
    share_v = verifier.process_prover_share(bad_prover.share_bytes)
    confirm_p, _ = bad_prover.process_verifier_share(share_v)
    with pytest.raises(pake.PakeError, match="wrong PIN"):
        verifier.verify_prover_confirmation(confirm_p)

    # Mismatched context (cross-box replay / MITM)
    prover_ctx = pake.Spake2PlusProver(
        "1234-5678", salt=reg.salt, context=b"box-A", scrypt_n=1024
    )
    verifier_ctx = pake.Spake2PlusVerifier(reg, context=b"box-B")
    share_v2 = verifier_ctx.process_prover_share(prover_ctx.share_bytes)
    confirm_p2, _ = prover_ctx.process_verifier_share(share_v2)
    with pytest.raises(pake.PakeError, match="confirmation failed"):
        verifier_ctx.verify_prover_confirmation(confirm_p2)


def test_pin_normalization_and_validation() -> None:
    assert pake.normalize_pin(" 1234-5678 ") == "12345678"
    for bad in ("", "123", "abcd-efgh", "1234-5678-9012-34567"):
        with pytest.raises(pake.PakeError):
            pake.normalize_pin(bad)
