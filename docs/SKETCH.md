# Design Sketch: OpenWrt-Bench Virtual / HIL Test Bench
<!-- Link base: write relative links with the repository root as the base. -->

> **Note:** This sketch follows the workflow defined in [SKETCH.md](agentic/SKETCH.md).

- **Author:** Oldie Enki
- **Created:** 2026-12-26
- **Updated:** 2026-12-31
- **Status:** active

## 1. Vision and Goals

This document captures the target architecture and design decisions for the OpenWrt router execution and testing bench (`bench/`).
The bench is built as a **virtual (QEMU/KVM)** environment first, while establishing uniform abstractions for attaching **real physical routers** later (e.g., `flint2`, `mt7621`).

1. **Full Router Boot Lifecycle**: base image on disk/flash -> U-Boot -> TFTP boot of `kernel + initramfs` (with our overlay) -> OpenWrt (`procd`).
2. **Both Architectures from Day One**: `x86_64` (KVM for native speed) and `aarch64` (`armsr/armv8`, closely matching real ARM64 routers).
3. **Uniform Virtual & Physical Operation**: a single interface for power/reset, UART, TFTP, networking, and port tunneling.
4. **Parallel Console & Tunneling**: bench automation, interactive UART console, and telemetry/debug tunnels operate concurrently without blocking each other.

## 2. Core Principles and Constraints

1. **No `sudo` on the Host**: the entire network topology, internet gateway, TFTP server, and virtual test hosts are managed via **Docker Compose**.
2. **Language Split by Responsibility**:
   - **Rust** — tools requiring native performance or zero runtime dependencies (primarily the future `bench-agent` on the router, cross-compiled via `env/<target>.sh`, plus high-performance host utilities as needed).
   - **Python (stdlib)** — bench orchestration (`bench-ctl`), tests, and benchmarks.
   - **Bash / POSIX `sh`** — thin container entrypoints and OpenWrt overlay scripts (`uci-defaults`, `/init`, `/etc/init.d/*`).

## 3. High-Level Architecture

### 3.1 Directory Layout (`bench/`)

All bench components live inside the `bench/` directory at the repository root:

```text
bench/
├── bench-ctl                  # Main CLI (--config <name|path>, defaults to default.toml)
├── config/                    # Self-contained bench configurations
│   ├── default.toml -> qemu-x86_64.toml
│   ├── qemu-x86_64.toml
│   ├── qemu-aarch64.toml
│   └── (future) flint2-hw.toml
├── lib/                       # Python controller package (stdlib only)
│   ├── config.py              # TOML config loading and validation
│   ├── images.py              # Image download/caching, rootfs -> cpio.gz conversion, qcow2 snapshot
│   ├── overlay.py             # Fast overlay.cpio.gz assembly
│   ├── compose.py             # Topology-driven docker-compose.yml generation
│   ├── uart_mux.py            # UART multiplexer (automation + interactive console + log)
│   ├── uboot.py               # U-Boot UART prompt interception and TFTP/disk boot automation
│   ├── tunnel.py              # Tunnel provider (Phase 1: SSH, Phase 2: Rust agent)
│   └── drivers/
│       ├── base.py            # Unified BoardDriver interface
│       ├── qemu_docker.py     # QEMU-in-Docker implementation (x86_64 / aarch64)
│       └── physical.py        # Skeleton for future physical hardware
├── docker/
│   ├── router-qemu/           # QEMU (x86_64 + aarch64) + u-boot-qemu + tap-bridge entrypoint
│   ├── wan-gw/                # ISP gateway (NAT, DHCP, DNS, tc netem)
│   └── test-host/             # Virtual test host image (LAN/WAN) and tftp-ctrl role
├── overlays/
│   └── default/               # Base overlay (uci-defaults, init script)
├── tools/                     # Future Cargo workspace for Rust utilities and bench-agent
├── images/                    # (git-ignored) Cached base images and initramfs artifacts
└── run/                       # (git-ignored) Runtime state (compose, qcow2, tftp/, sock/, logs/)
```

#### Configuration Selection
- Defaults to `bench/config/default.toml` (a symlink to the active default profile).
- Explicit selection:
  - `./bench/bench-ctl -c qemu-aarch64 up` -> resolves to `bench/config/qemu-aarch64.toml`.
  - `./bench/bench-ctl -c ./custom.toml up` -> loads the specified file path directly.
- Config files are **self-contained** (no inheritance/includes) to keep profiles readable and explicit.

### 3.2 Uniform Virtual & Physical Hardware Abstraction (`BoardDriver`)

The controller interacts with the router through a unified `BoardDriver` interface:

| Capability / Resource | Virtual Router (`qemu_docker`) | Physical Router (`physical`, future) |
| :--- | :--- | :--- |
| **Power / Reset** | Container start/stop, QMP `system_reset` | Smart plug / USB relay / PoE / manual power cycle |
| **UART** | QEMU Unix socket (`run/<name>/sock/uart.sock`) | `/dev/ttyUSB*` |
| **U-Boot Boot** | UART prompt interception -> `tftpboot` / `boot` | Identical UART prompt interception |
| **Network (LAN / WAN / CTRL)** | `tap` <-> Docker bridge (`net-lan`, `net-wan`, `net-ctrl`) | Host physical NICs / USB-Ethernet / VLANs |
| **TFTP Server** | `tftp-ctrl` container (`dnsmasq`) | Same `dnsmasq` on control/LAN interface |
| **SSH / Tunnels** | `ssh` via `ProxyCommand` (`docker exec` into `tftp-ctrl`) | Direct `ssh` to router IP |

### 3.3 Network Topology (Docker Compose)

All internal segments (`net-wan`, `net-lan`, `net-ctrl`) are created with `internal: true` so bench traffic never collides with host networking.

```text
                       [Internet (Docker uplink NAT)]
                                      │
                               ┌──────┴──────┐
                               │   wan-gw    │  (ISP: NAT, DHCP, DNS, tc netem)
                               └──────┬──────┘
                                      │ net-wan (internal)
                  ┌───────────────────┼───────────────────┐
            [wan-host-1]        ┌─────┴─────┐       [wan-host-2]
                                │  WAN eth1 │
                                │  OpenWrt  │◄──── UART (uart_mux)
                                │ (QEMU +   │
                                │  U-Boot)  │
                  ┌─────────────┤  LAN eth0 ├─────────────┐
                  │             └─────┬─────┘             │ net-lan (internal)
            [lan-host-1]              │             [lan-host-2]
                                      │
                                ┌─────┴─────┐
                                │ CTRL eth2 │ (optional control-LAN)
                                └─────┬─────┘
                                      │ net-ctrl (internal)
                               ┌──────┴──────┐
                               │  tftp-ctrl  │  (dnsmasq TFTP + SSH entry point)
                               └─────────────┘
```

#### Interfaces & Attachment Modes
- **Strict OpenWrt NIC Ordering**:
  - `eth0` — **LAN** (matches OpenWrt default `br-lan` / `192.168.1.1`).
  - `eth1` — **WAN** (DHCP client from `wan-gw`).
  - `eth2` — **Control-LAN** (optional dedicated LAN port for TFTP, SSH, and telemetry so LAN/WAN/firewall tests do not break control connectivity).
- **Deterministic Mapping in `router-qemu`**: Docker does not guarantee interface enumeration order across multiple networks. Therefore, `docker-compose.yml` assigns fixed subnet prefixes per network, and `entrypoint.sh` locates each `ethX` by IP prefix, bridges it at L2 to a `tap` device (preserving its MAC address), and passes NICs to QEMU in strict `LAN -> WAN -> CTRL` order.
- **Note for Physical Devices**:
  - With a dedicated `control-LAN`, the host requires at least **3 physical interfaces** (`WAN`, `LAN`, `control-LAN`).
  - Without `control-LAN` (`control_lan = false`), TFTP boot runs over the single `LAN` interface and control falls back to UART (or `LAN` when networking is up). The virtual bench supports both `control_lan = true` and `false`.
- **Virtual Test Hosts (`lan-host-*`, `wan-host-*`)**:
  - Alpine-based containers with standard networking tools (`iproute2`, `curl`, `iperf3`, `tcpdump`, `mtr`, `socat`, `bind-tools`, `python3`).
  - By default, they flush their Docker-assigned IP and acquire an address via DHCP from OpenWrt (`LAN`) or `wan-gw` (`WAN`), or use static addressing from config.
- **`wan-gw`**:
  - Emulates an ISP router: DHCP/DNS on `net-wan`, outbound NAT (when `wan_internet = true`), and link state / impairment control (`tc netem`).

### 3.4 Base Images, U-Boot & `initramfs` Overlay

#### Base Router Image
- Downloads official OpenWrt release images (`24.10` -> resolved to latest patch release, matching `bench-add`):
  - `aarch64` (`armsr/armv8`): `*-armsr-armv8-generic-squashfs-combined-efi.img.gz` (or `ext4`).
  - `x86_64` (`x86/64`): `*-x86-64-generic-squashfs-combined.img.gz` (or `ext4`).
- Stored read-only under `bench/images/` (with downloaded release archives isolated in `bench/images/.cache/` so `bench-del --purge-cache` on root `.cache/` cannot delete them); defaults to `squashfs` (`disk_fstype = "squashfs" | "ext4"`) to preserve OpenWrt `/rom` + `/overlay` layers. Each run creates a temporary `qcow2` copy-on-write snapshot (`backing_file`) so the base image remains unmodified.

#### U-Boot
- Compiled from pinned upstream U-Boot `v2024.10` in parallel multi-stage builders inside `bench/docker/router-qemu/Dockerfile` (enabling `CONFIG_VIRTIO_NET=y`, `CONFIG_VIRTIO_PCI=y`, `CONFIG_VIRTIO_BLK=y`, `CONFIG_CMD_TFTPBOOT=y`, `CONFIG_BOOTDELAY=5`):
  - `aarch64`: `qemu_arm64_defconfig` -> `/opt/u-boot/aarch64/u-boot.bin` (`-machine virt -cpu cortex-a53`).
  - `x86_64`: `qemu-x86_defconfig` -> `/opt/u-boot/x86_64/u-boot.rom` (`-machine pc -vga none`, `-enable-kvm -cpu host` when `/dev/kvm` is accessible; natively boots 64-bit OpenWrt `bzImage` via `zboot`).
- The controller (`uboot.py`) intercepts autoboot over UART (`Hit any key to stop autoboot`), discovers the target NIC dynamically via `net list` (after `pci enum; virtio scan` on `x86_64`), configures `ethact`/`ipaddr`/`netmask`/`serverip`, and either boots `kernel.bin + initramfs.cpio` over TFTP (`booti`/`zboot`) or boots the base SquashFS disk (`boot_mode = "disk"`).

#### Initramfs + Fast Overlay (Phase 1), Custom Kernels (Phase 4), & ImageBuilder (Future)
- **Phase 1 (Ready-made OpenWrt artifacts)**:
  - `aarch64` (`armsr/armv8`): uses prebuilt `kernel.bin` and `rootfs.cpio.gz`.
  - `x86_64` (`x86/64`): uses prebuilt `kernel.bin` and converts `rootfs.tar.gz` -> `base-rootfs.cpio.gz` once (injecting standard OpenWrt `/init` for `switch_root` into `tmpfs`).
  - Before each boot, `overlay.py` builds `overlay.cpio.gz` in <1s (pure Python `newc` cpio, no root required) and assembles an uncompressed 4-byte-aligned `initramfs.cpio` into the TFTP directory (compatible with kernels compiled without `CONFIG_RD_GZIP`, such as OpenWrt `armsr/armv8`).
  - Overlay contents:
    - `/etc/dropbear/authorized_keys` (dedicated Ed25519 SSH public key auto-generated in git-ignored `.secure_env/ssh/`);
    - `/etc/bench-ctrl.env` (`CONTROL_LAN`, `CTRL_IP`, `CTRL_NETMASK`);
    - `/etc/uci-defaults/99-bench` (`network.ctrl` on `eth2` and `firewall.ctrl` zone when `CONTROL_LAN=1`);
    - `/etc/init.d/bench-agent` (enabled via `/etc/rc.d/S99bench-agent`, emitting `bench-agent: ready` to `/dev/console` and `<5>/dev/kmsg`, and serving as the future debug/tunneling agent hook);
    - optional user overlay directories and extra `.ko` kernel modules.
- **Custom Kernel & Module Injection (`[kernel]` profile override — roadmap slice 4)**:
  - Allow each bench profile to choose between `source = "release"` (default OpenWrt `kernel.bin`), `source = "build"` (compile from shared `src/linux-<kver>` with a base `kconfig/openwrt-bench.fragment` plus per-profile `kconfig_fragments` / inline `kconfig_options`, packing compiled `.ko` modules from `make modules_install` into initramfs), or `source = "path"` (explicit local kernel image + `modules_dir` paired with any OpenWrt rootfs).
- **OpenWrt ImageBuilder (Future)**: build custom release images with arbitrary `kmod-*` and package sets.

### 3.5 Parallel Console (UART) & Port Tunneling

#### UART Multiplexer (`uart_mux.py`)
Attaches to the single UART backend (QEMU Unix socket or `/dev/ttyUSB*`), logs all output to `bench/run/<profile>/logs/uart.log`, and concurrently serves:
1. Controller automation (`uboot.py`, boot readiness detection, emergency commands over UART).
2. Interactive user sessions (`./bench/bench-ctl console`).

#### Port Tunneling (`tunnel.py`)
- **Phase 1 (Standard SSH)**:
  - Host connects to the router via `ssh` with `ProxyCommand docker exec -i <tftp-ctrl> socat - TCP:<router_ip>:22`.
  - Maintains a `ControlMaster` connection with `-L` / `-R` port forwards declared under `[[tunnels]]`.
  - Local tunnel ports bind on host `127.0.0.1` while `net-ctrl` stays isolated.
  - If SSH is unavailable (or `control_lan = false`), service startup/recovery can be triggered via UART.
- **Phase 2 (Rust Agent)**:
  - Replace the tunnel provider with a dedicated Rust binary (router agent + host client) supporting multiplexed telemetry and debug streams over SSH/TCP or UART.

### 3.6 Configuration Format (`bench/config/*.toml`)

Example self-contained profile (`bench/config/qemu-x86_64.toml`):

```toml
[bench]
name = "qemu-x86_64"

[router]
driver = "qemu-docker"         # "qemu-docker" | (future) "physical"
arch = "x86_64"                # "x86_64" | "aarch64"
openwrt_version = "24.10"
boot_mode = "tftp"             # "tftp" | "disk"
disk_fstype = "squashfs"       # "squashfs" | "ext4"
ram_mb = 512
cpus = 2
kvm = "auto"                   # "auto" | "on" | "off"
control_lan = true             # dedicated eth2 for TFTP and management
ctrl_ip = "10.99.0.2"
ctrl_netmask = "255.255.255.0"

[overlay]
ssh_privkey = ".secure_env/ssh/id_ed25519"
ssh_pubkey = ".secure_env/ssh/id_ed25519.pub"
extra_dirs = ["bench/overlays/default"]
extra_kmods = []

[topology]
wan_internet = true
wan_netem = ""                 # e.g. "delay 20ms loss 0.5%"
lan_hosts = ["lan1", "lan2"]
wan_hosts = ["wan1"]

[[tunnels]]
name = "telemetry"
direction = "local"            # "local" (-L) | "remote" (-R)
local_port = 9100
remote_port = 9100
```

### 3.7 CLI Interface (`bench/bench-ctl`)

General syntax:
```bash
./bench/bench-ctl [-c <name|path>] <command> [args...]
```

Core commands:
- `up` — prepare images and overlay, generate `docker-compose.yml`, start topology, launch `uart_mux`, intercept U-Boot and boot OpenWrt, establish tunnels.
- `down` — stop tunnels, `uart_mux`, and Docker Compose; clean up temporary runtime state.
- `status` — display container state, node IPs, UART status, and active tunnels.
- `reboot [--boot tftp|disk]` — reboot router, rebuilding overlay when `--boot tftp`.
- `console` — attach to the multiplexed UART (`Ctrl-]` to detach).
- `ssh [cmd...]` — open an interactive SSH session to the router or execute a command.
- `exec <node> <cmd...>` — execute a command on a test host (`lan1`, `wan1`, `wan-gw`, `tftp-ctrl`) or on the router (`router`).
- `tunnels [up|down|status]` — manage port forwards.
- `wan internet <on|off>` | `wan link <up|down>` | `wan netem <clear|args...>` — control outbound internet NAT, WAN link state, and `tc netem` parameters on `wan-gw`.
- `kernel [build [--force]|info]` — inspect or build the configured bench kernel and modules.

## 4. Key Design Decisions and Trade-offs

- **Docker Compose with `internal: true` networks instead of host networking:** removes the need for `sudo` and keeps bench traffic away from host networking (Section 3.3).
- **Deterministic NIC mapping by subnet prefix:** Docker does not guarantee interface order, so `entrypoint.sh` maps each `ethX` by IP prefix and passes NICs to QEMU in strict `LAN -> WAN -> CTRL` order (Section 3.3).
- **Optional control-LAN (`eth2`):** keeps TFTP, SSH, and telemetry reachable while LAN/WAN/firewall tests run; physical benches without a third NIC fall back to `LAN` plus UART (Section 3.3).
- **Read-only base images with per-run `qcow2` snapshots, `squashfs` by default:** the base image stays unmodified and OpenWrt keeps its `/rom` + `/overlay` layers (Section 3.4).
- **U-Boot built from pinned upstream `v2024.10`:** gives the same UART-driven TFTP/disk boot flow on `x86_64` and `aarch64`, matching physical routers (Sections 3.2 and 3.4).
- **Pure-Python `newc` overlay, uncompressed 4-byte-aligned `initramfs.cpio`:** builds in under a second without root and boots kernels compiled without `CONFIG_RD_GZIP` (Section 3.4).
- **Self-contained TOML profiles without inheritance:** keeps each profile readable and explicit at the cost of repeated fields (Section 3.1).
- **SSH tunnels first, Rust agent later:** standard SSH with `ControlMaster` delivers tunnels now; a dedicated Rust agent replaces it for multiplexed telemetry and debug streams (Section 3.5).

## 5. Phased Roadmap

1. **Foundation — Config, Images & Overlay** *(implemented: `015891d`, `6ecdcac`, `2151719`)*:
   - `bench/config/{qemu-x86_64.toml,qemu-aarch64.toml,default.toml}`, `bench/lib/{config,overlay,images}.py`, `bench/overlays/default/`, `.secure_env/ssh/` keygen, `.gitignore`.
2. **Docker Topology, QEMU/U-Boot & UART** *(implemented: `77b8894`, `429fce8`, `187a7a3`, `b7e7eff`)*:
   - `bench/docker/{router-qemu,wan-gw,test-host}`, multi-stage U-Boot `v2024.10`, `bench/lib/{compose,uart_mux,uboot}.py`, `bench/lib/drivers/{base,qemu_docker,physical}.py`, and live Tier 3 boot verification for `x86_64` KVM and `aarch64`.
3. **CLI Controller, SSH Tunnels & E2E Tests** *(implemented: `4837406`, `792e97f`, `bc569dc`, `7c65c56`)*:
   - `bench/bench-ctl`, `bench/lib/tunnel.py`, `bench/lib/wan.py`, raw-TTY UART console attach, and live Tier 3 E2E integration tests (`lan1 -> router -> wan1`, OpenWrt firewall isolation, outbound internet via `wan-gw`, `wan netem`, SSH, and `127.0.0.1` port tunnels).
4. **Custom Kernel & Module Injection (`bench_custom_kernel`)** *(implemented: `cc7a544`, `9988afd`, `39fa529`, `8907c5f`)*:
   - `[router].target -> targets.toml` SDK toolchain integration, `[kernel]` profile overrides (`source = "release" | "build" | "path"`, `kconfig_fragments`, `kconfig_options`, `localversion`), `kconfig/openwrt-bench.fragment`, `bench/lib/kernel.py`, `kmodloader`+`modprobe` `.ko` module injection + `autoload_kmods`, `bench-ctl kernel build|info`, and live Tier 3 E2E verification (`qemu-x86_64-custom-kernel`).
5. **Future Phases (Post-MVP)** *(planned)*:
   - OpenWrt ImageBuilder integration.
   - Rust `bench-agent` (`bench/tools/`) for multiplexed telemetry and tunneling (SSH + UART).
   - `drivers/physical.py` implementation for real physical routers.

## 6. Out of Scope and Non-Goals

- **Host changes that need `sudo`:** The bench never creates host bridges, TAP devices, or firewall rules. All topology stays inside Docker Compose networks (Section 3.3).
- **Modifying base OpenWrt images:** Release images stay read-only. Changes go only into per-run `qcow2` snapshots and the initramfs overlay (Section 3.4).
- **Non-Linux hosts:** macOS and Windows are not supported. The bench relies on Linux-only host features: KVM acceleration, Docker `internal` networks, and `/dev/ttyUSB*` serial devices for physical routers.
- **Kernel builds inside Docker:** Custom kernels build on the host with the OpenWrt SDK toolchain, not in a build container.

## 7. Open Questions and Future Ideas

- OpenWrt ImageBuilder integration for custom release images with arbitrary `kmod-*` and package sets (roadmap slice 5).
- Rust `bench-agent` for multiplexed telemetry and tunneling over SSH and UART (roadmap slice 5).
- `drivers/physical.py` implementation for real physical routers (roadmap slice 5).
