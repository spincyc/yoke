# 0032 — LAN HTTP endpoint administration and firmware flashing

Date: 2026-11-28. Status: accepted. Amends [ADR 0018](0018-linux-operator-release-updates.md).

## Context

[ADR 0018](0018-linux-operator-release-updates.md) restricted Linux endpoint
administration and updates to OpenSSH/SFTP. On the Buildroot Radxa ZERO 3E A/B
appliance (`firmware/zero3e/`), `ota-push.sh` likewise required SSH key access
to `root@<box-ip>`.

In practice, operator hosts on the LAN (including workstations and managers that
already hold the Yoke site PSK) often do not hold SSH private keys for every USB
dongle appliance. Requiring per-host SSH key distribution to flash signed A/B
firmware bundles or rename/re-address a dongle creates unnecessary operational
friction and blocks routine maintenance from otherwise authorized LAN hosts.

At the same time, a computer-side USB dongle is physically connected to a host
computer's USB port through Raw Gadget and must not accept unauthenticated LAN
or browser-SSRF mutations by default.

## Decision

1. **Direct LAN HTTP administration service (`yoke-admin`, TCP port 9755).**
   - Add a stdlib-only (`yoke.admin`) root-owned maintenance daemon
     (`yoke-admin.service`, default port `9755`) that runs alongside `yoked` on
     Linux endpoints and is baked into the Buildroot Radxa ZERO 3E A/B
     appliance image.
   - `yoke-admin` binds loopback (`127.0.0.1`) by default when invoked manually;
     listening on a non-loopback address requires explicit `--expose` (the
     appliance service unit passes `--listen 0.0.0.0 --expose --mode rauc`).
   - All administration remains strictly outside YWP/1 multicast
     (`239.121.111.107:9753`), never touches `yoke.core`, and never inspects
     media or USB payloads (ADRs 0002, 0006, 0008, 0011).

2. **Authentication using the existing Yoke site PSK, with explicit lab opt-in.**
   - `GET /v1/status` is read-only and unauthenticated on the LAN, returning
     firmware version, mode (`rauc` or `updater`), hostname, role, endpoint
     identity/config summary (never secrets or PSK material), RAUC or
     `/opt/yoke/updater.py` status, server clock, and active authentication mode.
   - Mutating endpoints (`PUT /v1/firmware`, `PUT /v1/release`, `PUT /v1/config`,
     `POST /v1/reboot`) require HMAC-SHA256 authentication keyed with the
     endpoint's existing Yoke site PSK (`/etc/yoke/psk`), eliminating separate
     SSH keys or TLS certificates.
   - Each authenticated request carries `X-Yoke-SHA256` (exact body SHA-256),
     `X-Yoke-Boot-ID` (the target endpoint's current boot identifier from
     `GET /v1/status`, preventing cross-host and cross-reboot replay),
     `X-Yoke-Timestamp` (Unix seconds within `±300 s` of server time),
     `X-Yoke-Nonce` (random per-request hex nonce rejected on replay within the
     skew window), and `X-Yoke-Auth` (HMAC-SHA256 over the domain-separated
     canonical header string
     `yoke-admin-v1\nMETHOD\nPATH\nBOOT_ID\nTIMESTAMP\nNONCE\nSHA256\n`).
   - The server verifies headers and HMAC **before** reading request bodies,
     then streams the body with bounded deadlines to a private `0600` staging
     file while verifying the exact byte count and SHA-256 digest.
   - An explicit `--open` flag enables unauthenticated LAN writes for isolated
     labs and reports `"authentication": "open-unauthenticated"` in
     `/v1/status`. Without a valid PSK and without `--open`, mutating requests
     fail closed (`503 Service Unavailable`).
   - On RAUC appliances, `PUT /v1/firmware` **additionally** relies on RAUC's
     X.509 CMS bundle signature verification against `/etc/rauc/ca.cert.pem` and
     U-Boot + hardware-watchdog A/B rollback. `yoke-zero3e-mark-good` requires
     `yoke-admin.service` to be active before marking a newly booted slot good,
     so a broken firmware update automatically rolls back to the working slot.

3. **Preserved boundaries and transports.**
   - `/opt/yoke/updater.py` remains untouched and isolated from `/etc/yoke` and
     `/var/lib/yoke`. On mutable Linux hosts (`mode=updater`), `PUT /v1/release`
     invokes `/opt/yoke/updater.py stage` and `activate` as bounded subprocesses.
   - `PUT /v1/config` validates and applies identity/address changes via
     `yoke.rename.rename_local` (with automatic service rollback) and optional
     persistent hostname updates.
   - Existing OpenSSH and local workflows (`yoke upgrade`, `yoke rename --ssh`,
     `ota-push.sh --ssh`) remain supported alongside the new LAN HTTP CLI
     commands (`yoke flash`, `yoke admin status`, `yoke upgrade --http`,
     `yoke rename --http`, and `ota-push.sh --http`).

## Consequences

- Any LAN host with the Yoke site PSK can query endpoint status, flash signed
  `.raucb` firmware bundles (or `.tar` Linux releases), and rename/re-address
  endpoints without SSH keys or interactive shells.
- A holder of the Yoke site PSK now also holds endpoint firmware/configuration
  administration authority on hosts running `yoke-admin.service`, amending ADR
  0018's separation between the YWP site PSK and host update authority.
- Appliances already deployed prior to this ADR require a one-time SSH
  (`ota-push.sh --ssh`) or microSD flash to install `yoke-admin.service`; all
  subsequent upgrades and renames run directly over LAN HTTP.
- See [UPDATES.md](../design/UPDATES.md) for the normative HTTP API and CLI
  reference.
