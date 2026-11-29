#pragma once
/* Device-side USB hub scanner and USB 2.0 IAD composite device synthesizer
 * (ADR 0035).
 *
 * Pure synthesis + sysfs discovery separated from socket I/O so both can be
 * tested deterministically without real USB hardware.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "yusb_ch9.h"
#include "yusb_desc.h"
#include "yusb_usbip.h"

#define HMUX_MAX_CHILDREN 8u
#define HMUX_MAX_CONFIG_RAW 8192u
#define HMUX_MAX_IFACES 32u
#define HMUX_MAX_EP_PER_DIR 7u     /* RK3566 DWC3 non-control IN/OUT budget */
#define HMUX_SYNTH_VID 0x1d6bu     /* Linux Foundation */
#define HMUX_SYNTH_PID 0x0104u     /* Multifunction Composite Gadget */

/* Scan `<sysfs_dir>/<root_busid>` for a USB hub (bDeviceClass == "09").
 * If it is a hub, populates `out` with up to `max` lexically sorted non-hub
 * descendant busids under `<root_busid>.*` that are bound to `usbip-host`,
 * sets `*is_hub = true`, and returns their count.
 * If it is not a hub (or absent), sets `*is_hub = false` and returns 0. */
size_t hmux_scan_hub(const char *sysfs_dir, const char *root_busid,
                     char out[][YUSB_BUSID_SIZE], size_t max, bool *is_hub);

typedef struct {
    yusb_device_info_t info;
    yusb_device_desc_t dev_desc;
    yusb_config_t cfg;
    const uint8_t *cfg_raw;
    size_t cfg_len;
} hmux_child_in_t;

typedef struct {
    bool valid;
    uint8_t child;
    uint8_t orig_if;
} hmux_if_map_t;

typedef struct {
    bool valid;
    uint8_t child;
    uint8_t orig_ep;           /* endpoint number 1..15 */
    uint8_t orig_addr;         /* original bEndpointAddress (with dir bit) */
    uint8_t type;              /* YUSB_XFER_* */
    int32_t native_interval;   /* URB interval in child's native speed */
    bool override_interval;    /* true when composite speed differs from child */
} hmux_ep_map_t;

typedef struct {
    size_t num_children;
    uint8_t child_cfg_value[HMUX_MAX_CHILDREN];
    uint8_t child_if_offset[HMUX_MAX_CHILDREN];
    uint8_t child_num_ifaces[HMUX_MAX_CHILDREN];
    uint8_t child_ep_to_virt[HMUX_MAX_CHILDREN][2][16]; /* [child][dir][orig_ep] -> virt_ep */
    yusb_speed_t speed;        /* presented speed: FULL or HIGH */
    uint8_t num_interfaces;
    uint8_t num_in_eps;
    uint8_t num_out_eps;
    hmux_if_map_t if_map[HMUX_MAX_IFACES];
    hmux_ep_map_t ep_map[2][16]; /* [dir: 0=OUT, 1=IN][virt_ep: 1..15] */
    uint8_t device_desc[18];
    uint8_t config_desc[HMUX_MAX_CONFIG_RAW];
    size_t config_len;
    uint8_t str_lang[4];
    uint8_t str_mfg[64];
    size_t str_mfg_len;
    uint8_t str_prod[64];
    size_t str_prod_len;
    uint8_t str_serial[128];
    size_t str_serial_len;
} hmux_composite_t;

/* Build one virtual USB 2.0 IAD composite presentation from 1..HMUX_MAX_CHILDREN
 * parsed child devices. Returns YUSB_OK or a negative YUSB_ERR_* with reason
 * in `why`. */
int hmux_build(const hmux_child_in_t *children, size_t count, hmux_composite_t *out,
               char *why, size_t cap);

/* Answer a device-recipient standard GET_DESCRIPTOR from the synthesized
 * composite descriptors. Returns true with data and len set, or false (STALL). */
bool hmux_get_descriptor(const hmux_composite_t *m, const yusb_setup_t *s,
                         const uint8_t **data, size_t *len);

/* Translate a control SETUP targeting an interface or endpoint into the
 * owning child index and rewritten SETUP packet. Returns child index (0..N-1)
 * or -1 if unmapped/invalid. */
int hmux_route_setup(const hmux_composite_t *m, const yusb_setup_t *in, yusb_setup_t *out);
