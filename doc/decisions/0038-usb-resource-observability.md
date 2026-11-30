# ADR 0038: USB Resource Observability, Saturation Diagnostics, and Fleet Web Parity

- **Status:** Accepted
- **Date:** 2026-11-30
- **Amends:** [ADR 0020](0020-optional-read-only-telemetry.md), [ADR 0031](0031-interactive-tui-control-and-cli-parity.md), [ADR 0032](0032-lan-http-admin-and-updates.md), [ADR 0035](0035-device-side-usb-hub-composite.md)

## Context

Under ADR 0035, a device-side hub multiplexer (`yoke-usbip-tlsd`) flattens 2–8 USB 2.0 leaf devices behind a hub into one virtual USB 2.0 IAD Composite Device so a single computer-side UDC (RK3566 DWC3, default budget `7 IN` / `7 OUT` non-control endpoints ⚠) can present them over one USB device address.

In practice, modern USB 2.0 peripherals are themselves composite devices whose interfaces consume multiple directional endpoints (e.g., gaming keyboards, wireless receivers, UAC1 audio headsets). Three physical peripherals routinely saturate the `7 IN` endpoint budget while child count is `3/8`, and several silent failure paths made saturation invisible to operators and monitoring:

1. `hmux_scan_hub()` stopped `readdir()` at `HMUX_MAX_CHILDREN` (8) before sorting, silently dropping 9th+ leaves with zero log.
2. `yoke-usbip-tlsd` logged omitted children only to local `stderr`/journald while both endpoints continued announcing `ACTIVE`.
3. `HMUX_MAX_CONFIG_RAW` (8,192 B) exceeded Linux `raw_gadget` EP0 `PAGE_SIZE` (4,096 B), allowing oversized composite descriptors to fail silently at enumeration.
4. On the computer box, `UsbGadgetDriver.poll()` discarded `WorkerStatus.detail` on UDC `EP_ENABLE`/`SET_INTERFACE` faults (`px_fault`), `YUSB_ERR_NOMEM` descriptor overflows looped in `PENDING` instead of `ERROR`, and `yusb_check_supported()` counted zero-bandwidth ISO endpoints (`wMaxPacketSize == 0`) that `enable_interface()` skips.
5. `yoke-admin` `GET /v1/usb/devices` filtered out USB hubs (`bDeviceClass == "09"`), `--busid auto` skipped hubs and pinned a single leaf, and neither `yoke top`, `yoke metrics`, nor `yoke-admin` displayed USB capacity, omission counts, saturation errors, or the hierarchical USB device chain.

## Decision

Split USB resource observability cleanly across YWP/1 (tiny bounded summary), Prometheus (bounded-cardinality gauges/counters), and LAN HTTP (rich hierarchical chain on demand), without violating the 1,200-byte YWP/1 frame cap or adding unbounded Prometheus labels:

### 1. Compact `driver_status.usb` summary on YWP/1 `ann`
Extend the existing optional `driver_status` object in `ann` frames (whose unknown members receivers already ignore per `PROTOCOL.md`) with an optional `usb` object emitted by USB drivers when resource data is known:

```json
"driver_status": {
  "detail": "<up to 128 UTF-8 bytes>",
  "usb": {
    "devices": 3,
    "devices_max": 8,
    "omitted": 1,
    "ep_in": 7,
    "ep_in_max": 7,
    "ep_out": 2,
    "ep_out_max": 7,
    "ifaces": 9,
    "ifaces_max": 32,
    "err_code": "ep_in_full"
  }
}
```

- All counts are non-negative integers (`0..1024`). `err_code` is omitted when clear and otherwise restricted to a fixed bounded vocabulary: `ep_in_full`, `ep_out_full`, `max_devices`, `max_ifaces`, `config_too_large`, `speed_mismatch`, `udc_fault`, `descriptor_limit`, `import_failed`, `unbound`, `other`.
- Non-USB drivers and drivers without USB summary omit `usb`, keeping wire frames byte-identical to prior releases and native YWP/1 lockstep tests.
- When `ann` approaches `MAX_FRAME_BYTES` (1,200 B), `driver_status` continues to be dropped first so `media` is never displaced.
- Full USB device chains (hub hierarchy, VID/PID, strings, per-child endpoints) MUST NOT be placed on YWP/1.

### 2. Device-side `yoke-usbip-tlsd` atomic status file & saturation fixes
- `yoke-usbip-tlsd` accepts `--status-file <path>` (configured to `/run/yoke-usbip-tlsd/status.json` with `RuntimeDirectory=yoke-usbip-tlsd` on ZERO 3E) and writes an atomic JSON snapshot (`schema_version: 1`) recording per-root mode, composite counts/caps, active error code/message, and every discovered child's inclusion/omission status and reason.
- Fix `hmux_scan_hub()` to scan and lexically sort all bound leaves before slicing to `HMUX_MAX_CHILDREN` (8), recording overflow leaves as `omitted` (`max_devices`).
- Cap `HMUX_MAX_CONFIG_RAW` at `4096` B to match Linux `raw_gadget` EP0 `PAGE_SIZE` (`config_too_large`).
- Log `MUX_MAX_PENDING`/`MUX_MAX_TOMBS` exhaustion explicitly before session reset.
- Fix computer-side `yusb_check_supported()` / `check_supported()` to ignore zero-bandwidth ISO endpoints (`max_packet == 0`), classify `YUSB_ERR_NOMEM` descriptor overflows as `rejected`/`ERROR` (`descriptor_limit`), expose actual UDC `EPS_INFO` capacity and active endpoint/interface counts in `WorkerStatus.usb`, and stop `UsbGadgetDriver.poll()` from masking `px_fault` errors.
- Fix `--busid auto` detection to select a hub's root port (`1-1`) rather than pinning one leaf (`1-1.1`).

### 3. Bounded Prometheus USB metrics & Thermite integration
`yoke metrics` exports bounded-cardinality USB series derived passively from `driver_status.usb` (never putting device names, VID/PIDs, or free-text errors in labels):

- `yoke_usb_devices{node_id}` and `yoke_usb_devices_max{node_id}`
- `yoke_usb_devices_omitted{node_id}`
- `yoke_usb_endpoints_used{node_id,direction}` and `yoke_usb_endpoints_max{node_id,direction}` (`direction` ∈ `{in, out}`)
- `yoke_usb_interfaces_used{node_id}` and `yoke_usb_interfaces_max{node_id}`
- `yoke_usb_error_active{node_id,reason}` (gauge `1` only while active, `reason` ∈ fixed `USB_ERROR_CODES`)
- `yoke_usb_errors_total{node_id,reason}` (counter incremented on observed error transitions)

Thermite's optional `yoke` Grafana dashboard displays USB device/endpoint saturation, omitted counts, and active/rate USB errors. When `metrics.yoke_targets` is configured, Thermite emits a separate non-blocking `warning`-severity `"yoke"` Prometheus rule group (`YokeUsbDevicesOmitted`, `YokeUsbResourcesSaturated`, `YokeUsbErrors`) that never participates in `thermite:control_health`. Houses without `yoke_targets` emit no Yoke rules.

### 4. LAN HTTP `GET /v1/usb/topology`, `yoke top` dropdown, and Web UI parity
- `yoke-admin` (`:9755`) adds unauthenticated read-only `GET /v1/usb/topology` (`schema_version: 1`) merging `/sys/bus/usb/devices` (including hub hierarchy), `/run/yoke-usbip-tlsd/status.json` on device boxes, or `/run/yoke-gadget/control.sock` + UDC state on computer boxes, without exposing secrets.
- `yoke-admin` Web UI (`:9755`) renders the appliance's live USB resource usage, active saturation errors, and collapsible USB hub/device chain tree.
- `yoke top` adds a `USB` column (`devices/max` + binding directional EP usage + `!omitted` badge, sortable via `s`) and an inline expandable USB chain dropdown (`c`/`Tab`/`Right`) that fetches `/v1/usb/topology` asynchronously on demand (or uses demo fixtures in `--demo` mode) and falls back cleanly to the YWP/1 summary if HTTP is unreachable.
- `yoke metrics` (`:9754`) adds a strictly read-only, zero-inline-JS Fleet Web UI (`GET /`, `GET /assets/fleet.js`) with 1:1 read parity with `yoke top` (host summary, endpoint table with `USB` column, error badges, and expandable USB chain dropdowns via SSRF-bounded `GET /v1/usb/topology?node_id=<id>` restricted strictly to observed nodes).

## Consequences

- Operators immediately see both device count (`3/8`) and directional endpoint saturation (`7/7 IN`, `2/7 OUT`), omitted leaf count, exact omission reason, and full hub-to-leaf chain in `yoke top`, `yoke metrics` Fleet Web UI, `yoke-admin` Web UI, and Thermite Grafana/Prometheus.
- YWP/1 remains backwards-compatible with existing peers and C `native/ywp` implementations; `yoke.core` remains sans-I/O and stdlib-only.
- Actual RK3566 DWC3 hardware endpoint and TX FIFO counts remain ⚠ bench-unverified until measured via `EPS_INFO` / debugfs on hardware.
