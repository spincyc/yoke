# ADR 0034: Mutual TLS 1.3 PSK Encryption for the USB/IP Data Plane

- **Status:** Accepted
- **Date:** 2026-11-29
- **Amends:** [ADR 0021](0021-userspace-usbip-client-and-raw-gadget-presentation.md), [ADR 0024](0024-usbip-data-plane-admission-and-device-box-privileges.md)

## Context

ADR 0024 added `nftables` source-IPv4 admission control on the device-side box's USB/IP TCP port (`3240`), blocking off-path LAN hosts from importing exported USB devices. As recorded in `HANDOFF.md` and `ARCHITECTURE.md`, however, TCP `3240` remained unencrypted cleartext. Any passive on-path observer (switch port mirror, compromised router, or ARP-spoofing attacker on the same VLAN) could capture USB HID keystrokes, audio streams, and storage traffic.

Both ZERO 3E appliances already hold a provisioned 256-bit site secret in `/etc/yoke/psk` (`0600 yoke:yoke`, ADR 0023). Requiring operators to mint and rotate per-device X.509 certificates would add provisioning friction and risk boot-time failures when a box lacks an RTC-synced clock before NTP converges.

## Decision

Encrypt and mutually authenticate the box-to-box USB/IP TCP transport with **TLS 1.3 External PSK (`psk_dhe_ke`)** using OpenSSL (`libssl` / `libcrypto`, already built into the ZERO 3E image for Python SSL, OpenSSH, and RAUC):

1. **Key derivation:** Both endpoints derive a 48-byte TLS 1.3 external PSK from `/etc/yoke/psk` using HKDF-SHA256 (`salt="yoke-usbip-tls-v1"`, `info="tls13-external-psk-aes256gcm"`). Data-plane keys are cryptographically domain-separated from YWP/1 HMAC-SHA256 control-plane keys, and no secret ever crosses the multicast control plane.
2. **Cipher suite and forward secrecy:** TLS 1.3 only (`TLS1_3_VERSION`), `TLS_AES_256_GCM_SHA384` (hardware-accelerated via ARMv8 Crypto Extensions on RK3566 Cortex-A55) with ephemeral `X25519` ECDHE (`psk_dhe_ke`) per TCP session and `SSL_OP_NO_TICKET`. No X.509 certificates are loaded on the server, and both sides verify `SSL_session_reused(ssl) == 1` after the handshake, making certificate or cleartext downgrade impossible.
3. **Device-side architecture (`yoke-usbip-tlsd`):**
   - Stock Linux `usbipd` (which hands sockets directly to kernel `usbip-host`) moves to internal TCP port `3241`.
   - `yoke-usbip-admission` (`--port 3240 --local-port 3241`) keeps port `3240` allowlisted to admitted consumer IPv4s and drops all non-loopback traffic to port `3241`, ensuring plaintext `usbipd` is strictly loopback-only.
   - `yoke-usbip-tlsd` runs unprivileged (`User=yoke`, `LoadCredential=psk:/etc/yoke/psk`), terminates TLS 1.3 PSK on `0.0.0.0:3240`, and proxies to `127.0.0.1:3241`.
4. **Computer-side architecture (`yoke-gadget-worker`):**
   - `yoke-gadget-worker` links the same `tls.c` module (`--psk-file PATH`, or automatic `$YOKE_GADGET_PSK_FILE` / `$CREDENTIALS_DIRECTORY/psk` via systemd `LoadCredential=psk:/etc/yoke/psk`).
   - `/etc/yoke/psk` remains `0600 yoke:yoke` (`yoke.config.read_psk` invariant unchanged); systemd's `LoadCredential` exposes a read-only private copy to `User=yoke-gadget`.
   - When TLS is enabled, `session.c`'s `io_main` thread owns `SSL *` exclusively in a single-threaded non-blocking `poll` loop (woken via an internal `tx_wake` pipe), preventing concurrent `SSL_read`/`SSL_write` across threads.
5. **Fail-closed on appliances:** Both `yoke-usbip-tlsd` and `yoke-gadget-worker` exit with status `78` (`EX_CONFIG`, non-restarting) if a configured PSK is missing, group/other-readable, or invalid. Plaintext mode remains available only when explicitly invoked without a PSK (worker) or with `--plain` (`yoke-usbip-tlsd`) for local simulator tests.

## Consequences

- Passive network sniffing and active on-path MITM on the USB/IP LAN segment can no longer observe keystrokes, audio, or USB payloads, nor inject URBs without the site PSK.
- Ephemeral X25519 provides forward secrecy per session; compromise of `/etc/yoke/psk` does not decrypt previously recorded traffic.
- Existing ZERO 3E appliances upgrade cleanly via RAUC with zero manual re-provisioning: both boxes already hold `/data/etc/yoke/psk`.
- The pure C11 `yusb` core library (shared with Tier-1 ESP32) has zero OpenSSL dependency; TLS lives strictly in the Linux tier-2 transport layer.
