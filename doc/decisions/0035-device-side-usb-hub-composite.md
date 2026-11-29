# ADR 0035: Device-Side USB Hub Support and Virtual Composite Multiplexing

- **Status:** Accepted
- **Date:** 2026-11-29
- **Amends:** [ADR 0021](0021-userspace-usbip-client-and-raw-gadget-presentation.md), [ADR 0024](0024-usbip-data-plane-admission-and-device-box-privileges.md)

## Context

ADR 0021 explicitly excluded USB hubs (`bDeviceClass == 0x09`) for two hardware/kernel reasons:

1. On the device-side box, Linux `usbip-host` refuses to bind USB hubs; plugging a hub into the configured host port (`1-1`) causes `yoke-usbip-bind@1-1.service` to fail and `UsbipBindDriver` to report `1-1` unbound, while peripherals behind the hub enumerate at `1-1.1`, `1-1.2`, etc.
2. On the computer-side box, a single RK3566 DWC3 peripheral controller (`fcc00000.usb`) owns only one USB device address (`SET_ADDRESS`) on the host bus and cannot emulate a physical USB hub with multiple downstream device addresses.

In practice, lounge and desk deployments plug a single USB hub into the device box's host port to share a keyboard, mouse, and USB audio headset (or single dongle behind an extension hub) over one ZERO 3E pair.

## Decision

Support USB hubs attached to any configured host port (such as `1-1`) end-to-end without changing the YWP/1 control protocol, ADR 0022 control socket, or `yusb_proxy_t` core:

1. **Hub-aware udev binding and boot coldplug (device box):**
   - For each configured root port `B` (e.g. `1-1`), udev matches `KERNEL=="B|B.*"` with `ATTR{bDeviceClass}!="09"`, leaving hubs (including nested hubs) on the kernel `hub` driver and automatically triggering `yoke-usbip-bind@%k.service` for every non-hub descendant.
   - `yoke-usbip-coldplug.service` runs after `/data` mounts and before `yoke-usbipd.service`, regenerating `/run/udev/rules.d/70-yoke-usbip-bind.rules` from `/data/etc/yoke/agent.toml` and retriggering USB coldplug so existing boxes gain hub support immediately upon RAUC upgrade.
2. **Hub-aware export verification (`UsbipBindDriver`):**
   - When `/sys/bus/usb/devices/<busid>/bDeviceClass` is `09`, `UsbipBindDriver` scans `<busid>.*` for non-hub leaf devices, checks `usbip-host` bindings and `usbipd` exports for those leaves, reports `IDLE` when a hub has no downstream devices, and continues advertising the configured root port (`["1-1"]`).
3. **Three-mode hub handling inside `yoke-usbip-tlsd`:**
   - **Direct device (`1-1` is not a hub):** transparent passthrough to `usbipd`, preserving original descriptors and VID/PID.
   - **Hub with 1 bound child (`1-1.x`):** transparent passthrough rewriting only `OP_REQ_IMPORT` / `OP_REP_IMPORT` busid (`1-1` ↔ `1-1.x`), preserving original VID/PID and descriptors while monitoring sysfs for topology changes.
   - **Hub with ≥2 bound children (`1-1.1`, `1-1.2`, ... up to 8):** synthesizes one **USB 2.0 IAD Composite Device** (`0xEF/0x02/0x01`, VID `0x1d6b`, PID `0x0104`) on the fly:
     - Remaps interface numbers sequentially (`0..31`) and endpoint addresses per direction within the RK3566 DWC3 budget (`7 IN`, `7 OUT`), reusing the same virtual endpoint address across alternate settings of one interface.
     - Relocates class-specific interface/endpoint references: existing IADs (`0x0B`), UAC1 Audio Control `HEADER` (`baInterfaceNr[]`) and 9-byte audio endpoint `bSynchAddress`, CDC `Union` (`0x24/0x06`) and `Call Management` (`0x24/0x01`), and inserts synthetic IADs when multi-interface UAC1/CDC children lack one.
     - Mixed-speed hubs: Low/Full-Speed children present together at Full Speed; when combined with a High-Speed child, composite speed becomes High Speed with FS Interrupt/Isochronous `bInterval` translated to microframes (preserving native intervals on remote URBs), while incompatible FS Bulk endpoints in a mixed-speed hub are skipped cleanly with a warning rather than failing the whole hub.
     - Routes standard/class/vendor `EP0` interface- and endpoint-recipient requests (preserving high-byte entity/unit IDs in `wIndex` for UAC1), fans out `SET_CONFIGURATION` and `PORT_RESET` to all children, and multiplexes Bulk, Interrupt, and Isochronous (ADR 0033) URBs and `CMD_UNLINK`s across the children's `usbipd` sockets.
     - Monitors the hub's bound child list every 250 ms (2-tick debounce) and cleanly closes the session on add/remove (or child disconnect), prompting `eligius-usb` to reconnect and re-enumerate the updated composite device on the computer within ~500 ms.

## Limitations

- Total non-control endpoints across all simultaneously active children behind a hub cannot exceed the computer-side UDC budget (`7 IN` and `7 OUT` on RK3566 DWC3 ⚠); excess children are omitted with a warning.
- SuperSpeed (`2-1.*`) devices plugged into a USB 3.0 hub remain unsupported (ADR 0021); USB 1.1/2.0 devices plugged into a USB 3.0 hub enumerate on its USB 2.0 companion hub (`1-1.*`) and work normally.
- Device-recipient vendor control requests (which carry no interface or endpoint selector) cannot be routed in multi-device composite mode and STALL; standard HID, UAC1 audio, CDC, and BOT mass-storage devices use interface/endpoint-recipient requests.
- Real-hardware composite enumeration of simultaneous keyboard + mouse + UAC1 audio behind a hub on RK3566 DWC3 is ⚠ bench-unverified until flashed.
