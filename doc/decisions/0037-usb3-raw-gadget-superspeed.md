# 0037 — USB 3.0 SuperSpeed `raw_gadget` UAPI extension and userspace support

Date: 2026-11-29. Status: accepted for Tier-2/3 Linux gadget workers; real-silicon
UDC and SuperSpeed link behavior are bench-unverified (⚠). Amends ADRs 0021 and 0027.

## Context

ADR 0021 rejected SuperSpeed devices (`USB_SPEED_SUPER`, `USB_SPEED_SUPER_PLUS`)
because the initial ZERO 3E prototype targets USB 2.0 first (the RK3566 OTG
controller `fcc00000.usb` is USB 2.0 High-Speed only in silicon ⚠) and upstream
Linux `CONFIG_USB_RAW_GADGET` cannot present a compliant SuperSpeed device
(`doc/research/USB3-SINGLE-CHIP-2026.md`).

Inspecting Linux 6.12.6 (`include/uapi/linux/usb/raw_gadget.h`,
`drivers/usb/gadget/legacy/raw_gadget.c`, `drivers/usb/gadget/composite.c`,
`drivers/usb/gadget/udc/core.c`, and `drivers/usb/dwc3/gadget.c`) shows four
specific gaps in upstream `raw_gadget`:

1. **`USB_RAW_IOCTL_INIT` rejects `USB_SPEED_SUPER_PLUS`.** It accepts
   `USB_SPEED_SUPER` (5) but returns `-EINVAL` for `USB_SPEED_SUPER_PLUS` (6).
2. **`USB_RAW_IOCTL_EP_ENABLE` has no SuperSpeed companion descriptor.** It
   copies only `struct usb_endpoint_descriptor`, passes `NULL` as the companion
   descriptor to `usb_gadget_ep_match_desc()`, and never populates
   `ep->comp_desc`, `ep->maxpacket`, `ep->maxburst`, or `ep->mult`. On a real
   SuperSpeed Synopsys DWC3 UDC, `dwc3_gadget_set_ep_config()` computes
   `DWC3_DEPCFG_BURST_SIZE(dep->endpoint.maxburst - 1)` when `speed >= USB_SPEED_SUPER`,
   which underflows when `maxburst == 0`, and never sees
   `usb_ss_max_streams(comp_desc)`.
3. **`raw_alloc_io_data()` caps every transfer at `PAGE_SIZE` (4096 B).** That
   limit throttles SuperSpeed burst throughput where a single 16-packet bulk
   burst is 16 KiB and BOT/streaming transfers routinely use 32–64 KiB requests.
4. **No UAPI for SuperSpeed bulk streams.** There is no ioctl to configure bulk
   stream bounds on an enabled endpoint or pass `stream_id` into
   `struct usb_request` (along with `req->is_last`, which DWC3 requires before
   switching streams). Note that the Linux 6.12.6 gadget core
   (`include/linux/usb/gadget.h`) has no `usb_ep_alloc_streams()` /
   `usb_ep_free_streams()` API (`alloc_streams` exists only on the host-side
   `struct usb_hcd`); instead, SuperSpeed UDCs (`dwc3`, `dummy_hcd`, `cdns3`,
   `tegra-xudc`) enable hardware stream support inside `usb_ep_enable()` when
   `ep->comp_desc` reports `usb_ss_max_streams(comp_desc) > 0`, and read
   `req->stream_id` and `req->is_last` when queueing each `usb_request`.

Because Yoke builds its own pinned Buildroot Linux 6.12.6 appliance kernel, we
can ship a minimal, ABI-additive `raw_gadget` kernel patch while keeping both
the Python reference (`src/yoke/usb/`) and the C11 native worker
(`native/yusb/`) in strict parity for future DWC3 SuperSpeed SBCs (RK3576,
RK3568, RK3588, STM32MP257, or x86 UDCs ⚠) and `dummy_hcd` SuperSpeed loopback.

## Decision

### 1. Kernel UAPI extension (Linux 6.12.6 patch, ioctls 16–20)

Existing `raw_gadget` structs and ioctls `0..15` remain 100% ABI-compatible.
Patch `firmware/zero3e/board/yoke-zero3e/patches/linux/0001-usb-gadget-raw-gadget-add-superspeed-support.patch`
(wired via `BR2_GLOBAL_PATCH_DIR="$(BR2_EXTERNAL_YOKE_ZERO3E_PATH)/board/yoke-zero3e/patches"`
in `firmware/zero3e/configs/yoke_zero3e_defconfig`) adds:

- **`USB_RAW_IOCTL_INIT` speeds:** accept `USB_SPEED_SUPER` (5) and
  `USB_SPEED_SUPER_PLUS` (6) alongside existing USB 1.1/2.0 speeds.
- **DMA-safe 64 KiB non-EP0 transfer cap (`USB_RAW_EP_IO_MAX_LEN = 64 * 1024`):**
  `raw_alloc_io_data()` keeps EP0 transfers capped at `PAGE_SIZE` (4096 B) and
  raises non-EP0 transfers (`EP_WRITE`, `EP_READ`, `EP_WRITE_SS`, `EP_READ_SS`)
  to `65536` bytes allocated with `kmalloc(..., GFP_KERNEL)` (never `vmalloc` /
  `kvmalloc`) so UDC DMA mapping always receives physically contiguous memory.
- **New structs and ioctl numbers** (asm-generic `_IOC`, zero implicit padding on
  arm64 and x86_64):

| Ioctl | Encoding | Hex | Argument struct / size |
|---|---|---|---|
| `USB_RAW_IOCTL_EP_ENABLE_SS` | `_IOW('U', 16, struct usb_raw_ep_enable_ss)` | `0x400F5510` | `{ struct usb_endpoint_descriptor desc; struct usb_ss_ep_comp_descriptor comp; }` (15 B) |
| `USB_RAW_IOCTL_EP_ALLOC_STREAMS` | `_IOW('U', 17, struct usb_raw_ep_streams)` | `0x40085511` | `{ __u32 ep; __u32 num_streams; }` (8 B) |
| `USB_RAW_IOCTL_EP_FREE_STREAMS` | `_IOW('U', 18, __u32)` | `0x40045512` | `__u32 ep` passed by value (4 B, matching `EP_DISABLE`) |
| `USB_RAW_IOCTL_EP_WRITE_SS` | `_IOW('U', 19, struct usb_raw_ep_io_ss)` | `0x400C5513` | `{ __u16 ep; __u16 flags; __u32 length; __u16 stream_id; __u16 reserved; __u8 data[]; }` (12 B header) |
| `USB_RAW_IOCTL_EP_READ_SS` | `_IOWR('U', 20, struct usb_raw_ep_io_ss)` | `0xC00C5514` | `struct usb_raw_ep_io_ss` (12 B header) |

- **Endpoint enable semantics (`USB_RAW_IOCTL_EP_ENABLE_SS`):**
  - Validates `desc.bLength >= USB_DT_ENDPOINT_SIZE`,
    `desc.bDescriptorType == USB_DT_ENDPOINT`, `usb_endpoint_maxp(&desc) != 0`,
    `comp.bLength >= USB_DT_SS_EP_COMP_SIZE`,
    `comp.bDescriptorType == USB_DT_SS_ENDPOINT_COMP`, `comp.bMaxBurst <= 15`,
    bulk `(comp.bmAttributes & 0x1f) <= 16`, isochronous
    `(comp.bmAttributes & 0x03) <= 2`, and `dev->driver.max_speed >= USB_SPEED_SUPER`.
  - Matches a free UDC endpoint with `usb_gadget_ep_match_desc(dev->gadget, ep->ep, desc, comp)`.
  - Sets `ep->ep->maxpacket = usb_endpoint_maxp(desc)`, `ep->ep->desc = desc`,
    `ep->ep->comp_desc = comp`, `ep->ep->maxburst = comp->bMaxBurst + 1`
    (1..16), and `ep->ep->mult = USB_SS_MULT(comp->bmAttributes)` for
    isochronous endpoints (`1` otherwise), mirroring `composite.c:config_ep_by_speed_and_alt()`.
  - Clears and frees both `desc` and `comp_desc` (and resets `maxburst`, `mult`,
    and `num_streams`) on enable error, in `raw_ioctl_ep_disable()`, and in
    `dev_free()` teardown so no leak or dangling pointer is possible.
- **Bulk stream semantics (`EP_ALLOC_STREAMS`, `EP_FREE_STREAMS`, `EP_WRITE_SS`, `EP_READ_SS`):**
  - `EP_ALLOC_STREAMS` requires an enabled bulk endpoint with `comp_desc` and no
    queued URB. It validates `1 <= num_streams <= min(usb_ss_max_streams(comp), hw_max_streams, 65533)`
    (USB 3.0 Table 8-22 reserves stream IDs `0`, `65534`, and `65535`), returning
    `-EOPNOTSUPP` when `ep->max_streams == 0`, `-EINVAL` when out of bounds, or
    the active `num_streams` count (`>= 1`) on success.
  - `EP_FREE_STREAMS` resets `ep->num_streams = 0` when no URB is queued; endpoint
    disable and device release also reset it unconditionally.
  - `EP_WRITE_SS` / `EP_READ_SS` require `reserved == 0` and
    `length <= USB_RAW_EP_IO_MAX_LEN`. When `ep->num_streams > 0`, `stream_id`
    must be in `1..ep->num_streams` (else `-EINVAL`); when `ep->num_streams == 0`,
    `stream_id` must be `0`. The driver populates `ep->req->stream_id = stream_id`
    and `ep->req->is_last = stream_id ? 1 : 0` before `usb_ep_queue()`.

### 2. Backwards compatibility with unpatched host kernels

- Native C headers (`native/yusb/linux/rawgadget.h`) guard the new UAPI macros
  with `#ifndef USB_RAW_IOCTL_EP_ENABLE_SS` so builds succeed unchanged against
  unpatched host `<linux/usb/raw_gadget.h>`.
- USB 1.1 and 2.0 devices continue using legacy `USB_RAW_IOCTL_EP_ENABLE`,
  `EP_WRITE`, and `EP_READ` untouched, keeping `YUSB_HEADROOM` at 8 bytes.
- At `USB_SPEED_SUPER` / `USB_SPEED_SUPER_PLUS`, workers invoke
  `USB_RAW_IOCTL_EP_ENABLE_SS`. If the kernel returns `ENOTTY`, the worker
  surfaces a clear error indicating that the ADR 0037 `raw_gadget` SuperSpeed
  kernel patch is required rather than silently calling legacy `EP_ENABLE`
  (which would leave `comp_desc == NULL` and underflow `maxburst - 1` on DWC3).
  Note that unpatched upstream Linux 6.12.6 `raw_ioctl()`'s `default:` branch
  returns `-EINVAL` rather than `-ENOTTY` for unknown ioctl numbers; error
  diagnostics for `EP_ENABLE_SS` note this as well.

### 3. Userspace parity (`src/yoke/usb` and `native/yusb`)

Both the Python reference and C11 native worker implement identical SuperSpeed
handling:

- **Platform budget flag (`UdcBudget.superspeed` / `yusb_budget_t.superspeed`):**
  Enabled (`true`) by default on Tier-2/3 Linux workers and `false` on Tier-1/1.5
  ESP32 MCU builds (designated initializers leave `.superspeed = false`,
  preserving MCU rejection and RAM footprint).
- **Descriptor parsing and validation (`descriptors.py` / `desc.c`):**
  - Parse `USB_DT_SS_ENDPOINT_COMP` (`0x30`, 6 bytes) immediately following each
    endpoint descriptor, validating `bMaxBurst <= 15`, bulk `MaxStreams <= 16`,
    and isochronous `Mult <= 2`. Require a companion descriptor on every
    SuperSpeed endpoint.
  - Allow SuperSpeed bulk `wMaxPacketSize <= 1024`, control `bMaxPacketSize0 = 9`
    (512 B), and interrupt/isochronous transfers up to
    `1024 × (bMaxBurst + 1) × mult`.
  - Preserve `USB_DT_SS_ENDPOINT_COMP` byte-for-byte in configuration descriptor
    rewrites.
- **Presentation rewrites at SuperSpeed:**
  - `bMaxPacketSize0` in the presented device descriptor is `9` (512 B,
    USB 3.0 §9.6.1) when `presented_speed >= Speed.SUPER`.
  - `GET_DESCRIPTOR(DEVICE_QUALIFIER)` and `OTHER_SPEED_CONFIG` are not fetched
    at SuperSpeed and STALL if queried (USB 3.0 §9.2.6.6).
  - `GET_DESCRIPTOR(BOS)` (`0x0F`) is fetched, validated, stripped of the USB 2.0
    Extension LPM bit, cached, and served with its `SuperSpeed USB Device
    Capability` descriptor intact.
  - `bMaxPower` uses 8 mA units for `bcdUSB >= 0x0300` (up to 900 mA / 112 × 8 =
    896 mA) versus 2 mA units (up to 500 mA) for USB 2.0, and converts accurately
    to milliamps for `USB_RAW_IOCTL_VBUS_DRAW` (which always takes 2 mA units).
- **UDC endpoint matching & streams:**
  - Unpack `usb_raw_ep_limits.max_streams` from `EPS_INFO` into `UdcEndpoint` /
    `yusb_udc_ep_t` and verify bulk stream requirements when matching UDC
    endpoints.
  - Expose `ep_enable_ss`, `ep_alloc_streams`, `ep_free_streams`, `ep_write_ss`,
    and `ep_read_ss` in both `src/yoke/usb/rawgadget.py` and
    `native/yusb/linux/{rawgadget.h,rawgadget.c,session.c}` (and `sys_rpc.c` for
    simulation).
  - Stock Linux USB/IP 1.1.1 (`usbip-host` / `vhci_hcd`) has no `stream_id`
    field in `CMD_SUBMIT`, so bulk streams over the network await a future native
    `usbdevfs` exporter extension; non-stream SuperSpeed devices (BOT storage,
    UVC, DisplayLink, HID, audio, bulk/interrupt/isoc) work immediately over
    plain USB/IP 1.1.1 using `EP_ENABLE_SS` and 64 KiB non-EP0 transfers.
- **Control-plane boundary preserved:** Neither the agent nor control plane
  inspects USB payload (ADRs 0002, 0011), and `yoke.core` remains sans-I/O and
  stdlib-only (ADRs 0006, 0008).

## Consequences

- Both `yoke.usb.worker` and `yoke-gadget-worker` enumerate and relay SuperSpeed
  devices end-to-end in the offline simulator (`tests/usbsim/`,
  `tests/native_usb/`), including BOS caching, 8 mA `bMaxPower`, `EP_ENABLE_SS`,
  multi-packet (>4096 B) transfers, bulk stream ioctls, and `ENOTTY` detection
  against unpatched kernels.
- Tier-1/1.5 MCU builds and USB 1.1/2.0 Linux gadget paths keep identical
  behavior, wire compatibility, and memory budgets.
- Real-silicon SuperSpeed link training, DWC3 burst/stream DMA, and end-to-end
  throughput on RK3576 / RK3568 / RK3588 / STM32MP257 / x86 UDC hardware remain
  **⚠ bench-unverified** until tested on physical SuperSpeed UDC silicon.
