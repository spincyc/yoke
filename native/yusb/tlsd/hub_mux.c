/* Device-side USB hub scanner and USB 2.0 IAD composite synthesizer (ADR 0035). */
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>
#include "hub_mux.h"

static void put16_le(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xffu);
    p[1] = (uint8_t)(v >> 8);
}

static int fail(int err, char *why, size_t cap, const char *fmt, ...)
{
    if (why && cap) {
        va_list args;
        va_start(args, fmt);
        vsnprintf(why, cap, fmt, args);
        va_end(args);
    }
    return err;
}

static bool read_trimmed(const char *path, char *out, size_t cap)
{
    FILE *f = fopen(path, "r");
    if (!f) return false;
    size_t n = fread(out, 1, cap - 1, f);
    fclose(f);
    out[n] = 0;
    while (n && (out[n - 1] == '\n' || out[n - 1] == '\r' || out[n - 1] == ' ' || out[n - 1] == '\t'))
        out[--n] = 0;
    return n > 0;
}

static bool is_usb_hub_dir(const char *sysfs_dir, const char *busid)
{
    char path[PATH_MAX], cls[16];
    snprintf(path, sizeof(path), "%s/%s/bDeviceClass", sysfs_dir, busid);
    return read_trimmed(path, cls, sizeof(cls)) && !strcmp(cls, "09");
}

static bool is_bound_usbip_host(const char *sysfs_dir, const char *busid)
{
    char link[PATH_MAX], target[PATH_MAX], status_path[PATH_MAX], st[16];
    snprintf(link, sizeof(link), "%s/%s/driver", sysfs_dir, busid);
    ssize_t n = readlink(link, target, sizeof(target) - 1);
    if (n <= 0) return false;
    target[n] = 0;
    const char *base = strrchr(target, '/');
    base = base ? base + 1 : target;
    if (strcmp(base, "usbip-host") != 0) return false;
    snprintf(status_path, sizeof(status_path), "%s/%s/usbip_status", sysfs_dir, busid);
    if (!read_trimmed(status_path, st, sizeof(st))) return false;
    return !strcmp(st, "1") || !strcmp(st, "2");
}

static bool valid_busid_name(const char *name)
{
    size_t len = strlen(name);
    if (len < 3 || len >= YUSB_BUSID_SIZE) return false;
    size_t i = 0;
    while (i < len && isdigit((unsigned char)name[i])) ++i;
    if (!i || i >= len || name[i] != '-') return false;
    for (++i;; ++i) {
        size_t start = i;
        while (i < len && isdigit((unsigned char)name[i])) ++i;
        if (i == start) return false;
        if (i == len) return true;
        if (name[i] != '.') return false;
    }
}

bool hmux_parse_busid(const char *req_busid, char root_out[YUSB_BUSID_SIZE],
                      bool *sharded, unsigned *lane)
{
    if (root_out) root_out[0] = '\0';
    if (sharded) *sharded = false;
    if (lane) *lane = 0;
    if (!req_busid || !*req_busid) return false;
    size_t len = strlen(req_busid);
    if (len >= YUSB_BUSID_SIZE) return false;

    const char *hash = strchr(req_busid, '#');
    if (!hash) {
        if (!valid_busid_name(req_busid)) return false;
        if (root_out) memcpy(root_out, req_busid, len + 1u);
        return true;
    }
    if (hash[1] < '0' || hash[1] > (char)('0' + (int)HMUX_MAX_SHARDS - 1) || hash[2] != '\0')
        return false;
    size_t rlen = (size_t)(hash - req_busid);
    if (rlen == 0 || rlen >= YUSB_BUSID_SIZE) return false;
    char root[YUSB_BUSID_SIZE];
    memcpy(root, req_busid, rlen);
    root[rlen] = '\0';
    if (!valid_busid_name(root)) return false;
    if (root_out) memcpy(root_out, root, rlen + 1u);
    if (sharded) *sharded = true;
    if (lane) *lane = (unsigned)(hash[1] - '0');
    return true;
}

static yusb_speed_t parse_sysfs_speed(const char *raw)
{
    if (!raw || !*raw) return YUSB_SPEED_UNKNOWN;
    if (!strcmp(raw, "1.5") || !strcasecmp(raw, "low") || !strcasecmp(raw, "low-speed"))
        return YUSB_SPEED_LOW;
    if (!strcmp(raw, "12") || !strcasecmp(raw, "full") || !strcasecmp(raw, "full-speed"))
        return YUSB_SPEED_FULL;
    if (!strcmp(raw, "480") || !strcasecmp(raw, "high") || !strcasecmp(raw, "high-speed"))
        return YUSB_SPEED_HIGH;
    if (!strcmp(raw, "5000") || !strcasecmp(raw, "super") || !strcasecmp(raw, "super-speed"))
        return YUSB_SPEED_SUPER;
    if (!strcmp(raw, "10000") || !strcmp(raw, "20000") ||
        !strcasecmp(raw, "super-plus") || !strcasecmp(raw, "super-speed-plus"))
        return YUSB_SPEED_SUPER_PLUS;
    return yusb_speed_from_name(raw, strlen(raw));
}

bool hmux_read_sysfs_descriptors(const char *sysfs_dir, const char *busid,
                                 hmux_child_in_t *out,
                                 uint8_t cfg_buf[HMUX_MAX_CONFIG_RAW])
{
    if (!sysfs_dir || !*sysfs_dir || !busid || !*busid || !out || !cfg_buf) return false;
    if (!valid_busid_name(busid)) return false;
    memset(out, 0, sizeof(*out));

    char path[PATH_MAX];
    if (snprintf(path, sizeof(path), "%s/%s/descriptors", sysfs_dir, busid) >= (int)sizeof(path))
        return false;
    FILE *f = fopen(path, "rb");
    if (!f) return false;

    const size_t raw_cap = 18u + (size_t)YUSB_MAX_CONFIGS * HMUX_MAX_CONFIG_RAW;
    uint8_t *raw = malloc(raw_cap + 1u);
    if (!raw) {
        fclose(f);
        return false;
    }
    size_t n = fread(raw, 1, raw_cap + 1u, f);
    bool io_err = ferror(f) != 0;
    fclose(f);
    if (io_err || n > raw_cap || n < 18u + 9u) goto fail;

    if (yusb_parse_device(raw, 18u, &out->dev_desc, NULL, 0) != YUSB_OK) goto fail;

    bool have_want_cfg = false;
    uint8_t want_cfg = 0;
    char txt[64];
    if (snprintf(path, sizeof(path), "%s/%s/bConfigurationValue", sysfs_dir, busid) <
            (int)sizeof(path) &&
        read_trimmed(path, txt, sizeof(txt))) {
        char *end = NULL;
        long v = strtol(txt, &end, 10);
        if (end != txt && *end == '\0' && v >= 1 && v <= 255) {
            have_want_cfg = true;
            want_cfg = (uint8_t)v;
        }
    }

    size_t first_off = 0, first_len = 0;
    size_t match_off = 0, match_len = 0;
    size_t off = 18u;
    while (off < n) {
        if (off + 9u > n) goto fail;
        if (raw[off] < 9u || raw[off + 1u] != YUSB_DT_CONFIG) goto fail;
        uint16_t wtot = (uint16_t)(raw[off + 2u] | ((uint16_t)raw[off + 3u] << 8));
        if (wtot < 9u || off + (size_t)wtot > n) goto fail;
        if (!first_len) {
            first_off = off;
            first_len = wtot;
        }
        if (have_want_cfg && !match_len && raw[off + 5u] == want_cfg) {
            match_off = off;
            match_len = wtot;
        }
        off += wtot;
    }

    size_t chosen_off = match_len ? match_off : first_off;
    size_t chosen_len = match_len ? match_len : first_len;
    if (!chosen_len || chosen_len > HMUX_MAX_CONFIG_RAW) goto fail;
    memcpy(cfg_buf, raw + chosen_off, chosen_len);
    if (yusb_parse_config(cfg_buf, chosen_len, &out->cfg, NULL, 0) != YUSB_OK) goto fail;

    if (snprintf(path, sizeof(path), "%s/%s/speed", sysfs_dir, busid) >= (int)sizeof(path) ||
        !read_trimmed(path, txt, sizeof(txt)))
        goto fail;
    yusb_speed_t spd = parse_sysfs_speed(txt);
    if (spd == YUSB_SPEED_UNKNOWN) goto fail;

    snprintf(out->info.busid, sizeof(out->info.busid), "%s", busid);
    out->info.speed = (uint32_t)spd;
    out->info.vendor = out->dev_desc.vendor;
    out->info.product = out->dev_desc.product;
    out->info.bcd_device = out->dev_desc.bcd_device;
    out->info.device_class = out->dev_desc.cls;
    out->info.device_subclass = out->dev_desc.subclass;
    out->info.device_protocol = out->dev_desc.protocol;
    out->info.num_configurations = out->dev_desc.num_configurations;
    out->info.configuration_value = out->cfg.value;
    out->info.num_interfaces = out->cfg.num_interfaces;
    out->cfg_raw = cfg_buf;
    out->cfg_len = chosen_len;
    free(raw);
    return true;

fail:
    memset(out, 0, sizeof(*out));
    free(raw);
    return false;
}

static int cmp_busid(const void *a, const void *b)
{
    return strcmp((const char *)a, (const char *)b);
}

size_t hmux_scan_hub_ex(const char *sysfs_dir, const char *root_busid,
                        char out[][YUSB_BUSID_SIZE], size_t max, bool *is_hub,
                        char overflow[][YUSB_BUSID_SIZE], size_t overflow_max,
                        size_t *total_found)
{
    if (is_hub) *is_hub = false;
    if (total_found) *total_found = 0;
    if (!sysfs_dir || !root_busid || !*root_busid) return 0;
    if (!is_usb_hub_dir(sysfs_dir, root_busid)) return 0;
    if (is_hub) *is_hub = true;
    DIR *dir = opendir(sysfs_dir);
    if (!dir) return 0;
    char all[HMUX_MAX_DISCOVERED][YUSB_BUSID_SIZE];
    size_t prefix_len = strlen(root_busid);
    size_t stored = 0;
    size_t total = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        const char *name = ent->d_name;
        if (strncmp(name, root_busid, prefix_len) != 0 || name[prefix_len] != '.')
            continue;
        if (!valid_busid_name(name)) continue;
        if (is_usb_hub_dir(sysfs_dir, name)) continue;
        if (!is_bound_usbip_host(sysfs_dir, name)) continue;
        size_t nlen = strlen(name);
        if (nlen >= YUSB_BUSID_SIZE) continue;
        total++;
        if (stored < HMUX_MAX_DISCOVERED) {
            memcpy(all[stored], name, nlen + 1);
            stored++;
        }
    }
    closedir(dir);
    if (stored > 1) qsort(all, stored, YUSB_BUSID_SIZE, cmp_busid);
    size_t n_out = (out && max) ? (stored < max ? stored : max) : 0;
    for (size_t i = 0; i < n_out; ++i)
        memcpy(out[i], all[i], YUSB_BUSID_SIZE);
    if (overflow && overflow_max && stored > n_out) {
        size_t rem = stored - n_out;
        if (rem > overflow_max) rem = overflow_max;
        for (size_t i = 0; i < rem; ++i)
            memcpy(overflow[i], all[n_out + i], YUSB_BUSID_SIZE);
    }
    if (total_found) *total_found = total;
    return n_out;
}

size_t hmux_scan_hub(const char *sysfs_dir, const char *root_busid,
                     char out[][YUSB_BUSID_SIZE], size_t max, bool *is_hub)
{
    return hmux_scan_hub_ex(sysfs_dir, root_busid, out, max, is_hub, NULL, 0, NULL);
}

/* Encode an ASCII string into a USB UTF-16LE string descriptor. */
static size_t encode_usb_string(const char *ascii, uint8_t *out, size_t cap)
{
    size_t len = strlen(ascii);
    if (2 + 2 * len > cap) len = (cap - 2) / 2;
    out[0] = (uint8_t)(2 + 2 * len);
    out[1] = YUSB_DT_STRING;
    for (size_t i = 0; i < len; ++i) {
        out[2 + 2 * i] = (uint8_t)ascii[i];
        out[2 + 2 * i + 1] = 0;
    }
    return 2 + 2 * len;
}

/* Translate a full/low-speed bInterval into a high-speed exponent (1..16). */
static uint8_t fs_to_hs_interval(unsigned type, uint8_t b_interval)
{
    if (type == YUSB_XFER_ISOC) {
        unsigned v = b_interval < 1 ? 1 : b_interval;
        unsigned hs = v + 3u; /* 2^(b-1) ms = 2^(b-1) * 8 uframes = 2^((b+3)-1) uframes */
        return (uint8_t)(hs > 16u ? 16u : hs);
    }
    if (type == YUSB_XFER_INT) {
        unsigned ms = b_interval < 1 ? 1 : b_interval;
        unsigned uframes = ms * 8u;
        unsigned exp = 1;
        while (exp < 16u && (1u << (exp - 1u)) < uframes) exp++;
        return (uint8_t)(exp < 4u ? 4u : exp);
    }
    return b_interval;
}

/* Check whether child's raw configuration already contains an IAD. */
static bool config_has_iad(const uint8_t *raw, size_t len)
{
    if (len < 9 || raw[0] < 9) return false;
    size_t off = raw[0];
    while (off + 2 <= len) {
        size_t n = raw[off];
        if (n < 2 || off + n > len) break;
        if (raw[off + 1] == 0x0bu) return true; /* DT_INTERFACE_ASSOCIATION */
        off += n;
    }
    return false;
}

static bool append_bytes(hmux_composite_t *m, const uint8_t *src, size_t n)
{
    if (m->config_len + n > sizeof(m->config_desc)) return false;
    memcpy(m->config_desc + m->config_len, src, n);
    m->config_len += n;
    return true;
}

/* Inspect child's UAC1 Audio Control HEADER or CDC Union to see if we should
 * emit a synthetic IAD grouping contiguous interfaces when the child lacks one. */
static void detect_auto_iad(const uint8_t *raw, size_t len, uint8_t if_offset,
                            uint8_t *iad_first, uint8_t *iad_count,
                            uint8_t *iad_cls, uint8_t *iad_sub, uint8_t *iad_proto)
{
    *iad_count = 0;
    if (len < 9 || raw[0] < 9 || config_has_iad(raw, len)) return;
    size_t off = raw[0];
    uint8_t cur_if = 0, cur_cls = 0, cur_sub = 0, cur_proto = 0;
    bool in_if = false;
    while (off + 2 <= len) {
        size_t n = raw[off];
        if (n < 2 || off + n > len) break;
        const uint8_t *d = raw + off;
        if (d[1] == YUSB_DT_INTERFACE && n >= 9) {
            in_if = true;
            cur_if = d[2];
            cur_cls = d[5];
            cur_sub = d[6];
            cur_proto = d[7];
        } else if (d[1] == 0x24u && in_if && cur_cls == 0x01u && cur_sub == 0x01u &&
                   n >= 8 && d[2] == 0x01u) {
            /* UAC1 Audio Control HEADER: baInterfaceNr[] starts at byte 8. */
            uint8_t min_if = cur_if, max_if = cur_if;
            uint8_t cnt = d[7];
            for (unsigned k = 0; k < cnt && 8u + k < n; ++k) {
                uint8_t sub_if = d[8u + k];
                if (sub_if < min_if) min_if = sub_if;
                if (sub_if > max_if) max_if = sub_if;
            }
            if (max_if > min_if) {
                *iad_first = (uint8_t)(min_if + if_offset);
                *iad_count = (uint8_t)(max_if - min_if + 1u);
                *iad_cls = cur_cls;
                *iad_sub = cur_sub;
                *iad_proto = cur_proto;
                return;
            }
        } else if (d[1] == 0x24u && in_if && cur_cls == 0x02u && n >= 5 && d[2] == 0x06u) {
            /* CDC Union functional descriptor: control + subordinate interfaces. */
            uint8_t min_if = d[3], max_if = d[3];
            for (size_t k = 4; k < n; ++k) {
                if (d[k] < min_if) min_if = d[k];
                if (d[k] > max_if) max_if = d[k];
            }
            if (max_if > min_if) {
                *iad_first = (uint8_t)(min_if + if_offset);
                *iad_count = (uint8_t)(max_if - min_if + 1u);
                *iad_cls = cur_cls;
                *iad_sub = cur_sub;
                *iad_proto = cur_proto;
                return;
            }
        }
        off += n;
    }
}

int hmux_build(const hmux_child_in_t *children, size_t count, hmux_composite_t *out,
               char *why, size_t cap)
{
    memset(out, 0, sizeof(*out));
    if (count < 1 || count > HMUX_MAX_CHILDREN)
        return fail(YUSB_ERR_RANGE, why, cap, "child count %zu out of range 1..%u",
                    count, HMUX_MAX_CHILDREN);

    /* 1. Determine presented composite speed (HIGH if any child is HIGH, else FULL). */
    yusb_speed_t comp_speed = YUSB_SPEED_FULL;
    for (size_t c = 0; c < count; ++c) {
        yusb_speed_t ps = yusb_presented_speed_for(children[c].info.speed, false);
        if (ps == YUSB_SPEED_UNKNOWN)
            return fail(YUSB_ERR_UNSUPPORTED, why, cap, "child %s has unsupported speed %u",
                        children[c].info.busid, (unsigned)children[c].info.speed);
        if (ps == YUSB_SPEED_HIGH) comp_speed = YUSB_SPEED_HIGH;
    }
    out->speed = comp_speed;
    out->num_children = count;

    /* 2. Allocate interface offsets and endpoint addresses across all children. */
    uint8_t next_if = 0;
    uint8_t next_ep[2] = {1, 1}; /* [0]=OUT, [1]=IN */
    for (size_t c = 0; c < count; ++c) {
        const yusb_config_t *cfg = &children[c].cfg;
        if (children[c].cfg_len < 9 || children[c].cfg_raw[0] < 9)
            return fail(YUSB_ERR_DESCRIPTOR, why, cap, "child %s config descriptor malformed",
                        children[c].info.busid);
        out->child_cfg_value[c] = cfg->value;
        out->child_if_offset[c] = next_if;

        /* Find distinct interface numbers used by this child (may be sparse). */
        uint8_t max_orig_if = 0;
        bool has_any_if = false;
        for (unsigned a = 0; a < cfg->num_alts; ++a) {
            uint8_t orig = cfg->alts[a].number;
            if (!has_any_if || orig > max_orig_if) max_orig_if = orig;
            has_any_if = true;
        }
        unsigned span = has_any_if ? (unsigned)max_orig_if + 1u : 0u;
        if ((unsigned)next_if + span > HMUX_MAX_IFACES)
            return fail(YUSB_ERR_UNSUPPORTED, why, cap, "composite exceeds %u interfaces",
                        HMUX_MAX_IFACES);

        /* Record interface mapping and assign endpoint numbers. */
        bool child_hs = yusb_presented_speed(children[c].info.speed) == YUSB_SPEED_HIGH;
        bool mixed = (comp_speed == YUSB_SPEED_HIGH && !child_hs);
        for (unsigned a = 0; a < cfg->num_alts; ++a) {
            const yusb_alt_t *alt = &cfg->alts[a];
            uint8_t v_if = (uint8_t)(next_if + alt->number);
            if (!out->if_map[v_if].valid) {
                out->if_map[v_if].valid = true;
                out->if_map[v_if].child = (uint8_t)c;
                out->if_map[v_if].orig_if = alt->number;
                out->num_interfaces++;
            }
            for (unsigned ei = 0; ei < alt->num_endpoints; ++ei) {
                const yusb_endpoint_t *e = yusb_alt_endpoint(cfg, alt, ei);
                unsigned dir = yusb_ep_is_in(e) ? 1u : 0u;
                unsigned orig_num = yusb_ep_number(e);
                unsigned xfer = yusb_ep_type(e);
                if (mixed && xfer == YUSB_XFER_BULK)
                    return fail(YUSB_ERR_UNSUPPORTED, why, cap,
                                "cannot mix full-speed bulk device %s with high-speed devices",
                                children[c].info.busid);
                uint8_t v_num = out->child_ep_to_virt[c][dir][orig_num];
                if (!v_num) {
                    if (next_ep[dir] > HMUX_MAX_EP_PER_DIR)
                        return fail(YUSB_ERR_UNSUPPORTED, why, cap,
                                    "composite exceeds %u %s endpoints",
                                    HMUX_MAX_EP_PER_DIR, dir ? "IN" : "OUT");
                    v_num = next_ep[dir]++;
                    out->child_ep_to_virt[c][dir][orig_num] = v_num;
                    hmux_ep_map_t *em = &out->ep_map[dir][v_num];
                    em->valid = true;
                    em->child = (uint8_t)c;
                    em->orig_ep = (uint8_t)orig_num;
                    em->orig_addr = e->address;
                    em->type = (uint8_t)xfer;
                    em->native_interval = (int32_t)yusb_urb_interval(
                        children[c].info.speed, xfer, e->interval);
                    em->override_interval = mixed && (xfer == YUSB_XFER_INT || xfer == YUSB_XFER_ISOC);
                }
            }
        }
        out->child_num_ifaces[c] = (uint8_t)span;
        next_if = (uint8_t)(next_if + span);
    }
    out->num_out_eps = (uint8_t)(next_ep[0] - 1u);
    out->num_in_eps = (uint8_t)(next_ep[1] - 1u);

    /* 3. Synthesize 18-byte USB 2.0 IAD Composite Device Descriptor. */
    uint8_t *dev = out->device_desc;
    dev[0] = 18;
    dev[1] = YUSB_DT_DEVICE;
    put16_le(dev + 2, 0x0200);
    dev[4] = 0xef; /* Miscellaneous */
    dev[5] = 0x02; /* Common Class */
    dev[6] = 0x01; /* Interface Association Descriptor */
    dev[7] = 64;   /* bMaxPacketSize0 */
    put16_le(dev + 8, HMUX_SYNTH_VID);
    put16_le(dev + 10, HMUX_SYNTH_PID);
    put16_le(dev + 12, 0x0100);
    dev[14] = 1;   /* iManufacturer */
    dev[15] = 2;   /* iProduct */
    dev[16] = 3;   /* iSerialNumber */
    dev[17] = 1;   /* bNumConfigurations */

    /* 4. Synthesize Composite Configuration Descriptor. */
    uint8_t cfg_hdr[9] = {9, YUSB_DT_CONFIG, 0, 0, out->num_interfaces, 1, 0, 0x80, 250};
    if (!append_bytes(out, cfg_hdr, sizeof(cfg_hdr)))
        return fail(YUSB_ERR_NOMEM, why, cap, "composite config descriptor exceeds %u bytes",
                    HMUX_MAX_CONFIG_RAW);

    for (size_t c = 0; c < count; ++c) {
        const uint8_t *raw = children[c].cfg_raw;
        size_t len = children[c].cfg_len;
        uint8_t if_off = out->child_if_offset[c];
        bool child_hs = yusb_presented_speed(children[c].info.speed) == YUSB_SPEED_HIGH;
        bool mixed = (comp_speed == YUSB_SPEED_HIGH && !child_hs);

        uint8_t iad_first = 0, iad_cnt = 0, iad_cls = 0, iad_sub = 0, iad_proto = 0;
        detect_auto_iad(raw, len, if_off, &iad_first, &iad_cnt, &iad_cls, &iad_sub, &iad_proto);
        bool emitted_auto_iad = false;

        size_t off = raw[0];
        uint8_t cur_cls = 0, cur_sub = 0;
        while (off + 2 <= len) {
            size_t n = raw[off];
            if (n < 2 || off + n > len)
                return fail(YUSB_ERR_DESCRIPTOR, why, cap, "child %s TLV truncated",
                            children[c].info.busid);
            uint8_t copy[256];
            memcpy(copy, raw + off, n);
            off += n;

            if (copy[1] == YUSB_DT_INTERFACE && n >= 9) {
                uint8_t new_if = (uint8_t)(copy[2] + if_off);
                if (iad_cnt > 0 && !emitted_auto_iad && new_if == iad_first) {
                    uint8_t iad[8] = {8, 0x0b, iad_first, iad_cnt, iad_cls, iad_sub, iad_proto, 0};
                    if (!append_bytes(out, iad, sizeof(iad)))
                        return fail(YUSB_ERR_NOMEM, why, cap,
                                    "composite config descriptor exceeds %u bytes",
                                    HMUX_MAX_CONFIG_RAW);
                    emitted_auto_iad = true;
                }
                copy[2] = new_if;
                cur_cls = copy[5];
                cur_sub = copy[6];
                copy[8] = 0; /* iInterface cleared: composite owns string table */
            } else if (copy[1] == 0x0bu && n >= 8) {
                /* DT_INTERFACE_ASSOCIATION */
                copy[2] = (uint8_t)(copy[2] + if_off);
                copy[7] = 0; /* iFunction */
            } else if (copy[1] == YUSB_DT_ENDPOINT && n >= 7) {
                unsigned dir = (copy[2] & 0x80u) ? 1u : 0u;
                unsigned orig_num = copy[2] & 0x0fu;
                uint8_t v_num = out->child_ep_to_virt[c][dir][orig_num];
                if (!v_num)
                    return fail(YUSB_ERR_STATE, why, cap, "unmapped endpoint 0x%02x", copy[2]);
                copy[2] = (uint8_t)((dir ? 0x80u : 0u) | v_num);
                if (mixed) copy[6] = fs_to_hs_interval(copy[3] & 3u, copy[6]);
                if (n >= 9 && copy[8] != 0) {
                    /* UAC1 bSynchAddress */
                    unsigned sdir = (copy[8] & 0x80u) ? 1u : 0u;
                    unsigned snum = copy[8] & 0x0fu;
                    uint8_t vs = out->child_ep_to_virt[c][sdir][snum];
                    if (vs) copy[8] = (uint8_t)((sdir ? 0x80u : 0u) | vs);
                }
            } else if (copy[1] == 0x24u && cur_cls == 0x01u && cur_sub == 0x01u &&
                       n >= 8 && copy[2] == 0x01u) {
                /* UAC1 Audio Control HEADER: relocate baInterfaceNr[]. */
                uint8_t bcnt = copy[7];
                for (unsigned k = 0; k < bcnt && 8u + k < n; ++k)
                    copy[8u + k] = (uint8_t)(copy[8u + k] + if_off);
            } else if (copy[1] == 0x24u && cur_cls == 0x02u && n >= 5 && copy[2] == 0x06u) {
                /* CDC Union: relocate bControlInterface & bSubordinateInterface[]. */
                for (size_t k = 3; k < n; ++k) copy[k] = (uint8_t)(copy[k] + if_off);
            } else if (copy[1] == 0x24u && cur_cls == 0x02u && n >= 5 && copy[2] == 0x01u) {
                /* CDC Call Management: relocate bDataInterface. */
                copy[4] = (uint8_t)(copy[4] + if_off);
            }
            if (!append_bytes(out, copy, n))
                return fail(YUSB_ERR_NOMEM, why, cap,
                            "composite config descriptor exceeds %u bytes",
                            HMUX_MAX_CONFIG_RAW);
        }
    }
    put16_le(out->config_desc + 2, (uint16_t)out->config_len);

    /* 5. Synthesize UTF-16LE string descriptors (0: lang, 1: mfg, 2: prod, 3: serial). */
    out->str_lang[0] = 4;
    out->str_lang[1] = YUSB_DT_STRING;
    out->str_lang[2] = 0x09;
    out->str_lang[3] = 0x04;
    out->str_mfg_len = encode_usb_string("Yoke", out->str_mfg, sizeof(out->str_mfg));
    out->str_prod_len = encode_usb_string("Yoke Composite Hub", out->str_prod, sizeof(out->str_prod));
    char serial[64];
    size_t spos = 0;
    serial[0] = 0;
    for (size_t c = 0; c < count && spos + 10 < sizeof(serial); ++c) {
        int n = snprintf(serial + spos, sizeof(serial) - spos, "%s%04x%04x",
                         c ? "-" : "", children[c].info.vendor, children[c].info.product);
        if (n > 0) spos += (size_t)n;
    }
    out->str_serial_len = encode_usb_string(serial[0] ? serial : "yoke-hub",
                                            out->str_serial, sizeof(out->str_serial));
    return YUSB_OK;
}

bool hmux_get_descriptor(const hmux_composite_t *m, const yusb_setup_t *s,
                         const uint8_t **data, size_t *len)
{
    unsigned type = s->value >> 8, index = s->value & 0xffu;
    switch (type) {
    case YUSB_DT_DEVICE:
        *data = m->device_desc;
        *len = sizeof(m->device_desc);
        return true;
    case YUSB_DT_CONFIG:
        if (index != 0) return false;
        *data = m->config_desc;
        *len = m->config_len;
        return true;
    case YUSB_DT_STRING:
        if (index == 0) { *data = m->str_lang; *len = sizeof(m->str_lang); return true; }
        if (index == 1) { *data = m->str_mfg; *len = m->str_mfg_len; return true; }
        if (index == 2) { *data = m->str_prod; *len = m->str_prod_len; return true; }
        if (index == 3) { *data = m->str_serial; *len = m->str_serial_len; return true; }
        return false;
    default:
        return false;
    }
}

int hmux_route_setup(const hmux_composite_t *m, const yusb_setup_t *in, yusb_setup_t *out)
{
    *out = *in;
    unsigned recip = yusb_setup_recipient(in);
    if (recip == YUSB_RECIP_INTERFACE) {
        uint8_t v_if = (uint8_t)(in->index & 0xffu);
        if (v_if >= HMUX_MAX_IFACES || !m->if_map[v_if].valid) return -1;
        out->index = (uint16_t)((in->index & 0xff00u) | m->if_map[v_if].orig_if);
        return (int)m->if_map[v_if].child;
    }
    if (recip == YUSB_RECIP_ENDPOINT) {
        unsigned addr = in->index & 0x8fu;
        unsigned dir = (addr & 0x80u) ? 1u : 0u;
        unsigned v_num = addr & 0x0fu;
        if (v_num == 0 || v_num >= 16u || !m->ep_map[dir][v_num].valid) return -1;
        out->index = (uint16_t)((in->index & 0xff00u) | m->ep_map[dir][v_num].orig_addr);
        return (int)m->ep_map[dir][v_num].child;
    }
    return -1;
}

static bool child_in_is_fs_bulk(const hmux_child_in_t *ch)
{
    if (yusb_presented_speed_for(ch->info.speed, false) == YUSB_SPEED_HIGH)
        return false;
    for (unsigned i = 0; i < ch->cfg.num_endpoints; ++i) {
        if (yusb_ep_type(&ch->cfg.endpoints[i]) == YUSB_XFER_BULK)
            return true;
    }
    return false;
}

typedef struct {
    hmux_child_in_t trial[HMUX_MAX_CHILDREN];
    hmux_composite_t probe;
} shard_scratch_t;

void hmux_plan_shards(const hmux_child_in_t *children, const bool *ready,
                      const int8_t *pinned_lane, size_t count,
                      unsigned max_lanes, hmux_shard_plan_t *plan)
{
    if (!plan) return;
    memset(plan, 0, sizeof(*plan));
    for (size_t i = 0; i < HMUX_MAX_DISCOVERED; ++i) plan->lane[i] = HMUX_LANE_UNASSIGNED;
    if (!children || !ready || count == 0) return;
    if (count > HMUX_MAX_DISCOVERED) count = HMUX_MAX_DISCOVERED;
    if (max_lanes < 1u) max_lanes = 1u;
    if (max_lanes > HMUX_MAX_SHARDS) max_lanes = HMUX_MAX_SHARDS;

    shard_scratch_t *sc = calloc(1, sizeof(*sc));
    if (!sc) return;

    size_t lane_idx[HMUX_MAX_SHARDS][HMUX_MAX_CHILDREN];
    memset(lane_idx, 0, sizeof(lane_idx));

    /* Pass 0: active-owner affinity — keep leaves pinned to their active lane. */
    for (size_t i = 0; i < count; ++i) {
        if (!ready[i] || !pinned_lane || pinned_lane[i] < 0) continue;
        unsigned target_lane = (unsigned)pinned_lane[i];
        if (target_lane >= max_lanes) continue;
        if (yusb_presented_speed_for(children[i].info.speed, false) == YUSB_SPEED_UNKNOWN)
            continue;
        size_t cur_n = plan->lane_count[target_lane];
        if (cur_n >= HMUX_MAX_CHILDREN) continue;
        for (size_t k = 0; k < cur_n; ++k)
            sc->trial[k] = children[lane_idx[target_lane][k]];
        sc->trial[cur_n] = children[i];
        char why[160] = {0};
        if (hmux_build(sc->trial, cur_n + 1u, &sc->probe, why, sizeof(why)) == YUSB_OK) {
            lane_idx[target_lane][cur_n] = i;
            plan->lane_count[target_lane] = (uint8_t)(cur_n + 1u);
            plan->lane[i] = (int8_t)target_lane;
        }
    }

    /* Probe order: if any ready child is High-Speed, probe non-FS-bulk before
     * FS-bulk so HS children pack into Lane 0 while FS-bulk spills cleanly. */
    bool any_hs = false;
    for (size_t i = 0; i < count; ++i) {
        if (ready[i] &&
            yusb_presented_speed_for(children[i].info.speed, false) == YUSB_SPEED_HIGH) {
            any_hs = true;
            break;
        }
    }
    size_t order[HMUX_MAX_DISCOVERED];
    size_t norder = 0;
    if (!any_hs) {
        for (size_t i = 0; i < count; ++i)
            if (ready[i] && plan->lane[i] == HMUX_LANE_UNASSIGNED) order[norder++] = i;
    } else {
        for (size_t i = 0; i < count; ++i)
            if (ready[i] && plan->lane[i] == HMUX_LANE_UNASSIGNED &&
                !child_in_is_fs_bulk(&children[i]))
                order[norder++] = i;
        for (size_t i = 0; i < count; ++i)
            if (ready[i] && plan->lane[i] == HMUX_LANE_UNASSIGNED &&
                child_in_is_fs_bulk(&children[i]))
                order[norder++] = i;
    }

    /* Pass 1: First-Fit bin-packing validated against hmux_build(). */
    for (size_t oi = 0; oi < norder; ++oi) {
        size_t idx = order[oi];
        if (yusb_presented_speed_for(children[idx].info.speed, false) == YUSB_SPEED_UNKNOWN) {
            snprintf(plan->why[idx], sizeof(plan->why[idx]), "unsupported speed %u",
                     (unsigned)children[idx].info.speed);
            continue;
        }
        for (unsigned lane = 0; lane < max_lanes; ++lane) {
            size_t cur_n = plan->lane_count[lane];
            if (cur_n >= HMUX_MAX_CHILDREN) {
                if (!plan->why[idx][0])
                    snprintf(plan->why[idx], sizeof(plan->why[idx]),
                             "exceeds max %u hub devices", HMUX_MAX_CHILDREN);
                continue;
            }
            for (size_t k = 0; k < cur_n; ++k)
                sc->trial[k] = children[lane_idx[lane][k]];
            sc->trial[cur_n] = children[idx];
            char why[160] = {0};
            if (hmux_build(sc->trial, cur_n + 1u, &sc->probe, why, sizeof(why)) == YUSB_OK) {
                lane_idx[lane][cur_n] = idx;
                plan->lane_count[lane] = (uint8_t)(cur_n + 1u);
                plan->lane[idx] = (int8_t)lane;
                break;
            }
            if (cur_n == 0) {
                snprintf(plan->why[idx], sizeof(plan->why[idx]), "%s", why);
                break;
            }
            if (!plan->why[idx][0])
                snprintf(plan->why[idx], sizeof(plan->why[idx]), "%s", why);
        }
    }

    plan->lanes_used = 0;
    for (unsigned lane = 0; lane < max_lanes; ++lane) {
        if (plan->lane_count[lane] > 0) plan->lanes_used = (uint8_t)(lane + 1u);
    }
    free(sc);
}
