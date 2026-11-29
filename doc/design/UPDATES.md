# Linux endpoint updates

Status: normative application update contract, version 1 (ADR 0018, amended by
[ADR 0032](../decisions/0032-lan-http-admin-and-updates.md) for LAN HTTP
administration and RAUC firmware flashing and
[ADR 0036](../decisions/0036-decoupled-admin-auth-signed-ota-and-onboarding.md)
for decoupled authentication, zero-PSK signed firmware upgrades, and SPAKE2+
onboarding).
Applies to an onboard Linux Yoke agent, including the Radxa ZERO 3E endpoint.
For ESP32 application firmware see [ESP32-UPDATES.md](ESP32-UPDATES.md).

## Authority and transport

Provision OpenSSH independently, disable unused authentication methods, and
authorize the operator's own SSH key through normal host administration.
Verify the device SSH host key on first connection. Yoke creates no account,
password, remote listener, update key, or hidden access mechanism. Transfer
the artifact using SFTP/SCP over Ethernet, then explicitly run the local
updater through SSH with administrative permission. Neither Thermite nor a
central server needs to exist. A third-party SFTP/SSH client has the same
access and artifact format as the supplied command-line examples.

The whole-artifact SHA-256 argument is mandatory. Obtain it through the
operator's trusted release approval path, independently of an untrusted
download location. A hash establishes integrity against that approved
digest; it is not a publisher signature or an automatic trust decision.
The SSH operator and host administrator can already replace software and
are trusted. A holder of the YWP site PSK alone cannot install an update.
No update payload or command is sent through multicast or `yoke.core`.

## Persistent layout

| Path | Owner and purpose |
|---|---|
| `/opt/yoke/updater.py` | root-owned, fixed maintenance tool, stdlib only |
| `/opt/yoke/releases/<release>/venv` | root-owned installed release; never replaced in place |
| `/opt/yoke/releases/<release>/release.json` | verified artifact identity and manifest |
| `/opt/yoke/current` | atomic relative symlink to `releases/<release>` |
| `/opt/yoke/update-state.json` | durable transaction journal and last outcome |
| `/opt/yoke/.update.lock` | exclusive local update lock, never unlinked |
| `/etc/yoke/` | existing config, identity, and site key; updater never writes here |
| `/var/lib/yoke/` | existing pairing, sequence, and driver state; updater never writes here |

The agent account must not be able to modify `/opt/yoke`. Update commands
must use the fixed maintenance script, not the candidate virtual environment.
The script also works as `python -m yoke.update` for local build and test
use. A host Python 3.12+ with `venv` and bundled `ensurepip` is required.
The host OS, external drivers, and Python ABI are separate maintenance
responsibilities. No package manager contacts the network during staging.

Install the fixed tool and recovery unit from the same reviewed checkout
when provisioning the service (see [DEPLOYMENT.md](DEPLOYMENT.md)):

```sh
sudo install -m 0644 src/yoke/update.py /opt/yoke/updater.py
sudo install -m 0644 examples/yoke-update-recover.service /etc/systemd/system/
sudo install -m 0644 examples/yoked.service /etc/systemd/system/
sudo systemctl daemon-reload
```

The endpoint unit MUST use `Type=notify`, `NotifyAccess=main`, and
`ExecStart=/opt/yoke/current/venv/bin/python -m yoke.cli agent ...`.
It MUST require the recovery unit and start after it. Recovery must run
before any candidate service can start. The baseline installation must
already have a commissioned state and working `current` release. The
fresh-install `initial` release may predate `release.json`; it is a valid
rollback baseline but cannot be selected as a new staged update.

## Build and transfer

Build a dependency-free `yoke-<version>-py3-none-any.whl` from the reviewed
checkout on a build machine with Python 3.12+. Build tooling may download
dependencies there; the endpoint does not. The bundle command accepts only
the Yoke pure Python wheel, refuses runtime dependency declarations and unsafe ZIP
paths, and writes a
new artifact without overwriting an existing file:

```sh
python -m pip wheel --no-deps --wheel-dir .scratch/update-build .
PYTHONPATH=src python -m yoke.update bundle \
  --wheel .scratch/update-build/yoke-0.1.0-py3-none-any.whl \
  --release 2026.11.02-r1 --output .scratch/update-build/yoke-2026.11.02-r1.tar
```

Record the printed `sha256` in the approved release record. The command
emits sorted JSON. Transfer to an operator-controlled incoming directory
on the device; the incoming location is not executable release storage:

```sh
scp .scratch/update-build/yoke-2026.11.02-r1.tar operator@device:/var/tmp/
ssh -t operator@device
```

On the device, substitute the independently approved 64-character digest:

```sh
sudo /usr/bin/python3 /opt/yoke/updater.py stage /var/tmp/yoke-2026.11.02-r1.tar \
  --sha256 APPROVED_SHA256 --dry-run
sudo /usr/bin/python3 /opt/yoke/updater.py stage /var/tmp/yoke-2026.11.02-r1.tar \
  --sha256 APPROVED_SHA256
sudo /usr/bin/python3 /opt/yoke/updater.py status
sudo /usr/bin/python3 /opt/yoke/updater.py activate 2026.11.02-r1 --dry-run
sudo /usr/bin/python3 /opt/yoke/updater.py activate 2026.11.02-r1
```

Or run the same OpenSSH/SFTP verification, upload, stage, activation, and
cleanup sequence from an operator machine with `yoke upgrade`:

```sh
yoke upgrade operator@device \
  --artifact .scratch/update-build/yoke-2026.11.02-r1.tar \
  --sha256 APPROVED_SHA256 --dry-run
yoke upgrade operator@device \
  --artifact .scratch/update-build/yoke-2026.11.02-r1.tar \
  --sha256 APPROVED_SHA256
```

## Renaming an endpoint

To change a Linux endpoint's `node_id`, display `name`, `interface`, or
producer `[driver] host` without editing `/etc/yoke/agent.toml` by hand, run
`yoke rename` locally (as root) or over OpenSSH (`--ssh`). It validates the
rewritten configuration and driver contract before writing, preserves file
ownership and permissions on `/etc/yoke/agent.toml` and
`/var/lib/yoke/state.json`, keeps sequence reservations monotonic, restarts
`yoked.service`, and rolls back automatically if the restarted service fails
health checks. Like updates, renames use host OpenSSH administration, never
YWP/1 multicast, and `/opt/yoke/updater.py` still never writes to `/etc/yoke`
or `/var/lib/yoke`.

```sh
yoke rename --ssh operator@device \
  --node-id usb-desk --name "Desk USB" \
  --interface 10.20.30.2 --host 10.20.30.2 --dry-run
yoke rename --ssh operator@device \
  --node-id usb-desk --name "Desk USB" \
  --interface 10.20.30.2 --host 10.20.30.2
```

## LAN HTTP administration, decoupled auth, and signed flashing (ADRs 0032, 0036)

Linux endpoints running `yoke-admin.service` (baked into the Buildroot Radxa
ZERO 3E A/B appliance image on TCP port `9755`, and installable on mutable Linux
hosts via `packaging/zero3e/install.sh ... --with-admin`) expose a stdlib-only
HTTP admin API and interactive Web UI so any device on the household LAN can
inspect status, flash signed `.raucb` bundles **without needing `/etc/yoke/psk`**,
onboard new boxes over RFC 9383 SPAKE2+, and manage configuration with a
household passphrase (or site PSK):

| Endpoint | Auth | Behavior |
|---|---|---|
| `GET /`, `GET /assets/admin.js` | None (CSP-locked) | Interactive household dashboard showing Yoke version, firmware version, role, A/B slot state, setup wizard, signed `.raucb` upload/pull, rename, box-to-box enrollment, and fleet scan (zero inline JS, zero external origins, zero secrets) |
| `GET /v1/status` | None (read-only) | Returns `yoke_version`, `firmware_version`, `mode`, `setup_mode`, `signed_firmware_open`, `password_configured`, `presence_active`, `hostname`, `role`, `boot_id`, `health_confirmed`, endpoint summary (never secrets), RAUC/updater status, and `server_time` |
| `GET /v1/usb/devices`, `GET /v1/fleet` | None (read-only) | Enumerates local non-hub USB devices (for setup) and LAN appliances discovered via `_yoke._tcp.local` mDNS |
| `PUT /v1/firmware[?reboot=0\|1&allow_downgrade=0\|1]` | Signed RAUC keyring (`X-Yoke-CSRF: 1`), or operator session / PSK / presence | Streams a signed `.raucb` bundle, verifies its CMS/X.509 signature (`rauc info --keyring=...`) and monotonic anti-rollback floor (`/data/rauc/min-version`), installs into the inactive A/B slot, and schedules reboot (HTTP `202`) |
| `POST /v1/firmware/pull[?reboot=0\|1&dry_run=0\|1]` | Signed RAUC keyring (`X-Yoke-CSRF: 1`), or operator session / PSK / presence | SSRF-safe signed channel pull from the configured `--release-url` only; streams via `rauc install <bundle_url>` |
| `POST /v1/auth/login`, `POST /v1/auth/logout`, `POST /v1/auth/password` | Passphrase (`scrypt`) / Operator | Issues and revokes `HttpOnly; SameSite=Strict` session cookies and Bearer tokens; rate-limited against brute force |
| `GET /v1/pake/params`, `POST /v1/pake/start`, `POST /v1/pake/finish` | 8-digit setup PIN (`setup_mode` only) | RFC 9383 SPAKE2+ (P-256) handshake; rotates PIN automatically after 5 failed attempts |
| `POST /v1/setup/init`, `POST /v1/setup/join`, `POST /v1/enroll` | SPAKE2+ session / Presence / Operator | Generates a fresh PSK on-device (`init`) or transfers the site PSK and household auth hash directly box-to-box (`enroll` → `join`) without exposing `/etc/yoke/psk` to any workstation |
| `PUT /v1/release[?dry_run=0\|1]` | Operator (Passphrase session, PSK HMAC, presence, or `--open`) | On mutable Linux hosts: verifies `X-Yoke-SHA256` and ADR 0018 bundle structure, then runs `/opt/yoke/updater.py stage` and `activate` |
| `PUT /v1/config` | Operator (Passphrase session, PSK HMAC, presence, or `--open`) | Validates and applies `yoke.rename.RenameSpec` via `rename_local` (with automatic service rollback) and optional persistent `hostname` updates |
| `POST /v1/reboot` | Operator (Passphrase session, PSK HMAC, presence, or `--open`) | Schedules an orderly host reboot (HTTP `202`) |

All mutating requests enforce strict `Host` header validation (anti-DNS-rebinding)
and `X-Yoke-CSRF: 1` for cookie, presence, and keyless signed-firmware calls.
ADR 0032 site-PSK HMAC headers remain fully supported for automated scripts.

```sh
# Discover all Yoke appliances on the LAN via mDNS (_yoke._tcp)
yoke discover

# Flash one or ALL discovered ZERO 3E boxes from any laptop (NO /etc/yoke/psk needed!)
yoke flash yoke-a3f1.local --bundle yoke-zero3e.raucb
yoke flash --all --bundle yoke-zero3e.raucb

# Trigger SSRF-safe signed release-channel pull
yoke flash --all --pull

# Initialize the first box (generates /etc/yoke/psk on-device) and enroll a second box box-to-box
yoke enroll yoke-a3f1.local --pin 1234-5678 --role computer --node-id desk-usb --passphrase "household-secret"
yoke enroll yoke-b904.local --from yoke-a3f1.local --pin 8765-4321 --role device --node-id lounge-usb --passphrase "household-secret"

# Rename or reboot with household passphrase (no workstation PSK needed)
yoke rename --http yoke-b904.local --passphrase "household-secret" --name "Lounge USB" --host auto
```

Staging verifies first, reserves a fresh release directory, checks the
installed CLI with `--help`, and publishes a completion marker atomically.
The virtual environment is created at its permanent path so its absolute
console-script paths remain valid. An incomplete release cannot be activated.
The currently running service is untouched. No source build, dependency
resolution, arbitrary manifest command, configuration copy, or migration
runs. Dry runs validate and report their intended action without creating
directories, taking a persistent lock, stopping a service, or installing.
Keep the approved artifact and digest off-device for disaster recovery.

## Activation, rollback, and recovery

Activation verifies the unit's notify contract, executable path, required
boot recovery ordering, and fixed maintenance script. The recovery oneshot
must already be active, so starting a candidate cannot run offline recovery
in the middle of the transaction. A normal service start establishes that
condition. When first adding update support to an existing installation,
stop `yoked`, start `yoke-update-recover.service`, then start `yoked` before
activating a release.

Activation takes the exclusive lock, durably records the previous release,
stops the old service, replaces `current` atomically, and starts the new service. Start
waits for READY, then repeated active checks establish a short local
readiness window. All external commands have finite deadlines and argv
vectors; there is no shell interpolation. SSH loss does not expire a
pairing or commission a new identity.

On failed start or health, the updater stops the candidate, restores the
previous link, and starts and checks the previous release. An automatic
rollback is a nonzero update result even when recovery succeeds. It retains
the failed candidate for inspection but does not make it a manual rollback
target. No state backup is restored automatically: replacing a sequence
history with an older copy would be unsafe. A package declaring a state
format other than 1 is refused before installation.

For an intentional rollback after a healthy activation:

```sh
sudo /usr/bin/python3 /opt/yoke/updater.py rollback --dry-run
sudo /usr/bin/python3 /opt/yoke/updater.py rollback
```

If activation was interrupted, the boot recovery unit restores the previous
link before the agent starts. To recover immediately on a running host:

```sh
sudo /usr/bin/python3 /opt/yoke/updater.py recover
```

`recover --offline` only restores the link and journal; it never starts or
stops services. It is for the ordered boot unit or an already stopped
endpoint. If stopping, restoring, restarting, or checking the previous
release fails, the journal reports `recovery-required`; investigate with
`status` and `journalctl -u yoked`. No successful outcome is inferred.
An interrupted staging directory can remain under `releases/<release>`
without `release.json`; it is never a published release or boot target.
Remove it only when no updater holds the lock, or choose a new release id.
The tool does not garbage-collect old releases.

## Artifact and outcome schemas

An artifact is an uncompressed USTAR archive, at most 96 MiB, containing
exactly two regular files at its root: `manifest.json` and the wheel.
No links, devices, sparse members, duplicate paths, or extension headers
are accepted. `manifest.json` is finite unique-key UTF-8 JSON, at most
16 KiB, with exactly this schema (field order is immaterial):

```json
{
  "format": "yoke-linux-release-v1",
  "release": "2026.11.02-r1",
  "state_format": 1,
  "wheel": {
    "filename": "yoke-0.1.0-py3-none-any.whl",
    "sha256": "64 lowercase hex characters",
    "size": 12345
  }
}
```

Release identifiers match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` and may not
be `.` or `..`. The wheel is at most 64 MiB compressed and expanded, uses
stored or deflate ZIP compression, contains at most 4096 entries, and is
restricted to `yoke/` and its one `yoke-*.dist-info/` directory. It must declare `Name: yoke`, no
runtime `Requires-Dist`, `Root-Is-Purelib: true`, and only `Tag: py3-none-any`.
The checkout's optional development tools may appear in `Requires-Dist`
only with the exact marker `extra == 'dev'` (double quotes are also accepted)
and a declared `Provides-Extra: dev`. Other marker expressions and
unconditional dependencies are refused. Installation never selects an extra.
The approved digest binds every archive byte; the manifest also binds the
wheel's exact size and SHA-256. There is no executable hook field.

All commands emit one sorted JSON object with `schema_version: 1`.
`status` includes `current`, published `releases`, and the last transaction
`state` with `phase`, `active`, `previous`, `candidate`, and `detail`.
Phases are `idle`, `staging`, `staged`, `stage-failed`, `activating`,
`healthy`, `rolling-back`, `rolled-back`, and `recovery-required`.
Exit 0 means the requested operation succeeded; 2 means validation or an
operation error; 3 means activation failed but rollback succeeded; 4 means
recovery is required. Status is local update metadata, available through
SSH even when YWP is unavailable. It is not a claim about media or the
physical target. Service logs remain in the normal systemd journal.

The updater's offline tests cover verified installation, bad archives and
digests, serialized updates, failure before/after link replacement,
readiness failure, rollback failure, interrupted transaction recovery,
explicit rollback, and persistent-state preservation. Board provisioning,
real SSH authorization, systemd notification timing, filesystem power-loss
behavior, and physical devices still require a hardware acceptance run.
