# USB 3.0 single-chip silicon and compression feasibility (2026-11-29)

Status: desk research and live distributor/datasheet verification on 2026-11-29.
Revisits Tier-3 USB 3.0 passthrough (deferred in
[ADR 0027](../decisions/0027-tiered-usb-product-line-and-native-c-data-path.md)
and [HARDWARE.md](HARDWARE.md)) to answer two concrete questions:

1. Is there an **easy-to-buy single chip** that can act as a two-box USB 3.0
   SuperSpeed (5 Gbps) passthrough endpoint over Ethernet?
2. Can **payload compression** (e.g., Yoke's existing
   [ADR 0028](../decisions/0028-negotiated-usbip-payload-extension.md) `YX`
   FILL+LZ4+CACHE extension or Zstd) make USB 3.0 practical over standard
   1GbE or 2.5GbE home networks?

Flags: **V** verified on a primary datasheet, distributor listing, or mainline
source; **I** inferred from architecture/benchmarks; **U** uncertain. **⚠**
marks a claim that remains bench-unverified (`AGENTS.md`).

## 1. Executive verdict (candid summary)

- **No true single-chip MCU or dedicated open ASIC exists for USB 3.0 + Ethernet + compression.**
  Every sub-$15 QFN/MCU candidate (`WCH CH569W`, `WCH CH32H417`) fails on either
  CPU/SRAM headroom (`CH569W`: 120 MHz single-core RISC-V + 96 KB SRAM cannot
  run GbE TCP/IP + TLS + LZ4 + USB 3.0) or Ethernet speed (`CH32H417`: built-in
  Ethernet is **10/100 Mbps only**, slower than USB 2.0!). Dedicated USB 3.0
  device bridges (`Infineon EZ-USB FX3/FX10`, `Lattice CrossLinkU-NX`) have
  **no Ethernet MAC** and are device-only. Dedicated USB 3.0 extenders
  (`Valens VS6320`, `Icron ExtremeUSB`) are proprietary, NDA-gated, and
  point-to-point (not open IP over switched Ethernet).
- **Yes — easy-to-buy single Application SoCs *do* exist** (one BGA SoC +
  LPDDR4 + GbE PHY on a custom PCB, or ready-to-buy compact SBCs today) that
  integrate **Synopsys DWC3 USB 3.0 SuperSpeed Dual-Role (Host + Device/Gadget)**
  with native Gigabit Ethernet and enough ARMv8 compute for real-time LZ4/Zstd
  compression and TLS 1.3:
  1. **Best overall silicon (LCSC qty-1 ~$22.30; compact SBCs $75–139): Rockchip RK3576.**
     Dual DWC3 USB 3.2 Gen1 (5 Gbps) DRD controllers with integrated PHYs,
     Quad Cortex-A72 + Quad A53 (~250–320 MB/s single-core LZ4, >1 GB/s
     multi-core, ARMv8 AES-GCM), 2× native GbE GMACs **plus** a separate
     PCIe 2.1 lane that supports **2.5GbE simultaneously with USB 3.0 OTG0**
     (available today on the compact 62.5×62.5 mm NanoPi R76S and Radxa ROCK 4D).
  2. **Best Western-distributor single chip (DigiKey qty-1 $27.92, 794+ in stock): STMicroelectronics STM32MP257 (`STM32MP257FAK3`).**
     Mainline Synopsys DWC3 USB 3.0 DRD + 3× native Gigabit Ethernet ports
     (RGMII independent of the USB3/PCIe COMBOPHY), Dual Cortex-A35 @ 1.5 GHz.
     *Trade-off:* 1GbE ceiling (PCIe and USB 3.0 share one COMBOPHY so no
     simultaneous PCIe 2.5GbE), and A35 cores have ~2× lower single-core LZ4
     throughput than RK3576's Cortex-A72.
  3. **Budget Rockchip option (LCSC qty-1 ~$16–20): Rockchip RK3568.**
     DWC3 USB 3.0 OTG0 + 2× GbE + separate PCIe 2.0/3.0 (2.5GbE capable),
     Quad Cortex-A55 (~140–180 MB/s single-core LZ4), mature mainline Linux 6.12
     support (direct step-up from ZERO 3E's RK3566).
- **Critical software blocker (must be engineered first):** Mainline Linux
  `CONFIG_USB_RAW_GADGET` **still does not support USB 3.0 SuperSpeed**
  (`xairy/raw-gadget#61` remains open in 2026). Because Yoke builds its own
  Buildroot Linux 6.12 kernel, the cleanest path is an **out-of-tree ~250–350
  LOC kernel patch to `raw_gadget.c`** adding `USB_DT_SS_EP_COMP`,
  `ep->maxburst`, `ep->mult`, `USB_SPEED_SUPER`, and bulk `stream_id` — which
  preserves Yoke's entire C11 `native/yusb` proxy core.
- **Critical compression reality check:** LZ4/Zstd over **1GbE (~112 MB/s)**
  delivers **220–330 MB/s effective throughput** on compressible/sparse USB 3.0
  workloads (uncompressed UVC cameras, DAQ/SDR, sparse/code disk I/O), **but
  gains 0% on incompressible payloads** (encrypted SSDs, MJPEG/H.264 cameras,
  high-entropy DisplayLink). Even then, 1GbE gives a **~110 MB/s floor (~3×
  USB 2.0)** and unlocks USB-3-only peripherals; adding **2.5GbE (~285 MB/s
  floor)** covers virtually all real-world USB 3.0 peripherals without relying
  on compressibility.

## 2. Silicon candidate matrix (verified 2026-11-29)

### 2.1 Single-chip MCUs, bridges, and proprietary ASICs (all disqualified)

| Part | Type | USB 3.0 Device/Host | Ethernet | CPU / RAM | Price & stock (2026-11-29) | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| **WCH CH569W** (`C2857462`) | RISC-V MCU (QFN-68) | Yes — 5 Gbps Host/Device + PHY (V, HydraUSB3 >250–330 MB/s raw bulk) | 1GbE MAC (RGMII/RMII; **needs external PHY**) (V) | 1× RV32IMAC @ 120 MHz, **96 KB DMA RAM** (V) | $6–$8 LCSC; not on DigiKey/Mouser (V) | **Fail.** 120 MHz + 96 KB RAM cannot run GbE TCP/IP + TLS 1.3 + LZ4 + USB 3.0 queues; undocumented USB3/MAC registers locked to WCH SDK. |
| **WCH CH32H417** (`MEU6/QEU6`) | Dual RISC-V MCU | Yes — USB 3.2 Gen1 5 Gbps Host/Device + PHY (~430–450 MB/s raw) (V) | **10/100 Mbps MAC+PHY only** (V, datasheet) | RV5F 400 MHz + RV3F 150 MHz, 896 KB SRAM (V) | ~$3.75+ LCSC (fluctuating); not on DigiKey/Mouser (V) | **Fail.** 10/100 Ethernet caps raw TCP at ~11 MB/s (slower than USB 2.0 High-Speed!). Would need external FPGA/MAC on UHSIF. |
| **Infineon EZ-USB FX3 (`CYUSB3014`) / FX10 (`CYUSB4014`)** | USB 3.x peripheral bridge | Device-only (5 Gbps / 10 Gbps) + GPIF II/III (V) | **None** (V) | ARM9 / M4F+M0+ (V) | FX3 ~$38–$47 DigiKey (thousands in stock); FX10 ~$25–$35+ (V) | **Fail single-chip.** Device-only (cannot be device-side host) and lacks Ethernet MAC; requires companion FPGA or SoC. |
| **Lattice CrossLinkU-NX (`LIFCL-33U`)** | FPGA w/ hard USB 3.2 PHY | **Device-only** 5 Gbps hard macro (V) | **None** (soft MAC + external PHY needed) (V) | Soft RISC-V only (V) | Mouser/DigiKey (V) | **Fail single-chip.** Device-only, no Ethernet PHY, heavy RTL bring-up. |
| **Valens VS6320 / VS6310** | HDBaseT-USB3 ASIC | Transparent 5–6 Gbps USB 3.2 (V) | **Not Ethernet** (proprietary point-to-point CAT6a PHY) (V) | Fixed ASIC | **NDA-only**, no retail stock (V) | **Fail.** Violates switched Ethernet and open-protocol invariants; NDA-gated. |
| **Icron / ADI ExtremeUSB** | Proprietary extender ASIC/box | Transparent USB 3.2 Gen1 (V) | Proprietary / 10GbE Raven ($1,295) (V) | Fixed | Retail boxes $300–$1,295; silicon **NDA-only** (V) | **Fail.** Proprietary protocol, NDA silicon. |
| **Raspberry Pi 5 / CM5 (`BCM2712`)** | Linux SBC/SOM | **USB 2.0 only on OTG** (`dwc2`/480 Mbps); USB 3.0 ports are host-only via RP1 (V) | 1GbE (V) | 4× Cortex-A76 (V) | Widely stocked (V) | **Fail.** Cannot present a SuperSpeed device on the computer side. |

### 2.2 Single-chip Linux Application SoCs (viable candidates)

All parts below use the **Synopsys DWC3** USB 3.0 Dual-Role controller (the
same mainline Linux driver already proven on Yoke's ZERO 3E, upgraded from
high-speed-limited RK3566 silicon to full SuperSpeed PHYs) and run Yoke's
Buildroot + RAUC + C11 `native/yusb` stack.

| SoC | USB 3.0 SuperSpeed DRD | Ethernet & 2.5GbE path | CPU & est. LZ4 / Zstd-1 (1-core) | Bare chip price & stock (2026-11-29) | Off-the-shelf boards | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| **Rockchip RK3576** | **2× DWC3 USB 3.2 Gen1 (5 Gbps) DRD** w/ integrated PHYs (`OTG0` USBDP + `OTG1` combo) (V) | 2× native GbE GMAC **+** independent PCIe 2.1 lane for **simultaneous 2.5GbE** (V) | 4× A72 (2.2 GHz) + 4× A53; **~250–320 MB/s LZ4**, **~170–220 MB/s Zstd-1** (I) | **~$22.30** qty 1 on LCSC (~$20.60 @ 30+); not raw on DigiKey (V) | **NanoPi R76S** ($75–$120, 2× 2.5GbE, 62.5 mm), **Radxa ROCK 4D** (~$105–$139, GbE + USB3 OTG) (V) | **Top pick (overall & 2.5GbE).** Best perf/$, simultaneous USB 3.0 OTG + 2.5GbE, direct ZERO 3E lineage. ⚠ Linux SS gadget on R76S/4D needs bench test. |
| **STMicro STM32MP257** (`STM32MP257FAK3`) | **1× DWC3 USB 3.0 DRD** w/ integrated COMBOPHY (V) | **3× native GbE** (RGMII, independent of COMBOPHY); **no simultaneous PCIe 2.5GbE** (V) | 2× A35 (1.5 GHz) + M33; ~100–140 MB/s LZ4 (I) | **$27.92** qty 1 (**794+ in stock DigiKey**), $19.66 @ 100 (V) | STM32MP257F-DK (~$103, backordered) / EV1 (~$425) (V) | **Top pick (Western DigiKey/Mouser single-chip custom PCB, 1GbE).** Deep stock, clean docs, 10-yr longevity. 1GbE ceiling only. |
| **Rockchip RK3568** | **1× DWC3 USB 3.0 DRD** (`OTG0`) + separate USB 3.0 host (V) | 2× native GbE GMAC + separate PCIe 2.0/3.0 (2.5GbE capable) (V) | 4× A55 (2.0 GHz); **~140–180 MB/s LZ4**, ~90–120 MB/s Zstd-1 (I) | **$16–$20.50** qty 1 on LCSC (V) | ROCK 3A / 3B / CM3 modules (V) | **Best budget SoC.** Mature mainline Linux 6.12; identical A55 core family to ZERO 3E. |
| **TI Sitara AM6442 / AM6411** | **1× DWC3 USB 3.1 Gen1 DRD** (shares single SerDes w/ PCIe) (V) | 2× native GbE (`CPSW3G`) + PRU-ICSSG; **no simultaneous PCIe** when using USB 3.0 (V) | 2× A53 (1.0 GHz) + 4× R5F; ~90–130 MB/s LZ4 (I) | **$37–$51** qty 1 DigiKey/Mouser (stocked) (V) | TI SK-AM64B (~$99) (V) | **Viable (1GbE industrial)**, but pricier and slower CPU than STM32MP257 and RK3576. |
| **NXP i.MX 8M Plus** (`MIMX8ML8`) | **2× independent DWC3 USB 3.0 DRD** w/ PHYs (V) | 2× native GbE + separate PCIe Gen3 (2.5GbE capable) (V) | 4× A53 (1.8 GHz); ~140–180 MB/s LZ4 (I) | **$55–$65** qty 1 DigiKey/Mouser (fluctuating) (V) | Many industrial SOMs (Variscite, Toradex, Phytec) (V) | **Strong but expensive.** 2.5× the silicon cost of RK3576/STM32MP257. |
| **Rockchip RK3588S / RK3588** | **DWC3 USB 3.1 Gen1 OTG0** (USBDP PHY, mainline 6.12+ mature) (V) | 1× GbE + PCIe Gen2/3 for 2.5GbE (V) | 4× A76 + 4× A55; **~400–550 MB/s 1-core LZ4**, >1.2 GB/s multi-core (I) | **$57–$62** qty 1 LCSC (V) | Radxa ROCK 5C, ArmSoM Sige7, NanoPC-T6 (V) | **Overkill unless 10GbE / heavy Zstd.** Best mainline SS OTG maturity today, higher power & cost than RK3576. |
| **Allwinner T527** | DWC3 USB 3.0 DRD (V) | 2× GbE (V) | 8× A55 (V) | Asian distribution / SOMs | Radxa Cubie A5E, etc. | Less mature mainline Linux USB3 PHY than Rockchip/ST/TI/NXP. |
| **NXP i.MX 95 / AMD ZynqMP (`XCZU2CG`)** | DWC3 USB 3.0 DRD (V) | Native 10GbE (i.MX 95) / FPGA 10G + HW LZ4 (ZU2CG) (V) | 6× A55 (i.MX 95) / 2× A53 + 103k LUTs (V) | FRDM-IMX95 ~$220; ZU2CG silicon **$332–$566** DigiKey (V) | Eval kits only ($220–$1,374) (V) | **Out of budget** for a consumer two-box USB dongle. |

*Note on "single chip" BOM reality:* Any Linux Application SoC still needs
external LPDDR4/LPDDR5 DRAM, PMIC, eMMC/microSD, and a 1GbE RGMII PHY (e.g.,
`RTL8211F`, ~$1.50) or PCIe 2.5GbE NIC (`RTL8125B`, ~$2.50). If you want to
avoid custom 6–8 layer BGA PCB layout altogether, an off-the-shelf RK3576
board (NanoPi R76S or Radxa ROCK 4D) or RK3576/STM32MP25 SOM is dramatically
faster and cheaper to ship in low volume.

## 3. Compression + Ethernet physics: what works and what cannot

USB 3.0 SuperSpeed (5 Gbps raw, 8b/10b encoded) achieves **~400–450 MB/s**
(~3.2–3.6 Gbps) of real-world bulk payload. Home Ethernet links carry:

| Link | Usable TCP payload (MTU 1500) | Ratio needed for full USB 3.0 (~400 MB/s) | Incompressible floor (1.0:1) | Effective throughput at 2.5:1 LZ4 |
| --- | --- | --- | --- | --- |
| **1GbE** | **~112 MB/s** (~900 Mbps) | 3.6:1 | **~110 MB/s** (~3× USB 2.0) | **~275 MB/s** (~2.2 Gbps) |
| **2.5GbE** | **~285 MB/s** (~2.3 Gbps) | 1.4:1 | **~280 MB/s** (~7.5× USB 2.0) | **~400+ MB/s** (USB 3.0 line rate) |
| **5GbE** | **~570 MB/s** (~4.6 Gbps) | 1.0:1 (none) | **~420 MB/s** (USB 3.0 line rate) | USB 3.0 line rate |

### 3.1 Workload compressibility reality check

Yoke already implements a zero-copy, adaptive block codec (**ADR 0028 `YX`:**
`FILL` zero/repeat elimination + independent 4 KiB `LZ4` blocks with an
incompressible bypass + optional `xxh32` block `CACHE`) in `native/yusb`.
How that behaves across real USB 3.0 peripherals:

| USB 3.0 peripheral class | Typical bitrate | Compressibility (LZ4 / Zstd-1) | Fits on 1GbE + YX? | Fits on 2.5GbE + YX? |
| --- | --- | --- | --- | --- |
| **USB 3.0 UVC raw capture / webcam** (1080p60 YUY2/NV12) | 160–250 MB/s | **1.8:1 – 3.0:1** (spatial redundancy; YUV planes compress well with byte-shuffle + LZ4/Zstd-1) | **Often yes** (at 2:1–2.5:1) | **Yes, easily** |
| **USB 3.0 NVMe/SSD (code, OS images, VM disks, sparse files)** | 200–420 MB/s | **2.0:1 – 5.0:1+** (`FILL` crushes zeroed sectors; LZ4/CACHE crush metadata & text) | **Yes** (~220–350 MB/s effective) | **Yes** (near USB 3.0 line rate) |
| **USB 3.0 NVMe/SSD (BitLocker/LUKS encrypted, MP4/ZIP/media)** | 200–420 MB/s | **1.0:1 (incompressible)** — YX bypass skips LZ4 at ~0% CPU overhead | **Throttles to ~110 MB/s** (still 3× USB 2.0!) | **Throttles to ~280 MB/s** (7.5× USB 2.0) |
| **DisplayLink USB 3.0 displays** (e.g. 3× WinWing D1) | ~50–350 Mbps each (~130 MB/s peak for 3×) | **~1.0:1 – 1.3:1** (host DisplayLink driver already compresses!) | Tight for 3× simultaneously; **fine for 1–2×** | **Yes, comfortably** (no compression needed) |
| **USB 3.0 DAQ / SDR / logic analyzer** | 50–300 MB/s | **1.2:1 – 4.0:1** (depends on bit depth / noise floor) | Workload-dependent | **Yes** |
| **USB-3-only hubs / docks / webcams / audio / VR tracking** | <80 MB/s | N/A — fails on USB 2.0 purely due to SuperSpeed enumeration requirement | **Yes** (unlocks compatibility!) | **Yes** |

### 3.2 CPU headroom check (LZ4 + TLS 1.3 AES-GCM)

On an **RK3576** (4× Cortex-A72 @ 2.2 GHz + 4× A53 + ARMv8 Crypto Extensions):
- **Single-core LZ4:** ~250–320 MB/s compress, ~700–900 MB/s decompress (I).
  Pipelining 4 KiB `YX` blocks across 2–3 Cortex-A72 threads trivially exceeds
  **500+ MB/s** (faster than USB 3.0 itself!).
- **Single-core Zstd-1:** ~170–220 MB/s compress, ~650–800 MB/s decompress (I).
  2× A72 threads saturate a 2.5GbE link if a better ratio than LZ4 is wanted.
- **TLS 1.3 AES-256-GCM (ADR 0034):** ARMv8 Crypto Extensions on Cortex-A72
  exceed **1+ GB/s** per core — encryption is not the bottleneck.
- **Device-side prerequisite:** Stock Linux kernel `usbip-host` cannot speak
  ADR 0028 `YX` compression. To compress in both directions on Tier 3, the
  device-side box must run Yoke's own C11 export core (`native/yusb` over
  Linux `usbdevfs` / `libusb` async URBs) rather than stock kernel `usbipd`.
  That also eliminates the `yoke-usbip-tlsd` loopback proxy hop, cutting one
  full userspace/kernel data copy per packet!

## 4. The Linux USB 3.0 Gadget blocker and how to solve it

Hardware silicon is only half the problem. On the **computer-side box**, Linux
must present an *arbitrary* remote USB 3.0 device (unknown VID/PID, unknown
class, dynamic SuperSpeed descriptors) through its DWC3 UDC:

1. **Upstream `raw_gadget` (`CONFIG_USB_RAW_GADGET`) has NO SuperSpeed support (V):**
   GitHub issue `xairy/raw-gadget#61` ("Support USB 3 SuperSpeed") remains open
   as of 2026. `drivers/usb/gadget/legacy/raw_gadget.c` does not accept
   `USB_DT_SS_EP_COMP` (SuperSpeed Endpoint Companion descriptors), does not
   populate `ep->maxburst` / `ep->mult` / `ep->comp_desc`, caps speed at
   `USB_SPEED_HIGH`, and has no `stream_id` field for USB 3.0 bulk streams
   (UASP).
2. **Recommended engineering path for Yoke — Buildroot kernel patch to `raw_gadget.c` (~250–350 LOC):**
   Because Yoke already builds its own pinned Buildroot Linux 6.12 kernel for
   its appliances, extending `raw_gadget` inside `firmware/` is completely
   self-contained:
   - Set `raw_gadget_driver.max_speed = USB_SPEED_SUPER` when the underlying
     UDC reports `gadget->max_speed >= USB_SPEED_SUPER`.
   - Add `USB_RAW_IOCTL_EP_ENABLE_SS` accepting `{ usb_endpoint_descriptor,
     usb_ss_ep_comp_descriptor }` and setting `ep->comp_desc`, `ep->maxburst`,
     and `ep->mult` before calling `usb_ep_enable()`.
   - Add BOS (`USB_DT_BOS`) descriptor forwarding over EP0 (already handled
     transparently by Raw Gadget's raw EP0 event loop!).
   - Phase 2 (for UASP SSDs): add `USB_RAW_IOCTL_EP_ALLOC_STREAMS` and pass
     `stream_id` in `usb_raw_ep_io` (`req->stream_id`). Note that BOT storage,
     UVC webcams, DisplayLink, HID, and audio do **not** require bulk streams.
   - This keeps **100% of `native/yusb`** (descriptor cache, control relay,
     endpoint pumps, YX compression, TLS 1.3 PSK) intact!
3. **Mainline-clean fallback — Dynamic ConfigFS + FunctionFS (`f_fs`):**
   Mainline Linux FunctionFS already supports SuperSpeed companion descriptors
   (`FUNCTIONFS_DESCRIPTORS_MAGIC_V2`) on DWC3 without any kernel patch.
   However, FunctionFS handles standard EP0 descriptors/requests in the kernel
   and requires tearing down and rebuilding ConfigFS function layouts per
   imported device — making quirky vendor devices (like WinWing HID or
   DisplayLink) harder to emulate faithfully than patched Raw Gadget.

## 5. Concrete next steps and bench plan

1. **Prototype platform (no custom PCB required first):** Acquire two
   **RK3576** boards — **NanoPi R76S** (2× 2.5GbE, compact 62.5×62.5 mm) or
   **Radxa ROCK 4D** (1GbE + documented USB 3.0 Type-A OTG0) — to reuse
   Yoke's Rockchip Buildroot + U-Boot + RAUC pipeline with minimal porting.
2. **Bench gate #1 (USB 3.0 UDC verification ⚠):** Confirm DWC3 `OTG0`
   enumerates at `5000M` (`SuperSpeed`) to a Windows/macOS/Linux host using a
   stock ConfigFS `f_fs` or `g_mass_storage` gadget, and verify VBUS/power
   isolation (USB 3.0 Type-A offers 900 mA / 4.5 W; RK3576 under full
   compression load will likely need USB-C 5 V/1.5–3 A or isolated PoE!).
3. **Bench gate #2 (`raw_gadget` SuperSpeed patch ⚠):** Prototype the
   `USB_RAW_IOCTL_EP_ENABLE_SS` kernel patch in `make verify-usb-kernel`
   (`dummy_hcd` supports SuperSpeed!) before running on RK3576 silicon.
4. **Bench gate #3 (Real-device YX throughput ⚠):** Implement the Linux
   `usbdevfs` backend for `native/yusb`'s export core and measure real
   end-to-end throughput + latency on: (a) USB 3.0 NVMe SSD (compressible vs
   encrypted), (b) USB 3.0 UVC 1080p60/4K webcam, and (c) USB 3.0 DisplayLink
   over both 1GbE and 2.5GbE.
5. **Custom single-SoC PCB path (later, if productizing):** Use **RK3576** (for
   2.5GbE + high compression headroom) or **STM32MP257** (if Western
   DigiKey/Mouser single-chip sourcing + 1GbE + 10-year industrial supply is
   the top priority).
