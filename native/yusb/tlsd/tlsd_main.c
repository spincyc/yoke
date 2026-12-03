/* yoke-usbip-tlsd: device-side TLS 1.3 PSK proxy and USB hub composite
 * multiplexer for Yoke USB/IP exports (ADRs 0034, 0035).
 *
 * Sits in front of loopback-only usbipd on the device box:
 *  - Mutual TLS 1.3 PSK (X25519 + AES-256-GCM) authenticated via /etc/yoke/psk
 *    (fail-closed unless --plain is explicitly given for local tests).
 *  - Direct device (non-hub): zero-overhead bidirectional relay to usbipd.
 *  - USB hub with 1 bound child: relay rewriting OP_REQ/REP_IMPORT busid +
 *    hotplug monitor so adding a second device seamlessly upgrades.
 *  - USB hub with >=2 bound children: USB 2.0 IAD composite multiplexer
 *    combining bulk, interrupt, and isochronous (ADR 0033) devices behind one
 *    exported port while monitoring sysfs for hub hotplug changes.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <limits.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <openssl/crypto.h>
#include "hub_mux.h"
#include "tls.h"
#include "yusb_usbip.h"

#define MAX_CLIENTS 16
#define HANDSHAKE_TIMEOUT_MS 5000u
#define HUB_POLL_MS 250u
#define HUB_DEBOUNCE_TICKS 2u
#define MUX_MAX_PENDING 512u
#define MUX_MAX_TOMBS 256u
#define MUX_MAX_FANOUT 16u
#define MUX_MAX_ISO_BYTES (YUSB_MAX_ISO_PACKETS * YUSB_ISO_DESC_SIZE)
#define STATUS_MAX_ROOTS 32u
#define STATUS_MAX_HUBS 16u
#define STATUS_MAX_CHILDREN HMUX_MAX_DISCOVERED
#define HUB_MAX_COORDS 16u
#define HUB_CACHE_SIZE HMUX_MAX_DISCOVERED
#define SHARD_IMPORT_RETRIES 15u
#define SHARD_IMPORT_RETRY_MS 10u

enum { LOG_DEBUG, LOG_INFO, LOG_WARNING, LOG_ERROR };
static const char *const level_names[] = {"DEBUG", "INFO", "WARNING", "ERROR"};
static int log_level = LOG_INFO;
static pthread_mutex_t log_lock = PTHREAD_MUTEX_INITIALIZER;
static atomic_int stop_flag;
static int stop_pipe[2] = {-1, -1};
static char status_file_path[PATH_MAX];
static pthread_mutex_t status_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t status_next_sid;

static bool stopping(void) { return atomic_load_explicit(&stop_flag, memory_order_relaxed) != 0; }

static void tlogf(int level, const char *fmt, ...)
{
    if (level < log_level) return;
    char text[400];
    va_list args;
    va_start(args, fmt);
    vsnprintf(text, sizeof(text), fmt, args);
    va_end(args);
    pthread_mutex_lock(&log_lock);
    fprintf(stderr, "%s yoke-usbip-tlsd: %s\n", level_names[level], text);
    pthread_mutex_unlock(&log_lock);
}

static uint64_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static void on_term(int sig)
{
    (void)sig;
    atomic_store_explicit(&stop_flag, 1, memory_order_relaxed);
    if (stop_pipe[1] >= 0 && write(stop_pipe[1], "x", 1) < 0) {}
}

/* --- atomic status JSON telemetry (ADR 0038) ----------------------------- */

typedef struct {
    char busid[YUSB_BUSID_SIZE];
    char vendor[8];
    char product[8];
    char speed[16];
    char status[16];     /* "included", "passthrough", "omitted", "error" */
    unsigned ifaces;
    unsigned ep_in;
    unsigned ep_out;
    char err_code[32];   /* "" -> JSON null */
    char reason[200];    /* "" -> JSON null */
} status_child_t;

typedef struct {
    bool used;
    uint64_t session_id;
    char busid[YUSB_BUSID_SIZE];
    char root_busid[YUSB_BUSID_SIZE];
    int lane;            /* -1 when unsharded -> JSON null; 0..7 when sharded */
    char mode[16];       /* "direct", "empty", "single", "composite" */
    char speed[16];
    bool active;
    unsigned devices;
    unsigned devices_max;
    unsigned omitted;
    unsigned ep_in;
    unsigned ep_in_max;
    unsigned ep_out;
    unsigned ep_out_max;
    unsigned ifaces;
    unsigned ifaces_max;
    size_t config_bytes;
    size_t config_bytes_max;
    char err_code[32];   /* "" -> JSON null */
    char error[256];     /* "" -> JSON null */
    status_child_t children[STATUS_MAX_CHILDREN];
    size_t nchildren;
} status_root_t;

typedef struct {
    char busid[YUSB_BUSID_SIZE];
    int lane;            /* -1 when unassigned -> JSON null; 0..7 */
    char vendor[8];
    char product[8];
    char speed[16];
    unsigned ifaces;
    unsigned ep_in;
    unsigned ep_out;
    char err_code[32];
    char reason[200];
    char spill_err_code[32];
    char spill_reason[200];
} status_hub_child_t;

typedef struct {
    bool used;
    char root_busid[YUSB_BUSID_SIZE];
    unsigned lanes_needed;
    status_hub_child_t children[STATUS_MAX_CHILDREN];
    size_t nchildren;
} status_hub_t;

static status_root_t status_roots[STATUS_MAX_ROOTS];
static status_hub_t status_hubs[STATUS_MAX_HUBS];

static const char *status_speed_name(unsigned speed)
{
    switch (speed) {
    case YUSB_SPEED_LOW: return "low";
    case YUSB_SPEED_FULL: return "full";
    case YUSB_SPEED_HIGH: return "high";
    case YUSB_SPEED_SUPER: return "super";
    case YUSB_SPEED_SUPER_PLUS: return "super-plus";
    default: return "unknown";
    }
}

static const char *sysfs_speed_to_name(const char *raw)
{
    if (!raw || !*raw) return "unknown";
    if (!strcmp(raw, "1.5") || !strcasecmp(raw, "low")) return "low";
    if (!strcmp(raw, "12") || !strcasecmp(raw, "full")) return "full";
    if (!strcmp(raw, "480") || !strcasecmp(raw, "high")) return "high";
    if (!strcmp(raw, "5000") || !strcasecmp(raw, "super")) return "super";
    if (!strcmp(raw, "10000") || !strcmp(raw, "20000") || !strcasecmp(raw, "super-plus"))
        return "super-plus";
    return "unknown";
}

/* Classify an omission or failure message into the bounded ADR 0038 err_code
 * vocabulary: ep_in_full, ep_out_full, max_devices, max_ifaces,
 * config_too_large, speed_mismatch, import_failed, other. */
static const char *classify_err_code(const char *why)
{
    if (!why || !*why) return NULL;
    if (strcasestr(why, "IN endpoint") || strcasestr(why, "ep_in")) return "ep_in_full";
    if (strcasestr(why, "OUT endpoint") || strcasestr(why, "ep_out")) return "ep_out_full";
    if (strcasestr(why, "max 8") || strcasestr(why, "max_devices") ||
        (strcasestr(why, "child count") && strcasestr(why, "out of range")))
        return "max_devices";
    if (strcasestr(why, "interfaces") && (strcasestr(why, "exceed") || strcasestr(why, "max")))
        return "max_ifaces";
    if (strcasestr(why, "config") &&
        (strcasestr(why, "bytes") || strcasestr(why, "overflow") ||
         strcasestr(why, "4096") || strcasestr(why, "wTotalLength")))
        return "config_too_large";
    if (strcasestr(why, "speed") || strcasestr(why, "full-speed bulk") ||
        strcasestr(why, "FS bulk"))
        return "speed_mismatch";
    if (strcasestr(why, "import") || strcasestr(why, "upstream") ||
        strcasestr(why, "refused") || strcasestr(why, "fetch failed") ||
        strcasestr(why, "decode failed"))
        return "import_failed";
    return "other";
}

static bool read_sysfs_trimmed(const char *path, char *out, size_t cap)
{
    FILE *f = fopen(path, "r");
    if (!f) return false;
    size_t n = fread(out, 1, cap - 1, f);
    fclose(f);
    out[n] = 0;
    while (n && (out[n - 1] == '\n' || out[n - 1] == '\r' ||
                 out[n - 1] == ' ' || out[n - 1] == '\t'))
        out[--n] = 0;
    return n > 0;
}

static void read_sysfs_child_meta(const char *sysfs_dir, const char *busid, status_child_t *ch)
{
    if (!sysfs_dir || !*sysfs_dir || !busid || !*busid) return;
    char dev_dir[PATH_MAX];
    int dn = snprintf(dev_dir, sizeof(dev_dir), "%s/%s", sysfs_dir, busid);
    if (dn < 0 || (size_t)dn >= sizeof(dev_dir)) return;

    char path[PATH_MAX], buf[64];
    if (snprintf(path, sizeof(path), "%s/idVendor", dev_dir) < (int)sizeof(path) &&
        read_sysfs_trimmed(path, buf, sizeof(buf))) {
        for (size_t i = 0; buf[i]; ++i) buf[i] = (char)tolower((unsigned char)buf[i]);
        snprintf(ch->vendor, sizeof(ch->vendor), "%.4s", buf);
    }
    if (snprintf(path, sizeof(path), "%s/idProduct", dev_dir) < (int)sizeof(path) &&
        read_sysfs_trimmed(path, buf, sizeof(buf))) {
        for (size_t i = 0; buf[i]; ++i) buf[i] = (char)tolower((unsigned char)buf[i]);
        snprintf(ch->product, sizeof(ch->product), "%.4s", buf);
    }
    if (snprintf(path, sizeof(path), "%s/speed", dev_dir) < (int)sizeof(path) &&
        read_sysfs_trimmed(path, buf, sizeof(buf))) {
        snprintf(ch->speed, sizeof(ch->speed), "%s", sysfs_speed_to_name(buf));
    }
    unsigned declared_ifaces = 0;
    if (snprintf(path, sizeof(path), "%s/bNumInterfaces", dev_dir) < (int)sizeof(path) &&
        read_sysfs_trimmed(path, buf, sizeof(buf))) {
        long v = strtol(buf, NULL, 10);
        if (v > 0 && v <= 255) declared_ifaces = (unsigned)v;
    }

    DIR *dir = opendir(dev_dir);
    if (!dir) {
        if (declared_ifaces > ch->ifaces) ch->ifaces = declared_ifaces;
        return;
    }
    size_t blen = strlen(busid);
    unsigned in_mask = 0, out_mask = 0, seen_ifaces = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        const char *name = ent->d_name;
        if (strncmp(name, busid, blen) != 0 || name[blen] != ':') continue;
        seen_ifaces++;
        char if_dir[PATH_MAX];
        if (snprintf(if_dir, sizeof(if_dir), "%s/%s", dev_dir, name) >= (int)sizeof(if_dir))
            continue;
        DIR *idir = opendir(if_dir);
        if (!idir) continue;
        struct dirent *eent;
        while ((eent = readdir(idir)) != NULL) {
            if (strncmp(eent->d_name, "ep_", 3) != 0 || strlen(eent->d_name) != 5) continue;
            char ep_path[PATH_MAX];
            unsigned addr = (unsigned)strtoul(eent->d_name + 3, NULL, 16);
            if (snprintf(ep_path, sizeof(ep_path), "%s/%s/bEndpointAddress", if_dir, eent->d_name) <
                    (int)sizeof(ep_path) &&
                read_sysfs_trimmed(ep_path, buf, sizeof(buf))) {
                addr = (unsigned)strtoul(buf, NULL, 16);
            }
            unsigned num = addr & 0x0fu;
            if (num == 0) continue;
            bool skip = false;
            if (snprintf(ep_path, sizeof(ep_path), "%s/%s/bmAttributes", if_dir, eent->d_name) <
                    (int)sizeof(ep_path) &&
                read_sysfs_trimmed(ep_path, buf, sizeof(buf))) {
                unsigned attr = (unsigned)strtoul(buf, NULL, 16);
                if ((attr & 3u) == YUSB_XFER_ISOC &&
                    snprintf(ep_path, sizeof(ep_path), "%s/%s/wMaxPacketSize", if_dir,
                             eent->d_name) < (int)sizeof(ep_path) &&
                    read_sysfs_trimmed(ep_path, buf, sizeof(buf))) {
                    unsigned mp = (unsigned)strtoul(buf, NULL, 16);
                    if (yusb_packet_size(mp) == 0) skip = true;
                }
            }
            if (skip) continue;
            if (addr & 0x80u) in_mask |= 1u << num;
            else out_mask |= 1u << num;
        }
        closedir(idir);
    }
    closedir(dir);

    unsigned nin = 0, nout = 0;
    for (unsigned n = 1; n < 16; ++n) {
        if (in_mask & (1u << n)) nin++;
        if (out_mask & (1u << n)) nout++;
    }
    unsigned ifc = seen_ifaces > declared_ifaces ? seen_ifaces : declared_ifaces;
    if (ifc > ch->ifaces) ch->ifaces = ifc;
    if (nin > ch->ep_in) ch->ep_in = nin;
    if (nout > ch->ep_out) ch->ep_out = nout;
}

static void count_config_resources(const yusb_config_t *cfg, unsigned *out_ifaces,
                                   unsigned *out_ep_in, unsigned *out_ep_out)
{
    unsigned in_mask = 0, out_mask = 0;
    for (unsigned a = 0; a < cfg->num_alts; ++a) {
        const yusb_alt_t *alt = &cfg->alts[a];
        for (unsigned i = 0; i < alt->num_endpoints; ++i) {
            const yusb_endpoint_t *e = yusb_alt_endpoint(cfg, alt, i);
            if (yusb_ep_type(e) == YUSB_XFER_ISOC && yusb_packet_size(e->max_packet) == 0)
                continue;
            unsigned num = yusb_ep_number(e);
            if (num == 0 || num >= 16) continue;
            if (yusb_ep_is_in(e)) in_mask |= 1u << num;
            else out_mask |= 1u << num;
        }
    }
    unsigned nin = 0, nout = 0;
    for (unsigned n = 1; n < 16; ++n) {
        if (in_mask & (1u << n)) nin++;
        if (out_mask & (1u << n)) nout++;
    }
    if (out_ifaces) *out_ifaces = cfg->num_interfaces;
    if (out_ep_in) *out_ep_in = nin;
    if (out_ep_out) *out_ep_out = nout;
}

static void write_json_str(FILE *f, const char *s)
{
    fputc('"', f);
    for (const unsigned char *p = (const unsigned char *)(s ? s : ""); *p; ++p) {
        switch (*p) {
        case '"': fputs("\\\"", f); break;
        case '\\': fputs("\\\\", f); break;
        case '\b': fputs("\\b", f); break;
        case '\f': fputs("\\f", f); break;
        case '\n': fputs("\\n", f); break;
        case '\r': fputs("\\r", f); break;
        case '\t': fputs("\\t", f); break;
        default:
            if (*p < 0x20u) fprintf(f, "\\u%04x", (unsigned)*p);
            else fputc((int)*p, f);
            break;
        }
    }
    fputc('"', f);
}

static void write_json_str_or_null(FILE *f, const char *s)
{
    if (!s || !*s) fputs("null", f);
    else write_json_str(f, s);
}

static void status_flush_locked(void)
{
    if (!status_file_path[0]) return;
    char tmp_path[PATH_MAX];
    int n = snprintf(tmp_path, sizeof(tmp_path), "%s.tmp.%ld", status_file_path, (long)getpid());
    if (n < 0 || (size_t)n >= sizeof(tmp_path)) {
        tlogf(LOG_WARNING, "status file path too long: %s", status_file_path);
        return;
    }
    int fd = open(tmp_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0) {
        tlogf(LOG_WARNING, "cannot open status temp file %s: %s", tmp_path, strerror(errno));
        return;
    }
    (void)fchmod(fd, 0644);
    FILE *f = fdopen(fd, "w");
    if (!f) {
        close(fd);
        unlink(tmp_path);
        return;
    }

    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    long long sec = (long long)ts.tv_sec;
    long usec = ts.tv_nsec / 1000L;
    if (usec < 0) usec = 0;

    fprintf(f, "{\"schema_version\":1,\"updated\":%lld.%06ld,\"roots\":{", sec, usec);
    bool first_root = true;
    for (size_t i = 0; i < STATUS_MAX_ROOTS; ++i) {
        const status_root_t *r = &status_roots[i];
        if (!r->used) continue;
        if (!first_root) fputc(',', f);
        first_root = false;
        write_json_str(f, r->busid);
        fputs(":{\"busid\":", f);
        write_json_str(f, r->busid);
        fputs(",\"root_busid\":", f);
        write_json_str(f, r->root_busid[0] ? r->root_busid : r->busid);
        fputs(",\"lane\":", f);
        if (r->lane >= 0) fprintf(f, "%d", r->lane);
        else fputs("null", f);
        fputs(",\"mode\":", f);
        write_json_str(f, r->mode[0] ? r->mode : "direct");
        fputs(",\"speed\":", f);
        write_json_str(f, r->speed[0] ? r->speed : "unknown");
        fprintf(f,
                ",\"active\":%s,\"devices\":%u,\"devices_max\":%u,\"omitted\":%u,"
                "\"ep_in\":%u,\"ep_in_max\":%u,\"ep_out\":%u,\"ep_out_max\":%u,"
                "\"ifaces\":%u,\"ifaces_max\":%u,\"config_bytes\":%zu,\"config_bytes_max\":%zu,"
                "\"err_code\":",
                r->active ? "true" : "false", r->devices, r->devices_max, r->omitted,
                r->ep_in, r->ep_in_max, r->ep_out, r->ep_out_max,
                r->ifaces, r->ifaces_max, r->config_bytes, r->config_bytes_max);
        write_json_str_or_null(f, r->err_code);
        fputs(",\"error\":", f);
        write_json_str_or_null(f, r->error);
        fputs(",\"children\":[", f);
        for (size_t c = 0; c < r->nchildren; ++c) {
            const status_child_t *ch = &r->children[c];
            if (c) fputc(',', f);
            fputs("{\"busid\":", f);
            write_json_str(f, ch->busid);
            fputs(",\"vendor\":", f);
            write_json_str(f, ch->vendor);
            fputs(",\"product\":", f);
            write_json_str(f, ch->product);
            fputs(",\"speed\":", f);
            write_json_str(f, ch->speed[0] ? ch->speed : "unknown");
            fputs(",\"status\":", f);
            write_json_str(f, ch->status[0] ? ch->status : "included");
            fprintf(f, ",\"ifaces\":%u,\"ep_in\":%u,\"ep_out\":%u,\"err_code\":",
                    ch->ifaces, ch->ep_in, ch->ep_out);
            write_json_str_or_null(f, ch->err_code);
            fputs(",\"reason\":", f);
            write_json_str_or_null(f, ch->reason);
            fputc('}', f);
        }
        fputs("]}", f);
    }
    fputs("},\"hubs\":{", f);
    bool first_hub = true;
    for (size_t i = 0; i < STATUS_MAX_HUBS; ++i) {
        const status_hub_t *h = &status_hubs[i];
        if (!h->used) continue;
        if (!first_hub) fputc(',', f);
        first_hub = false;
        write_json_str(f, h->root_busid);
        fprintf(f, ":{\"lanes_needed\":%u,\"children\":[", h->lanes_needed);
        for (size_t c = 0; c < h->nchildren; ++c) {
            const status_hub_child_t *ch = &h->children[c];
            if (c) fputc(',', f);
            fputs("{\"busid\":", f);
            write_json_str(f, ch->busid);
            fputs(",\"lane\":", f);
            if (ch->lane >= 0) fprintf(f, "%d", ch->lane);
            else fputs("null", f);
            fputs(",\"vendor\":", f);
            write_json_str(f, ch->vendor);
            fputs(",\"product\":", f);
            write_json_str(f, ch->product);
            fputs(",\"speed\":", f);
            write_json_str(f, ch->speed[0] ? ch->speed : "unknown");
            fprintf(f, ",\"ifaces\":%u,\"ep_in\":%u,\"ep_out\":%u,\"err_code\":",
                    ch->ifaces, ch->ep_in, ch->ep_out);
            write_json_str_or_null(f, ch->err_code);
            fputs(",\"reason\":", f);
            write_json_str_or_null(f, ch->reason);
            fputs(",\"spill_err_code\":", f);
            write_json_str_or_null(f, ch->spill_err_code);
            fputs(",\"spill_reason\":", f);
            write_json_str_or_null(f, ch->spill_reason);
            fputc('}', f);
        }
        fputs("]}", f);
    }
    fputs("}}\n", f);

    bool ok = !ferror(f) && fclose(f) == 0;
    if (!ok) {
        unlink(tmp_path);
        tlogf(LOG_WARNING, "failed writing status temp file %s", tmp_path);
        return;
    }
    if (rename(tmp_path, status_file_path) != 0) {
        tlogf(LOG_WARNING, "failed renaming status file %s -> %s: %s",
              tmp_path, status_file_path, strerror(errno));
        unlink(tmp_path);
    }
}

static void status_init_file(void)
{
    if (!status_file_path[0]) return;
    pthread_mutex_lock(&status_lock);
    status_flush_locked();
    pthread_mutex_unlock(&status_lock);
}

static uint64_t status_publish(const status_root_t *root)
{
    if (!status_file_path[0] || !root || !root->busid[0]) return 0;
    pthread_mutex_lock(&status_lock);
    size_t slot = STATUS_MAX_ROOTS;
    for (size_t i = 0; i < STATUS_MAX_ROOTS; ++i) {
        if (status_roots[i].used && !strcmp(status_roots[i].busid, root->busid)) {
            slot = i;
            break;
        }
        if (!status_roots[i].used && slot == STATUS_MAX_ROOTS) slot = i;
    }
    if (slot == STATUS_MAX_ROOTS) slot = 0;
    uint64_t sid = ++status_next_sid;
    status_roots[slot] = *root;
    status_roots[slot].used = true;
    status_roots[slot].session_id = sid;
    status_flush_locked();
    pthread_mutex_unlock(&status_lock);
    return sid;
}

static void status_mark_inactive(const char *busid, uint64_t sid)
{
    if (!status_file_path[0] || !busid || !*busid || !sid) return;
    pthread_mutex_lock(&status_lock);
    for (size_t i = 0; i < STATUS_MAX_ROOTS; ++i) {
        if (status_roots[i].used && status_roots[i].session_id == sid &&
            !strcmp(status_roots[i].busid, busid)) {
            status_roots[i].active = false;
            status_flush_locked();
            break;
        }
    }
    pthread_mutex_unlock(&status_lock);
}

static void status_mark_all_inactive(void)
{
    if (!status_file_path[0]) return;
    pthread_mutex_lock(&status_lock);
    for (size_t i = 0; i < STATUS_MAX_ROOTS; ++i) {
        if (status_roots[i].used) status_roots[i].active = false;
    }
    status_flush_locked();
    pthread_mutex_unlock(&status_lock);
}

static void status_publish_hub(const status_hub_t *hub)
{
    if (!status_file_path[0] || !hub || !hub->root_busid[0]) return;
    pthread_mutex_lock(&status_lock);
    size_t slot = STATUS_MAX_HUBS;
    for (size_t i = 0; i < STATUS_MAX_HUBS; ++i) {
        if (status_hubs[i].used && !strcmp(status_hubs[i].root_busid, hub->root_busid)) {
            slot = i;
            break;
        }
        if (!status_hubs[i].used && slot == STATUS_MAX_HUBS) slot = i;
    }
    if (slot == STATUS_MAX_HUBS) slot = 0;
    status_hubs[slot] = *hub;
    status_hubs[slot].used = true;
    status_flush_locked();
    pthread_mutex_unlock(&status_lock);
}

static void status_root_init(status_root_t *st, const char *busid, const char *root_busid,
                             int lane, const char *mode, unsigned devices_max)
{
    memset(st, 0, sizeof(*st));
    snprintf(st->busid, sizeof(st->busid), "%s", busid ? busid : "");
    snprintf(st->root_busid, sizeof(st->root_busid), "%s",
             (root_busid && *root_busid) ? root_busid : (busid ? busid : ""));
    st->lane = lane;
    snprintf(st->mode, sizeof(st->mode), "%s", mode ? mode : "direct");
    snprintf(st->speed, sizeof(st->speed), "unknown");
    st->devices_max = devices_max;
    st->ep_in_max = HMUX_MAX_EP_PER_DIR;
    st->ep_out_max = HMUX_MAX_EP_PER_DIR;
    st->ifaces_max = HMUX_MAX_IFACES;
    st->config_bytes_max = HMUX_MAX_CONFIG_RAW;
}

static void status_set_first_error(status_root_t *st, const char *err_code,
                                   const char *fmt, ...)
{
    if (st->err_code[0] || st->error[0]) return;
    va_list args;
    va_start(args, fmt);
    vsnprintf(st->error, sizeof(st->error), fmt, args);
    va_end(args);
    const char *code = (err_code && *err_code) ? err_code : classify_err_code(st->error);
    if (code) snprintf(st->err_code, sizeof(st->err_code), "%s", code);
}

/* --- connection abstraction (TLS 1.3 or plain TCP) ----------------------- */

typedef struct {
    int fd;
    SSL *ssl;
} conn_t;

static bool conn_has_buffered(const conn_t *c)
{
    return c->ssl && SSL_pending(c->ssl) > 0;
}

static int poll_one(int fd, short ev, int timeout_ms)
{
    struct pollfd pfd[2] = {{fd, ev, 0}, {stop_pipe[0], POLLIN, 0}};
    for (;;) {
        int r = poll(pfd, 2, timeout_ms);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return r;
        if (pfd[1].revents) return -2; /* stop requested */
        return 1;
    }
}

static int conn_read_exact(conn_t *c, uint8_t *buf, size_t n, int timeout_ms)
{
    size_t got = 0;
    uint64_t deadline = timeout_ms > 0 ? now_ms() + (uint64_t)timeout_ms : 0;
    while (got < n) {
        if (stopping()) return -1;
        int wait = -1;
        if (deadline) {
            uint64_t t = now_ms();
            if (t >= deadline) return -1;
            wait = (int)(deadline - t);
        }
        if (c->ssl) {
            int want = (n - got) > (size_t)INT_MAX ? INT_MAX : (int)(n - got);
            int r = SSL_read(c->ssl, buf + got, want);
            if (r > 0) { got += (size_t)r; continue; }
            int serr = SSL_get_error(c->ssl, r);
            if (serr == SSL_ERROR_WANT_READ) {
                if (poll_one(c->fd, POLLIN, wait) != 1) return -1;
                continue;
            }
            if (serr == SSL_ERROR_WANT_WRITE) {
                if (poll_one(c->fd, POLLOUT, wait) != 1) return -1;
                continue;
            }
            return -1;
        }
        if (poll_one(c->fd, POLLIN, wait) != 1) return -1;
        ssize_t r = recv(c->fd, buf + got, n - got, 0);
        if (r < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (r <= 0) return -1;
        got += (size_t)r;
    }
    return 0;
}

static int conn_write_all(conn_t *c, const uint8_t *buf, size_t n)
{
    size_t sent = 0;
    while (sent < n) {
        if (stopping()) return -1;
        if (c->ssl) {
            int want = (n - sent) > (size_t)INT_MAX ? INT_MAX : (int)(n - sent);
            int w = SSL_write(c->ssl, buf + sent, want);
            if (w > 0) { sent += (size_t)w; continue; }
            int serr = SSL_get_error(c->ssl, w);
            if (serr == SSL_ERROR_WANT_WRITE) {
                if (poll_one(c->fd, POLLOUT, 5000) != 1) return -1;
                continue;
            }
            if (serr == SSL_ERROR_WANT_READ) {
                if (poll_one(c->fd, POLLIN, 5000) != 1) return -1;
                continue;
            }
            return -1;
        }
        ssize_t w = send(c->fd, buf + sent, n - sent, MSG_NOSIGNAL);
        if (w > 0) { sent += (size_t)w; continue; }
        if (w < 0 && errno == EINTR) continue;
        if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (poll_one(c->fd, POLLOUT, 5000) != 1) return -1;
            continue;
        }
        return -1;
    }
    return 0;
}

static int fd_read_exact(int fd, uint8_t *buf, size_t n, int timeout_ms)
{
    conn_t c = {fd, NULL};
    return conn_read_exact(&c, buf, n, timeout_ms);
}

static int fd_write_all(int fd, const uint8_t *buf, size_t n)
{
    conn_t c = {fd, NULL};
    return conn_write_all(&c, buf, n);
}

static void set_tcp_opts(int fd)
{
    int one = 1, idle = 2, intvl = 1, cnt = 3;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof(cnt));
}

static int connect_upstream(const char *host, uint16_t port)
{
    char port_s[8];
    snprintf(port_s, sizeof(port_s), "%u", port);
    struct addrinfo hints = {.ai_family = AF_UNSPEC, .ai_socktype = SOCK_STREAM}, *res = NULL;
    if (getaddrinfo(host, port_s, &hints, &res) != 0 || !res) return -1;
    int fd = -1;
    for (struct addrinfo *ai = res; ai; ai = ai->ai_next) {
        fd = socket(ai->ai_family, ai->ai_socktype | SOCK_CLOEXEC, ai->ai_protocol);
        if (fd < 0) continue;
        if (connect(fd, ai->ai_addr, ai->ai_addrlen) == 0) break;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd >= 0) set_tcp_opts(fd);
    return fd;
}

/* --- hub change tracking ------------------------------------------------- */

typedef struct {
    char sysfs[256];
    char up_host[128];
    uint16_t up_port;
    char root_busid[YUSB_BUSID_SIZE];
    bool sharded;
    bool is_direct;
    bool direct_present_at_start;
    unsigned lane;
    char active[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    size_t active_count;
    size_t total_found;
    char last_all[HMUX_MAX_DISCOVERED][YUSB_BUSID_SIZE];
    size_t last_all_count;
    unsigned diff_ticks;
    uint64_t next_check_ms;
} hub_watch_t;

static bool hub_lists_equal(const char a[][YUSB_BUSID_SIZE], size_t na,
                            const char b[][YUSB_BUSID_SIZE], size_t nb)
{
    if (na != nb) return false;
    for (size_t i = 0; i < na; ++i)
        if (strcmp(a[i], b[i]) != 0) return false;
    return true;
}

static bool hub_watch_changed(hub_watch_t *w);

/* --- Mode 1 & 3: bidirectional byte relay -------------------------------- */

static void relay_loop(conn_t *client, int up_fd, hub_watch_t *watch)
{
    int flags = fcntl(up_fd, F_GETFL, 0);
    if (flags >= 0) fcntl(up_fd, F_SETFL, flags | O_NONBLOCK);
    if (!client->ssl) {
        int cf = fcntl(client->fd, F_GETFL, 0);
        if (cf >= 0) fcntl(client->fd, F_SETFL, cf | O_NONBLOCK);
    }
    uint8_t c2u[16384], u2c[16384];
    size_t c2u_len = 0, c2u_off = 0, u2c_len = 0, u2c_off = 0;
    bool c_want_w_for_r = false, c_want_r_for_w = false;

    while (!stopping()) {
        if (watch && hub_watch_changed(watch)) {
            tlogf(LOG_INFO, "hub %s topology changed during relay; resetting session",
                  watch->root_busid);
            return;
        }
        bool progress = false;
        /* Drain client -> upstream buffer */
        while (c2u_off < c2u_len) {
            ssize_t w = send(up_fd, c2u + c2u_off, c2u_len - c2u_off, MSG_NOSIGNAL);
            if (w > 0) { c2u_off += (size_t)w; progress = true; continue; }
            if (w < 0 && errno == EINTR) continue;
            if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
            return;
        }
        if (c2u_off == c2u_len) c2u_off = c2u_len = 0;

        /* Drain upstream -> client buffer */
        c_want_r_for_w = false;
        while (u2c_off < u2c_len) {
            if (client->ssl) {
                int w = SSL_write(client->ssl, u2c + u2c_off, (int)(u2c_len - u2c_off));
                if (w > 0) { u2c_off += (size_t)w; progress = true; continue; }
                int serr = SSL_get_error(client->ssl, w);
                if (serr == SSL_ERROR_WANT_WRITE) break;
                if (serr == SSL_ERROR_WANT_READ) { c_want_r_for_w = true; break; }
                return;
            } else {
                ssize_t w = send(client->fd, u2c + u2c_off, u2c_len - u2c_off, MSG_NOSIGNAL);
                if (w > 0) { u2c_off += (size_t)w; progress = true; continue; }
                if (w < 0 && errno == EINTR) continue;
                if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
                return;
            }
        }
        if (u2c_off == u2c_len) u2c_off = u2c_len = 0;

        /* Read client -> buffer */
        c_want_w_for_r = false;
        if (c2u_len == 0) {
            if (client->ssl) {
                int r = SSL_read(client->ssl, c2u, (int)sizeof(c2u));
                if (r > 0) { c2u_len = (size_t)r; progress = true; }
                else {
                    int serr = SSL_get_error(client->ssl, r);
                    if (serr == SSL_ERROR_WANT_WRITE) c_want_w_for_r = true;
                    else if (serr != SSL_ERROR_WANT_READ) return;
                }
            } else {
                ssize_t r = recv(client->fd, c2u, sizeof(c2u), 0);
                if (r > 0) { c2u_len = (size_t)r; progress = true; }
                else if (r == 0) return;
                else if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) return;
            }
        }

        /* Read upstream -> buffer */
        if (u2c_len == 0) {
            ssize_t r = recv(up_fd, u2c, sizeof(u2c), 0);
            if (r > 0) { u2c_len = (size_t)r; progress = true; }
            else if (r == 0) return;
            else if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) return;
        }

        if (progress || (c2u_len == 0 && conn_has_buffered(client))) continue;

        short cev = 0, uev = 0;
        if (c2u_len == 0 || c_want_r_for_w) cev |= POLLIN;
        if (u2c_len > 0 || c_want_w_for_r) cev |= POLLOUT;
        if (u2c_len == 0) uev |= POLLIN;
        if (c2u_len > 0) uev |= POLLOUT;
        struct pollfd pfd[3] = {
            {client->fd, cev, 0}, {up_fd, uev, 0}, {stop_pipe[0], POLLIN, 0}
        };
        int r = poll(pfd, 3, watch ? (int)HUB_POLL_MS : 1000);
        if (r < 0 && errno != EINTR) return;
        if (r > 0 && pfd[2].revents) return;
    }
}

/* --- Mode 4: USB 2.0 IAD Composite Hub Multiplexer ----------------------- */

typedef struct {
    int fd;
    char busid[YUSB_BUSID_SIZE];
    yusb_device_info_t info;
    uint32_t devid;
    uint32_t next_seq;
    uint8_t cfg_raw[4096];
    size_t cfg_len;
    yusb_device_desc_t dev_desc;
    yusb_config_t cfg;
} mux_child_t;

typedef struct {
    bool used;
    bool is_unlink;
    uint8_t child;
    uint8_t dir;
    uint16_t iso_packets;
    uint32_t child_seq;
    uint32_t client_seq;
    uint32_t victim_child_seq; /* is_unlink: target child seqnum */
    int8_t fanout_idx;         /* -1 if normal; 0..MUX_MAX_FANOUT-1 if fanout */
} mux_pending_t;

typedef struct {
    bool used;
    uint32_t client_seq;
    uint8_t remaining;
    int32_t status;
    bool is_set_config;
    uint8_t new_config;
} mux_fanout_t;

/* Synchronous control IN fetch from one child during composite open. */
static int child_control_in(mux_child_t *ch, const yusb_setup_t *setup,
                            uint8_t *out, size_t cap, size_t *out_len)
{
    uint8_t sraw[8];
    yusb_setup_pack(setup, sraw);
    uint32_t seq = ++ch->next_seq;
    yusb_usbip_hdr_t req = yusb_cmd_submit(seq, ch->devid, YUSB_USBIP_DIR_IN, 0,
                                           YUSB_URB_DIR_IN, setup->length, 0, sraw);
    uint8_t raw[YUSB_USBIP_HEADER_SIZE];
    yusb_usbip_encode(&req, raw);
    if (fd_write_all(ch->fd, raw, sizeof(raw)) != 0) return -1;
    if (fd_read_exact(ch->fd, raw, sizeof(raw), 5000) != 0) return -1;
    yusb_usbip_hdr_t rep;
    if (yusb_usbip_decode(raw, &rep) != YUSB_OK || rep.command != YUSB_RET_SUBMIT ||
        rep.seqnum != seq || rep.actual_length > cap)
        return -1;
    if (rep.actual_length && fd_read_exact(ch->fd, out, rep.actual_length, 5000) != 0) return -1;
    if (rep.status != 0) return -1;
    *out_len = rep.actual_length;
    return 0;
}

/* Open an upstream USB/IP socket and complete OP_REQ_IMPORT / OP_REP_IMPORT.
 * Returns >= 0 (connected fd) on status == 0; -2 if upstream answered with
 * non-zero status (with rep_op filled); -1 on transport/protocol error. */
static int open_upstream_import(const char *up_host, uint16_t up_port, const char *busid,
                                bool retry_refused, uint8_t rep_op[YUSB_OP_HEADER_SIZE],
                                uint32_t *out_rstatus, char *why, size_t cap)
{
    unsigned max_attempts = retry_refused ? SHARD_IMPORT_RETRIES : 1u;
    for (unsigned attempt = 0; attempt < max_attempts; ++attempt) {
        int fd = connect_upstream(up_host, up_port);
        if (fd < 0) {
            snprintf(why, cap, "connect upstream failed");
            return -1;
        }
        uint8_t req[YUSB_REQ_IMPORT_SIZE];
        if (yusb_req_import_encode(busid, req) != YUSB_OK ||
            fd_write_all(fd, req, sizeof(req)) != 0) {
            snprintf(why, cap, "OP_REQ_IMPORT send failed");
            close(fd);
            return -1;
        }
        uint16_t rcode = 0;
        uint32_t rstatus = 1;
        if (fd_read_exact(fd, rep_op, YUSB_OP_HEADER_SIZE, 5000) != 0 ||
            yusb_op_decode(rep_op, &rcode, &rstatus) != YUSB_OK ||
            rcode != YUSB_OP_REP_IMPORT) {
            snprintf(why, cap, "OP_REP_IMPORT failed");
            close(fd);
            return -1;
        }
        if (out_rstatus) *out_rstatus = rstatus;
        if (rstatus == 0) return fd;
        close(fd);
        if (retry_refused && attempt + 1u < max_attempts && !stopping()) {
            struct pollfd sp = {stop_pipe[0], POLLIN, 0};
            (void)poll(&sp, 1, (int)SHARD_IMPORT_RETRY_MS);
            continue;
        }
        snprintf(why, cap, "OP_REP_IMPORT refused");
        return -2;
    }
    snprintf(why, cap, "OP_REP_IMPORT refused");
    return -2;
}

static int child_open_and_fetch_ex(const char *up_host, uint16_t up_port, const char *busid,
                                   mux_child_t *ch, bool retry_refused, char *why, size_t cap)
{
    memset(ch, 0, sizeof(*ch));
    ch->fd = -1;
    snprintf(ch->busid, sizeof(ch->busid), "%.*s", (int)(sizeof(ch->busid) - 1), busid);
    uint8_t ophdr[YUSB_OP_HEADER_SIZE];
    uint32_t rstatus = 0;
    ch->fd = open_upstream_import(up_host, up_port, busid, retry_refused, ophdr, &rstatus,
                                  why, cap);
    if (ch->fd < 0) return -1;
    uint8_t dinfo[YUSB_DEVICE_INFO_SIZE];
    if (fd_read_exact(ch->fd, dinfo, sizeof(dinfo), 5000) != 0 ||
        yusb_device_info_decode(dinfo, &ch->info) != YUSB_OK) {
        snprintf(why, cap, "device info decode failed");
        goto fail;
    }
    ch->devid = yusb_devid(&ch->info);

    /* Fetch Device Descriptor (18B) */
    uint8_t ddesc[18];
    size_t dlen = 0;
    yusb_setup_t s = yusb_get_descriptor(YUSB_DT_DEVICE, 0, 18, 0, 0);
    if (child_control_in(ch, &s, ddesc, sizeof(ddesc), &dlen) != 0 ||
        yusb_parse_device(ddesc, dlen, &ch->dev_desc, why, cap) != YUSB_OK) {
        if (!why[0]) snprintf(why, cap, "device descriptor fetch failed");
        goto fail;
    }
    /* Fetch Configuration 0 header (9B) then full configuration */
    uint8_t chead[9];
    size_t clen = 0;
    s = yusb_get_descriptor(YUSB_DT_CONFIG, 0, 9, 0, 0);
    if (child_control_in(ch, &s, chead, sizeof(chead), &clen) != 0 || clen < 9) {
        snprintf(why, cap, "config header fetch failed");
        goto fail;
    }
    uint16_t total = (uint16_t)(chead[2] | (chead[3] << 8));
    if (total < 9 || total > sizeof(ch->cfg_raw)) {
        snprintf(why, cap, "config wTotalLength %u out of range", total);
        goto fail;
    }
    s = yusb_get_descriptor(YUSB_DT_CONFIG, 0, total, 0, 0);
    if (child_control_in(ch, &s, ch->cfg_raw, sizeof(ch->cfg_raw), &ch->cfg_len) != 0 ||
        ch->cfg_len != total ||
        yusb_parse_config(ch->cfg_raw, ch->cfg_len, &ch->cfg, why, cap) != YUSB_OK) {
        if (!why[0]) snprintf(why, cap, "config descriptor fetch failed");
        goto fail;
    }
    return 0;
fail:
    if (ch->fd >= 0) close(ch->fd);
    ch->fd = -1;
    return -1;
}

static int child_open_and_fetch(const char *up_host, uint16_t up_port, const char *busid,
                                mux_child_t *ch, char *why, size_t cap)
{
    return child_open_and_fetch_ex(up_host, up_port, busid, ch, false, why, cap);
}

/* --- Multi-lane hub coordinator & shard-aware watch (ADR 0039) ----------- */

typedef struct {
    char id_vendor[16];
    char id_product[16];
    char devnum[16];
    bool has_stat;
    dev_t st_dev;
    ino_t st_ino;
} leaf_sysfs_id_t;

typedef struct {
    bool valid;
    char busid[YUSB_BUSID_SIZE];
    leaf_sysfs_id_t id;
    hmux_child_in_t profile;
    uint8_t cfg_buf[HMUX_MAX_CONFIG_RAW];
} hub_leaf_cache_t;

typedef struct {
    bool used;
    char root_busid[YUSB_BUSID_SIZE];
    bool lane_active[HMUX_MAX_SHARDS];
    uint64_t lane_sid[HMUX_MAX_SHARDS];
    char lane_children[HMUX_MAX_SHARDS][HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    size_t lane_nchildren[HMUX_MAX_SHARDS];
    hub_leaf_cache_t *cache;
} hub_coord_t;

typedef struct {
    bool is_hub;
    char all_leaves[HMUX_MAX_DISCOVERED][YUSB_BUSID_SIZE];
    size_t n_all;
    char lane_leaves[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    size_t n_lane;
    bool any_probe_failed;
    status_hub_t hub_snap;
} hub_plan_result_t;

static pthread_mutex_t hub_lock = PTHREAD_MUTEX_INITIALIZER;
static hub_coord_t hub_coords[HUB_MAX_COORDS];
static uint64_t hub_next_lane_sid;

static void read_leaf_sysfs_id(const char *sysfs_dir, const char *busid, leaf_sysfs_id_t *out)
{
    memset(out, 0, sizeof(*out));
    if (!sysfs_dir || !*sysfs_dir || !busid || !*busid) return;
    char dev_dir[PATH_MAX], path[PATH_MAX];
    if (snprintf(dev_dir, sizeof(dev_dir), "%s/%s", sysfs_dir, busid) >= (int)sizeof(dev_dir))
        return;
    struct stat st;
    if (stat(dev_dir, &st) == 0) {
        out->has_stat = true;
        out->st_dev = st.st_dev;
        out->st_ino = st.st_ino;
    }
    if (snprintf(path, sizeof(path), "%s/idVendor", dev_dir) < (int)sizeof(path))
        read_sysfs_trimmed(path, out->id_vendor, sizeof(out->id_vendor));
    if (snprintf(path, sizeof(path), "%s/idProduct", dev_dir) < (int)sizeof(path))
        read_sysfs_trimmed(path, out->id_product, sizeof(out->id_product));
    if (snprintf(path, sizeof(path), "%s/devnum", dev_dir) < (int)sizeof(path))
        read_sysfs_trimmed(path, out->devnum, sizeof(out->devnum));
}

static bool leaf_sysfs_id_equal(const leaf_sysfs_id_t *a, const leaf_sysfs_id_t *b)
{
    return a->has_stat == b->has_stat && a->st_dev == b->st_dev && a->st_ino == b->st_ino &&
           strcmp(a->id_vendor, b->id_vendor) == 0 &&
           strcmp(a->id_product, b->id_product) == 0 &&
           strcmp(a->devnum, b->devnum) == 0;
}

static hub_coord_t *hub_coord_get_locked(const char *root_busid)
{
    hub_coord_t *empty_slot = NULL;
    for (size_t i = 0; i < HUB_MAX_COORDS; ++i) {
        if (hub_coords[i].used && !strcmp(hub_coords[i].root_busid, root_busid))
            return &hub_coords[i];
        if (!hub_coords[i].used && !empty_slot) empty_slot = &hub_coords[i];
    }
    if (!empty_slot) return NULL;
    memset(empty_slot, 0, sizeof(*empty_slot));
    empty_slot->used = true;
    snprintf(empty_slot->root_busid, sizeof(empty_slot->root_busid), "%s", root_busid);
    return empty_slot;
}

static uint64_t hub_coord_claim_lane_locked(hub_coord_t *coord, unsigned lane,
                                            const char leaves[][YUSB_BUSID_SIZE], size_t nleaves)
{
    if (!coord || lane >= HMUX_MAX_SHARDS) return 0;
    if (nleaves > HMUX_MAX_CHILDREN) nleaves = HMUX_MAX_CHILDREN;
    uint64_t lsid = ++hub_next_lane_sid;
    coord->lane_active[lane] = true;
    coord->lane_sid[lane] = lsid;
    coord->lane_nchildren[lane] = nleaves;
    for (size_t i = 0; i < nleaves; ++i)
        memcpy(coord->lane_children[lane][i], leaves[i], YUSB_BUSID_SIZE);
    return lsid;
}

static void hub_coord_release_lane(const char *root_busid, unsigned lane, uint64_t lsid)
{
    if (!root_busid || !*root_busid || !lsid || lane >= HMUX_MAX_SHARDS) return;
    pthread_mutex_lock(&hub_lock);
    for (size_t i = 0; i < HUB_MAX_COORDS; ++i) {
        if (hub_coords[i].used && !strcmp(hub_coords[i].root_busid, root_busid)) {
            if (hub_coords[i].lane_active[lane] && hub_coords[i].lane_sid[lane] == lsid) {
                hub_coords[i].lane_active[lane] = false;
                hub_coords[i].lane_sid[lane] = 0;
                hub_coords[i].lane_nchildren[lane] = 0;
            }
            break;
        }
    }
    pthread_mutex_unlock(&hub_lock);
}

static void hub_coord_cleanup(void)
{
    pthread_mutex_lock(&hub_lock);
    for (size_t i = 0; i < HUB_MAX_COORDS; ++i) {
        free(hub_coords[i].cache);
        hub_coords[i].cache = NULL;
    }
    pthread_mutex_unlock(&hub_lock);
}

static void hub_cache_store_locked(hub_coord_t *coord, const char *busid,
                                   const leaf_sysfs_id_t *id, const hmux_child_in_t *in,
                                   const uint8_t *cfg_src)
{
    if (!coord || !coord->cache || !in || !cfg_src || in->cfg_len > HMUX_MAX_CONFIG_RAW) return;
    hub_leaf_cache_t *slot = NULL;
    for (size_t i = 0; i < HUB_CACHE_SIZE; ++i) {
        if (coord->cache[i].valid && !strcmp(coord->cache[i].busid, busid)) {
            slot = &coord->cache[i];
            break;
        }
        if (!coord->cache[i].valid && !slot) slot = &coord->cache[i];
    }
    if (!slot) slot = &coord->cache[0];
    slot->valid = true;
    snprintf(slot->busid, sizeof(slot->busid), "%s", busid);
    slot->id = *id;
    slot->profile = *in;
    memcpy(slot->cfg_buf, cfg_src, in->cfg_len);
    slot->profile.cfg_raw = slot->cfg_buf;
}

static bool busid_in_list(const char list[][YUSB_BUSID_SIZE], size_t n, const char *busid)
{
    for (size_t i = 0; i < n; ++i)
        if (!strcmp(list[i], busid)) return true;
    return false;
}

/* Plan shards for `coord->root_busid` under `hub_lock`. Populates `res`. */
static void hub_plan_for_root_locked(hub_coord_t *coord, const char *sysfs,
                                     const char *up_host, uint16_t up_port,
                                     unsigned my_lane, bool pin_self,
                                     hub_plan_result_t *res)
{
    memset(res, 0, sizeof(*res));
    res->n_all = hmux_scan_hub_ex(sysfs, coord->root_busid, res->all_leaves,
                                  HMUX_MAX_DISCOVERED, &res->is_hub, NULL, 0, NULL);
    if (!res->is_hub) return;

    if (!coord->cache) coord->cache = calloc(HUB_CACHE_SIZE, sizeof(*coord->cache));
    if (coord->cache) {
        for (size_t i = 0; i < HUB_CACHE_SIZE; ++i) {
            if (coord->cache[i].valid &&
                !busid_in_list(res->all_leaves, res->n_all, coord->cache[i].busid)) {
                coord->cache[i].valid = false;
            }
        }
    }

    int8_t pinned[HMUX_MAX_DISCOVERED];
    for (size_t i = 0; i < HMUX_MAX_DISCOVERED; ++i) pinned[i] = HMUX_LANE_UNASSIGNED;
    for (unsigned l = 0; l < HMUX_MAX_SHARDS; ++l) {
        if (!coord->lane_active[l]) continue;
        if (!pin_self && l == my_lane) continue;
        for (size_t k = 0; k < coord->lane_nchildren[l]; ++k) {
            for (size_t i = 0; i < res->n_all; ++i) {
                if (pinned[i] == HMUX_LANE_UNASSIGNED &&
                    !strcmp(res->all_leaves[i], coord->lane_children[l][k])) {
                    pinned[i] = (int8_t)l;
                    break;
                }
            }
        }
    }

    hmux_child_in_t *children = calloc(HMUX_MAX_DISCOVERED, sizeof(*children));
    uint8_t (*cfg_bufs)[HMUX_MAX_CONFIG_RAW] =
        calloc(HMUX_MAX_DISCOVERED, HMUX_MAX_CONFIG_RAW);
    bool ready[HMUX_MAX_DISCOVERED];
    char fetch_why[HMUX_MAX_DISCOVERED][160];
    memset(ready, 0, sizeof(ready));
    memset(fetch_why, 0, sizeof(fetch_why));
    if (!children || !cfg_bufs) {
        free(children);
        free(cfg_bufs);
        res->any_probe_failed = true;
        return;
    }

    for (size_t i = 0; i < res->n_all; ++i) {
        const char *leaf = res->all_leaves[i];
        leaf_sysfs_id_t id;
        read_leaf_sysfs_id(sysfs, leaf, &id);

        /* (a) Valid cache hit */
        bool cached = false;
        if (coord->cache) {
            for (size_t c = 0; c < HUB_CACHE_SIZE; ++c) {
                if (!coord->cache[c].valid || strcmp(coord->cache[c].busid, leaf) != 0)
                    continue;
                if (leaf_sysfs_id_equal(&coord->cache[c].id, &id)) {
                    children[i] = coord->cache[c].profile;
                    memcpy(cfg_bufs[i], coord->cache[c].cfg_buf, coord->cache[c].profile.cfg_len);
                    children[i].cfg_raw = cfg_bufs[i];
                    ready[i] = true;
                    cached = true;
                } else {
                    coord->cache[c].valid = false;
                }
                break;
            }
        }
        if (cached) continue;

        /* (b) Direct sysfs binary descriptors (zero usbipd import) */
        if (hmux_read_sysfs_descriptors(sysfs, leaf, &children[i], cfg_bufs[i])) {
            hub_cache_store_locked(coord, leaf, &id, &children[i], cfg_bufs[i]);
            ready[i] = true;
            continue;
        }

        /* (c) One-shot usbipd probe ONLY if not currently owned by any active lane */
        if (pinned[i] != HMUX_LANE_UNASSIGNED) {
            snprintf(fetch_why[i], sizeof(fetch_why[i]),
                     "owned by active lane without cached descriptors");
            res->any_probe_failed = true;
            continue;
        }
        mux_child_t *probe = calloc(1, sizeof(*probe));
        if (!probe) {
            snprintf(fetch_why[i], sizeof(fetch_why[i]), "out of memory");
            res->any_probe_failed = true;
            continue;
        }
        if (child_open_and_fetch(up_host, up_port, leaf, probe,
                                 fetch_why[i], sizeof(fetch_why[i])) == 0) {
            close(probe->fd);
            probe->fd = -1;
            children[i].info = probe->info;
            children[i].dev_desc = probe->dev_desc;
            children[i].cfg = probe->cfg;
            children[i].cfg_len = probe->cfg_len;
            memcpy(cfg_bufs[i], probe->cfg_raw, probe->cfg_len);
            children[i].cfg_raw = cfg_bufs[i];
            hub_cache_store_locked(coord, leaf, &id, &children[i], cfg_bufs[i]);
            ready[i] = true;
        } else {
            res->any_probe_failed = true;
        }
        free(probe);
    }

    hmux_shard_plan_t plan;
    hmux_plan_shards(children, ready, pinned, res->n_all, HMUX_MAX_SHARDS, &plan);

    for (size_t i = 0; i < res->n_all; ++i) {
        if (plan.lane[i] == (int8_t)my_lane && res->n_lane < HMUX_MAX_CHILDREN)
            memcpy(res->lane_leaves[res->n_lane++], res->all_leaves[i], YUSB_BUSID_SIZE);
    }

    res->hub_snap.used = true;
    snprintf(res->hub_snap.root_busid, sizeof(res->hub_snap.root_busid), "%s", coord->root_busid);
    res->hub_snap.lanes_needed = plan.lanes_used;
    size_t nsnap = res->n_all < STATUS_MAX_CHILDREN ? res->n_all : STATUS_MAX_CHILDREN;
    res->hub_snap.nchildren = nsnap;
    for (size_t i = 0; i < nsnap; ++i) {
        status_hub_child_t *hc = &res->hub_snap.children[i];
        snprintf(hc->busid, sizeof(hc->busid), "%s", res->all_leaves[i]);
        hc->lane = plan.lane[i];
        if (ready[i]) {
            snprintf(hc->vendor, sizeof(hc->vendor), "%04x", children[i].info.vendor);
            snprintf(hc->product, sizeof(hc->product), "%04x", children[i].info.product);
            snprintf(hc->speed, sizeof(hc->speed), "%s", status_speed_name(children[i].info.speed));
            count_config_resources(&children[i].cfg, &hc->ifaces, &hc->ep_in, &hc->ep_out);
        } else {
            status_child_t tmp;
            memset(&tmp, 0, sizeof(tmp));
            snprintf(tmp.speed, sizeof(tmp.speed), "unknown");
            read_sysfs_child_meta(sysfs, res->all_leaves[i], &tmp);
            snprintf(hc->vendor, sizeof(hc->vendor), "%s", tmp.vendor);
            snprintf(hc->product, sizeof(hc->product), "%s", tmp.product);
            snprintf(hc->speed, sizeof(hc->speed), "%s", tmp.speed);
            hc->ifaces = tmp.ifaces;
            hc->ep_in = tmp.ep_in;
            hc->ep_out = tmp.ep_out;
        }
        if (plan.lane[i] == HMUX_LANE_UNASSIGNED) {
            const char *why = ready[i]
                ? plan.why[i]
                : (fetch_why[i][0] ? fetch_why[i] : "descriptor probe failed");
            snprintf(hc->reason, sizeof(hc->reason), "%.*s",
                     (int)(sizeof(hc->reason) - 1), why);
            const char *ec = classify_err_code(why);
            if (ec) snprintf(hc->err_code, sizeof(hc->err_code), "%s", ec);
        } else if (plan.why[i][0]) {
            snprintf(hc->spill_reason, sizeof(hc->spill_reason), "%.*s",
                     (int)(sizeof(hc->spill_reason) - 1), plan.why[i]);
            const char *sc = classify_err_code(plan.why[i]);
            if (sc) snprintf(hc->spill_err_code, sizeof(hc->spill_err_code), "%s", sc);
        }
    }

    free(children);
    free(cfg_bufs);
}

/* Returns true once hub topology has differed for HUB_DEBOUNCE_TICKS checks
 * (and for sharded hubs, once this lane's assigned leaf list actually changed). */
static bool hub_watch_changed(hub_watch_t *w)
{
    uint64_t t = now_ms();
    if (t < w->next_check_ms) return false;
    w->next_check_ms = t + HUB_POLL_MS;

    if (w->is_direct) {
        bool is_hub = false;
        (void)hmux_scan_hub_ex(w->sysfs, w->root_busid, NULL, 0, &is_hub, NULL, 0, NULL);
        bool still_present = true;
        if (w->direct_present_at_start) {
            char dev_dir[PATH_MAX];
            struct stat st;
            still_present =
                snprintf(dev_dir, sizeof(dev_dir), "%s/%s", w->sysfs, w->root_busid) <
                    (int)sizeof(dev_dir) &&
                stat(dev_dir, &st) == 0;
        }
        if (!is_hub && still_present) {
            w->diff_ticks = 0;
            return false;
        }
        return ++w->diff_ticks >= HUB_DEBOUNCE_TICKS;
    }

    if (!w->sharded) {
        char cur[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
        bool is_hub = false;
        size_t total = 0;
        size_t n = hmux_scan_hub_ex(w->sysfs, w->root_busid, cur, HMUX_MAX_CHILDREN,
                                    &is_hub, NULL, 0, &total);
        if (is_hub && total == w->total_found &&
            hub_lists_equal(w->active, w->active_count, cur, n)) {
            w->diff_ticks = 0;
            return false;
        }
        return ++w->diff_ticks >= HUB_DEBOUNCE_TICKS;
    }

    char cur_all[HMUX_MAX_DISCOVERED][YUSB_BUSID_SIZE];
    bool is_hub = false;
    size_t total = 0;
    size_t n_all = hmux_scan_hub_ex(w->sysfs, w->root_busid, cur_all,
                                    HMUX_MAX_DISCOVERED, &is_hub, NULL, 0, &total);
    if (is_hub && hub_lists_equal(w->last_all, w->last_all_count, cur_all, n_all)) {
        w->diff_ticks = 0;
        return false;
    }
    if (++w->diff_ticks < HUB_DEBOUNCE_TICKS) return false;
    if (!is_hub) return true;

    hub_plan_result_t *res = calloc(1, sizeof(*res));
    if (!res) return true;

    pthread_mutex_lock(&hub_lock);
    hub_coord_t *coord = hub_coord_get_locked(w->root_busid);
    if (coord) {
        hub_plan_for_root_locked(coord, w->sysfs, w->up_host, w->up_port,
                                 w->lane, true, res);
    }
    pthread_mutex_unlock(&hub_lock);

    if (!coord || !res->is_hub) {
        free(res);
        return true;
    }
    status_publish_hub(&res->hub_snap);

    bool changed = !hub_lists_equal(w->active, w->active_count,
                                    res->lane_leaves, res->n_lane);
    if (!changed) {
        if (!res->any_probe_failed) {
            w->last_all_count = res->n_all;
            for (size_t i = 0; i < res->n_all; ++i)
                memcpy(w->last_all[i], res->all_leaves[i], YUSB_BUSID_SIZE);
        }
        w->diff_ticks = 0;
    }
    free(res);
    return changed;
}

static int send_ret_submit_local(conn_t *client, uint32_t seq, int32_t status,
                                 const uint8_t *data, uint32_t len, uint16_t iso_packets)
{
    uint8_t raw[YUSB_USBIP_HEADER_SIZE];
    yusb_usbip_hdr_t h = iso_packets
        ? yusb_ret_submit_iso(seq, status, len, iso_packets, status ? (int32_t)iso_packets : 0)
        : yusb_ret_submit(seq, status, len);
    yusb_usbip_encode(&h, raw);
    if (conn_write_all(client, raw, sizeof(raw)) != 0) return -1;
    if (data && len && conn_write_all(client, data, len) != 0) return -1;
    if (iso_packets) {
        uint8_t d[YUSB_ISO_DESC_SIZE];
        yusb_iso_desc_t desc = {0, len, 0, status};
        yusb_iso_desc_encode(&desc, d);
        for (uint16_t k = 0; k < iso_packets; ++k)
            if (conn_write_all(client, d, sizeof(d)) != 0) return -1;
    }
    return 0;
}

static int send_ret_unlink_local(conn_t *client, uint32_t seq, int32_t status)
{
    uint8_t raw[YUSB_USBIP_HEADER_SIZE];
    yusb_usbip_hdr_t h = yusb_ret_unlink(seq, status);
    yusb_usbip_encode(&h, raw);
    return conn_write_all(client, raw, sizeof(raw));
}

typedef struct {
    char root_busid[YUSB_BUSID_SIZE];
    mux_child_t children[HMUX_MAX_CHILDREN];
    size_t nchildren;
    hmux_composite_t mux;
    mux_pending_t pending[MUX_MAX_PENDING];
    mux_pending_t tombs[MUX_MAX_TOMBS];
    unsigned tomb_next;
    mux_fanout_t fanouts[MUX_MAX_FANOUT];
    uint8_t current_config;
    uint8_t *xfer_buf;
    size_t xfer_cap;
    uint8_t iso_buf[MUX_MAX_ISO_BYTES];
} mux_session_t;

static uint8_t *mux_ensure_buf(mux_session_t *ms, size_t need)
{
    if (need <= ms->xfer_cap) return ms->xfer_buf;
    if (need > YUSB_MAX_TRANSFER) return NULL;
    uint8_t *p = realloc(ms->xfer_buf, need);
    if (!p) return NULL;
    ms->xfer_buf = p;
    ms->xfer_cap = need;
    return p;
}

static mux_pending_t *mux_alloc_pending(mux_session_t *ms)
{
    for (unsigned i = 0; i < MUX_MAX_PENDING; ++i)
        if (!ms->pending[i].used) {
            memset(&ms->pending[i], 0, sizeof(ms->pending[i]));
            ms->pending[i].used = true;
            ms->pending[i].fanout_idx = -1;
            return &ms->pending[i];
        }
    return NULL;
}

static mux_pending_t *mux_find_child(mux_session_t *ms, uint8_t child, uint32_t child_seq,
                                     bool want_unlink)
{
    for (unsigned i = 0; i < MUX_MAX_PENDING; ++i) {
        mux_pending_t *p = &ms->pending[i];
        if (p->used && p->child == child && p->child_seq == child_seq && p->is_unlink == want_unlink)
            return p;
    }
    return NULL;
}

static mux_pending_t *mux_find_tomb(mux_session_t *ms, uint8_t child, uint32_t child_seq)
{
    for (unsigned i = 0; i < MUX_MAX_TOMBS; ++i) {
        mux_pending_t *t = &ms->tombs[i];
        if (t->used && t->child == child && t->child_seq == child_seq) return t;
    }
    return NULL;
}

static void mux_add_tomb(mux_session_t *ms, const mux_pending_t *p)
{
    if (ms->tombs[ms->tomb_next].used) {
        tlogf(LOG_WARNING,
              "hub %s: MUX_MAX_TOMBS (%u) exhausted; overwriting live tombstone (child=%u seq=%u)",
              ms->root_busid, MUX_MAX_TOMBS,
              ms->tombs[ms->tomb_next].child, ms->tombs[ms->tomb_next].child_seq);
    }
    ms->tombs[ms->tomb_next] = *p;
    ms->tombs[ms->tomb_next].used = true;
    ms->tomb_next = (ms->tomb_next + 1u) % MUX_MAX_TOMBS;
}

static mux_pending_t *mux_find_client(mux_session_t *ms, uint32_t client_seq)
{
    for (unsigned i = 0; i < MUX_MAX_PENDING; ++i) {
        mux_pending_t *p = &ms->pending[i];
        if (p->used && !p->is_unlink && p->fanout_idx < 0 && p->client_seq == client_seq)
            return p;
    }
    return NULL;
}

static int mux_alloc_fanout(mux_session_t *ms)
{
    for (int i = 0; i < (int)MUX_MAX_FANOUT; ++i)
        if (!ms->fanouts[i].used) {
            memset(&ms->fanouts[i], 0, sizeof(ms->fanouts[i]));
            ms->fanouts[i].used = true;
            return i;
        }
    return -1;
}

static int mux_handle_client_msg(mux_session_t *ms, conn_t *client)
{
    uint8_t raw[YUSB_USBIP_HEADER_SIZE];
    if (conn_read_exact(client, raw, sizeof(raw), 5000) != 0) return -1;
    yusb_usbip_hdr_t h;
    if (yusb_usbip_decode(raw, &h) != YUSB_OK) return -1;

    if (h.command == YUSB_CMD_UNLINK) {
        mux_pending_t *victim = mux_find_client(ms, h.unlink_seqnum);
        if (!victim) return send_ret_unlink_local(client, h.seqnum, -YUSB_ENOENT);
        mux_pending_t *up = mux_alloc_pending(ms);
        if (!up) {
            tlogf(LOG_WARNING, "hub %s: MUX_MAX_PENDING (%u) exhausted during CMD_UNLINK",
                  ms->root_busid, MUX_MAX_PENDING);
            return send_ret_unlink_local(client, h.seqnum, -YUSB_ENOMEM);
        }
        mux_child_t *ch = &ms->children[victim->child];
        uint32_t cseq = ++ch->next_seq;
        up->is_unlink = true;
        up->child = victim->child;
        up->child_seq = cseq;
        up->client_seq = h.seqnum;
        up->victim_child_seq = victim->child_seq;
        up->dir = victim->dir;
        up->iso_packets = victim->iso_packets;
        yusb_usbip_hdr_t u = yusb_cmd_unlink(cseq, ch->devid, victim->child_seq);
        yusb_usbip_encode(&u, raw);
        return fd_write_all(ch->fd, raw, sizeof(raw));
    }
    if (h.command != YUSB_CMD_SUBMIT) return -1;

    uint16_t iso = 0;
    if (h.number_of_packets != YUSB_NON_ISO_PACKETS && h.number_of_packets > 0) {
        if (h.number_of_packets > YUSB_MAX_ISO_PACKETS) return -1;
        iso = (uint16_t)h.number_of_packets;
    }
    uint8_t *payload = NULL;
    if (h.direction == YUSB_USBIP_DIR_OUT && h.length > 0) {
        payload = mux_ensure_buf(ms, h.length);
        if (!payload || conn_read_exact(client, payload, h.length, 5000) != 0) return -1;
    }
    size_t iso_bytes = (size_t)iso * YUSB_ISO_DESC_SIZE;
    if (iso_bytes && conn_read_exact(client, ms->iso_buf, iso_bytes, 5000) != 0) return -1;

    /* Control endpoint (ep == 0) */
    if (h.ep == 0) {
        yusb_setup_t s = yusb_setup_unpack(h.setup);
        unsigned kind = yusb_setup_kind(&s);
        unsigned recip = yusb_setup_recipient(&s);
        bool is_in = yusb_setup_is_in(&s);

        /* Synthetic standard device-level requests */
        if (kind == YUSB_TYPE_STANDARD && recip == YUSB_RECIP_DEVICE) {
            if (s.request == YUSB_REQ_GET_DESCRIPTOR && is_in) {
                const uint8_t *data = NULL;
                size_t dlen = 0;
                if (!hmux_get_descriptor(&ms->mux, &s, &data, &dlen))
                    return send_ret_submit_local(client, h.seqnum, -YUSB_EPIPE, NULL, 0, 0);
                uint32_t reply_len = (uint32_t)(dlen < s.length ? dlen : s.length);
                return send_ret_submit_local(client, h.seqnum, 0, data, reply_len, 0);
            }
            if (s.request == YUSB_REQ_GET_CONFIGURATION && is_in) {
                uint8_t cfg = ms->current_config;
                return send_ret_submit_local(client, h.seqnum, 0, &cfg, s.length ? 1u : 0u, 0);
            }
            if (s.request == YUSB_REQ_GET_STATUS && is_in) {
                uint8_t st[2] = {0, 0};
                return send_ret_submit_local(client, h.seqnum, 0, st, s.length < 2 ? s.length : 2u, 0);
            }
            if (s.request == YUSB_REQ_SET_ADDRESS && !is_in) {
                return send_ret_submit_local(client, h.seqnum, 0, NULL, 0, 0);
            }
            if (s.request == YUSB_REQ_SET_CONFIGURATION && !is_in) {
                int fi = mux_alloc_fanout(ms);
                if (fi < 0) {
                    tlogf(LOG_WARNING,
                          "hub %s: MUX_MAX_FANOUT (%u) exhausted during SET_CONFIGURATION",
                          ms->root_busid, MUX_MAX_FANOUT);
                    return send_ret_submit_local(client, h.seqnum, -YUSB_ENOMEM, NULL, 0, 0);
                }
                mux_fanout_t *f = &ms->fanouts[fi];
                f->client_seq = h.seqnum;
                f->remaining = (uint8_t)ms->nchildren;
                f->status = 0;
                f->is_set_config = true;
                f->new_config = (uint8_t)(s.value ? 1u : 0u);
                for (size_t c = 0; c < ms->nchildren; ++c) {
                    mux_pending_t *p = mux_alloc_pending(ms);
                    if (!p) {
                        tlogf(LOG_WARNING,
                              "hub %s: MUX_MAX_PENDING (%u) exhausted during SET_CONFIGURATION "
                              "fanout; dropping session",
                              ms->root_busid, MUX_MAX_PENDING);
                        return -1;
                    }
                    mux_child_t *ch = &ms->children[c];
                    uint32_t cseq = ++ch->next_seq;
                    p->child = (uint8_t)c;
                    p->dir = YUSB_USBIP_DIR_OUT;
                    p->child_seq = cseq;
                    p->client_seq = h.seqnum;
                    p->fanout_idx = (int8_t)fi;
                    yusb_setup_t cs = s;
                    cs.value = s.value ? ms->mux.child_cfg_value[c] : 0;
                    uint8_t csraw[8];
                    yusb_setup_pack(&cs, csraw);
                    yusb_usbip_hdr_t out = yusb_cmd_submit(cseq, ch->devid, YUSB_USBIP_DIR_OUT,
                                                           0, 0, 0, 0, csraw);
                    yusb_usbip_encode(&out, raw);
                    if (fd_write_all(ch->fd, raw, sizeof(raw)) != 0) return -1;
                }
                return 0;
            }
            return send_ret_submit_local(client, h.seqnum, -YUSB_EPIPE, NULL, 0, 0);
        }

        /* Hub/Port Reset (Yoke sends SET_FEATURE(PORT_RESET) on host bus reset) */
        if (s.request_type == YUSB_RT_PORT && s.request == YUSB_REQ_SET_FEATURE &&
            s.value == YUSB_PORT_FEAT_RESET && s.length == 0) {
            int fi = mux_alloc_fanout(ms);
            if (fi < 0) {
                tlogf(LOG_WARNING,
                      "hub %s: MUX_MAX_FANOUT (%u) exhausted during PORT_RESET",
                      ms->root_busid, MUX_MAX_FANOUT);
                return send_ret_submit_local(client, h.seqnum, -YUSB_ENOMEM, NULL, 0, 0);
            }
            mux_fanout_t *f = &ms->fanouts[fi];
            f->client_seq = h.seqnum;
            f->remaining = (uint8_t)ms->nchildren;
            f->status = 0;
            f->is_set_config = false;
            for (size_t c = 0; c < ms->nchildren; ++c) {
                mux_pending_t *p = mux_alloc_pending(ms);
                if (!p) {
                    tlogf(LOG_WARNING,
                          "hub %s: MUX_MAX_PENDING (%u) exhausted during PORT_RESET fanout; "
                          "dropping session",
                          ms->root_busid, MUX_MAX_PENDING);
                    return -1;
                }
                mux_child_t *ch = &ms->children[c];
                uint32_t cseq = ++ch->next_seq;
                p->child = (uint8_t)c;
                p->dir = YUSB_USBIP_DIR_OUT;
                p->child_seq = cseq;
                p->client_seq = h.seqnum;
                p->fanout_idx = (int8_t)fi;
                yusb_usbip_hdr_t out = yusb_cmd_submit(cseq, ch->devid, YUSB_USBIP_DIR_OUT,
                                                       0, 0, 0, 0, h.setup);
                yusb_usbip_encode(&out, raw);
                if (fd_write_all(ch->fd, raw, sizeof(raw)) != 0) return -1;
            }
            return 0;
        }

        /* Interface- or endpoint-targeted control request: route to owning child */
        yusb_setup_t rewritten;
        int c = hmux_route_setup(&ms->mux, &s, &rewritten);
        if (c < 0) return send_ret_submit_local(client, h.seqnum, -YUSB_EPIPE, NULL, 0, 0);
        mux_pending_t *p = mux_alloc_pending(ms);
        if (!p) {
            tlogf(LOG_WARNING, "hub %s: MUX_MAX_PENDING (%u) exhausted on routed control URB",
                  ms->root_busid, MUX_MAX_PENDING);
            return send_ret_submit_local(client, h.seqnum, -YUSB_ENOMEM, NULL, 0, 0);
        }
        mux_child_t *ch = &ms->children[c];
        uint32_t cseq = ++ch->next_seq;
        p->child = (uint8_t)c;
        p->dir = (uint8_t)h.direction;
        p->child_seq = cseq;
        p->client_seq = h.seqnum;
        h.seqnum = cseq;
        h.devid = ch->devid;
        yusb_setup_pack(&rewritten, h.setup);
        yusb_usbip_encode(&h, raw);
        if (fd_write_all(ch->fd, raw, sizeof(raw)) != 0) return -1;
        if (h.direction == YUSB_USBIP_DIR_OUT && h.length > 0 &&
            fd_write_all(ch->fd, payload, h.length) != 0)
            return -1;
        return 0;
    }

    /* Data endpoint (ep 1..15): Bulk, Interrupt, or Isochronous */
    unsigned dir = h.direction ? 1u : 0u;
    if (h.ep >= 16u || !ms->mux.ep_map[dir][h.ep].valid)
        return send_ret_submit_local(client, h.seqnum, -YUSB_EPIPE, NULL, 0, iso);
    const hmux_ep_map_t *em = &ms->mux.ep_map[dir][h.ep];
    mux_pending_t *p = mux_alloc_pending(ms);
    if (!p) {
        tlogf(LOG_WARNING, "hub %s: MUX_MAX_PENDING (%u) exhausted on data EP %u",
              ms->root_busid, MUX_MAX_PENDING, h.ep);
        return send_ret_submit_local(client, h.seqnum, -YUSB_ENOMEM, NULL, 0, iso);
    }
    mux_child_t *ch = &ms->children[em->child];
    uint32_t cseq = ++ch->next_seq;
    p->child = em->child;
    p->dir = (uint8_t)dir;
    p->iso_packets = iso;
    p->child_seq = cseq;
    p->client_seq = h.seqnum;

    h.seqnum = cseq;
    h.devid = ch->devid;
    h.ep = em->orig_ep;
    if (em->override_interval) h.interval = em->native_interval;
    yusb_usbip_encode(&h, raw);
    if (fd_write_all(ch->fd, raw, sizeof(raw)) != 0) return -1;
    if (dir == YUSB_USBIP_DIR_OUT && h.length > 0 &&
        fd_write_all(ch->fd, payload, h.length) != 0)
        return -1;
    if (iso_bytes && fd_write_all(ch->fd, ms->iso_buf, iso_bytes) != 0) return -1;
    return 0;
}

static int mux_handle_child_msg(mux_session_t *ms, uint8_t ci, conn_t *client)
{
    mux_child_t *ch = &ms->children[ci];
    uint8_t raw[YUSB_USBIP_HEADER_SIZE];
    if (fd_read_exact(ch->fd, raw, sizeof(raw), 5000) != 0) return -1;
    yusb_usbip_hdr_t h;
    if (yusb_usbip_decode(raw, &h) != YUSB_OK) return -1;

    if (h.command == YUSB_RET_UNLINK) {
        mux_pending_t *up = mux_find_child(ms, ci, h.seqnum, true);
        if (!up) {
            tlogf(LOG_WARNING,
                  "hub %s: unknown RET_UNLINK seq=%u from child %s; dropping session",
                  ms->root_busid, h.seqnum, ch->busid);
            return -1;
        }
        uint32_t client_seq = up->client_seq;
        uint32_t victim_seq = up->victim_child_seq;
        up->used = false;
        if (h.status == -YUSB_ECONNRESET || h.status == -YUSB_ENOENT) {
            mux_pending_t *v = mux_find_child(ms, ci, victim_seq, false);
            if (v) {
                mux_add_tomb(ms, v);
                v->used = false;
            }
        }
        h.seqnum = client_seq;
        yusb_usbip_encode(&h, raw);
        return conn_write_all(client, raw, sizeof(raw));
    }
    if (h.command != YUSB_RET_SUBMIT) return -1;

    mux_pending_t *p = mux_find_child(ms, ci, h.seqnum, false);
    if (!p) p = mux_find_tomb(ms, ci, h.seqnum);
    if (!p) {
        tlogf(LOG_WARNING,
              "hub %s: unknown RET_SUBMIT seq=%u from child %s (possible MUX_MAX_TOMBS "
              "overflow); dropping session",
              ms->root_busid, h.seqnum, ch->busid);
        return -1;
    }
    mux_pending_t copy = *p;
    p->used = false;

    uint8_t *payload = NULL;
    if (copy.dir == YUSB_USBIP_DIR_IN && h.actual_length > 0) {
        payload = mux_ensure_buf(ms, h.actual_length);
        if (!payload || fd_read_exact(ch->fd, payload, h.actual_length, 5000) != 0) return -1;
    }
    size_t iso_bytes = (size_t)copy.iso_packets * YUSB_ISO_DESC_SIZE;
    if (iso_bytes) {
        if (h.number_of_packets != copy.iso_packets ||
            fd_read_exact(ch->fd, ms->iso_buf, iso_bytes, 5000) != 0)
            return -1;
    }

    if (copy.fanout_idx >= 0) {
        mux_fanout_t *f = &ms->fanouts[copy.fanout_idx];
        if (h.status != 0 && f->status == 0) f->status = h.status;
        if (--f->remaining == 0) {
            uint32_t cseq = f->client_seq;
            int32_t st = f->status;
            if (f->is_set_config && st == 0) ms->current_config = f->new_config;
            f->used = false;
            return send_ret_submit_local(client, cseq, st, NULL, 0, 0);
        }
        return 0;
    }

    h.seqnum = copy.client_seq;
    yusb_usbip_encode(&h, raw);
    if (conn_write_all(client, raw, sizeof(raw)) != 0) return -1;
    if (copy.dir == YUSB_USBIP_DIR_IN && h.actual_length > 0 &&
        conn_write_all(client, payload, h.actual_length) != 0)
        return -1;
    if (iso_bytes && conn_write_all(client, ms->iso_buf, iso_bytes) != 0) return -1;
    return 0;
}

static void send_import_refused(conn_t *client)
{
    uint8_t op[YUSB_OP_HEADER_SIZE];
    yusb_op_encode(YUSB_OP_REP_IMPORT, 1, op);
    conn_write_all(client, op, sizeof(op));
}

static void send_import_empty(conn_t *client)
{
    uint8_t op[YUSB_OP_HEADER_SIZE];
    yusb_op_encode(YUSB_OP_REP_IMPORT, YUSB_IMPORT_EMPTY, op);
    conn_write_all(client, op, sizeof(op));
}

static bool child_is_fs_bulk(const mux_child_t *ch)
{
    if (yusb_presented_speed_for(ch->info.speed, false) == YUSB_SPEED_HIGH)
        return false;
    for (unsigned i = 0; i < ch->cfg.num_endpoints; ++i) {
        if (yusb_ep_type(&ch->cfg.endpoints[i]) == YUSB_XFER_BULK)
            return true;
    }
    return false;
}

static void run_composite_mux(conn_t *client, const char *up_host, uint16_t up_port,
                              const char *sysfs, const char *req_busid,
                              const char *root_busid, int lane, bool retry_refused,
                              const char children[][YUSB_BUSID_SIZE], size_t count,
                              const char overflow[][YUSB_BUSID_SIZE], size_t noverflow,
                              hub_watch_t *watch)
{
    mux_session_t *ms = calloc(1, sizeof(*ms));
    status_root_t *st = calloc(1, sizeof(*st));
    mux_child_t *cand = calloc(HMUX_MAX_CHILDREN, sizeof(*cand));
    uint64_t sid = 0;
    if (!ms || !st || !cand) {
        free(cand);
        free(st);
        free(ms);
        send_import_refused(client);
        return;
    }
    snprintf(ms->root_busid, sizeof(ms->root_busid), "%s", req_busid);
    for (size_t i = 0; i < HMUX_MAX_CHILDREN; ++i) {
        ms->children[i].fd = -1;
        cand[i].fd = -1;
    }
    status_root_init(st, req_busid, root_busid, lane, "composite", HMUX_MAX_CHILDREN);
    if (count > HMUX_MAX_CHILDREN) count = HMUX_MAX_CHILDREN;

    enum { CAND_FAILED, CAND_READY, CAND_INCLUDED, CAND_OMITTED } cstate[HMUX_MAX_CHILDREN];
    for (size_t i = 0; i < count; ++i) {
        cstate[i] = CAND_FAILED;
        status_child_t *sc = &st->children[i];
        snprintf(sc->busid, sizeof(sc->busid), "%.*s", (int)(sizeof(sc->busid) - 1), children[i]);
        snprintf(sc->speed, sizeof(sc->speed), "unknown");
        read_sysfs_child_meta(sysfs, children[i], sc);

        char why[160] = {0};
        if (child_open_and_fetch_ex(up_host, up_port, children[i], &cand[i],
                                    retry_refused, why, sizeof(why)) != 0) {
            tlogf(LOG_WARNING, "hub %s: skipping child %s: %s", req_busid, children[i], why);
            snprintf(sc->status, sizeof(sc->status), "error");
            snprintf(sc->reason, sizeof(sc->reason), "%s", why);
            const char *code = classify_err_code(why);
            if (code) snprintf(sc->err_code, sizeof(sc->err_code), "%s", code);
            st->omitted++;
            status_set_first_error(st, sc->err_code, "omitted %s: %s", children[i], why);
            continue;
        }
        snprintf(sc->vendor, sizeof(sc->vendor), "%04x", cand[i].info.vendor);
        snprintf(sc->product, sizeof(sc->product), "%04x", cand[i].info.product);
        snprintf(sc->speed, sizeof(sc->speed), "%s", status_speed_name(cand[i].info.speed));
        count_config_resources(&cand[i].cfg, &sc->ifaces, &sc->ep_in, &sc->ep_out);

        if (yusb_presented_speed_for(cand[i].info.speed, false) == YUSB_SPEED_UNKNOWN) {
            snprintf(why, sizeof(why), "unsupported speed %u", (unsigned)cand[i].info.speed);
            tlogf(LOG_WARNING, "hub %s: skipping child %s (%s)", req_busid, children[i], why);
            close(cand[i].fd);
            cand[i].fd = -1;
            cstate[i] = CAND_OMITTED;
            snprintf(sc->status, sizeof(sc->status), "omitted");
            snprintf(sc->err_code, sizeof(sc->err_code), "speed_mismatch");
            snprintf(sc->reason, sizeof(sc->reason), "%s", why);
            st->omitted++;
            status_set_first_error(st, "speed_mismatch", "omitted %s: %s", children[i], why);
            continue;
        }
        cstate[i] = CAND_READY;
    }

    /* Mixed-speed probing: when any High-Speed child is present, probe
     * non-FS-bulk children first so a Full-Speed Bulk device at a lower busid
     * does not evict High-Speed children. If no HS child ends up included, the
     * second pass still admits the FS Bulk child cleanly. */
    bool any_hs = false;
    for (size_t i = 0; i < count; ++i) {
        if (cstate[i] == CAND_READY &&
            yusb_presented_speed_for(cand[i].info.speed, false) == YUSB_SPEED_HIGH) {
            any_hs = true;
            break;
        }
    }
    size_t order[HMUX_MAX_CHILDREN];
    size_t norder = 0;
    if (!any_hs) {
        for (size_t i = 0; i < count; ++i)
            if (cstate[i] == CAND_READY) order[norder++] = i;
    } else {
        for (size_t i = 0; i < count; ++i)
            if (cstate[i] == CAND_READY && !child_is_fs_bulk(&cand[i])) order[norder++] = i;
        for (size_t i = 0; i < count; ++i)
            if (cstate[i] == CAND_READY && child_is_fs_bulk(&cand[i])) order[norder++] = i;
    }

    hmux_child_in_t inputs[HMUX_MAX_CHILDREN];
    size_t ok = 0;
    for (size_t k = 0; k < norder && ok < HMUX_MAX_CHILDREN; ++k) {
        size_t idx = order[k];
        char why[160] = {0};
        inputs[ok] = (hmux_child_in_t){
            .info = cand[idx].info,
            .dev_desc = cand[idx].dev_desc,
            .cfg = cand[idx].cfg,
            .cfg_raw = cand[idx].cfg_raw,
            .cfg_len = cand[idx].cfg_len,
        };
        /* Incrementally verify adding this child stays within composite bounds. */
        hmux_composite_t probe;
        if (hmux_build(inputs, ok + 1u, &probe, why, sizeof(why)) != YUSB_OK) {
            tlogf(LOG_WARNING, "hub %s: omitting child %s: %s",
                  req_busid, cand[idx].busid, why);
            close(cand[idx].fd);
            cand[idx].fd = -1;
            cstate[idx] = CAND_OMITTED;
            status_child_t *sc = &st->children[idx];
            snprintf(sc->status, sizeof(sc->status), "omitted");
            snprintf(sc->reason, sizeof(sc->reason), "%s", why);
            const char *code = classify_err_code(why);
            if (code) snprintf(sc->err_code, sizeof(sc->err_code), "%s", code);
            st->omitted++;
            status_set_first_error(st, sc->err_code, "omitted %s: %s",
                                   cand[idx].busid, why);
            continue;
        }
        ms->children[ok] = cand[idx];
        cand[idx].fd = -1;
        inputs[ok].cfg_raw = ms->children[ok].cfg_raw;
        ms->mux = probe;
        cstate[idx] = CAND_INCLUDED;
        status_child_t *sc = &st->children[idx];
        snprintf(sc->status, sizeof(sc->status), "included");
        sc->err_code[0] = 0;
        sc->reason[0] = 0;
        ok++;
    }
    st->nchildren = count;

    for (size_t i = 0; i < noverflow; ++i) {
        char owhy[64];
        snprintf(owhy, sizeof(owhy), "exceeds max %u hub devices", HMUX_MAX_CHILDREN);
        tlogf(LOG_WARNING, "hub %s: omitting child %s: %s", req_busid, overflow[i], owhy);
        if (st->nchildren < STATUS_MAX_CHILDREN) {
            status_child_t *oc = &st->children[st->nchildren++];
            snprintf(oc->busid, sizeof(oc->busid), "%.*s", (int)(sizeof(oc->busid) - 1), overflow[i]);
            snprintf(oc->speed, sizeof(oc->speed), "unknown");
            read_sysfs_child_meta(sysfs, overflow[i], oc);
            snprintf(oc->status, sizeof(oc->status), "omitted");
            snprintf(oc->err_code, sizeof(oc->err_code), "max_devices");
            snprintf(oc->reason, sizeof(oc->reason), "%s", owhy);
        }
        st->omitted++;
        status_set_first_error(st, "max_devices", "omitted %s: %s", overflow[i], owhy);
    }

    ms->nchildren = ok;
    if (ok == 0) {
        st->active = false;
        st->devices = 0;
        status_set_first_error(st, "import_failed", "no compatible devices available");
        status_publish(st);
        tlogf(LOG_WARNING, "hub %s: no compatible devices available", req_busid);
        send_import_refused(client);
        goto cleanup;
    }

    st->active = true;
    st->devices = (unsigned)ok;
    snprintf(st->speed, sizeof(st->speed), "%s", status_speed_name(ms->mux.speed));
    st->ep_in = ms->mux.num_in_eps;
    st->ep_out = ms->mux.num_out_eps;
    st->ifaces = ms->mux.num_interfaces;
    st->config_bytes = ms->mux.config_len;
    sid = status_publish(st);

    tlogf(LOG_INFO, "hub %s: presenting composite of %zu device(s) (%u ifaces, %u IN / %u OUT eps, %s)",
          req_busid, ok, ms->mux.num_interfaces, ms->mux.num_in_eps, ms->mux.num_out_eps,
          yusb_speed_name(ms->mux.speed));

    /* Reply OP_REP_IMPORT with synthetic composite usbip_usb_device */
    uint8_t rep[YUSB_REP_IMPORT_SIZE];
    yusb_op_encode(YUSB_OP_REP_IMPORT, 0, rep);
    yusb_device_info_t info;
    memset(&info, 0, sizeof(info));
    snprintf(info.path, sizeof(info.path), "/sys/devices/virtual/yoke-hub/%s", req_busid);
    snprintf(info.busid, sizeof(info.busid), "%s", req_busid);
    info.busnum = 1;
    info.devnum = 1;
    info.speed = ms->mux.speed;
    info.vendor = HMUX_SYNTH_VID;
    info.product = HMUX_SYNTH_PID;
    info.bcd_device = 0x0100;
    info.device_class = 0xef;
    info.device_subclass = 0x02;
    info.device_protocol = 0x01;
    info.configuration_value = 1;
    info.num_configurations = 1;
    info.num_interfaces = ms->mux.num_interfaces;
    yusb_device_info_encode(&info, rep + YUSB_OP_HEADER_SIZE);
    if (conn_write_all(client, rep, sizeof(rep)) != 0) goto cleanup;

    /* Event loop over client + N children + stop pipe */
    while (!stopping()) {
        if (watch && hub_watch_changed(watch)) {
            tlogf(LOG_INFO, "hub %s topology changed; resetting composite session", req_busid);
            break;
        }
        if (conn_has_buffered(client)) {
            if (mux_handle_client_msg(ms, client) != 0) break;
            continue;
        }
        struct pollfd pfd[2 + HMUX_MAX_CHILDREN];
        pfd[0] = (struct pollfd){client->fd, POLLIN, 0};
        pfd[1] = (struct pollfd){stop_pipe[0], POLLIN, 0};
        for (size_t c = 0; c < ms->nchildren; ++c)
            pfd[2 + c] = (struct pollfd){ms->children[c].fd, POLLIN, 0};
        int r = poll(pfd, (nfds_t)(2 + ms->nchildren), (int)HUB_POLL_MS);
        if (r < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (r == 0) continue;
        if (pfd[1].revents) break;
        if (pfd[0].revents) {
            if (mux_handle_client_msg(ms, client) != 0) break;
        }
        bool child_err = false;
        for (size_t c = 0; c < ms->nchildren; ++c) {
            if (pfd[2 + c].revents) {
                if (mux_handle_child_msg(ms, (uint8_t)c, client) != 0) {
                    tlogf(LOG_INFO, "hub %s: child %s disconnected", req_busid, ms->children[c].busid);
                    child_err = true;
                    break;
                }
            }
        }
        if (child_err) break;
    }

cleanup:
    if (sid) status_mark_inactive(req_busid, sid);
    for (size_t i = 0; i < HMUX_MAX_CHILDREN; ++i)
        if (cand[i].fd >= 0) close(cand[i].fd);
    for (size_t c = 0; c < ms->nchildren; ++c)
        if (ms->children[c].fd >= 0) close(ms->children[c].fd);
    free(cand);
    free(st);
    free(ms->xfer_buf);
    free(ms);
}

/* --- per-connection worker thread ---------------------------------------- */

typedef struct {
    int fd;
    ytls_ctx_t *tls_ctx;
    char up_host[128];
    uint16_t up_port;
    char sysfs[256];
    bool force_composite;
} client_arg_t;

static void *client_thread(void *arg)
{
    client_arg_t cfg = *(client_arg_t *)arg;
    free(arg);
    set_tcp_opts(cfg.fd);
    conn_t client = {.fd = cfg.fd, .ssl = NULL};
    char err[200] = {0};
    char root_busid[YUSB_BUSID_SIZE] = {0};
    bool sharded = false;
    unsigned lane = 0;
    uint64_t my_lane_sid = 0;

    if (cfg.tls_ctx) {
        client.ssl = ytls_wrap(cfg.tls_ctx, cfg.fd, true, err, sizeof(err));
        if (!client.ssl ||
            ytls_handshake(client.ssl, cfg.fd, stop_pipe[0], HANDSHAKE_TIMEOUT_MS,
                           err, sizeof(err)) != 0) {
            tlogf(LOG_WARNING, "rejected client: %s", err);
            goto done;
        }
        tlogf(LOG_DEBUG, "accepted TLS 1.3 PSK client");
    }

    uint8_t op[YUSB_OP_HEADER_SIZE];
    if (conn_read_exact(&client, op, sizeof(op), 5000) != 0) goto done;
    uint16_t code;
    uint32_t status;
    if (yusb_op_decode(op, &code, &status) != YUSB_OK) {
        tlogf(LOG_WARNING, "malformed USB/IP op header");
        goto done;
    }

    if (code == YUSB_OP_REQ_DEVLIST) {
        int up = connect_upstream(cfg.up_host, cfg.up_port);
        if (up < 0) goto done;
        if (fd_write_all(up, op, sizeof(op)) == 0) relay_loop(&client, up, NULL);
        close(up);
        goto done;
    }
    if (code != YUSB_OP_REQ_IMPORT) {
        tlogf(LOG_WARNING, "unexpected USB/IP op 0x%04x", code);
        goto done;
    }

    uint8_t busid_field[YUSB_BUSID_SIZE];
    if (conn_read_exact(&client, busid_field, sizeof(busid_field), 5000) != 0) goto done;
    char req_busid[YUSB_BUSID_SIZE];
    if (yusb_busid_decode(busid_field, req_busid) != YUSB_OK) {
        tlogf(LOG_WARNING, "malformed busid in OP_REQ_IMPORT");
        goto done;
    }

    if (!hmux_parse_busid(req_busid, root_busid, &sharded, &lane)) {
        tlogf(LOG_WARNING, "invalid busid '%s' in OP_REQ_IMPORT", req_busid);
        send_import_refused(&client);
        goto done;
    }

    char children[HMUX_MAX_CHILDREN][YUSB_BUSID_SIZE];
    char overflow[STATUS_MAX_CHILDREN][YUSB_BUSID_SIZE];
    bool is_hub = false;
    size_t total_found = 0;
    size_t nchildren = 0;
    size_t noverflow = 0;
    unsigned single_ep_in = 0, single_ep_out = 0, single_ifaces = 0;

    hub_watch_t watch;
    memset(&watch, 0, sizeof(watch));
    snprintf(watch.sysfs, sizeof(watch.sysfs), "%s", cfg.sysfs);
    snprintf(watch.up_host, sizeof(watch.up_host), "%s", cfg.up_host);
    watch.up_port = cfg.up_port;
    snprintf(watch.root_busid, sizeof(watch.root_busid), "%s", root_busid);
    watch.sharded = sharded;
    watch.lane = lane;

    if (!sharded) {
        nchildren = hmux_scan_hub_ex(cfg.sysfs, root_busid, children, HMUX_MAX_CHILDREN,
                                     &is_hub, overflow, STATUS_MAX_CHILDREN, &total_found);
        noverflow = total_found > nchildren ? total_found - nchildren : 0;
        if (noverflow > STATUS_MAX_CHILDREN) noverflow = STATUS_MAX_CHILDREN;
        watch.active_count = nchildren;
        watch.total_found = total_found;
        for (size_t i = 0; i < nchildren; ++i)
            memcpy(watch.active[i], children[i], YUSB_BUSID_SIZE);
    } else {
        hub_plan_result_t *pres = calloc(1, sizeof(*pres));
        if (!pres) {
            send_import_refused(&client);
            goto done;
        }
        pthread_mutex_lock(&hub_lock);
        hub_coord_t *coord = hub_coord_get_locked(root_busid);
        if (!coord) {
            pthread_mutex_unlock(&hub_lock);
            free(pres);
            send_import_refused(&client);
            goto done;
        }
        if (coord->lane_active[lane]) {
            pthread_mutex_unlock(&hub_lock);
            free(pres);
            tlogf(LOG_WARNING, "hub %s lane %u already active; refusing duplicate import of %s",
                  root_busid, lane, req_busid);
            send_import_refused(&client);
            goto done;
        }
        hub_plan_for_root_locked(coord, cfg.sysfs, cfg.up_host, cfg.up_port, lane, false, pres);
        is_hub = pres->is_hub;
        if (!is_hub) {
            if (lane == 0) my_lane_sid = hub_coord_claim_lane_locked(coord, 0, NULL, 0);
            pthread_mutex_unlock(&hub_lock);
            free(pres);
            if (lane > 0) {
                status_root_t *st = calloc(1, sizeof(*st));
                if (st) {
                    status_root_init(st, req_busid, root_busid, (int)lane,
                                     "empty", HMUX_MAX_CHILDREN);
                    status_publish(st);
                    free(st);
                }
                tlogf(LOG_INFO, "direct device %s: lane %u is empty", root_busid, lane);
                send_import_empty(&client);
                goto done;
            }
        } else {
            if (pres->n_lane > 0) {
                my_lane_sid = hub_coord_claim_lane_locked(coord, lane,
                                                          pres->lane_leaves, pres->n_lane);
            }
            pthread_mutex_unlock(&hub_lock);
            status_publish_hub(&pres->hub_snap);
            nchildren = pres->n_lane;
            for (size_t i = 0; i < nchildren; ++i) {
                memcpy(children[i], pres->lane_leaves[i], YUSB_BUSID_SIZE);
                memcpy(watch.active[i], pres->lane_leaves[i], YUSB_BUSID_SIZE);
            }
            watch.active_count = nchildren;
            watch.last_all_count = pres->n_all;
            for (size_t i = 0; i < pres->n_all; ++i)
                memcpy(watch.last_all[i], pres->all_leaves[i], YUSB_BUSID_SIZE);
            if (nchildren == 1) {
                for (size_t i = 0; i < pres->hub_snap.nchildren; ++i) {
                    if (!strcmp(pres->hub_snap.children[i].busid, children[0])) {
                        single_ifaces = pres->hub_snap.children[i].ifaces;
                        single_ep_in = pres->hub_snap.children[i].ep_in;
                        single_ep_out = pres->hub_snap.children[i].ep_out;
                        break;
                    }
                }
            }
            free(pres);
        }
    }
    watch.next_check_ms = now_ms() + HUB_POLL_MS;

    if (!is_hub) {
        /* Mode 1: Direct device passthrough (unsharded preserves raw bytes including YX;
         * sharded lane 0 rewrites req_busid <-> root_busid and monitors sysfs). */
        status_root_t *st = calloc(1, sizeof(*st));
        if (st) status_root_init(st, req_busid, root_busid, sharded ? (int)lane : -1, "direct", 1u);
        int up = connect_upstream(cfg.up_host, cfg.up_port);
        if (up < 0) {
            tlogf(LOG_WARNING, "upstream %s:%u unreachable for %s", cfg.up_host, cfg.up_port, req_busid);
            if (st) {
                status_set_first_error(st, "import_failed", "upstream %s:%u unreachable",
                                       cfg.up_host, cfg.up_port);
                status_publish(st);
                free(st);
            }
            send_import_refused(&client);
            goto done;
        }
        uint8_t req[YUSB_REQ_IMPORT_SIZE];
        if (sharded) {
            if (yusb_req_import_encode(root_busid, req) != YUSB_OK) {
                if (st) {
                    status_set_first_error(st, "import_failed", "OP_REQ_IMPORT encode failed");
                    status_publish(st);
                    free(st);
                }
                close(up);
                send_import_refused(&client);
                goto done;
            }
        } else {
            memcpy(req, op, YUSB_OP_HEADER_SIZE);
            memcpy(req + YUSB_OP_HEADER_SIZE, busid_field, YUSB_BUSID_SIZE);
        }
        if (fd_write_all(up, req, sizeof(req)) != 0) {
            if (st) {
                status_set_first_error(st, "import_failed", "OP_REQ_IMPORT send failed");
                status_publish(st);
                free(st);
            }
            close(up);
            send_import_refused(&client);
            goto done;
        }
        uint8_t rep_op[YUSB_OP_HEADER_SIZE];
        uint16_t rcode;
        uint32_t rstatus;
        if (fd_read_exact(up, rep_op, sizeof(rep_op), 5000) != 0 ||
            yusb_op_decode(rep_op, &rcode, &rstatus) != YUSB_OK ||
            rcode != YUSB_OP_REP_IMPORT) {
            if (st) {
                status_set_first_error(st, "import_failed", "upstream OP_REP_IMPORT failed");
                status_publish(st);
                free(st);
            }
            close(up);
            send_import_refused(&client);
            goto done;
        }
        if (rstatus != 0) {
            if (st) {
                status_set_first_error(st, "import_failed", "OP_REP_IMPORT refused");
                status_publish(st);
                free(st);
            }
            close(up);
            conn_write_all(&client, rep_op, sizeof(rep_op));
            goto done;
        }
        uint8_t dinfo[YUSB_DEVICE_INFO_SIZE];
        yusb_device_info_t info;
        if (fd_read_exact(up, dinfo, sizeof(dinfo), 5000) != 0) {
            if (st) {
                status_set_first_error(st, "import_failed", "device info read failed");
                status_publish(st);
                free(st);
            }
            close(up);
            send_import_refused(&client);
            goto done;
        }
        bool decoded_info = yusb_device_info_decode(dinfo, &info) == YUSB_OK;
        if (sharded) {
            if (!decoded_info) {
                if (st) {
                    status_set_first_error(st, "import_failed", "device info decode failed");
                    status_publish(st);
                    free(st);
                }
                close(up);
                send_import_refused(&client);
                goto done;
            }
            snprintf(info.busid, sizeof(info.busid), "%s", req_busid);
            yusb_device_info_encode(&info, dinfo);
        }
        uint64_t sid = 0;
        if (st) {
            st->active = true;
            st->devices = 1;
            status_child_t *sc = &st->children[0];
            snprintf(sc->busid, sizeof(sc->busid), "%s", root_busid);
            snprintf(sc->speed, sizeof(sc->speed), "unknown");
            snprintf(sc->status, sizeof(sc->status), "passthrough");
            read_sysfs_child_meta(cfg.sysfs, root_busid, sc);
            if (decoded_info) {
                snprintf(sc->vendor, sizeof(sc->vendor), "%04x", info.vendor);
                snprintf(sc->product, sizeof(sc->product), "%04x", info.product);
                snprintf(sc->speed, sizeof(sc->speed), "%s", status_speed_name(info.speed));
                if (info.num_interfaces > sc->ifaces) sc->ifaces = info.num_interfaces;
            }
            snprintf(st->speed, sizeof(st->speed), "%s", sc->speed);
            st->ifaces = sc->ifaces;
            st->ep_in = sc->ep_in;
            st->ep_out = sc->ep_out;
            st->nchildren = 1;
            sid = status_publish(st);
            free(st);
        }
        hub_watch_t *dwatch = NULL;
        if (sharded) {
            watch.is_direct = true;
            char dev_dir[PATH_MAX];
            struct stat dst;
            watch.direct_present_at_start =
                snprintf(dev_dir, sizeof(dev_dir), "%s/%s", cfg.sysfs, root_busid) <
                    (int)sizeof(dev_dir) &&
                stat(dev_dir, &dst) == 0;
            dwatch = &watch;
        }
        if (conn_write_all(&client, rep_op, sizeof(rep_op)) == 0 &&
            conn_write_all(&client, dinfo, sizeof(dinfo)) == 0) {
            relay_loop(&client, up, dwatch);
        }
        if (sid) status_mark_inactive(req_busid, sid);
        close(up);
        goto done;
    }

    if (nchildren == 0) {
        status_root_t *st = calloc(1, sizeof(*st));
        if (st) {
            status_root_init(st, req_busid, root_busid, sharded ? (int)lane : -1,
                             "empty", HMUX_MAX_CHILDREN);
            status_child_t tmp;
            memset(&tmp, 0, sizeof(tmp));
            read_sysfs_child_meta(cfg.sysfs, root_busid, &tmp);
            if (tmp.speed[0]) snprintf(st->speed, sizeof(st->speed), "%s", tmp.speed);
            status_publish(st);
            free(st);
        }
        if (sharded)
            tlogf(LOG_INFO, "hub %s (lane %u) has no assigned devices", req_busid, lane);
        else
            tlogf(LOG_INFO, "hub %s has no bound downstream devices", req_busid);
        send_import_empty(&client);
        goto done;
    }

    if (nchildren == 1 && !cfg.force_composite) {
        /* Mode 3: Single device behind hub -> transparent passthrough with busid rewrite */
        tlogf(LOG_INFO, "hub %s: proxying single child %s", req_busid, children[0]);
        status_root_t *st = calloc(1, sizeof(*st));
        if (st) {
            status_root_init(st, req_busid, root_busid, sharded ? (int)lane : -1,
                             "single", HMUX_MAX_CHILDREN);
            status_child_t *sc = &st->children[0];
            snprintf(sc->busid, sizeof(sc->busid), "%s", children[0]);
            snprintf(sc->speed, sizeof(sc->speed), "unknown");
            read_sysfs_child_meta(cfg.sysfs, children[0], sc);
            if (single_ifaces > sc->ifaces) sc->ifaces = single_ifaces;
            if (single_ep_in > sc->ep_in) sc->ep_in = single_ep_in;
            if (single_ep_out > sc->ep_out) sc->ep_out = single_ep_out;
            st->nchildren = 1;
        }
        uint8_t rep_op[YUSB_OP_HEADER_SIZE];
        uint32_t rstatus = 0;
        char iwhy[160] = {0};
        int up = open_upstream_import(cfg.up_host, cfg.up_port, children[0], sharded,
                                      rep_op, &rstatus, iwhy, sizeof(iwhy));
        if (up < 0) {
            if (st) {
                snprintf(st->children[0].status, sizeof(st->children[0].status), "error");
                snprintf(st->children[0].err_code, sizeof(st->children[0].err_code), "import_failed");
                snprintf(st->children[0].reason, sizeof(st->children[0].reason), "%s", iwhy);
                st->omitted = 1;
                status_set_first_error(st, "import_failed", "omitted %s: %s", children[0], iwhy);
                status_publish(st);
                free(st);
            }
            if (up == -2) conn_write_all(&client, rep_op, sizeof(rep_op));
            else send_import_refused(&client);
            goto done;
        }
        uint8_t dinfo[YUSB_DEVICE_INFO_SIZE];
        yusb_device_info_t info;
        if (fd_read_exact(up, dinfo, sizeof(dinfo), 5000) != 0 ||
            yusb_device_info_decode(dinfo, &info) != YUSB_OK) {
            if (st) {
                snprintf(st->children[0].status, sizeof(st->children[0].status), "error");
                snprintf(st->children[0].err_code, sizeof(st->children[0].err_code), "import_failed");
                snprintf(st->children[0].reason, sizeof(st->children[0].reason), "device info decode failed");
                st->omitted = 1;
                status_set_first_error(st, "import_failed", "omitted %s: device info decode failed", children[0]);
                status_publish(st);
                free(st);
            }
            close(up);
            send_import_refused(&client);
            goto done;
        }
        uint64_t sid = 0;
        if (st) {
            status_child_t *sc = &st->children[0];
            snprintf(sc->vendor, sizeof(sc->vendor), "%04x", info.vendor);
            snprintf(sc->product, sizeof(sc->product), "%04x", info.product);
            snprintf(sc->speed, sizeof(sc->speed), "%s", status_speed_name(info.speed));
            snprintf(sc->status, sizeof(sc->status), "passthrough");
            if (info.num_interfaces > sc->ifaces) sc->ifaces = info.num_interfaces;
            st->active = true;
            st->devices = 1;
            snprintf(st->speed, sizeof(st->speed), "%s", sc->speed);
            st->ifaces = sc->ifaces;
            st->ep_in = sc->ep_in;
            st->ep_out = sc->ep_out;
            sid = status_publish(st);
            free(st);
        }
        snprintf(info.busid, sizeof(info.busid), "%s", req_busid);
        yusb_device_info_encode(&info, dinfo);
        if (conn_write_all(&client, rep_op, sizeof(rep_op)) == 0 &&
            conn_write_all(&client, dinfo, sizeof(dinfo)) == 0) {
            relay_loop(&client, up, &watch);
        }
        if (sid) status_mark_inactive(req_busid, sid);
        close(up);
        goto done;
    }

    /* Mode 4: >=2 children behind hub -> USB 2.0 IAD composite multiplexer */
    run_composite_mux(&client, cfg.up_host, cfg.up_port, cfg.sysfs, req_busid,
                      root_busid, sharded ? (int)lane : -1, sharded,
                      children, nchildren, overflow, noverflow, &watch);

done:
    if (my_lane_sid) hub_coord_release_lane(root_busid, lane, my_lane_sid);
    ytls_close(client.ssl);
    close(cfg.fd);
    return NULL;
}

/* --- CLI and accept loop ------------------------------------------------- */

static bool parse_host_port(const char *text, char *host, size_t hcap, uint16_t *port)
{
    const char *colon = strrchr(text, ':');
    if (!colon || !colon[1]) return false;
    size_t hlen = (size_t)(colon - text);
    if (!hlen || hlen >= hcap) return false;
    char *end = NULL;
    errno = 0;
    long p = strtol(colon + 1, &end, 10);
    if (errno || end == colon + 1 || *end || p < 0 || p > 65535) return false;
    memcpy(host, text, hlen);
    host[hlen] = 0;
    *port = (uint16_t)p;
    return true;
}

static bool parse_level(const char *s, int *out)
{
    if (!strcasecmp(s, "DEBUG")) { *out = LOG_DEBUG; return true; }
    if (!strcasecmp(s, "INFO")) { *out = LOG_INFO; return true; }
    if (!strcasecmp(s, "WARN") || !strcasecmp(s, "WARNING")) { *out = LOG_WARNING; return true; }
    if (!strcasecmp(s, "ERROR")) { *out = LOG_ERROR; return true; }
    return false;
}

static void usage(FILE *f)
{
    fputs("usage: yoke-usbip-tlsd [--listen ADDR:PORT] [--upstream HOST:PORT]\n"
          "         [--psk-file PATH | --plain] [--sysfs DIR] [--status-file PATH]\n"
          "         [--print-port] [--force-composite] [--log-level LEVEL]\n"
          "TLS 1.3 PSK proxy and USB hub composite multiplexer (ADRs 0034, 0035, 0038).\n", f);
}

int main(int argc, char **argv)
{
    enum { O_LISTEN = 256, O_UPSTREAM, O_PSK, O_PLAIN, O_SYSFS, O_STATUS_FILE,
           O_PRINT_PORT, O_FORCE_COMP, O_LEVEL };
    static const struct option options[] = {
        {"listen", required_argument, 0, O_LISTEN},
        {"upstream", required_argument, 0, O_UPSTREAM},
        {"psk-file", required_argument, 0, O_PSK},
        {"plain", no_argument, 0, O_PLAIN},
        {"sysfs", required_argument, 0, O_SYSFS},
        {"status-file", required_argument, 0, O_STATUS_FILE},
        {"print-port", no_argument, 0, O_PRINT_PORT},
        {"force-composite", no_argument, 0, O_FORCE_COMP},
        {"log-level", required_argument, 0, O_LEVEL},
        {"help", no_argument, 0, 'h'},
        {0, 0, 0, 0},
    };
    char listen_host[128] = "0.0.0.0", up_host[128] = "127.0.0.1";
    uint16_t listen_port = 3240, up_port = 3241;
    const char *psk_file = NULL, *sysfs = "/sys/bus/usb/devices";
    bool plain = false, print_port = false, force_composite = false;

    int opt;
    while ((opt = getopt_long(argc, argv, "h", options, NULL)) != -1) {
        switch (opt) {
        case O_LISTEN:
            if (!parse_host_port(optarg, listen_host, sizeof(listen_host), &listen_port)) {
                fprintf(stderr, "yoke-usbip-tlsd: bad --listen %s\n", optarg);
                return 2;
            }
            break;
        case O_UPSTREAM:
            if (!parse_host_port(optarg, up_host, sizeof(up_host), &up_port) || up_port == 0) {
                fprintf(stderr, "yoke-usbip-tlsd: bad --upstream %s\n", optarg);
                return 2;
            }
            break;
        case O_PSK: psk_file = optarg; break;
        case O_PLAIN: plain = true; break;
        case O_SYSFS: sysfs = optarg; break;
        case O_STATUS_FILE:
            if (!optarg[0] || strlen(optarg) + 32 >= sizeof(status_file_path)) {
                fprintf(stderr, "yoke-usbip-tlsd: bad --status-file %s\n", optarg);
                return 2;
            }
            snprintf(status_file_path, sizeof(status_file_path), "%s", optarg);
            break;
        case O_PRINT_PORT: print_port = true; break;
        case O_FORCE_COMP: force_composite = true; break;
        case O_LEVEL:
            if (!parse_level(optarg, &log_level)) {
                fprintf(stderr, "yoke-usbip-tlsd: bad --log-level %s\n", optarg);
                return 2;
            }
            break;
        case 'h': usage(stdout); return 0;
        default: usage(stderr); return 2;
        }
    }
    if (optind != argc) { usage(stderr); return 2; }
    if (plain && psk_file) {
        fprintf(stderr, "yoke-usbip-tlsd: --plain and --psk-file are mutually exclusive\n");
        return 2;
    }

    char auto_psk[512];
    if (!plain && !psk_file && ytls_default_psk_path(auto_psk, sizeof(auto_psk)))
        psk_file = auto_psk;

    ytls_ctx_t *tls_ctx = NULL;
    if (!plain) {
        char why[200] = {0};
        if (!psk_file) {
            fprintf(stderr, "yoke-usbip-tlsd: no PSK configured (pass --psk-file or LoadCredential=psk)\n");
            return 78; /* EX_CONFIG: fail closed */
        }
        uint8_t key[YTLS_KEY_LEN];
        if (ytls_load_psk(psk_file, key, why, sizeof(why)) != 0 ||
            !(tls_ctx = ytls_ctx_create(true, key, why, sizeof(why)))) {
            OPENSSL_cleanse(key, sizeof(key));
            fprintf(stderr, "yoke-usbip-tlsd: TLS PSK setup failed: %s\n", why);
            return 78;
        }
        OPENSSL_cleanse(key, sizeof(key));
    }

    if (pipe2(stop_pipe, O_CLOEXEC | O_NONBLOCK) != 0) {
        perror("yoke-usbip-tlsd: pipe");
        ytls_ctx_free(tls_ctx);
        return 1;
    }
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_term;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    int srv = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (srv < 0) {
        perror("yoke-usbip-tlsd: socket");
        ytls_ctx_free(tls_ctx);
        return 1;
    }
    int one = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(listen_port)};
    if (inet_pton(AF_INET, listen_host, &addr.sin_addr) != 1 ||
        bind(srv, (struct sockaddr *)&addr, sizeof(addr)) != 0 ||
        listen(srv, 16) != 0) {
        perror("yoke-usbip-tlsd: bind/listen");
        close(srv);
        ytls_ctx_free(tls_ctx);
        return 1;
    }
    struct sockaddr_in bound;
    socklen_t blen = sizeof(bound);
    if (getsockname(srv, (struct sockaddr *)&bound, &blen) == 0)
        listen_port = ntohs(bound.sin_port);
    status_init_file();
    if (print_port) {
        printf("%u\n", listen_port);
        fflush(stdout);
    }
    tlogf(LOG_INFO, "listening on %s:%u -> %s:%u (%s, sysfs=%s)",
          listen_host, listen_port, up_host, up_port,
          tls_ctx ? "TLS 1.3 PSK" : "PLAIN", sysfs);

    pthread_t threads[MAX_CLIENTS];
    bool active[MAX_CLIENTS] = {false};

    while (!stopping()) {
        struct pollfd pfd[2] = {{srv, POLLIN, 0}, {stop_pipe[0], POLLIN, 0}};
        int r = poll(pfd, 2, 500);
        for (int i = 0; i < MAX_CLIENTS; ++i) {
            if (active[i] && pthread_tryjoin_np(threads[i], NULL) == 0) active[i] = false;
        }
        if (r <= 0 || pfd[1].revents) continue;
        int cfd = accept4(srv, NULL, NULL, SOCK_CLOEXEC);
        if (cfd < 0) continue;
        int slot = -1;
        for (int i = 0; i < MAX_CLIENTS; ++i)
            if (!active[i]) { slot = i; break; }
        if (slot < 0) {
            tlogf(LOG_WARNING, "too many concurrent clients; dropping connection");
            close(cfd);
            continue;
        }
        client_arg_t *carg = calloc(1, sizeof(*carg));
        if (!carg) { close(cfd); continue; }
        carg->fd = cfd;
        carg->tls_ctx = tls_ctx;
        snprintf(carg->up_host, sizeof(carg->up_host), "%s", up_host);
        carg->up_port = up_port;
        snprintf(carg->sysfs, sizeof(carg->sysfs), "%s", sysfs);
        carg->force_composite = force_composite;
        if (pthread_create(&threads[slot], NULL, client_thread, carg) != 0) {
            free(carg);
            close(cfd);
        } else {
            active[slot] = true;
        }
    }

    close(srv);
    for (int i = 0; i < MAX_CLIENTS; ++i)
        if (active[i]) pthread_join(threads[i], NULL);
    status_mark_all_inactive();
    hub_coord_cleanup();
    close(stop_pipe[0]);
    close(stop_pipe[1]);
    ytls_ctx_free(tls_ctx);
    return 0;
}
