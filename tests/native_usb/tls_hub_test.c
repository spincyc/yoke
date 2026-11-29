/* Unit tests for native TLS 1.3 PSK key derivation and USB hub composite
 * descriptor synthesis (ADRs 0034, 0035). */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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

int main(void)
{
    test_uac1_and_cdc_relocation_and_mixed_speed();
    test_mixed_fs_bulk_rejected_and_key_derivation();
    if (failures) {
        fprintf(stderr, "%d failures\n", failures);
        return 1;
    }
    puts("all tls/hub unit tests passed");
    return 0;
}
