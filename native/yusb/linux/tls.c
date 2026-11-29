/* TLS 1.3 external-PSK transport for Yoke USB/IP (ADR 0034). */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <openssl/core_names.h>
#include <openssl/crypto.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/kdf.h>
#include "tls.h"

#define YTLS_MIN_PSK_BYTES 32u
#define YTLS_MAX_PSK_BYTES 4096u

struct ytls_ctx {
    SSL_CTX *ssl_ctx;
    uint8_t key[YTLS_KEY_LEN];
};

static uint64_t mono_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static void set_err(char *err, size_t cap, const char *fmt, ...)
{
    if (!err || !cap) return;
    va_list args;
    va_start(args, fmt);
    vsnprintf(err, cap, fmt, args);
    va_end(args);
}

void ytls_format_error(const char *prefix, char *err, size_t cap)
{
    if (!err || !cap) return;
    unsigned long code = ERR_get_error();
    if (!code) {
        snprintf(err, cap, "%s", prefix);
        return;
    }
    char buf[160];
    ERR_error_string_n(code, buf, sizeof(buf));
    snprintf(err, cap, "%s: %s", prefix, buf);
    while (ERR_get_error()) {}
}

int ytls_derive_key(const uint8_t *raw, size_t raw_len, uint8_t out[YTLS_KEY_LEN],
                    char *err, size_t cap)
{
    if (!raw || raw_len < YTLS_MIN_PSK_BYTES) {
        set_err(err, cap, "PSK must be at least %u bytes", YTLS_MIN_PSK_BYTES);
        return -1;
    }
    EVP_KDF *kdf = EVP_KDF_fetch(NULL, "HKDF", NULL);
    if (!kdf) {
        ytls_format_error("HKDF unavailable", err, cap);
        return -1;
    }
    EVP_KDF_CTX *kctx = EVP_KDF_CTX_new(kdf);
    EVP_KDF_free(kdf);
    if (!kctx) {
        ytls_format_error("HKDF context allocation failed", err, cap);
        return -1;
    }
    static const char digest[] = "SHA256";
    static const uint8_t salt[] = "yoke-usbip-tls-v1";
    static const uint8_t info[] = "tls13-external-psk-aes256gcm";
    OSSL_PARAM params[] = {
        OSSL_PARAM_construct_utf8_string(OSSL_KDF_PARAM_DIGEST, (char *)digest, sizeof(digest) - 1),
        OSSL_PARAM_construct_octet_string(OSSL_KDF_PARAM_KEY, (void *)raw, raw_len),
        OSSL_PARAM_construct_octet_string(OSSL_KDF_PARAM_SALT, (void *)salt, sizeof(salt) - 1),
        OSSL_PARAM_construct_octet_string(OSSL_KDF_PARAM_INFO, (void *)info, sizeof(info) - 1),
        OSSL_PARAM_construct_end(),
    };
    int ok = EVP_KDF_derive(kctx, out, YTLS_KEY_LEN, params);
    EVP_KDF_CTX_free(kctx);
    if (ok != 1) {
        OPENSSL_cleanse(out, YTLS_KEY_LEN);
        ytls_format_error("HKDF derive failed", err, cap);
        return -1;
    }
    return 0;
}

int ytls_load_psk(const char *path, uint8_t out[YTLS_KEY_LEN], char *err, size_t cap)
{
    if (!path || !*path) {
        set_err(err, cap, "empty PSK path");
        return -1;
    }
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        set_err(err, cap, "open PSK %s: %s", path, strerror(errno));
        return -1;
    }
    struct stat st;
    if (fstat(fd, &st) != 0) {
        set_err(err, cap, "stat PSK %s: %s", path, strerror(errno));
        close(fd);
        return -1;
    }
    if (!S_ISREG(st.st_mode)) {
        set_err(err, cap, "PSK %s must be a regular file", path);
        close(fd);
        return -1;
    }
    if (st.st_mode & 0077) {
        set_err(err, cap, "PSK %s is group/other-accessible (mode %03o); chmod 600 it",
                path, (unsigned)(st.st_mode & 0777));
        close(fd);
        return -1;
    }
    uint8_t buf[YTLS_MAX_PSK_BYTES + 1];
    size_t total = 0;
    for (;;) {
        ssize_t n = read(fd, buf + total, sizeof(buf) - total);
        if (n < 0) {
            if (errno == EINTR) continue;
            set_err(err, cap, "read PSK %s: %s", path, strerror(errno));
            OPENSSL_cleanse(buf, sizeof(buf));
            close(fd);
            return -1;
        }
        if (n == 0) break;
        total += (size_t)n;
        if (total > YTLS_MAX_PSK_BYTES) {
            set_err(err, cap, "PSK %s exceeds %u bytes", path, YTLS_MAX_PSK_BYTES);
            OPENSSL_cleanse(buf, sizeof(buf));
            close(fd);
            return -1;
        }
    }
    close(fd);
    if (total > 0 && buf[total - 1] == '\n') total--;
    int rc = ytls_derive_key(buf, total, out, err, cap);
    OPENSSL_cleanse(buf, sizeof(buf));
    return rc;
}

bool ytls_default_psk_path(char *out, size_t cap)
{
    if (!out || !cap) return false;
    out[0] = 0;
    const char *env = getenv("YOKE_GADGET_PSK_FILE");
    if (env && *env) {
        if (strlen(env) >= cap) return false;
        snprintf(out, cap, "%s", env);
        return true;
    }
    const char *cred = getenv("CREDENTIALS_DIRECTORY");
    if (cred && *cred) {
        int n = snprintf(out, cap, "%s/psk", cred);
        if (n > 0 && (size_t)n < cap && access(out, R_OK) == 0) return true;
        out[0] = 0;
    }
    return false;
}

static SSL_SESSION *make_psk_session(SSL *ssl, const uint8_t key[YTLS_KEY_LEN])
{
    static const unsigned char cipher_id[2] = {0x13, 0x02}; /* TLS_AES_256_GCM_SHA384 */
    const SSL_CIPHER *cipher = SSL_CIPHER_find(ssl, cipher_id);
    if (!cipher) return NULL;
    SSL_SESSION *sess = SSL_SESSION_new();
    if (!sess) return NULL;
    if (SSL_SESSION_set1_master_key(sess, key, YTLS_KEY_LEN) != 1 ||
        SSL_SESSION_set_cipher(sess, cipher) != 1 ||
        SSL_SESSION_set_protocol_version(sess, TLS1_3_VERSION) != 1) {
        SSL_SESSION_free(sess);
        return NULL;
    }
    return sess;
}

static int client_psk_cb(SSL *ssl, const EVP_MD *md, const unsigned char **id,
                         size_t *idlen, SSL_SESSION **sess)
{
    (void)md;
    const ytls_ctx_t *ctx = SSL_CTX_get_app_data(SSL_get_SSL_CTX(ssl));
    if (!ctx) return 0;
    SSL_SESSION *s = make_psk_session(ssl, ctx->key);
    if (!s) return 0;
    *sess = s;
    *id = (const unsigned char *)YTLS_PSK_IDENTITY;
    *idlen = YTLS_PSK_IDENTITY_LEN;
    return 1;
}

static int server_psk_cb(SSL *ssl, const unsigned char *identity, size_t identity_len,
                         SSL_SESSION **sess)
{
    *sess = NULL;
    const ytls_ctx_t *ctx = SSL_CTX_get_app_data(SSL_get_SSL_CTX(ssl));
    if (!ctx) return 0;
    if (identity_len != YTLS_PSK_IDENTITY_LEN ||
        CRYPTO_memcmp(identity, YTLS_PSK_IDENTITY, YTLS_PSK_IDENTITY_LEN) != 0)
        return 1; /* unknown identity -> OpenSSL fails handshake because no cert is configured */
    SSL_SESSION *s = make_psk_session(ssl, ctx->key);
    if (!s) return 0;
    *sess = s;
    return 1;
}

ytls_ctx_t *ytls_ctx_create(bool server, const uint8_t key[YTLS_KEY_LEN],
                            char *err, size_t cap)
{
    ytls_ctx_t *ctx = calloc(1, sizeof(*ctx));
    if (!ctx) {
        set_err(err, cap, "out of memory");
        return NULL;
    }
    memcpy(ctx->key, key, YTLS_KEY_LEN);
    ctx->ssl_ctx = SSL_CTX_new(server ? TLS_server_method() : TLS_client_method());
    if (!ctx->ssl_ctx) {
        ytls_format_error("SSL_CTX_new failed", err, cap);
        ytls_ctx_free(ctx);
        return NULL;
    }
    if (SSL_CTX_set_min_proto_version(ctx->ssl_ctx, TLS1_3_VERSION) != 1 ||
        SSL_CTX_set_max_proto_version(ctx->ssl_ctx, TLS1_3_VERSION) != 1 ||
        SSL_CTX_set_ciphersuites(ctx->ssl_ctx, "TLS_AES_256_GCM_SHA384") != 1 ||
        SSL_CTX_set1_groups_list(ctx->ssl_ctx, "X25519") != 1) {
        ytls_format_error("TLS 1.3 context setup failed", err, cap);
        ytls_ctx_free(ctx);
        return NULL;
    }
    SSL_CTX_set_options(ctx->ssl_ctx, SSL_OP_NO_TICKET);
    SSL_CTX_set_mode(ctx->ssl_ctx, SSL_MODE_ENABLE_PARTIAL_WRITE |
                                   SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER |
                                   SSL_MODE_AUTO_RETRY);
    SSL_CTX_set_verify(ctx->ssl_ctx, SSL_VERIFY_NONE, NULL);
    SSL_CTX_set_app_data(ctx->ssl_ctx, ctx);
    if (server) SSL_CTX_set_psk_find_session_callback(ctx->ssl_ctx, server_psk_cb);
    else SSL_CTX_set_psk_use_session_callback(ctx->ssl_ctx, client_psk_cb);
    return ctx;
}

void ytls_ctx_free(ytls_ctx_t *ctx)
{
    if (!ctx) return;
    if (ctx->ssl_ctx) SSL_CTX_free(ctx->ssl_ctx);
    OPENSSL_cleanse(ctx->key, sizeof(ctx->key));
    free(ctx);
}

SSL *ytls_wrap(ytls_ctx_t *ctx, int fd, bool server, char *err, size_t cap)
{
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) {
        set_err(err, cap, "set non-blocking: %s", strerror(errno));
        return NULL;
    }
    SSL *ssl = SSL_new(ctx->ssl_ctx);
    if (!ssl) {
        ytls_format_error("SSL_new failed", err, cap);
        return NULL;
    }
    if (SSL_set_fd(ssl, fd) != 1) {
        ytls_format_error("SSL_set_fd failed", err, cap);
        SSL_free(ssl);
        return NULL;
    }
    if (server) SSL_set_accept_state(ssl);
    else SSL_set_connect_state(ssl);
    return ssl;
}

int ytls_handshake(SSL *ssl, int fd, int abort_fd, uint64_t timeout_ms,
                   char *err, size_t cap)
{
    uint64_t deadline = mono_ms() + timeout_ms;
    for (;;) {
        int rc = SSL_do_handshake(ssl);
        if (rc == 1) {
            if (!SSL_session_reused(ssl)) {
                set_err(err, cap, "TLS handshake did not use PSK authentication");
                return -1;
            }
            return 0;
        }
        int ssl_err = SSL_get_error(ssl, rc);
        short ev = 0;
        if (ssl_err == SSL_ERROR_WANT_READ) ev = POLLIN;
        else if (ssl_err == SSL_ERROR_WANT_WRITE) ev = POLLOUT;
        else if (ssl_err == SSL_ERROR_SYSCALL) {
            int e = errno;
            set_err(err, cap, "TLS handshake I/O: %s", e ? strerror(e) : "peer closed");
            return -1;
        } else if (ssl_err == SSL_ERROR_ZERO_RETURN) {
            set_err(err, cap, "TLS handshake closed by peer");
            return -1;
        } else {
            ytls_format_error("TLS handshake failed", err, cap);
            return -1;
        }
        uint64_t now = mono_ms();
        if (now >= deadline) {
            set_err(err, cap, "TLS handshake timed out");
            return -1;
        }
        struct pollfd pfd[2] = {{fd, ev, 0}, {abort_fd, POLLIN, 0}};
        nfds_t nfds = abort_fd >= 0 ? 2 : 1;
        int wait = (int)(deadline - now);
        int ready = poll(pfd, nfds, wait);
        if (ready == 0) {
            set_err(err, cap, "TLS handshake timed out");
            return -1;
        }
        if (ready < 0) {
            if (errno == EINTR) continue;
            set_err(err, cap, "TLS handshake poll: %s", strerror(errno));
            return -1;
        }
        if (abort_fd >= 0 && pfd[1].revents) {
            set_err(err, cap, "route changed during TLS handshake");
            return -1;
        }
    }
}

void ytls_close(SSL *ssl)
{
    if (!ssl) return;
    SSL_shutdown(ssl);
    SSL_free(ssl);
}
