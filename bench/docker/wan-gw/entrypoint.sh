#!/bin/sh
set -eu

WAN_PREFIX="${WAN_MATCH_PREFIX:?WAN_MATCH_PREFIX required}"
WAN_IP="${WAN_GW_IP:-10.20.0.1/24}"
DHCP_RANGE="${WAN_DHCP_RANGE:-10.20.0.100,10.20.0.200,12h}"
ENABLE_INTERNET="${WAN_INTERNET:-1}"
NETEM_OPTS="${WAN_NETEM:-}"

WAN_IFACE="$(ip -o -4 addr show | awk -v p="$WAN_PREFIX" '$4 ~ "^" p {print $2; exit}')"
if [ -z "$WAN_IFACE" ]; then
    echo "[wan-gw] ERROR: cannot find WAN interface matching ${WAN_PREFIX}" >&2
    ip -o -4 addr show >&2
    exit 1
fi

UPLINK_IFACE="$(ip route show default | awk '{print $5; exit}')"

ip addr flush dev "$WAN_IFACE"
ip addr add "$WAN_IP" dev "$WAN_IFACE"
ip link set "$WAN_IFACE" up

echo "[wan-gw] WAN_IFACE=${WAN_IFACE} (${WAN_IP}) UPLINK_IFACE=${UPLINK_IFACE:-none} INTERNET=${ENABLE_INTERNET}"

if [ "$ENABLE_INTERNET" = "1" ] && [ -n "$UPLINK_IFACE" ]; then
    iptables -t nat -A POSTROUTING -o "$UPLINK_IFACE" -j MASQUERADE
    iptables -A FORWARD -i "$WAN_IFACE" -o "$UPLINK_IFACE" -j ACCEPT
    iptables -A FORWARD -i "$UPLINK_IFACE" -o "$WAN_IFACE" -m state --state RELATED,ESTABLISHED -j ACCEPT
fi

if [ -n "$NETEM_OPTS" ]; then
    echo "[wan-gw] Applying tc netem on ${WAN_IFACE}: ${NETEM_OPTS}"
    # shellcheck disable=SC2086
    tc qdisc replace dev "$WAN_IFACE" root netem $NETEM_OPTS
fi

exec dnsmasq \
    --no-daemon \
    --keep-in-foreground \
    --log-facility=- \
    --interface="$WAN_IFACE" \
    --bind-interfaces \
    --dhcp-range="$DHCP_RANGE" \
    --dhcp-option=option:router,"${WAN_IP%%/*}" \
    --dhcp-option=option:dns-server,"${WAN_IP%%/*}"
