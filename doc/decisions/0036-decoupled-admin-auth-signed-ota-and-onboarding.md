# 0036 — Decoupled admin authentication, signed no-PSK firmware upgrades, and SPAKE2+ onboarding

Date: 2026-11-29. Status: accepted. Amends [ADR 0032](0032-lan-http-admin-and-updates.md).

## Context

[ADR 0032](0032-lan-http-admin-and-updates.md) replaced per-box SSH keys with LAN
HTTP administration (`yoke-admin`, TCP port `9755`), authenticated by the Yoke site
pre-shared key (`/etc/yoke/psk`). That removed SSH friction for machines that already
hold the site PSK, but left three structural scaling problems for multi-user or
household deployments:

1. **Conflated trust planes.** The site PSK authenticates peer-to-peer YWP/1 control
   multicast and TLS-PSK USB/IP tunnels (ADR 0034). Requiring every workstation,
   laptop, or phone in the house to hold a copy of `/etc/yoke/psk` just to push a
   cryptographically signed `.raucb` firmware update or rename an appliance forces
   every human device onto the machine-to-machine mesh secret.
2. **Catch-22 onboarding and discovery.** A freshly flashed ZERO 3E image boots with
   a colliding static hostname (`yoke-zero3e`), no `/etc/yoke/psk`, no mDNS service
   advertisement, and a provisioning script that hardcodes DHCP IP addresses into
   `agent.toml` (`interface` and `[driver] host`). Installing a second box required
   SSH, manual IP lookup, and manual copying of `/etc/yoke/psk`.
3. **Ephemeral RAUC signing keys.** `firmware/zero3e/build.sh` stored the RAUC
   signing CA under `.scratch/zero3e-keys/`, which `wt tidy` deletes without
   prompting, risking silent orphaning of deployed appliances.

See [SEAMLESS-PROVISIONING-AND-UPGRADES.md](../research/SEAMLESS-PROVISIONING-AND-UPGRADES.md)
for the full threat-model analysis and trade-off study.

## Decision

Separate endpoint authority into three decoupled trust planes while keeping the
entire Python runtime stdlib-only (ADR 0008), keeping `yoke.core` strictly sans-I/O,
and preserving backwards compatibility with ADR 0032 site-PSK HMAC clients.

### 1. Trust Plane A — Firmware authenticity (zero-PSK signed RAUC upgrades)

- **Signature-verified upgrades without requiring `/etc/yoke/psk`.** On RAUC
  appliances (`mode == "rauc"`), `PUT /v1/firmware` accepts a cryptographically
  signed `.raucb` bundle from any LAN host without a site PSK or operator session
  when `signed_firmware_policy` permits it (`"open"`, or `"auto"` when a RAUC
  keyring certificate exists on disk).
- **Mandatory pre-install verification and anti-rollback.** Before invoking
  `rauc install`, `yoke-admin` validates the staged `.raucb` with
  `rauc info --keyring=<effective-keyring> --output-format=json` (honoring both
  the baked `/etc/rauc/ca.cert.pem` and an optional operator-provisioned
  `/data/rauc/local-ca.cert.pem` bundle) and enforces a **monotonic anti-rollback
  floor** persisted at `/data/rauc/min-version` (combined with the currently
  running `/etc/yoke-firmware-version`). Any bundle whose version is less than or
  equal to the floor is rejected with HTTP `409 Conflict` unless an authenticated
  operator explicitly supplies `?allow_downgrade=1`.
- **Anti-CSRF, anti-DNS-rebinding, and eMMC wear protection.** Unauthenticated
  signed-firmware requests MUST pass strict `Host` header validation (loopback,
  appliance hostname, `<hostname>.local`, or local IP literals), MUST carry
  `X-Yoke-CSRF: 1`, and are bounded by a cooldown rate limiter (`429 Too Many
  Requests`) so a LAN client cannot spam flash writes.
- **Explicit credential failures never downgrade.** If a caller sends `X-Yoke-Auth`
  (or any PSK-HMAC header), `Authorization: Bearer`, or a session cookie, invalid
  credentials always return HTTP `401` and never fall through to the unauthenticated
  signed-firmware path.
- **SSRF-safe channel pull (`POST /v1/firmware/pull`).** `yoke-admin` supports
  pulling signed release manifests and streaming `.raucb` bundles directly via
  `rauc install <bundle_url>` **only** from a locally configured release channel URL
  (`--release-url` / `release_channel_url`). Request bodies cannot override the URL
  or download arbitrary hosts.
- **Persistent signing CA location.** `firmware/zero3e/build.sh` stores the RAUC
  signing CA under `${XDG_DATA_HOME:-$HOME/.local/share}/yoke/zero3e-keys` by
  default (falling back with a warning if a legacy `.scratch/zero3e-keys/ca.key.pem`
  already exists so deployed boxes are not orphaned).

### 2. Trust Plane B — Household admin sessions and physical presence

- **Household passphrase store (`/etc/yoke/admin-auth.json`, mode `0600`).**
  Operators can configure a household admin passphrase stored solely as a salted
  `hashlib.scrypt` digest (`n=16384, r=8, p=1, dklen=32`) plus an internal random
  HMAC key for stateless expiring session tokens.
- **Credentials accepted for operator mutations** (`PUT /v1/config`, `PUT /v1/release`,
  `POST /v1/reboot`, `POST /v1/enroll`, `POST /v1/auth/password`, and firmware
  downgrades):
  1. **ADR 0032 site-PSK HMAC headers** (fully preserved for scripts and automation).
  2. **Household session cookie** (`yoke_session`, `HttpOnly; SameSite=Strict; Path=/`)
     or **`Authorization: Bearer <token>`** obtained via `POST /v1/auth/login`
     (rate-limited against brute force with HTTP `429`).
  3. **Physical-presence unlock window** (`/run/yoke-admin/presence-until`, written
     locally via `yoke admin unlock --seconds N` or a local hardware trigger),
     allowing time-bounded local administration without typing a password.
- **Interactive zero-dependency Web UI (`GET /` + `GET /assets/admin.js`).**
  `GET /` serves an HTML page locked with
  `Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'`
  (zero inline scripts, zero external origins, zero secrets in HTML) paired with a
  static `/assets/admin.js` bundle providing: status & version overview, first-boot
  setup wizard, passphrase sign-in, signed `.raucb` drag-and-drop upload & channel
  pull, endpoint rename/reconfigure, box-to-box PIN enrollment, fleet discovery,
  and reboot. Every mutating browser call sets `X-Yoke-CSRF: 1`.

### 3. Trust Plane C — First-boot setup, RFC 9383 SPAKE2+ enrollment, and mDNS

- **Unique first-boot hostnames and mDNS/DNS-SD.** On first boot without
  `/data/etc/hostname`, `yoke-zero3e-init-data` derives `yoke-<last4-eth0-mac>`.
  `10-eth0.network` sets `UseHostname=no`, and `/etc/systemd/dnssd/yoke-admin.dnssd`
  advertises `_yoke._tcp` and `_http._tcp` on port `9755` via `systemd-resolved`.
  `yoke.discover` provides pure-stdlib DNS-SD/mDNS multicast (`224.0.0.251:5353`)
  discovery exposed via `yoke discover`, `yoke flash --all`, and `GET /v1/fleet`.
- **Setup mode and 8-digit PIN.** When `/etc/yoke/agent.toml` or `/etc/yoke/psk` is
  absent, `yoke-admin` reports `"setup_mode": true` in `GET /v1/status` and
  generates an ephemeral 8-digit setup PIN (`XXXX-XXXX`) in
  `/run/yoke-admin/setup-pin` (mode `0600`).
- **RFC 9383 SPAKE2+ over P-256 (`yoke.pake`).** Pure-stdlib P-256 SPAKE2+ using the
  normative RFC 9383 generator points `M` and `N`, HKDF-SHA256 key derivation,
  mutual key confirmation (`cA` / `cB`), and Encrypt-then-MAC (`SHA-256-CTR` +
  `HMAC-SHA256`) payload sealing. Failed PIN attempts are strictly rate-limited
  (5 failures rotate the PIN).
- **Zero-workstation-PSK enrollment flows:**
  - *First box (`POST /v1/setup/init`):* authenticates with the setup PIN (via
    SPAKE2+ `POST /v1/pake/start` + `POST /v1/pake/finish`) or a local presence
    window, generates a fresh 256-bit `/etc/yoke/psk` on-device, stores the
    household passphrase hash, writes `agent.toml` (using `interface = "0.0.0.0"`
    and `host = "auto"` for device boxes), commissions `state.json` via
    `yoke agent --commission-only`, and activates services.
  - *Additional boxes (`POST /v1/enroll` → `POST /v1/setup/join`):* an already
    provisioned box connects directly to a new box on the LAN, executes SPAKE2+
    using the new box's 8-digit PIN, and transfers the encrypted site mesh PSK and
    household passphrase verifier directly box-to-box. No workstation or phone ever
    receives `/etc/yoke/psk`.
  - *Headless SD-card pre-configuration:* `yoke-zero3e-init-data` optionally
    ingests a `yoke-setup.toml` file placed on the FAT boot partition on first boot.
- **DHCP-resilient endpoints & RTC-less clock floor.**
  - `UsbipBindDriver` supports `host = "auto"`, dynamically resolving the box's
    current non-loopback IPv4 address when describing its USB/IP media endpoint so
    DHCP leases never break pairing.
  - `yoke-zero3e-provision` defaults `interface` to `0.0.0.0`, accepts
    `--host auto` and `--busid auto`, and uses `yoke agent --commission-only`
    instead of spawning and killing a background daemon.
  - A periodic and shutdown monotonic clock-floor helper persists
    `/data/etc/yoke/clock-floor` and restores it early in `yoke-zero3e-init-data`
    when an RTC-less box boots with a wall clock behind the floor.

## Consequences

- **Any device on the LAN can upgrade boxes safely without `/etc/yoke/psk`.**
  `yoke flash <host> --bundle <file.raucb>` and the browser Web UI work from any
  computer in the house without distributing mesh secrets; cryptographic RAUC
  signatures and monotonic anti-rollback enforce integrity.
- **Workstations never need to touch `/etc/yoke/psk` during onboarding.** First-box
  generation and box-to-box SPAKE2+ enrollment keep the mesh secret strictly inside
  the appliances.
- **Full backwards compatibility.** Existing ADR 0032 PSK-HMAC automation,
  `--open` lab servers, and SSH workflows continue to work unchanged.
- **Bench verification status.** ⚠ Pure-Python crypto, HTTP flows, anti-rollback,
  mDNS wire parsing, SPAKE2+ handshakes, CLI commands, and shell/systemd staging
  are verified offline in `pytest`; real ZERO 3E hardware mDNS multicast, FAT boot
  partition ingestion, live `rauc info`/`rauc install` streaming, and GPIO/physical
  presence triggers remain `⚠ bench-unverified`.
