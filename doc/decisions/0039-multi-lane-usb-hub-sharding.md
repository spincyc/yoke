# ADR 0039: Multi-Lane USB Hub Sharding Across Parallel UDCs

- **Status:** Accepted
- **Date:** 2026-12-03
- **Amends:** [ADR 0021](0021-userspace-usbip-client-and-raw-gadget-presentation.md), [ADR 0022](0022-gadget-worker-process-and-metadata-driver.md), [ADR 0035](0035-device-side-usb-hub-composite.md), [ADR 0038](0038-usb-resource-observability.md)

## Context

Under ADR 0035, a room's device box (`yoke-usbip-tlsd`) flattens 2–8 peripherals behind a USB hub into one virtual USB 2.0 IAD Composite Device so one computer-side UDC (RK3566 DWC3, default `7 IN` / `7 OUT` non-control endpoints ⚠) can present them over one USB device address.

As documented in ADR 0038, modern composite peripherals (gaming keyboards, wireless dongles, UAC1 audio headsets) routinely consume 2–4 IN endpoints each, saturating a single UDC at ~3 physical devices, and Full-Speed Bulk peripherals cannot mix into a High-Speed composite gadget. Reaching 2+ parallel USB 2.0 lanes previously required buying and cabling **two** complete device boxes, two PoE HATs, two Ethernet drops, and two hubs per room — even though the room-side Linux host port (`usbip-host` behind a powered Multi-TT hub) has no 7-endpoint bottleneck.

Meanwhile, Yoke's YWP/1 producer admission (`NftablesAdmission`, ADR 0024) already admits multiple consumers (`MAX_ADMITTED = 16`) paired to the same producer, and `yoke-usbip-tlsd` already handles concurrent TLS 1.3 PSK client sessions.

## Decision

Enable a single room device box (1× Radxa ZERO 3E + 1× PoE HAT + 1× powered USB hub) to shard its attached hub peripherals across 2–8 parallel virtual lanes feeding separate computer-side UDCs, without changing the YWP/1 envelope or adding a second agent process on the room box:

### 1. Backwards-compatible sharded busid syntax (`<busid>#<lane>`)
- Extend the USB/IP `media.busids` and ADR 0022 control-socket `busid` grammar from `<bus>-<port>[.<port>…]` to `<bus>-<port>[.<port>…][#<lane>]` (total length `≤ 31` bytes, where `<lane>` is a single digit `0..7`, `HMUX_MAX_SHARDS = 8`).
- Bare busids (`"1-1"`) preserve exact ADR 0035 single-lane behavior. Mixing bare `"1-1"` and sharded `"1-1#0"` for the same physical root in one producer is rejected at config validation.
- Producer `usbip` config accepts either explicit `busids = ["1-1#0", "1-1#1"]` or shorthand `busids = ["1-1"]` with `lanes = 2` (`1..8`), which expands to `["1-1#0", "1-1#1"]` in `media.busids`. Udev rules and `UsbipBindDriver` strip `#<lane>` and deduplicate physical roots when binding/checking sysfs and `usbipd`.
- Consumer `usb-gadget` config adds optional `driver.lane = <int>` (`0..63`, mutually exclusive with `driver.busid`) selecting `media.busids[lane]` independently of the room's physical USB bus number (`1-1#0`, `3-1#0`, or unsharded `1-1` for `lane = 0`).

### 2. Deterministic shard planning & active-owner affinity in `yoke-usbip-tlsd`
- `hmux_plan_shards()` deterministically partitions all lexically sorted bound leaves under a physical hub (up to `HMUX_MAX_DISCOVERED = 64`) across virtual lanes `0..7` using First-Fit bin-packing validated against exact `hmux_build()` constraints (`≤ 8` devices, `≤ 7 IN`, `≤ 7 OUT`, `≤ 32` interfaces, `≤ 4096 B` composite config descriptor, and speed compatibility).
- Non-FS-bulk children are probed before FS-bulk children when High-Speed children are present, so High-Speed devices pack into Lane 0 while Full-Speed Bulk devices spill cleanly onto a Full-Speed lane rather than being omitted.
- A mutex-protected per-hub coordinator inside `yoke-usbip-tlsd` caches parsed leaf descriptor profiles — reading Linux `/sys/bus/usb/devices/<leaf>/descriptors` directly when available (zero `usbipd` import contention) and falling back to one-shot `usbipd` probing only for unowned leaves — and pins leaves currently owned by another active lane session (**active-owner affinity**).
  - Unplugging a device on Lane 0 never disrupts an active device on Lane 1 and never races `usbipd` ownership.
  - Hot-adding a device that overflows into Lane 1 does not disconnect or re-enumerate Lane 0.
- Each lane serves its disjoint child subset via direct passthrough (if the physical root is not a hub: Lane 0 serves it, Lanes `1..7` report empty), single-child passthrough (1 assigned child), or composite multiplexing (2–8 assigned children).
- Duplicate simultaneous imports of the same `<root>#<lane>` are refused (`status = 1`).

### 3. Standby empty-lane `OP_REP_IMPORT` status (`2`)
- When a hub or shard lane is valid but currently has `0` assigned devices (e.g., Lane 1 while all current room devices fit on Lane 0), `yoke-usbip-tlsd` responds to `OP_REQ_IMPORT` with status `2` (`YUSB_IMPORT_EMPTY` / `IMPORT_STATUS_EMPTY`).
- Legacy USB/IP clients treat any non-zero status as a retryable refusal. ADR 0039 clients (`native/yusb/src/client.c` and `src/yoke/usb/client.py`) format status `2` as `"lane '<busid>' is empty (awaiting devices)"`, which `UsbGadgetDriver` and `yoke-gadget-worker` report as healthy `PENDING` with `err_code = None` rather than `import_failed` (preventing false-positive alerts on healthy standby lanes).

### 4. Multi-lane observability, provisioning, and routing parity
- `yoke-usbip-tlsd` extends `/run/yoke-usbip-tlsd/status.json` (`schema_version: 1`, backwards-compatible) with an optional top-level `"hubs"` map recording hub-wide lane assignments (`lane`, `lanes_needed`, and `spill_err_code`/`spill_reason` for leaves that overflowed earlier lanes) alongside per-shard `"roots"` entries (`"1-1#0"`, `"1-1#1"`).
- `usb_topology.py` aggregates all configured lanes of a physical hub so `summary` reflects total multi-lane capacity (e.g. `devices_max = 16`, `ep_in_max = 14`, `ep_out_max = 14` for 2 lanes), reports leaves spilling past the configured lane count as `omitted` with exact root-cause `err_code`/`reason`, and annotates leaves with their assigned lane (`L0`, `L1`, …) across `yoke top`, `yoke metrics` Fleet Web UI, and `yoke-admin`.
- `yoke-zero3e-provision`, `yoke-zero3e-usbip-coldplug`, `packaging/zero3e/install.sh`, and `yoke-admin` support `--lanes N` / `lanes` on device boxes and `--lane N` / `lane` on computer boxes.

## Consequences

- A 2-lane room requires only **1× ZERO 3E + 1× PoE HAT + 1× powered hub** over one Ethernet drop feeding **2× computer-side ZERO 3Es**, doubling effective room USB 2.0 capacity (`16` devices, `14 IN / 14 OUT` ⚠ endpoints, and clean HS + FS-Bulk separation) with zero changes to `yoke-usbip-tlsd.service` or YWP/1 framing.
- Actual RK3566 DWC3 per-UDC endpoint limits remain ⚠ bench-unverified until measured on hardware; per-lane budgets automatically follow `HMUX_MAX_EP_PER_DIR` and computer-side `EPS_INFO`.
