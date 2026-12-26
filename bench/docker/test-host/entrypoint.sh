#!/bin/sh
set -eu

MODE="${HOST_MODE:-dhcp}"
MATCH_PREFIX="${HOST_MATCH_PREFIX:-}"
STATIC_IP="${HOST_STATIC_IP:-}"
STATIC_GW="${HOST_STATIC_GW:-}"
TFTP_DIR="${TFTP_DIR:-/tftp}"

find_iface() {
    if [ -n "$MATCH_PREFIX" ]; then
        ip -o -4 addr show | awk -v p="$MATCH_PREFIX" '$4 ~ "^" p {print $2; exit}'
    else
        echo "eth0"
    fi
}

IFACE="$(find_iface)"
if [ -z "$IFACE" ]; then
    echo "[test-host] ERROR: cannot find interface for prefix=${MATCH_PREFIX}" >&2
    ip -o -4 addr show >&2
    exit 1
fi

case "$MODE" in
    tftp-ctrl)
        ip addr flush dev "$IFACE"
        ip addr add "${STATIC_IP:?HOST_STATIC_IP required for tftp-ctrl}" dev "$IFACE"
        ip link set "$IFACE" up
        echo "[tftp-ctrl] Serving TFTP from ${TFTP_DIR} on ${IFACE} (${STATIC_IP})"
        exec dnsmasq \
            --no-daemon \
            --keep-in-foreground \
            --log-facility=- \
            --port=0 \
            --interface="$IFACE" \
            --bind-interfaces \
            --enable-tftp \
            --tftp-root="$TFTP_DIR"
        ;;
    static)
        ip addr flush dev "$IFACE"
        ip addr add "${STATIC_IP:?HOST_STATIC_IP required for static}" dev "$IFACE"
        ip link set "$IFACE" up
        if [ -n "$STATIC_GW" ]; then
            ip route replace default via "$STATIC_GW" dev "$IFACE"
        fi
        echo "[test-host] Static mode on ${IFACE} (${STATIC_IP} gw=${STATIC_GW:-none})"
        exec sleep infinity
        ;;
    dhcp)
        ip addr flush dev "$IFACE"
        ip link set "$IFACE" up
        echo "[test-host] DHCP mode on ${IFACE} (retrying until router answers)"
        (
            while true; do
                if udhcpc -i "$IFACE" -f -q -n -t 3 -T 2 2>/dev/null; then
                    udhcpc -i "$IFACE" -f
                fi
                sleep 2
            done
        ) &
        exec sleep infinity
        ;;
    *)
        echo "[test-host] ERROR: unknown HOST_MODE='${MODE}'" >&2
        exit 1
        ;;
esac
