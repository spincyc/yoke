#pragma once
/* TLS 1.3 external-PSK transport for Yoke USB/IP (ADR 0034).
 *
 * Uses RFC 8446 external PSK with psk_dhe_ke (ephemeral X25519 ECDHE for
 * forward secrecy) and TLS_AES_256_GCM_SHA384 (hardware AES-CE on RK3566).
 * Keys are derived from /etc/yoke/psk via HKDF-SHA256 with domain separation
 * so data-plane keys are cryptographically independent of YWP/1 control-plane
 * HMAC keys. No X.509 certificates are loaded, so neither peer can silently
 * downgrade to unauthenticated or certificate-based handshakes.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <openssl/ssl.h>

#define YTLS_KEY_LEN 48u       /* matches TLS_AES_256_GCM_SHA384 (SHA-384 digest) */
#define YTLS_PSK_IDENTITY "yoke-usbip-v1"
#define YTLS_PSK_IDENTITY_LEN 13u

typedef struct ytls_ctx ytls_ctx_t;

/* Derive the 48-byte TLS 1.3 PSK from raw PSK bytes via HKDF-SHA256. */
int ytls_derive_key(const uint8_t *raw, size_t raw_len, uint8_t out[YTLS_KEY_LEN],
                    char *err, size_t cap);

/* Read a private PSK file (regular file, mode & 077 == 0, >= 32 bytes,
 * optional trailing '\n', matching yoke.config.read_psk) and derive the key. */
int ytls_load_psk(const char *path, uint8_t out[YTLS_KEY_LEN], char *err, size_t cap);

/* Resolve an implicit PSK path from $YOKE_GADGET_PSK_FILE or
 * $CREDENTIALS_DIRECTORY/psk (systemd LoadCredential). Writes into `out` and
 * returns true when a path is configured. */
bool ytls_default_psk_path(char *out, size_t cap);

/* Create a TLS 1.3 PSK-only client or server SSL_CTX. */
ytls_ctx_t *ytls_ctx_create(bool server, const uint8_t key[YTLS_KEY_LEN],
                            char *err, size_t cap);
void ytls_ctx_free(ytls_ctx_t *ctx);

/* Wrap a connected TCP socket (made non-blocking for TLS I/O) and create an
 * SSL object. Caller closes `fd` separately after ytls_close(). */
SSL *ytls_wrap(ytls_ctx_t *ctx, int fd, bool server, char *err, size_t cap);

/* Run the TLS 1.3 handshake with poll(), bounded by timeout_ms and abortable
 * via abort_fd (>= 0). Verifies PSK session resumption (no downgrade).
 * Returns 0 on success, -1 on error (with message in err). */
int ytls_handshake(SSL *ssl, int fd, int abort_fd, uint64_t timeout_ms,
                   char *err, size_t cap);

void ytls_close(SSL *ssl);

/* Format the latest OpenSSL error stack entry into `err`. */
void ytls_format_error(const char *prefix, char *err, size_t cap);
