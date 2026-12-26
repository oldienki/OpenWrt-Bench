#!/usr/bin/env bash
set -euo pipefail

ARCH="${BENCH_ARCH:-x86_64}"
RAM_MB="${BENCH_RAM_MB:-512}"
CPUS="${BENCH_CPUS:-2}"
SOCK_DIR="${BENCH_SOCK_DIR:-/run/bench/sock}"
DISK_IMAGE="${BENCH_DISK_IMAGE:-/images/disk.qcow2}"
USE_KVM="${BENCH_USE_KVM:-auto}"

mkdir -p "$SOCK_DIR"
rm -f "${SOCK_DIR}/uart.sock" "${SOCK_DIR}/qmp.sock"

find_iface_by_prefix() {
    local prefix="$1"
    ip -o -4 addr show | awk -v p="$prefix" '$4 ~ "^" p {print $2; exit}'
}

SUBNET_IDX="${BENCH_SUBNET_INDEX:-0}"

setup_tap_bridge() {
    local idx="$1"
    local role="$2"
    local prefix="$3"
    local iface
    iface="$(find_iface_by_prefix "$prefix")"
    if [[ -z "$iface" ]]; then
        echo "[router-qemu] ERROR: cannot find interface for role=${role} prefix=${prefix}" >&2
        ip -o -4 addr show >&2
        exit 1
    fi

    # Use a dedicated QEMU MAC distinct from the container ethX MAC so br-${role}
    # does not treat QEMU's MAC as a local bridge FDB address and swallow replies.
    local mac
    printf -v mac '52:54:00:be:%02x:%02x' "$SUBNET_IDX" "$idx"
    local tap="tap-${role}"
    local br="br-${role}"

    ip link set "$iface" down
    ip addr flush dev "$iface"
    ip tuntap add dev "$tap" mode tap
    ip link add name "$br" type bridge
    ip link set "$iface" master "$br"
    ip link set "$tap" master "$br"
    ip link set "$iface" promisc on up
    ip link set "$tap" promisc on up
    ip link set "$br" up

    echo "${tap}:${mac}"
}

NET_ARGS=()

# Strict OpenWrt NIC ordering:
#   NIC 0 (eth0 in OpenWrt) = LAN
#   NIC 1 (eth1 in OpenWrt) = WAN
#   NIC 2 (eth2 in OpenWrt) = CTRL (optional)
add_nic() {
    local idx="$1"
    local role="$2"
    local prefix="$3"
    local res tap mac
    res="$(setup_tap_bridge "$idx" "$role" "$prefix")"
    tap="${res%%:*}"
    mac="${res#*:}"
    echo "[router-qemu] NIC ${idx} (${role}): tap=${tap} mac=${mac}"
    NET_ARGS+=(
        -netdev "tap,id=net${idx},ifname=${tap},script=no,downscript=no"
        -device "virtio-net-pci,netdev=net${idx},mac=${mac},romfile="
    )
}

add_nic 0 "lan" "${LAN_MATCH_PREFIX:?LAN_MATCH_PREFIX required}"
add_nic 1 "wan" "${WAN_MATCH_PREFIX:?WAN_MATCH_PREFIX required}"
if [[ -n "${CTRL_MATCH_PREFIX:-}" ]]; then
    add_nic 2 "ctrl" "$CTRL_MATCH_PREFIX"
fi

# Allow unprivileged host user to connect to bind-mounted Unix sockets
umask 000

# Pause QEMU on uart.sock (wait=on) until uart_mux connects so zero U-Boot bytes are lost
COMMON_ARGS=(
    -nographic
    -m "$RAM_MB"
    -smp "$CPUS"
    -serial "unix:${SOCK_DIR}/uart.sock,server=on,wait=on"
    -qmp "unix:${SOCK_DIR}/qmp.sock,server=on,wait=off"
    -monitor none
    "${NET_ARGS[@]}"
)

if [[ -f "$DISK_IMAGE" ]]; then
    COMMON_ARGS+=(
        -drive "file=${DISK_IMAGE},if=virtio,format=qcow2,id=hd0"
    )
fi

case "$ARCH" in
    aarch64|arm64)
        UBOOT_BIN="/opt/u-boot/aarch64/u-boot.bin"
        if [[ ! -f "$UBOOT_BIN" ]]; then
            echo "[router-qemu] ERROR: U-Boot binary not found at ${UBOOT_BIN}" >&2
            exit 1
        fi
        echo "[router-qemu] Starting qemu-system-aarch64 with U-Boot (${UBOOT_BIN})"
        exec qemu-system-aarch64 \
            -machine virt \
            -cpu cortex-a53 \
            -bios "$UBOOT_BIN" \
            "${COMMON_ARGS[@]}"
        ;;
    x86_64)
        UBOOT_ROM="/opt/u-boot/x86_64/u-boot.rom"
        if [[ ! -f "$UBOOT_ROM" ]]; then
            echo "[router-qemu] ERROR: U-Boot ROM not found at ${UBOOT_ROM}" >&2
            exit 1
        fi
        ACCEL_ARGS=()
        if [[ "$USE_KVM" == "auto" && -r /dev/kvm && -w /dev/kvm ]]; then
            ACCEL_ARGS=(-enable-kvm -cpu host)
        elif [[ "$USE_KVM" == "on" ]]; then
            ACCEL_ARGS=(-enable-kvm -cpu host)
        else
            ACCEL_ARGS=(-cpu qemu64)
        fi
        echo "[router-qemu] Starting qemu-system-x86_64 with U-Boot (${UBOOT_ROM}) accel=${ACCEL_ARGS[*]}"
        exec qemu-system-x86_64 \
            -machine pc \
            -vga none \
            "${ACCEL_ARGS[@]}" \
            -bios "$UBOOT_ROM" \
            "${COMMON_ARGS[@]}"
        ;;
    *)
        echo "[router-qemu] ERROR: unsupported arch '${ARCH}'" >&2
        exit 1
        ;;
esac
