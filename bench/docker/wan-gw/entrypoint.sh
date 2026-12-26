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

# Persist discovered interface names before flushing Docker IP so runtime WanController
# can reliably toggle internet, link state, and tc netem.
cat > /run/wan-gw.env <<EOF
WAN_IFACE=${WAN_IFACE}
UPLINK_IFACE=${UPLINK_IFACE}
EOF

ip addr flush dev "$WAN_IFACE"
ip addr add "$WAN_IP" dev "$WAN_IFACE"
ip link set "$WAN_IFACE" up

echo "[wan-gw] WAN_IFACE=${WAN_IFACE} (${WAN_IP}) UPLINK_IFACE=${UPLINK_IFACE:-none} INTERNET=${ENABLE_INTERNET}"

# Dedicated chains for idempotent runtime internet toggling
iptables -t nat -N BENCH_NAT 2>/dev/null || iptables -t nat -F BENCH_NAT
iptables -t nat -C POSTROUTING -j BENCH_NAT 2>/dev/null || iptables -t nat -I POSTROUTING 1 -j BENCH_NAT

iptables -N BENCH_INTERNET 2>/dev/null || iptables -F BENCH_INTERNET
iptables -C FORWARD -j BENCH_INTERNET 2>/dev/null || iptables -I FORWARD 1 -j BENCH_INTERNET

if [ -n "$UPLINK_IFACE" ]; then
    if [ "$ENABLE_INTERNET" = "1" ]; then
        iptables -t nat -A BENCH_NAT -o "$UPLINK_IFACE" -j MASQUERADE
        iptables -A BENCH_INTERNET -i "$WAN_IFACE" -o "$UPLINK_IFACE" -j ACCEPT
        iptables -A BENCH_INTERNET -i "$UPLINK_IFACE" -o "$WAN_IFACE" -m state --state RELATED,ESTABLISHED -j ACCEPT
    else
        iptables -A BENCH_INTERNET -i "$WAN_IFACE" -o "$UPLINK_IFACE" -j DROP
    fi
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
