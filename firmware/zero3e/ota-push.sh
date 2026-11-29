#!/usr/bin/env bash
# Push and install a signed RAUC firmware bundle (.raucb) over the LAN to one
# or more Radxa ZERO 3E Yoke appliances, reboot into the new A/B slot, and
# verify that the new slot boots cleanly and is marked good.
#
# Defaults to direct LAN HTTP (ADR 0032, no SSH required). Use --ssh only for
# one-time bootstrap of appliances predating yoke-admin.service.
#
# Usage:
#   ./ota-push.sh [--http | --ssh] [--bundle PATH] [--psk-file PATH | --open]
#                 [--port 9755] [--no-reboot] [--no-wait] [--wait-timeout SEC]
#                 [--ssh-option OPT ...] [--json] <host-or-ip> [<host-or-ip> ...]
set -euo pipefail

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH='' cd -- "$SCRIPT_DIR/../.." && pwd)"
BUNDLE="$REPO_ROOT/.scratch/zero3e-br/output/images/yoke-zero3e.raucb"
TRANSPORT="http"
PSK_FILE=""
OPEN_MODE=0
PORT="9755"
REBOOT=1
WAIT=1
WAIT_TIMEOUT="150"
JSON_MODE=0
SSH_OPTS=()

while [ $# -gt 0 ]; do
	case "$1" in
	--http)
		TRANSPORT="http"
		shift
		;;
	--ssh)
		TRANSPORT="ssh"
		shift
		;;
	--bundle)
		[ $# -ge 2 ] || { echo "ota-push.sh: --bundle requires a value" >&2; exit 2; }
		BUNDLE="$2"
		shift 2
		;;
	--psk-file)
		[ $# -ge 2 ] || { echo "ota-push.sh: --psk-file requires a value" >&2; exit 2; }
		PSK_FILE="$2"
		shift 2
		;;
	--open)
		OPEN_MODE=1
		shift
		;;
	--port)
		[ $# -ge 2 ] || { echo "ota-push.sh: --port requires a value" >&2; exit 2; }
		PORT="$2"
		shift 2
		;;
	--no-reboot)
		REBOOT=0
		shift
		;;
	--no-wait)
		WAIT=0
		shift
		;;
	--wait-timeout)
		[ $# -ge 2 ] || { echo "ota-push.sh: --wait-timeout requires a value" >&2; exit 2; }
		WAIT_TIMEOUT="$2"
		shift 2
		;;
	--ssh-option)
		[ $# -ge 2 ] || { echo "ota-push.sh: --ssh-option requires a value" >&2; exit 2; }
		SSH_OPTS+=(-o "$2")
		shift 2
		;;
	--json)
		JSON_MODE=1
		shift
		;;
	-h | --help)
		sed -n '1,12p' "$0" | sed 's/^# \{0,1\}//'
		exit 0
		;;
	--)
		shift
		break
		;;
	-*)
		echo "ota-push.sh: unknown option: $1" >&2
		exit 2
		;;
	*)
		break
		;;
	esac
done

[ $# -ge 1 ] || { echo "ota-push.sh: specify at least one target IP or hostname" >&2; exit 2; }
[ -r "$BUNDLE" ] || { echo "ota-push.sh: bundle not readable: $BUNDLE" >&2; exit 1; }

if [ "$TRANSPORT" = "http" ]; then
	if [ -x "$REPO_ROOT/.scratch/venv/bin/python" ]; then
		PY="$REPO_ROOT/.scratch/venv/bin/python"
	else
		PY="python3"
	fi
	CMD=("$PY" -m yoke.cli flash --bundle "$BUNDLE" --admin-port "$PORT" --wait-timeout "$WAIT_TIMEOUT")
	if [ -n "$PSK_FILE" ]; then
		CMD+=(--psk-file "$PSK_FILE")
	elif [ "$OPEN_MODE" -eq 1 ]; then
		CMD+=(--open)
	fi
	[ "$REBOOT" -eq 0 ] && CMD+=(--no-reboot)
	[ "$WAIT" -eq 0 ] && CMD+=(--no-wait)
	[ "$JSON_MODE" -eq 1 ] && CMD+=(--json)
	CMD+=("$@")
	exec env PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "${CMD[@]}"
fi

# Legacy / one-time bootstrap transport over OpenSSH.
for target in "$@"; do
	echo "=== [$target] Installing $(basename "$BUNDLE") over SSH ==="
	scp -o BatchMode=yes "${SSH_OPTS[@]}" "$BUNDLE" "root@${target}:/tmp/yoke-update.raucb"
	ssh -o BatchMode=yes "${SSH_OPTS[@]}" "root@${target}" '
		set -eu
		rauc install /tmp/yoke-update.raucb
		rm -f /tmp/yoke-update.raucb
		fw_printenv BOOT_ORDER BOOT_A_LEFT BOOT_B_LEFT
	'
	if [ "$REBOOT" -eq 1 ]; then
		echo "=== [$target] Rebooting into newly flashed slot ==="
		ssh -o BatchMode=yes "${SSH_OPTS[@]}" "root@${target}" 'systemctl reboot' || true
	fi
done

if [ "$REBOOT" -eq 1 ] && [ "$WAIT" -eq 1 ]; then
	echo "=== Waiting for upgraded host(s) to come back online ==="
	POLL_ITERS=$(( (WAIT_TIMEOUT + 1) / 2 ))
	[ "$POLL_ITERS" -ge 1 ] || POLL_ITERS=1
	for target in "$@"; do
		ok=0
		for _ in $(seq 1 "$POLL_ITERS"); do
			if ssh -o BatchMode=yes -o ConnectTimeout=2 "${SSH_OPTS[@]}" "root@${target}" 'true' 2>/dev/null; then
				ok=1
				break
			fi
			sleep 2
		done
		if [ "$ok" -ne 1 ]; then
			echo "ota-push.sh: $target did not return over SSH within ${WAIT_TIMEOUT}s" >&2
			exit 1
		fi
		echo "=== [$target] Post-upgrade verification ==="
		ssh -o BatchMode=yes "${SSH_OPTS[@]}" "root@${target}" '
			echo "version: $(cat /etc/yoke-firmware-version)"
			rauc status | grep -E "Booted from|Activated|boot status|rootfs\."
			fw_printenv BOOT_ORDER BOOT_A_LEFT BOOT_B_LEFT
			systemctl --failed --no-pager
		'
	done
fi
