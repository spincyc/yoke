#pragma once
/* Linux Raw Gadget ABI (⚠ bench-unverified on the RK3566; reference:
 * src/yoke/usb/rawgadget.py). Request numbers and layouts follow
 * include/uapi/linux/usb/raw_gadget.h (asm-generic _IOC encoding, as on
 * arm64 and x86); tests/native_usb checks them against that header when
 * the host has it. Every hardware assumption is isolated here:
 *  - usb_raw_init.driver_name is the controller's gadget name
 *    (dwc3-gadget), not the UDC device name; a wrong name makes RUN fail
 *    with EBUSY (rg_gadget_name infers it from sysfs);
 *  - blocked EVENT_FETCH, EP0 and EP transfer calls return EINTR on a signal, and are
 *    never retried, so a SIGUSR1 aimed at the thread cancels them;
 *  - dwc3 gives started requests back with -EPIPE when the host clears the
 *    halt (YUSB_GADGET_HALT_CLEARED);
 *  - halting or disabling an endpoint fails while a request is queued.
 */
#include <stdint.h>
#include "yusb_proxy.h"

#define RG_DEVICE "/dev/raw-gadget"
#define RG_NAME_MAX 128u
#define RG_EPS_MAX 30u
#define RG_EP_NAME_MAX 16u
#define RG_EP_ADDR_ANY 0xffu
#define RG_IO_FLAGS_ZERO 0x0001u
#define RG_EP_IO_MAX_LEN (64u * 1024u)
#define RG_INIT_SIZE (2u * RG_NAME_MAX + 1u)
#define RG_EP_INFO_SIZE 32u
#define RG_EP_ENABLE_SS_SIZE 15u
#define RG_EP_STREAMS_SIZE 8u
#define RG_EP_IO_SS_SIZE 12u

#define RG_IOC(dir, nr, size) \
    ((unsigned long)(dir) << 30 | (unsigned long)(size) << 16 | (unsigned long)'U' << 8 | (nr))
#define RG_IOC_NONE 0u
#define RG_IOC_WRITE 1u
#define RG_IOC_READ 2u

#define RG_IOCTL_INIT RG_IOC(RG_IOC_WRITE, 0, RG_INIT_SIZE)
#define RG_IOCTL_RUN RG_IOC(RG_IOC_NONE, 1, 0)
#define RG_IOCTL_EVENT_FETCH RG_IOC(RG_IOC_READ, 2, 8)
#define RG_IOCTL_EP0_WRITE RG_IOC(RG_IOC_WRITE, 3, 8)
#define RG_IOCTL_EP0_READ RG_IOC(RG_IOC_READ | RG_IOC_WRITE, 4, 8)
#define RG_IOCTL_EP_ENABLE RG_IOC(RG_IOC_WRITE, 5, 9)
#define RG_IOCTL_EP_DISABLE RG_IOC(RG_IOC_WRITE, 6, 4)
#define RG_IOCTL_EP_WRITE RG_IOC(RG_IOC_WRITE, 7, 8)
#define RG_IOCTL_EP_READ RG_IOC(RG_IOC_READ | RG_IOC_WRITE, 8, 8)
#define RG_IOCTL_CONFIGURE RG_IOC(RG_IOC_NONE, 9, 0)
#define RG_IOCTL_VBUS_DRAW RG_IOC(RG_IOC_WRITE, 10, 4)
#define RG_IOCTL_EPS_INFO RG_IOC(RG_IOC_READ, 11, RG_EPS_MAX * RG_EP_INFO_SIZE)
#define RG_IOCTL_EP0_STALL RG_IOC(RG_IOC_NONE, 12, 0)
#define RG_IOCTL_EP_SET_HALT RG_IOC(RG_IOC_WRITE, 13, 4)
#define RG_IOCTL_EP_CLEAR_HALT RG_IOC(RG_IOC_WRITE, 14, 4)
#define RG_IOCTL_EP_SET_WEDGE RG_IOC(RG_IOC_WRITE, 15, 4)
/* ADR 0037 SuperSpeed raw_gadget UAPI extension (Linux 6.12.6 patch). */
#define RG_IOCTL_EP_ENABLE_SS RG_IOC(RG_IOC_WRITE, 16, RG_EP_ENABLE_SS_SIZE)
#define RG_IOCTL_EP_ALLOC_STREAMS RG_IOC(RG_IOC_WRITE, 17, RG_EP_STREAMS_SIZE)
#define RG_IOCTL_EP_FREE_STREAMS RG_IOC(RG_IOC_WRITE, 18, 4)
#define RG_IOCTL_EP_WRITE_SS RG_IOC(RG_IOC_WRITE, 19, RG_EP_IO_SS_SIZE)
#define RG_IOCTL_EP_READ_SS RG_IOC(RG_IOC_READ | RG_IOC_WRITE, 20, RG_EP_IO_SS_SIZE)

/* Compatibility fallback when building against unpatched host <linux/usb/raw_gadget.h>. */
#ifndef USB_RAW_IOCTL_EP_ENABLE_SS
#define USB_RAW_EP_IO_MAX_LEN RG_EP_IO_MAX_LEN
#define USB_RAW_IOCTL_EP_ENABLE_SS RG_IOCTL_EP_ENABLE_SS
#define USB_RAW_IOCTL_EP_ALLOC_STREAMS RG_IOCTL_EP_ALLOC_STREAMS
#define USB_RAW_IOCTL_EP_FREE_STREAMS RG_IOCTL_EP_FREE_STREAMS
#define USB_RAW_IOCTL_EP_WRITE_SS RG_IOCTL_EP_WRITE_SS
#define USB_RAW_IOCTL_EP_READ_SS RG_IOCTL_EP_READ_SS
#endif

/* struct usb_raw_init: two NUL-terminated names and the speed. 0 or -EINVAL. */
int rg_pack_init(uint8_t out[RG_INIT_SIZE], const char *driver, const char *device, unsigned speed);
/* struct usb_raw_ep_io written into the YUSB_HEADROOM bytes before data. */
void rg_pack_io(uint8_t *data, unsigned ep, size_t length, bool zero);
/* struct usb_raw_ep_enable_ss: 9-byte ep desc + 6-byte SS companion desc. 0 or -EINVAL. */
int rg_pack_ep_enable_ss(uint8_t out[RG_EP_ENABLE_SS_SIZE], const uint8_t *desc, size_t desc_len,
                         const uint8_t comp[YUSB_DT_SS_EP_COMP_SIZE]);
/* struct usb_raw_ep_streams: endpoint handle + requested bulk stream count. */
void rg_pack_ep_streams(uint8_t out[RG_EP_STREAMS_SIZE], unsigned ep, unsigned num_streams);
/* struct usb_raw_ep_io_ss written into the 12 bytes at header (payload at header + 12). */
void rg_pack_io_ss(uint8_t *header, unsigned ep, size_t length, unsigned stream_id, bool zero);
/* Parse EPS_INFO; returns the count used (<= max). */
size_t rg_unpack_eps(const uint8_t *raw, size_t count, yusb_udc_ep_t *out, size_t max);
/* -errno of a failed call to a yusb_gadget_result_t. */
int rg_result(long rc);

/* UDC platform driver -> usb_gadget.name Raw Gadget compares against.
 * ⚠ Only dummy_udc is checked against a running kernel; dwc3's name is
 * from its source. Unknown drivers use the UDC device name. */
const char *rg_gadget_name_for(const char *platform_driver, const char *udc);
/* Infer from <sysfs>/<udc>/device/driver (a symlink); writes into out. */
void rg_gadget_name(const char *sysfs, const char *udc, char *out, size_t cap);
