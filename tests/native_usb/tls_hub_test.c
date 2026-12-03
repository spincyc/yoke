/* Unit tests for native TLS 1.3 PSK key derivation and USB hub composite
 * descriptor synthesis (ADRs 0034, 0035). */
#define _GNU_SOURCE
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "hub_mux.h"
#include "tls.h"

static int failures;
#define CHECK(cond)                                                                  \
    do {                                                                             \
        if (!(cond)) {                                                               \
            fprintf(stderr, "%s:%d: CHECK(%s) failed\n", __FILE__, __LINE__, #cond); \
            failures++;                                                              \
        }                                                                            \
    } while (0)

static void fill_child(hmux_child_in_t *ch, const char *busid, unsigned speed,
                       uint16_t vid, uint16_t pid, const uint8_t *cfg_raw, size_t cfg_len)
{
    memset(ch, 0, sizeof(*ch));
    snprintf(ch->info.busid, sizeof(ch->info.busid), "%s", busid);
    ch->info.speed = speed;
    ch->info.vendor = vid;
    ch->info.product = pid;
    ch->cfg_raw = cfg_raw;
    ch->cfg_len = cfg_len;
    char why[160] = {0};
    CHECK(yusb_parse_config(cfg_raw, cfg_len, &ch->cfg, why, sizeof(why)) == YUSB_OK);
}

static void test_uac1_and_cdc_relocation_and_mixed_speed(void)
{
    /* Child 0: Full-Speed HID Keyboard (1 iface, EP 0x81 INT, bInterval=10ms) */
    static const uint8_t kbd_cfg[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0x03, 0x01, 0x01, 0,
        7, 5, 0x81, 0x03, 8, 0, 10,
    };
    /* Child 1: Full-Speed UAC1 Audio (AC if 0 with HEADER referencing if 1 & 2,
     * AS OUT if 1 alt 0/1 EP 0x01 9B audio desc with bSynchAddress=0x82,
     * AS IN if 2 alt 0/1 EP 0x82 9B audio desc) */
    static const uint8_t uac_cfg[] = {
        9, 2, 82, 0, 3, 1, 0, 0x80, 50,
        /* If 0: Audio Control + UAC1 HEADER (bInCollection=2, baInterfaceNr={1,2}) */
        9, 4, 0, 0, 0, 0x01, 0x01, 0x00, 0,
        10, 0x24, 0x01, 0x00, 0x01, 10, 0, 2, 1, 2,
        /* If 1 alt 0 & alt 1: ISO OUT 0x01 (9B, bSynchAddress=0x82, bInterval=1) */
        9, 4, 1, 0, 0, 0x01, 0x02, 0x00, 0,
        9, 4, 1, 1, 1, 0x01, 0x02, 0x00, 0,
        9, 5, 0x01, 0x05, 192, 0, 1, 0, 0x82,
        /* If 2 alt 0 & alt 1: ISO IN 0x82 (9B, bSynchAddress=0, bInterval=1) */
        9, 4, 2, 0, 0, 0x01, 0x02, 0x00, 0,
        9, 4, 2, 1, 1, 0x01, 0x02, 0x00, 0,
        9, 5, 0x82, 0x05, 96, 0, 1, 0, 0,
    };
    /* Child 2: High-Speed Bulk + CDC Union (control if 0, data if 1) */
    static const uint8_t cdc_cfg[] = {
        9, 2, 58, 0, 2, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0x02, 0x02, 0x01, 0,
        5, 0x24, 0x01, 0x00, 1, /* Call Management: bDataInterface = 1 */
        5, 0x24, 0x06, 0, 1,    /* Union: control=0, sub=1 */
        7, 5, 0x83, 0x03, 16, 0, 8,
        9, 4, 1, 0, 2, 0x0a, 0x00, 0x00, 0,
        7, 5, 0x81, 0x02, 0, 2, 0,
        7, 5, 0x01, 0x02, 0, 2, 0,
    };

    hmux_child_in_t kids[3];
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1111, 0x0001, kbd_cfg, sizeof(kbd_cfg));
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_FULL, 0x2222, 0x0002, uac_cfg, sizeof(uac_cfg));
    fill_child(&kids[2], "1-1.3", YUSB_SPEED_HIGH, 0x3333, 0x0003, cdc_cfg, sizeof(cdc_cfg));

    hmux_composite_t comp;
    char why[160] = {0};
    CHECK(hmux_build(kids, 3, &comp, why, sizeof(why)) == YUSB_OK);
    CHECK(comp.speed == YUSB_SPEED_HIGH);
    CHECK(comp.num_interfaces == 6);
    CHECK(comp.num_in_eps == 4 && comp.num_out_eps == 2);

    /* Composite config must parse cleanly and pass yusb_check_supported! */
    yusb_device_desc_t dev;
    yusb_config_t parsed;
    CHECK(yusb_parse_device(comp.device_desc, sizeof(comp.device_desc), &dev, why, sizeof(why)) == YUSB_OK);
    CHECK(yusb_parse_config(comp.config_desc, comp.config_len, &parsed, why, sizeof(why)) == YUSB_OK);
    yusb_budget_t budget = {7, 7, 15, true, true};
    CHECK(yusb_check_supported(&dev, &parsed, 1, comp.speed, &budget, why, sizeof(why)) == YUSB_OK);

    /* Walk synthesized TLV to verify UAC1 HEADER baInterfaceNr relocated to {2,3},
     * UAC1 bSynchAddress remapped to virtual EP of child 1's 0x82, synthetic IADs
     * emitted, FS ISO bInterval 1 -> HS 4 (8 uframes = 1ms), and CDC Union relocated to {4,5}. */
    bool saw_uac_hdr = false, saw_cdc_union = false, saw_uac_iad = false, saw_cdc_iad = false;
    bool saw_iso_out_synch = false;
    uint8_t uac_in_virt = (uint8_t)(0x80u | comp.child_ep_to_virt[1][1][2]);
    size_t off = comp.config_desc[0];
    while (off + 2 <= comp.config_len) {
        const uint8_t *d = comp.config_desc + off;
        size_t n = d[0];
        if (d[1] == 0x0bu && n == 8) {
            if (d[2] == 1 && d[3] == 3 && d[4] == 0x01) saw_uac_iad = true;
            if (d[2] == 4 && d[3] == 2 && d[4] == 0x02) saw_cdc_iad = true;
        } else if (d[1] == 0x24u && d[2] == 0x01u && n == 10) {
            CHECK(d[8] == 2 && d[9] == 3);
            saw_uac_hdr = true;
        } else if (d[1] == 0x24u && d[2] == 0x06u && n == 5) {
            CHECK(d[3] == 4 && d[4] == 5);
            saw_cdc_union = true;
        } else if (d[1] == YUSB_DT_ENDPOINT && n == 9 && !(d[2] & 0x80u)) {
            CHECK(d[6] == 4); /* FS ISO bInterval=1 -> HS 4 (1ms) */
            CHECK(d[8] == uac_in_virt);
            saw_iso_out_synch = true;
        }
        off += n;
    }
    CHECK(saw_uac_hdr && saw_cdc_union && saw_uac_iad && saw_cdc_iad && saw_iso_out_synch);

    /* Verify control routing preserves high byte (UAC Feature Unit ID 0x05) */
    yusb_setup_t uac_set = yusb_setup(0x21, 0x01, 0x0100, 0x0501, 2); /* entity 5, virt if 1 */
    yusb_setup_t routed;
    CHECK(hmux_route_setup(&comp, &uac_set, &routed) == 1);
    CHECK(routed.index == 0x0500); /* entity 5 preserved, orig if 0 */

    /* Verify endpoint-targeted UAC sampling rate SET_CUR routes to child 1 orig 0x01 */
    uint8_t uac_out_virt = comp.child_ep_to_virt[1][0][1];
    yusb_setup_t ep_set = yusb_setup(0x22, 0x01, 0x0100, uac_out_virt, 3);
    CHECK(hmux_route_setup(&comp, &ep_set, &routed) == 1);
    CHECK(routed.index == 0x01);
}

static void test_mixed_fs_bulk_rejected_and_key_derivation(void)
{
    /* Full-Speed bulk cannot safely mix into a High-Speed composite gadget. */
    static const uint8_t fs_bulk[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0xff, 0, 0, 0,
        7, 5, 0x81, 0x02, 64, 0, 0,
    };
    static const uint8_t hs_bulk[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0xff, 0, 0, 0,
        7, 5, 0x81, 0x02, 0, 2, 0,
    };
    hmux_child_in_t kids[2];
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 1, 1, fs_bulk, sizeof(fs_bulk));
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_HIGH, 2, 2, hs_bulk, sizeof(hs_bulk));
    hmux_composite_t comp;
    char why[160] = {0};
    CHECK(hmux_build(kids, 2, &comp, why, sizeof(why)) == YUSB_ERR_UNSUPPORTED);
    CHECK(strstr(why, "full-speed bulk") != NULL);

    /* HKDF-SHA256 deterministic key derivation and short-key rejection. */
    uint8_t raw1[32], raw2[32], k1a[YTLS_KEY_LEN], k1b[YTLS_KEY_LEN], k2[YTLS_KEY_LEN];
    memset(raw1, 0x11, sizeof(raw1));
    memset(raw2, 0x22, sizeof(raw2));
    CHECK(ytls_derive_key(raw1, 16, k1a, why, sizeof(why)) < 0);
    CHECK(ytls_derive_key(raw1, sizeof(raw1), k1a, why, sizeof(why)) == 0);
    CHECK(ytls_derive_key(raw1, sizeof(raw1), k1b, why, sizeof(why)) == 0);
    CHECK(ytls_derive_key(raw2, sizeof(raw2), k2, why, sizeof(why)) == 0);
    CHECK(memcmp(k1a, k1b, YTLS_KEY_LEN) == 0);
    CHECK(memcmp(k1a, k2, YTLS_KEY_LEN) != 0);
}

static void write_text_file(const char *path, const char *text)
{
    FILE *f = fopen(path, "w");
    CHECK(f != NULL);
    if (!f) return;
    fputs(text, f);
    fclose(f);
}

static void add_fake_sysfs_node(const char *sysfs_dir, const char *driver_target,
                                const char *busid, const char *cls, bool bound)
{
    char dir[512], path[1024];
    snprintf(dir, sizeof(dir), "%s/%s", sysfs_dir, busid);
    CHECK(mkdir(dir, 0755) == 0);
    snprintf(path, sizeof(path), "%s/bDeviceClass", dir);
    write_text_file(path, cls);
    if (bound) {
        snprintf(path, sizeof(path), "%s/driver", dir);
        CHECK(symlink(driver_target, path) == 0);
        snprintf(path, sizeof(path), "%s/usbip_status", dir);
        write_text_file(path, "1\n");
    }
}

static void test_scan_hub_gt8_sorted_truncation_and_overflow(void)
{
    char tmpl[] = "/tmp/yoke-hmux-test-XXXXXX";
    char *root = mkdtemp(tmpl);
    CHECK(root != NULL);
    if (!root) return;

    char sysfs[256], drv[256];
    snprintf(sysfs, sizeof(sysfs), "%s/devices", root);
    snprintf(drv, sizeof(drv), "%s/usbip-host", root);
    CHECK(mkdir(sysfs, 0755) == 0);
    CHECK(mkdir(drv, 0755) == 0);

    /* Root hub + nested hub + unbound leaf + 10 bound leaves added in reverse order. */
    add_fake_sysfs_node(sysfs, drv, "1-1", "09\n", false);
    add_fake_sysfs_node(sysfs, drv, "1-1.3", "09\n", false);
    add_fake_sysfs_node(sysfs, drv, "1-1.99", "00\n", false);
    static const char *const added[] = {
        "1-1.9", "1-1.8", "1-1.7", "1-1.6", "1-1.5",
        "1-1.4", "1-1.3.1", "1-1.2", "1-1.10", "1-1.1",
    };
    for (size_t i = 0; i < sizeof(added) / sizeof(added[0]); ++i)
        add_fake_sysfs_node(sysfs, drv, added[i], "00\n", true);

    char out[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    char overflow[16][YUSB_BUSID_SIZE];
    bool is_hub = false;
    size_t total_found = 0;
    size_t n = hmux_scan_hub_ex(sysfs, "1-1", out, HMUX_MAX_CHILDREN, &is_hub,
                                overflow, 16, &total_found);
    CHECK(is_hub);
    CHECK(n == HMUX_MAX_CHILDREN);
    CHECK(total_found == 10);

    static const char *const expected_out[8] = {
        "1-1.1", "1-1.10", "1-1.2", "1-1.3.1", "1-1.4", "1-1.5", "1-1.6", "1-1.7",
    };
    for (size_t i = 0; i < 8; ++i)
        CHECK(strcmp(out[i], expected_out[i]) == 0);
    CHECK(strcmp(overflow[0], "1-1.8") == 0);
    CHECK(strcmp(overflow[1], "1-1.9") == 0);

    /* Backwards-compatible hmux_scan_hub() must return the exact same sorted first 8. */
    char compat_out[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    bool compat_hub = false;
    size_t cn = hmux_scan_hub(sysfs, "1-1", compat_out, HMUX_MAX_CHILDREN, &compat_hub);
    CHECK(compat_hub && cn == HMUX_MAX_CHILDREN);
    for (size_t i = 0; i < 8; ++i)
        CHECK(strcmp(compat_out[i], expected_out[i]) == 0);

    /* Cleanup temp tree */
    char cmd[PATH_MAX + 32];
    snprintf(cmd, sizeof(cmd), "rm -rf '%s'", root);
    CHECK(system(cmd) == 0);
}

static size_t build_padded_config(uint8_t *buf, size_t cap, size_t pad_blocks)
{
    /* Config header (9B) + Interface 0 (9B, 1 EP) + N vendor TLVs (200B each) + EP 0x81 (7B) */
    size_t total = 9 + 9 + pad_blocks * 200u + 7;
    CHECK(total <= cap);
    memset(buf, 0, total);
    buf[0] = 9;
    buf[1] = YUSB_DT_CONFIG;
    buf[2] = (uint8_t)(total & 0xffu);
    buf[3] = (uint8_t)(total >> 8);
    buf[4] = 1;
    buf[5] = 1;
    buf[7] = 0x80;
    buf[8] = 50;
    size_t off = 9;
    uint8_t ifd[9] = {9, YUSB_DT_INTERFACE, 0, 0, 1, 0xff, 0, 0, 0};
    memcpy(buf + off, ifd, sizeof(ifd));
    off += sizeof(ifd);
    for (size_t k = 0; k < pad_blocks; ++k) {
        buf[off] = 200;
        buf[off + 1] = 0x24; /* class-specific interface TLV */
        off += 200;
    }
    uint8_t epd[7] = {7, YUSB_DT_ENDPOINT, 0x81, YUSB_XFER_INT, 8, 0, 10};
    memcpy(buf + off, epd, sizeof(epd));
    off += sizeof(epd);
    CHECK(off == total);
    return total;
}

static size_t build_multi_ep_config(uint8_t *buf, size_t cap, unsigned n_in, unsigned n_out)
{
    size_t total = 9 + 9 + (n_in + n_out) * 7u;
    CHECK(total <= cap);
    memset(buf, 0, total);
    buf[0] = 9;
    buf[1] = YUSB_DT_CONFIG;
    buf[2] = (uint8_t)(total & 0xffu);
    buf[3] = (uint8_t)(total >> 8);
    buf[4] = 1;
    buf[5] = 1;
    buf[7] = 0x80;
    buf[8] = 50;
    uint8_t ifd[9] = {9, YUSB_DT_INTERFACE, 0, 0, (uint8_t)(n_in + n_out), 0xff, 0, 0, 0};
    memcpy(buf + 9, ifd, 9);
    size_t off = 18;
    for (unsigned i = 0; i < n_in; ++i) {
        uint8_t epd[7] = {7, YUSB_DT_ENDPOINT, (uint8_t)(0x81u + i), YUSB_XFER_INT, 8, 0, 10};
        memcpy(buf + off, epd, 7);
        off += 7;
    }
    for (unsigned i = 0; i < n_out; ++i) {
        uint8_t epd[7] = {7, YUSB_DT_ENDPOINT, (uint8_t)(0x01u + i), YUSB_XFER_INT, 8, 0, 10};
        memcpy(buf + off, epd, 7);
        off += 7;
    }
    return total;
}

static size_t build_multi_iface_config(uint8_t *buf, size_t cap, unsigned n_ifaces)
{
    size_t total = 9 + n_ifaces * 9u;
    CHECK(total <= cap);
    memset(buf, 0, total);
    buf[0] = 9;
    buf[1] = YUSB_DT_CONFIG;
    buf[2] = (uint8_t)(total & 0xffu);
    buf[3] = (uint8_t)(total >> 8);
    buf[4] = (uint8_t)n_ifaces;
    buf[5] = 1;
    buf[7] = 0x80;
    buf[8] = 50;
    size_t off = 9;
    for (unsigned i = 0; i < n_ifaces; ++i) {
        uint8_t ifd[9] = {9, YUSB_DT_INTERFACE, (uint8_t)i, 0, 0, 0xff, 0, 0, 0};
        memcpy(buf + off, ifd, 9);
        off += 9;
    }
    return total;
}

static void test_config_raw_4096_cap_and_limit_diagnostics(void)
{
    CHECK(HMUX_MAX_CONFIG_RAW == 4096u);
    hmux_composite_t comp;
    char why[160] = {0};

    /* 1. Combined config descriptor > 4096 B fails cleanly with config descriptor + 4096 msg. */
    uint8_t big_a[2500], big_b[2500];
    size_t la = build_padded_config(big_a, sizeof(big_a), 11); /* 2225 B */
    size_t lb = build_padded_config(big_b, sizeof(big_b), 11); /* 2225 B -> 4450 B > 4096 */
    hmux_child_in_t kids[2];
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1001, 0x0001, big_a, la);
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_FULL, 0x1002, 0x0002, big_b, lb);
    CHECK(hmux_build(kids, 2, &comp, why, sizeof(why)) == YUSB_ERR_NOMEM);
    CHECK(strstr(why, "config descriptor") != NULL && strstr(why, "4096") != NULL);

    /* 2. Exceeding 7 IN endpoints produces clear IN endpoints diagnostic. */
    uint8_t in4a[256], in4b[256];
    size_t li1 = build_multi_ep_config(in4a, sizeof(in4a), 4, 0);
    size_t li2 = build_multi_ep_config(in4b, sizeof(in4b), 4, 0);
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1001, 0x0001, in4a, li1);
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_FULL, 0x1002, 0x0002, in4b, li2);
    why[0] = 0;
    CHECK(hmux_build(kids, 2, &comp, why, sizeof(why)) == YUSB_ERR_UNSUPPORTED);
    CHECK(strstr(why, "IN endpoints") != NULL);

    /* 3. Exceeding 7 OUT endpoints produces clear OUT endpoints diagnostic. */
    uint8_t out4a[256], out4b[256];
    size_t lo1 = build_multi_ep_config(out4a, sizeof(out4a), 0, 4);
    size_t lo2 = build_multi_ep_config(out4b, sizeof(out4b), 0, 4);
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1001, 0x0001, out4a, lo1);
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_FULL, 0x1002, 0x0002, out4b, lo2);
    why[0] = 0;
    CHECK(hmux_build(kids, 2, &comp, why, sizeof(why)) == YUSB_ERR_UNSUPPORTED);
    CHECK(strstr(why, "OUT endpoints") != NULL);

    /* 4. Exceeding 32 interfaces produces clear interfaces diagnostic. */
    uint8_t if20[256], if13[256];
    size_t lif1 = build_multi_iface_config(if20, sizeof(if20), 20);
    size_t lif2 = build_multi_iface_config(if13, sizeof(if13), 13);
    fill_child(&kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1001, 0x0001, if20, lif1);
    fill_child(&kids[1], "1-1.2", YUSB_SPEED_FULL, 0x1002, 0x0002, if13, lif2);
    why[0] = 0;
    CHECK(hmux_build(kids, 2, &comp, why, sizeof(why)) == YUSB_ERR_UNSUPPORTED);
    CHECK(strstr(why, "interfaces") != NULL);
}

static void write_bin_file(const char *path, const uint8_t *data, size_t len)
{
    FILE *f = fopen(path, "wb");
    CHECK(f != NULL);
    if (!f) return;
    CHECK(fwrite(data, 1, len, f) == len);
    fclose(f);
}

static void test_parse_busid(void)
{
    char root[YUSB_BUSID_SIZE];
    bool sharded = false;
    unsigned lane = 99;

    /* Valid unsharded */
    CHECK(hmux_parse_busid("1-1", root, &sharded, &lane));
    CHECK(strcmp(root, "1-1") == 0 && !sharded && lane == 0);
    CHECK(hmux_parse_busid("1-1.2.3", root, &sharded, &lane));
    CHECK(strcmp(root, "1-1.2.3") == 0 && !sharded && lane == 0);
    CHECK(hmux_parse_busid("10-20.30", root, &sharded, &lane));
    CHECK(strcmp(root, "10-20.30") == 0 && !sharded && lane == 0);

    /* Valid sharded 0..7 and max 31-byte boundary */
    for (unsigned l = 0; l < HMUX_MAX_SHARDS; ++l) {
        char buf[32];
        snprintf(buf, sizeof(buf), "1-1#%u", l);
        CHECK(hmux_parse_busid(buf, root, &sharded, &lane));
        CHECK(strcmp(root, "1-1") == 0 && sharded && lane == l);
    }
    CHECK(hmux_parse_busid("1-1.2.3#4", root, &sharded, &lane));
    CHECK(strcmp(root, "1-1.2.3") == 0 && sharded && lane == 4);
    CHECK(hmux_parse_busid("1-123456789012345678901234567#7", root, &sharded, &lane));
    CHECK(strcmp(root, "1-123456789012345678901234567") == 0 && sharded && lane == 7);
    CHECK(hmux_parse_busid("1-1#3", NULL, NULL, NULL));

    /* Invalid syntax */
    static const char *const bad[] = {
        "", "1-", "-1", "1-1.", "1-.1", "1-1..2", "1-1:1.0", "1-1:1.0#0",
        "1-1#8", "1-1#9", "1-1#", "1-1#00", "1-1#01", "1-1#a", "1-1#0#1",
        "1-1.#0", "1-#0", "#0", "1-1234567890123456789012345678#0",
    };
    CHECK(!hmux_parse_busid(NULL, root, &sharded, &lane));
    for (size_t i = 0; i < sizeof(bad) / sizeof(bad[0]); ++i) {
        CHECK(!hmux_parse_busid(bad[i], root, &sharded, &lane));
    }
}

static void test_read_sysfs_descriptors(void)
{
    char tmpl[] = "/tmp/yoke-sysfs-desc-XXXXXX";
    char *root = mkdtemp(tmpl);
    CHECK(root != NULL);
    if (!root) return;

    char sysfs[256];
    snprintf(sysfs, sizeof(sysfs), "%s/devices", root);
    CHECK(mkdir(sysfs, 0755) == 0);

    /* 18-byte USB 2.0 Device Descriptor: VID=0x1209, PID=0x5678, bcdDevice=0x0102, 2 configs */
    static const uint8_t dev_desc[18] = {
        18, YUSB_DT_DEVICE, 0x00, 0x02, 0x00, 0x00, 0x00, 64,
        0x09, 0x12, 0x78, 0x56, 0x02, 0x01, 1, 2, 3, 2,
    };
    uint8_t cfg1[128], cfg2[128];
    size_t l1 = build_multi_ep_config(cfg1, sizeof(cfg1), 1, 0);
    size_t l2 = build_multi_ep_config(cfg2, sizeof(cfg2), 2, 1);
    cfg1[5] = 1; /* bConfigurationValue = 1 */
    cfg2[5] = 2; /* bConfigurationValue = 2 */

    uint8_t dual[512];
    memcpy(dual, dev_desc, 18);
    memcpy(dual + 18, cfg1, l1);
    memcpy(dual + 18 + l1, cfg2, l2);
    size_t dual_len = 18 + l1 + l2;

    char dir[512], path[1024];
    hmux_child_in_t out;
    uint8_t cfg_buf[HMUX_MAX_CONFIG_RAW];

    /* 1. Single config HS device */
    snprintf(dir, sizeof(dir), "%s/1-1.1", sysfs);
    CHECK(mkdir(dir, 0755) == 0);
    snprintf(path, sizeof(path), "%s/descriptors", dir);
    write_bin_file(path, dual, 18 + l1);
    snprintf(path, sizeof(path), "%s/speed", dir);
    write_text_file(path, "480\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.1", &out, cfg_buf));
    CHECK(strcmp(out.info.busid, "1-1.1") == 0);
    CHECK(out.info.speed == YUSB_SPEED_HIGH);
    CHECK(out.info.vendor == 0x1209 && out.info.product == 0x5678);
    CHECK(out.info.bcd_device == 0x0102);
    CHECK(out.info.num_configurations == 2 && out.info.configuration_value == 1);
    CHECK(out.info.num_interfaces == 1);
    CHECK(out.cfg_raw == cfg_buf && out.cfg_len == l1 && out.cfg.num_endpoints == 1);

    /* 2. Dual config with bConfigurationValue=2 selected */
    snprintf(dir, sizeof(dir), "%s/1-1.2", sysfs);
    CHECK(mkdir(dir, 0755) == 0);
    snprintf(path, sizeof(path), "%s/descriptors", dir);
    write_bin_file(path, dual, dual_len);
    snprintf(path, sizeof(path), "%s/bConfigurationValue", dir);
    write_text_file(path, "2\n");
    snprintf(path, sizeof(path), "%s/speed", dir);
    write_text_file(path, "12\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.2", &out, cfg_buf));
    CHECK(out.info.speed == YUSB_SPEED_FULL);
    CHECK(out.info.configuration_value == 2);
    CHECK(out.cfg_len == l2 && out.cfg.num_endpoints == 3);

    /* 3. Unmatched bConfigurationValue falls back to first config; test speed variants */
    snprintf(path, sizeof(path), "%s/bConfigurationValue", dir);
    write_text_file(path, "9\n");
    snprintf(path, sizeof(path), "%s/speed", dir);
    write_text_file(path, "1.5\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.2", &out, cfg_buf));
    CHECK(out.info.configuration_value == 1 && out.info.speed == YUSB_SPEED_LOW);

    write_text_file(path, "5000\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.2", &out, cfg_buf));
    CHECK(out.info.speed == YUSB_SPEED_SUPER);

    write_text_file(path, "10000\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.2", &out, cfg_buf));
    CHECK(out.info.speed == YUSB_SPEED_SUPER_PLUS);

    write_text_file(path, "high\n");
    CHECK(hmux_read_sysfs_descriptors(sysfs, "1-1.2", &out, cfg_buf));
    CHECK(out.info.speed == YUSB_SPEED_HIGH);

    /* 4. Absent, truncated, oversized, and missing-speed descriptors fail cleanly */
    CHECK(!hmux_read_sysfs_descriptors(sysfs, "1-1.99", &out, cfg_buf));

    snprintf(dir, sizeof(dir), "%s/1-1.3", sysfs);
    CHECK(mkdir(dir, 0755) == 0);
    snprintf(path, sizeof(path), "%s/speed", dir);
    write_text_file(path, "12\n");
    snprintf(path, sizeof(path), "%s/descriptors", dir);
    write_bin_file(path, dual, 20); /* truncated config header */
    CHECK(!hmux_read_sysfs_descriptors(sysfs, "1-1.3", &out, cfg_buf));

    write_bin_file(path, dual, 18 + l1 - 3); /* truncated config body */
    CHECK(!hmux_read_sysfs_descriptors(sysfs, "1-1.3", &out, cfg_buf));

    /* Oversized single config (> HMUX_MAX_CONFIG_RAW = 4096) */
    uint8_t *huge = calloc(1, 18 + 4109);
    CHECK(huge != NULL);
    if (huge) {
        memcpy(huge, dev_desc, 18);
        size_t hl = build_padded_config(huge + 18, 4109, 20); /* 9+9+4000+7 = 4025 -> make 21 */
        (void)hl;
        /* Craft valid-header config with wTotalLength = 4100 > 4096 */
        memset(huge + 18, 0, 4100);
        huge[18 + 0] = 9;
        huge[18 + 1] = YUSB_DT_CONFIG;
        huge[18 + 2] = (uint8_t)(4100u & 0xffu);
        huge[18 + 3] = (uint8_t)(4100u >> 8);
        huge[18 + 4] = 1;
        huge[18 + 5] = 1;
        huge[18 + 7] = 0x80;
        huge[18 + 8] = 50;
        write_bin_file(path, huge, 18 + 4100);
        CHECK(!hmux_read_sysfs_descriptors(sysfs, "1-1.3", &out, cfg_buf));
        free(huge);
    }

    /* Missing speed file fails cleanly */
    snprintf(dir, sizeof(dir), "%s/1-1.4", sysfs);
    CHECK(mkdir(dir, 0755) == 0);
    snprintf(path, sizeof(path), "%s/descriptors", dir);
    write_bin_file(path, dual, 18 + l1);
    CHECK(!hmux_read_sysfs_descriptors(sysfs, "1-1.4", &out, cfg_buf));

    char cmd[PATH_MAX + 32];
    snprintf(cmd, sizeof(cmd), "rm -rf '%s'", root);
    CHECK(system(cmd) == 0);
}

static void test_plan_shards(void)
{
    hmux_shard_plan_t plan;

    /* 1. 10 IN endpoints (3 + 3 + 2 + 2) packed cleanly across 2 lanes */
    uint8_t ep_cfgs[4][128];
    hmux_child_in_t ep_kids[4];
    bool ep_ready[4] = {true, true, true, true};
    static const unsigned in_counts[4] = {3, 3, 2, 2};
    for (size_t i = 0; i < 4; ++i) {
        char bid[16];
        snprintf(bid, sizeof(bid), "1-1.%zu", i + 1);
        size_t len = build_multi_ep_config(ep_cfgs[i], sizeof(ep_cfgs[i]), in_counts[i], 0);
        fill_child(&ep_kids[i], bid, YUSB_SPEED_FULL, 0x1209, (uint16_t)(0x4100 + i),
                   ep_cfgs[i], len);
    }
    hmux_plan_shards(ep_kids, ep_ready, NULL, 4, HMUX_MAX_SHARDS, &plan);
    CHECK(plan.lanes_used == 2);
    CHECK(plan.lane_count[0] == 2 && plan.lane_count[1] == 2);
    CHECK(plan.lane[0] == 0 && plan.lane[1] == 0 && plan.lane[2] == 1 && plan.lane[3] == 1);
    CHECK(plan.why[0][0] == '\0' && plan.why[1][0] == '\0');
    CHECK(strstr(plan.why[2], "IN endpoints") != NULL);
    CHECK(strstr(plan.why[3], "IN endpoints") != NULL);

    /* 2. 10 devices packed across 2 lanes (8 on Lane 0, 2 on Lane 1) */
    uint8_t dev_cfgs[10][64];
    hmux_child_in_t dev_kids[10];
    bool dev_ready[10];
    for (size_t i = 0; i < 10; ++i) {
        char bid[16];
        snprintf(bid, sizeof(bid), "1-1.%zu", i + 1);
        size_t len = build_multi_ep_config(dev_cfgs[i], sizeof(dev_cfgs[i]),
                                           (i % 2 == 0) ? 1u : 0u,
                                           (i % 2 == 0) ? 0u : 1u);
        fill_child(&dev_kids[i], bid, YUSB_SPEED_FULL, 0x1209, (uint16_t)(0x4200 + i),
                   dev_cfgs[i], len);
        dev_ready[i] = true;
    }
    hmux_plan_shards(dev_kids, dev_ready, NULL, 10, HMUX_MAX_SHARDS, &plan);
    CHECK(plan.lanes_used == 2);
    CHECK(plan.lane_count[0] == 8 && plan.lane_count[1] == 2);
    for (size_t i = 0; i < 8; ++i) CHECK(plan.lane[i] == 0);
    CHECK(plan.lane[8] == 1 && plan.lane[9] == 1);
    CHECK(strstr(plan.why[8], "exceeds max 8 hub devices") != NULL);
    CHECK(strstr(plan.why[9], "exceeds max 8 hub devices") != NULL);

    /* 3. HS + FS-Bulk split cleanly across 2 lanes (HS+FS-INT on Lane 0, FS-Bulk on Lane 1) */
    static const uint8_t fs_bulk[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0xff, 0, 0, 0,
        7, 5, 0x81, YUSB_XFER_BULK, 64, 0, 0,
    };
    static const uint8_t hs_bulk[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0xff, 0, 0, 0,
        7, 5, 0x81, YUSB_XFER_BULK, 0, 2, 0,
    };
    static const uint8_t fs_int[] = {
        9, 2, 25, 0, 1, 1, 0, 0x80, 50,
        9, 4, 0, 0, 1, 0x03, 0, 0, 0,
        7, 5, 0x81, YUSB_XFER_INT, 8, 0, 10,
    };
    hmux_child_in_t mix_kids[3];
    bool mix_ready[3] = {true, true, true};
    fill_child(&mix_kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1111, 0x0001, fs_bulk, sizeof(fs_bulk));
    fill_child(&mix_kids[1], "1-1.2", YUSB_SPEED_HIGH, 0x2222, 0x0002, hs_bulk, sizeof(hs_bulk));
    fill_child(&mix_kids[2], "1-1.3", YUSB_SPEED_FULL, 0x3333, 0x0003, fs_int, sizeof(fs_int));
    hmux_plan_shards(mix_kids, mix_ready, NULL, 3, HMUX_MAX_SHARDS, &plan);
    CHECK(plan.lanes_used == 2);
    CHECK(plan.lane[0] == 1 && plan.lane[1] == 0 && plan.lane[2] == 0);
    CHECK(plan.lane_count[0] == 2 && plan.lane_count[1] == 1);
    CHECK(strstr(plan.why[0], "full-speed bulk") != NULL);

    /* 4. Active-owner affinity: pinning preserves Lane 1 when Lane 0 removes a child */
    uint8_t aff_cfgs[3][128];
    hmux_child_in_t aff_kids[3];
    bool aff_ready[3] = {true, true, true};
    int8_t pinned[3] = {HMUX_LANE_UNASSIGNED, 1, 1};
    for (size_t i = 0; i < 3; ++i) {
        char bid[16];
        snprintf(bid, sizeof(bid), "1-1.%zu", i + 2);
        size_t len = build_multi_ep_config(aff_cfgs[i], sizeof(aff_cfgs[i]), 3, 0);
        fill_child(&aff_kids[i], bid, YUSB_SPEED_FULL, 0x1209, (uint16_t)(0x4300 + i),
                   aff_cfgs[i], len);
    }
    hmux_plan_shards(aff_kids, aff_ready, pinned, 3, HMUX_MAX_SHARDS, &plan);
    CHECK(plan.lanes_used == 2);
    CHECK(plan.lane[0] == 0 && plan.lane[1] == 1 && plan.lane[2] == 1);
    CHECK(plan.lane_count[0] == 1 && plan.lane_count[1] == 2);

    /* 5. Permanently incompatible devices stay unassigned (lane == -1) */
    uint8_t bad8_cfg[128];
    size_t bad8_len = build_multi_ep_config(bad8_cfg, sizeof(bad8_cfg), 8, 0);
    hmux_child_in_t bad_kids[4];
    bool bad_ready[4] = {true, true, true, false};
    fill_child(&bad_kids[0], "1-1.1", YUSB_SPEED_FULL, 0x1209, 0x4401, fs_int, sizeof(fs_int));
    fill_child(&bad_kids[1], "1-1.2", YUSB_SPEED_SUPER, 0x1209, 0x4402, hs_bulk, sizeof(hs_bulk));
    fill_child(&bad_kids[2], "1-1.3", YUSB_SPEED_FULL, 0x1209, 0x4403, bad8_cfg, bad8_len);
    fill_child(&bad_kids[3], "1-1.4", YUSB_SPEED_FULL, 0x1209, 0x4404, fs_int, sizeof(fs_int));
    hmux_plan_shards(bad_kids, bad_ready, NULL, 4, HMUX_MAX_SHARDS, &plan);
    CHECK(plan.lanes_used == 1);
    CHECK(plan.lane[0] == 0);
    CHECK(plan.lane[1] == HMUX_LANE_UNASSIGNED && strstr(plan.why[1], "unsupported speed") != NULL);
    CHECK(plan.lane[2] == HMUX_LANE_UNASSIGNED && strstr(plan.why[2], "IN endpoints") != NULL);
    CHECK(plan.lane[3] == HMUX_LANE_UNASSIGNED);
}

int main(void)
{
    test_uac1_and_cdc_relocation_and_mixed_speed();
    test_mixed_fs_bulk_rejected_and_key_derivation();
    test_scan_hub_gt8_sorted_truncation_and_overflow();
    test_config_raw_4096_cap_and_limit_diagnostics();
    test_parse_busid();
    test_read_sysfs_descriptors();
    test_plan_shards();
    if (failures) {
        fprintf(stderr, "%d failures\n", failures);
        return 1;
    }
    puts("all tls/hub unit tests passed");
    return 0;
}
