# 0033 — Isochronous USB 2.0 transfers (USB Audio) on Tier-2 gadget boxes

Date: 2026-11-29. Status: accepted for Tier 2 (Radxa ZERO 3E / Linux Raw Gadget);
hardware behavior on RK3566 DWC3 is bench-unverified (⚠). Amends ADR 0021.

## Context

ADR 0021 rejected every device declaring an isochronous endpoint so the initial
USB 2 prototype could focus on control, interrupt and bulk devices. In field
deployment, wireless headset and audio+HID receivers (for example USB Audio
Class 1.0 dongles exposing Audio Control, Isochronous Audio Streaming OUT/IN,
and HID interfaces) are primary peripherals that must pass from a device-side
Radxa ZERO 3E (`usbip-host`) to a computer-side Radxa ZERO 3E (`dwc3-gadget` +
Raw Gadget) with full bidirectional USB audio.

Tier 1 / Tier 1.5 microcontroller boxes (ESP32-S3/P4 over TinyUSB, ADR 0030)
do not implement isochronous gadget streaming and must continue rejecting
isochronous devices explicitly at import time.

## Decision

1. **Platform capability flag (`UdcBudget.iso` / `yusb_budget_t.iso`).**
   - Tier-2 Linux gadget workers (both `native/yusb` and the Python reference)
     enable `budget.iso = true` by default and still check the hardware UDC's
     `EPS_INFO` `type_iso` capability on every isochronous endpoint after
     binding Raw Gadget.
   - Tier-1/1.5 MCU builds leave `budget.iso = false` and reject isochronous
     endpoints before presentation with the existing `"isochronous endpoint
     0x.. (interface ..) is unsupported"` message.
   - Low-speed isochronous endpoints remain invalid at every tier (USB 2.0
     §5.6.2). Full-speed isochronous endpoints are bounded to `wMaxPacketSize
     <= 1023` (USB 2.0 §5.6.3); high-speed isochronous endpoints allow up to
     `1024 × (1 + mult)` (≤ 3072 bytes per microframe).
   - Zero-bandwidth isochronous alternate settings (`wMaxPacketSize == 0` on
     an `XFER_ISOC` endpoint, USB 2.0 §5.6.3) are accepted during descriptor
     parsing and skipped when enabling hardware UDC endpoints until the host
     selects a non-zero alternate setting via `SET_INTERFACE`.
2. **USB/IP 1.1.1 isochronous wire format (stock `usbip-host` interop).**
   - Isochronous URBs use plain documented USB/IP 1.1.1 framing (never YX
     payload compression/framing from ADR 0028):
     - `CMD_SUBMIT`: `transfer_flags` sets `URB_ISO_ASAP` (`0x0002`, plus
       `URB_DIR_IN` `0x0200` for IN), `number_of_packets = 1`, `start_frame =
       0`, and `interval = 1 << (clamp(bInterval, 1, 16) - 1)` for both full
       speed (frames) and high speed (microframes) per USB 2.0 §9.6.6. The
       16-byte big-endian `usbip_iso_packet_descriptor` (`offset`, `length`,
       `actual_length`, `status`) follows the 48-byte header (and OUT payload
       when `DIR_OUT`).
     - `RET_SUBMIT`: Linux `stub_tx` appends `number_of_packets × 16` bytes of
       `usbip_iso_packet_descriptor` after the 48-byte header (and after the
       compacted IN payload when `DIR_IN` and `actual_length > 0`), for both
       IN and OUT URBs and even on late/tombstoned replies. The client
       validates `number_of_packets` against the submitted count, reads and
       validates the trailing descriptors, combines URB status and packet
       status, and records `iso_packets` in unlink tombstones so late ISO
       `RET_SUBMIT` frames are consumed completely without desynchronizing the
       TCP stream.
3. **Standard control requests for isochronous endpoints.**
   - `SYNCH_FRAME` (request `0x0C`, `bmRequestType = 0x82`, `wValue = 0`,
     `wLength = 2`) targeting an active isochronous endpoint is forwarded when
     `budget.iso` is enabled; malformed requests or non-isochronous targets
     STALL.
   - `CLEAR_FEATURE` / `SET_FEATURE(ENDPOINT_HALT)` targeting an active
     isochronous endpoint STALLs (USB 2.0 §9.4.5: isochronous endpoints do not
     support halt).
   - `SET_DESCRIPTOR` continues to STALL.
   - USB Audio Class requests (`SET_CUR`, `GET_CUR`, `GET_MIN`, `GET_MAX`,
     `GET_RES`, clock/unit controls) remain forwarded as class requests.
4. **Isochronous endpoint pumps and error model.**
   - **One packet per URB, no coalescing.** Each isochronous IN completion is
     written to Raw Gadget individually (`zero = false`); coalescing across
     frames would violate isochronous per-(micro)frame boundaries.
   - **Independent pipelining.** `in_depth_iso` (default `8`) keeps the
     device-side host controller's ISO IN ring continuously fed;
     `out_window_iso` (default `16`) keeps the computer-side ISO OUT gadget
     reads running without waiting for a LAN round-trip per 1 ms audio frame
     (leaving bulk/interrupt `out_window = 1` stall semantics untouched).
   - **No halt/stall on transient errors.** Isochronous pipes have no
     handshake phase and cannot halt. Device-gone statuses (`-ESHUTDOWN`,
     `-ENODEV`) end the session as usual; cancellation (`-ECONNRESET`,
     `-ENOENT`) drops the slot cleanly; per-frame USB errors (`-EXDEV`,
     `-EPROTO`, `-EILSEQ`, `-ETIME`, `-EOVERFLOW`, `-ENOSR`, `-ECOMM`,
     `-EPIPE`) increment `transaction_errors` and drop only that frame without
     calling `ep_set_halt`, `CLEAR_FEATURE(ENDPOINT_HALT)` or cancelling other
     in-flight URBs.
   - **DWC3 / Raw Gadget missed intervals (⚠).** On `dwc3-gadget`, missing a
     scheduled isochronous interval completes a Raw Gadget `EP_WRITE`/`EP_READ`
     with `-EXDEV` (or `-EAGAIN`/`-EOVERFLOW`/`-EPROTO`/`-EILSEQ`/`-ECOMM`/
     `-ENOSR`). Both workers map those errnos to a transient missed-frame
     result (`YUSB_GADGET_ISO_MISSED` / `GadgetIsoMissedError`), which ISO
     pumps count as `transaction_errors` and skip to the next frame instead of
     killing the pump (bulk and interrupt pumps still treat them as fatal
     gadget errors).

## Consequences

- Composite USB Audio + HID peripherals (such as wireless headsets/dongles)
  enumerate and stream full-duplex audio and HID reports end-to-end on Tier 2
  ZERO 3E boxes over standard Linux `usbip-host` and Raw Gadget.
- Bulk, interrupt and control semantics, YX framing, and Tier-1/1.5 ESP32 memory
  footprints are unchanged when `budget.iso` is false.
- Audio latency and glitch rate under real RK3566 DWC3 + LAN jitter depend on
  synchronous `raw_gadget` ioctl turnaround per frame and independent USB SOF
  clocks on the two boxes; real-silicon audio quality remains ⚠ until tested on
  the bench.
