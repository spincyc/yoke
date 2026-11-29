# Seamless installation, onboarding, and upgrades without a shared workstation PSK

Status: engineering research and architectural analysis (2026-11-29). Evaluates
why Yoke's current flashing, provisioning, and key-distribution flow does not
scale to other adopters or arbitrary hosts on a home LAN, audits every
concrete friction point in the current codebase, compares proven local-first
appliance patterns, and proposes a concrete decoupled architecture. No wire
protocol or authentication behavior is changed by this study; any adopted
design requires an ADR amending [ADR 0018](../decisions/0018-linux-operator-release-updates.md),
[ADR 0019](../decisions/0019-esp32-local-ethernet-firmware-updates.md), and
[ADR 0032](../decisions/0032-lan-http-admin-and-updates.md).

## 1. Executive diagnosis: why the current system cannot scale

[ADR 0032](../decisions/0032-lan-http-admin-and-updates.md) removed the need for
per-box SSH keys during routine ZERO 3E flashing and renaming by introducing
`yoke-admin` (TCP `9755`). However, it authenticated every mutating admin
request (`PUT /v1/firmware`, `PUT /v1/release`, `PUT /v1/config`,
`POST /v1/reboot`) with the **site pre-shared key** (`/etc/yoke/psk`).

That choice collapsed **three fundamentally different trust planes** into a
single static secret file that must be manually copied (with strict `0600`
permissions, non-symlink, regular file) onto every laptop, desktop, or phone
that touches a Yoke box:

| Trust plane | Security question | What actually needs to hold the secret | Current Yoke design (broken for scale) |
| --- | --- | --- | --- |
| **1. Firmware authenticity** | *Was this image built and approved by the trusted publisher?* | Offline signing key on CI/release machine; **public** CA cert baked into every box (`/etc/rauc/ca.cert.pem`) | Already verified asymmetrically by RAUC CMS + `dm-verity`, **yet `yoke-admin` still blocks the upload without the site PSK** |
| **2. Site mesh membership** | *May these two boxes pair and encrypt USB/IP traffic together?* | Only the Yoke boxes themselves (and optional headless automation) | Static 64-hex `/etc/yoke/psk` hand-generated and manually copied onto every box AND every operator workstation |
| **3. Local operator authority** | *Is this human on the home LAN allowed to trigger an update, rename a box, or pair devices?* | Ephemeral browser/CLI session established from **any box in the house** (PIN, passkey, local password, or physical presence) | Requires installing Python 3.12+, installing `yoke`, and placing `/etc/yoke/psk` (`0600`) on every machine in the house |

For a single developer with one build machine that already has `/etc/yoke/psk`,
`yoke flash` feels convenient. For **anyone else adopting Yoke** — or even the
same user sitting on a different laptop, tablet, or Windows/macOS desktop in
the house — requiring persistent shared-key distribution to flash or manage
appliances is a dead end.

## 2. Complete friction audit of Yoke today (codebase evidence)

A line-by-line audit of `firmware/zero3e/`, `firmware/esp32-usb/`,
`firmware/esp32/`, `packaging/zero3e/`, and `src/yoke/` identified twelve
concrete points where Yoke is still too fiddly for non-author users:

| # | Area | Concrete failure / friction in current tree | Evidence |
| --- | --- | --- | --- |
| 1 | **No official prebuilt releases** | New adopters must manually fetch Buildroot `2026.02.3`, install 10+ host packages, and compile Linux + U-Boot + rootfs locally for 30+ minutes before obtaining `sdcard.img`. | `firmware/zero3e/build.sh`, `firmware/zero3e/README.md` |
| 2 | **Disposable RAUC signing key footgun** | `build.sh` generates `ca.key.pem` inside `.scratch/zero3e-keys/` — a gitignored directory deleted by `make clean` and `wt tidy`. Losing that key permanently orphans every flashed box from LAN OTA upgrades until every microSD card is pulled and reflashed. | `firmware/zero3e/build.sh` (`KEY_DIR`), `post-build.sh` |
| 3 | **First-boot total network lockout** | Running `build.sh` without `--ssh-keys` leaves `/data/ssh/authorized_keys` absent while `sshd_config` disables password auth, and `yoke-admin` returns HTTP `503` without `/etc/yoke/psk`. A fresh card has zero network provisioning path. | `sshd_config`, `yoke-zero3e-init-data`, `src/yoke/admin.py` |
| 4 | **Broken Maskrom flasher for newcomers** | `flash-maskrom.sh` expects `rkdeveloptool` and `rk3566_loader.bin`, neither of which is built by `build.sh` or documented with acquisition steps. | `firmware/zero3e/flash-maskrom.sh` |
| 5 | **mDNS hostname collision + no service discovery** | `systemd-resolved` is built with mDNS enabled (`DEFAULT_MDNS_MODE=RESOLVE_SUPPORT_YES`) and `10-eth0.network` sets `MulticastDNS=yes`, so `.local` works for one box — **but** every fresh card boots as `yoke-zero3e` (instant collision with 2 boxes), `UseHostname=yes` allows DHCP option 12 to overwrite `/data/etc/hostname`, and zero `.dnssd` service records (`_yoke._tcp`) are published. | `yoke_zero3e_defconfig`, `10-eth0.network` |
| 6 | **PSK required on every workstation** | `yoke flash`, `yoke rename --http`, `yoke pair`, and writable `yoke top` (`[RW]`) all require `/etc/yoke/psk` (`0600`, non-symlink) on the operator machine. `yoke-zero3e-provision --psk` also exposes the secret in shell argv/history. | `src/yoke/config.py`, `src/yoke/admin.py`, `src/yoke/telemetry/cli.py`, `yoke-zero3e-provision` |
| 7 | **No HTTP/web first-boot provisioning** | `PUT /v1/config` only wraps `rename_local()`, which refuses an absent `agent.toml` and cannot set `role`, `busids`, `psk`, udev rules, or commission `state.json`. Initial setup still forces SSH or UART. | `src/yoke/admin.py`, `src/yoke/rename.py` |
| 8 | **DHCP fragility on `interface` and `driver.host`** | Device-side `usbip` with `admission = "nftables"` requires a literal IPv4 in `[driver] host`, and `yoke-zero3e-provision device` defaults `interface` to that same IP unless `--interface 0.0.0.0` is passed. Any DHCP lease change breaks both multicast and USB/IP until manually renamed. | `yoke-zero3e-provision`, `src/yoke/drivers/usbip.py` |
| 9 | **Manual USB `busid` hunting** | Adopters must SSH into the device box, plug in a peripheral, run `usbip list -l`, and pass `--busid` explicitly. Changing busids later is unsupported over HTTP `PUT /v1/config`. | `yoke-zero3e-provision`, `src/yoke/admin.py` |
| 10 | **Fragile `--commission` & RTC-less clocks** | `yoked` refuses to boot without `state.json`; `yoke-zero3e-provision` backgrounds `agent --commission` and polls for 15 s before sending `SIGTERM`. Commissioning with a skewed clock permanently locks a future sequence bound requiring manual `--rebase-sequence`. Forward clock skew `> 300 s` also breaks `yoke-admin` HMAC auth. | `yoke-zero3e-provision`, `src/yoke/net/runner.py`, `src/yoke/admin.py` |
| 11 | **Mutable Linux install drift** | `packaging/zero3e/install.sh` does not install `yoke-admin.service`, `yoke-usbip-tlsd.service`, `yoke-usbip-coldplug.service`, or `LoadCredential=psk`, leaving Debian installs without LAN flashing or TLS 1.3 data-plane encryption. | `packaging/zero3e/install.sh` |
| 12 | **ESP32 uses an incompatible fourth credential model** | ESP32 USB/IR boxes require pinned ESP-IDF `v5.5.6`, per-board OpenSSL EC P-256 mTLS certs compiled into `trust.bin` and flashed at `0x19000`, manual `curl --resolve` (no mDNS), separate JSON PSK upload, and manual `PUT /v1/usb/clock` on every cold boot on offline LANs. | `firmware/components/yoke_ota/`, `firmware/esp32-usb/` |

## 3. How best-in-class local-first appliances solve this

Research into modern local-first hardware appliances (JetKVM, PiKVM, Home
Assistant OS, OpenWrt, ESPHome / ESP Web Tools, Matter PASE/CASE, Ubiquiti
UniFi local adoption, and RAUC streaming OTA) converges on four proven patterns:

| Pattern | Real-world precedent | What it eliminates |
| --- | --- | --- |
| **Asymmetric release signatures + pull streaming (no shared secret)** | RAUC `format=verity` HTTP(S) streaming (`rauc install https://...`) + GitHub Releases + `min-bundle-version`; JetKVM GPG-verified OTA | Eliminates workstation PSK distribution and local Buildroot toolchains. Every box verifies the publisher's public key baked into `/etc/rauc/ca.cert.pem`. **Note:** Yoke's ZERO 3E Buildroot config *already* enables `BR2_PACKAGE_RAUC_NETWORK=y`, `BR2_PACKAGE_RAUC_STREAMING=y`, `BR2_PACKAGE_CA_CERTIFICATES=y`, and `format=verity`! |
| **Zero-touch media imaging + browser first-boot wizard** | Raspberry Pi Imager custom `os_list.json` (`init_format` preseed on FAT boot partition); ESP Web Tools (WebSerial + Improv in Chrome/Edge); JetKVM / Home Assistant `.local` Web UI | Eliminates SSH, UART, `dd` guesswork, manual `agent.toml` authoring, and `usbip list -l`. Any browser on the LAN opens `http://yoke-a1b2.local:9755/` and finishes setup in 30 seconds. |
| **Unique factory `.local` identity + DNS-SD discovery** | `systemd-resolved` `.dnssd` records (`_yoke._tcp`, `_http._tcp`), `hostname = yoke-<mac4>` on first boot | Eliminates `.local` collisions when unboxing two boxes at once and eliminates hunting DHCP leases in a router UI. |
| **Box-to-box mesh enrollment via PAKE (SPAKE2+ / 6-digit PIN) or physical presence** | Matter PASE (`SPAKE2+` over QR/PIN + physical button), Apple Home, Tailscale device approval | Eliminates copying `/etc/yoke/psk` to user laptops or typing 64-character hex strings. The 256-bit mesh secret is generated inside the first box and exchanged directly box-to-box over an authenticated PAKE channel. |

## 4. Recommended architecture for Yoke

### 4.1 Decouple the three trust planes cleanly

1. **Plane 1 — Firmware authenticity (asymmetric, zero workstation secret):**
   - Publish official CI-signed `sdcard.img.xz` and `yoke-zero3e.raucb`
     releases (plus a signed `release.json` manifest) on GitHub Releases using
     an offline/HSM-backed **Yoke Official Release CA** baked into
     `/etc/rauc/ca.cert.pem`.
   - For self-builders and developers, move local dev keys out of `.scratch/`
     to a durable user path (e.g. `~/.local/share/yoke/rauc-keys/` or explicit
     `--key-dir`) and allow opting into a second local CA cert in
     `/data/rauc/local-ca.cert.pem` via RAUC keyring bundling during local
     provisioning.
   - Enforce **anti-rollback protection**: store a monotonic minimum firmware
     version floor on `/data` (and/or RAUC `min-bundle-version`) so an older
     validly signed bundle with a known flaw cannot be replayed unless the
     operator explicitly authorizes a downgrade via local admin session.
   - **Result for upgrades:** Any box on the house LAN — laptop, phone, tablet,
     desktop, or another Yoke box — can trigger a pull of a signed release
     (`POST /v1/firmware/pull`) or drag-and-drop a signed `.raucb` file in the
     box's browser UI **without ever holding `/etc/yoke/psk`**.

   **Honest threat-model check (DoS & SSRF):** Removing the PSK requirement
   from signed firmware upgrades does **not** allow arbitrary code execution
   (RAUC's X.509 CMS signature + `dm-verity` Merkle tree prevent tampered code),
   *provided* three concrete defenses are enforced:
   - **No arbitrary pull URLs (prevents SSRF):** `POST /v1/firmware/pull` only
     pulls from the box's configured official release channel URL (HTTPS
     pinned/verified via `/etc/ssl/certs`) or an explicitly configured LAN
     mirror — never an arbitrary URL supplied by an unauthenticated caller.
   - **Anti-rollback + identical-version no-op:** Reject bundles with
     `version <= current_version` by default so an attacker cannot loop
     flashes or downgrade to vulnerable firmware.
   - **Browser CSRF/DNS-rebinding + reboot-flood protection:** Enforce `Host`
     header allowlist (`localhost`, `<hostname>.local`, own interface IP),
     require `X-Yoke-CSRF: 1` (blocked by browser cross-origin CORS preflight),
     enforce a rate limit/cooldown (e.g., 1 install attempt per 10 minutes),
     and require a lightweight **local operator session** (Section 4.2) for
     manual clicks when the appliance is locked.

2. **Plane 2 — Site mesh secret (lives inside boxes, never on user laptops):**
   - The first Yoke box set up in a house generates a fresh 256-bit site secret
     locally inside `/data/etc/yoke/psk` (`0600 yoke:yoke`). It continues to
     power YWP/1 HMAC-SHA256 (ADR 0023) and TLS 1.3 External PSK (ADR 0034)
     **unchanged** — zero wire break!
   - When the user plugs in a second box (or third, fourth, ESP32, etc.), they
     open either box's Web UI from **any browser in the house**, click
     **Add box to site**, and enter the **8-digit setup PIN** printed on the
     box (or displayed on its initial unprovisioned status page during a
     10-minute first-boot / physical-replug pairing window).
   - The existing box and new box run **SPAKE2+** (pure stdlib-implementable
     in ~150 lines of Python over P-256 / Ed25519, or `openssl` / native C for
     ESP32) to establish an encrypted, MITM-proof onboarding channel over the
     LAN and transfer the site mesh secret directly box-to-box.
   - Advanced headless automation (e.g., Thermite, CI, CLI scripts) can still
     export or provision a PSK explicitly, preserving 100% backwards
     compatibility.

3. **Plane 3 — Local operator Web UI & session (usable from any box in the house):**
   - Expand `yoke-admin` (`http://<box>.local:9755/`) from a read-only status
     page into a **zero-dependency, local-first Web UI** served straight from
     every Linux Yoke box (and mirrored by a lightweight CLI/TUI client):
     - **Fleet view (via passive YWP/1 observation + mDNS `_yoke._tcp`):**
       Opening *any* Yoke box in a browser shows **all** Yoke boxes on the
       house LAN, their versions, roles, health, and current pairings — and
       lets the user pair/unpair, rename, or click **"Update all boxes"** from
       that single page!
     - **Operator auth without PSK files:** On initial setup, the user sets a
       household admin passphrase (stored as salted `scrypt`/`PBKDF2` hash on
       `/data`, optionally synced across site boxes) and/or registers a
       **WebAuthn Passkey** (Touch ID / Windows Hello / YubiKey) or unlocks
       mutating operations via a **physical presence gesture** (e.g., brief
       power-cycle / USB port re-plug within 60 s, or an optional tactile
       button on custom enclosures). Any browser in the house signs in with a
       normal password manager or passkey — zero `chmod 0600` files!
     - **Offline-first preserved:** Internet is *never* required. If the house
       LAN is air-gapped, a user drops a downloaded `.raucb` file into the
       browser upload box (or runs `yoke flash --all --bundle ...` against
       mDNS-discovered targets) and the box flashes and distributes or verifies
       it offline.

### 4.2 Eliminating the remaining "fiddly" friction points

| Fiddly point today | Concrete fix |
| --- | --- |
| **Identical `yoke-zero3e` hostnames on fresh SD cards** | On first boot (when `/data/etc/hostname` does not exist), `yoke-zero3e-init-data` derives `yoke-<last4-eth0-mac>` (e.g. `yoke-4f2c`), writes `/data/etc/hostname`, and sets `UseHostname=no` in `10-eth0.network` so DHCP never clobbers it. |
| **No automatic discovery of boxes** | Ship `/etc/systemd/dnssd/yoke-admin.dnssd` advertising `_yoke._tcp` and `_http._tcp` on port `9755` with TXT records (`version=`, `firmware=`, `role=`, `node_id=`, `setup=0\|1`). `yoke discover` and `yoke flash --all` find every box automatically. |
| **Manual `usbip list -l` + rigid `--busid`** | On ZERO 3E device-role boxes, default to **auto-exporting the entire physical USB 3.0 host port** (`usb-port = "auto"` / root-hub port `1-1` + `3-1` with ADR 0035 hub-composite mux). Plug in any device or hub and it works with zero busid lookup; advanced per-busid pinning remains optional. |
| **Stale DHCP IP in `interface` and `[driver] host`** | Always set `interface = "0.0.0.0"` on single-NIC ZERO 3E appliances, and allow `[driver] host = "auto"` so the producer dynamically advertises the primary non-loopback IPv4 of `eth0` in its YWP/1 `ann` frame (updating automatically if DHCP renews a different address!). |
| **Fragile `--commission` + RTC-less clock traps** | Replace the 15-second background-kill hack in `yoke-zero3e-provision` with an explicit one-shot `yoke agent --commission-only` exit-0 subcommand; persist a monotonic clock floor on `/data` hourly + on clean shutdown (mirroring ESP32's `otatrust` floor) so cold boots on offline LANs never jump backwards to 1970 or fail admin timestamp checks. |
| **ESP32 setup friction** | Host an **ESP Web Tools** page on the Yoke site (zero ESP-IDF install for end users — click "Flash" in Chrome/Edge over USB!), enable mDNS (`_yoke._tcp`) in ESP32 firmware, and allow ESP32 boxes to join a site via the same SPAKE2+ PIN flow instead of manual per-board OpenSSL + `nvs_partition_gen.py` + `esptool 0x19000`. |
| **First-time microSD flashing** | Publish a Raspberry Pi Imager-compatible `os_list.json` feed for ZERO 3E `sdcard.img.xz`, plus support an optional `yoke-setup.toml` on the FAT `yoke-boot` partition so power users can pre-seed role, hostname, and SSH keys on Windows/macOS/Linux before first boot. |

## 5. Recommended phased implementation roadmap

| Phase | Scope | Impact on "fiddly" UX | ADR needed? |
| --- | --- | --- | --- |
| **Phase 1 (Quick wins — days)** | Unique `yoke-<mac4>` first-boot hostname; `UseHostname=no`; `.dnssd` `_yoke._tcp` advertisement; move `build.sh` dev RAUC keys out of `.scratch/`; `yoke discover` CLI; `interface = "0.0.0.0"` & dynamic `[driver] host = "auto"`; `auto` physical USB port export; `yoke agent --commission-only`. | Eliminates ~60% of setup/DHCP/busid/key-loss traps with zero security-model change. | Minor (config defaults) |
| **Phase 2 (No-PSK signed upgrades & browser UI — 1–2 weeks)** | GitHub Actions official signed release pipeline (official CA cert in `/etc/rauc/ca.cert.pem` + `release.json`); monotonic anti-rollback floor; `POST /v1/firmware/pull` via RAUC HTTP streaming + browser drag-and-drop `.raucb`; local household passphrase / session auth on `yoke-admin` Web UI + fleet pairing view; "Update all boxes" button. | **Directly solves the scalable upgrade & "any box in the house" problem** — no workstation ever needs `/etc/yoke/psk` or SSH or Python to flash or pair. | Yes (amends ADR 0032) |
| **Phase 3 (Zero-PSK onboarding & ESP32 parity — 2–4 weeks)** | First-boot browser setup wizard (`setup=1` mode on unprovisioned boxes); SPAKE2+ 8-digit PIN box-to-box mesh enrollment; ESP Web Tools web flasher + ESP32 mDNS & unified enrollment; optional WebAuthn passkeys. | Full consumer-grade unboxing: flash card (or plug in pre-flashed box), open browser on phone/laptop, enter PIN, done. | Yes (new onboarding ADR; amends ADR 0019) |
