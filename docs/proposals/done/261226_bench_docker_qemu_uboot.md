# Architecture Proposal: Docker Topology, QEMU/U-Boot Runtime, UART Multiplexer, and Board Drivers
<!-- Link base: write relative links with the repository root as the base. -->

> **Note:** This proposal follows the workflow defined in [ARCHITECT.md](agentic/ARCHITECT.md).

- **Author:** Antigravity Agent
- **Created:** 2026-12-26
- **Status:** implemented
- **Implemented:** 2026-12-26

## 1. Summary

This proposal defines the containerized virtualization and router-control runtime under `bench/`. It introduces three Docker images (`router-qemu`, `wan-gw`, `test-host`) with a pinned multi-stage U-Boot source build (`CONFIG_VIRTIO_NET=y` for both `x86_64` and `aarch64`), a pure-Python readable YAML Docker Compose generator (`bench/lib/compose.py`), a concurrent UART multiplexer (`bench/lib/uart_mux.py`), a U-Boot UART boot controller (`bench/lib/uboot.py`), and a unified `BoardDriver` abstraction (`bench/lib/drivers/`). Together, these components boot OpenWrt routers via U-Boot + TFTP or base disk inside isolated Docker networks without host `sudo`.

## 2. Motivation

The repository now manages bench TOML configs, OpenWrt disk/kernel/initramfs artifacts, `.secure_env/ssh/` keys, and `overlay.cpio.gz` archives (`015891d`, `6ecdcac`, `2151719`; see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)). However, nothing yet launches QEMU, serves TFTP, emulates LAN/WAN/control networks, multiplexes UART, or intercepts U-Boot.

To execute virtual routers with the same control model planned for physical routers (see [docs/SKETCH.md](docs/SKETCH.md)), we need a rootless Docker-based runtime that:

- Emulates isolated `LAN`, `WAN`, optional `control-LAN`, ISP gateway (`wan-gw`), and virtual test hosts (`lan-host-*`, `wan-host-*`).
- Compiles U-Boot from pinned upstream source for both `x86_64` and `aarch64` with `CONFIG_VIRTIO_NET=y` so both architectures use identical `virtio-net-pci` interfaces and prompts.
- Multiplexes the single router UART across logging, U-Boot automation, and interactive console sessions.
- Encapsulates QEMU/Docker mechanics behind `BoardDriver` so future physical hardware plugs into the exact same controller.

## 3. Current Architecture

The `bench/` package currently contains configuration loading, overlay building, and OpenWrt image provisioning with zero external Python dependencies (`docs/ARCHITECTURE.md`).

```mermaid
flowchart TD
    TOML[bench/config/*.toml] --> CFG[bench/lib/config.py]
    CFG --> IMG[bench/lib/images.py]
    CFG --> OVL[bench/lib/overlay.py]
    IMG --> BIMGS[bench/images/]
    OVL --> TFTP[initramfs.cpio.gz]
```

Current contracts this proposal extends:

- `bench/lib/config.py` defines `TopologyConfig(wan_internet, wan_netem, lan_hosts, wan_hosts)` without a multi-bench subnet offset yet.
- `bench/lib/images.py` outputs read-only `disk-<fstype>.img`, `kernel.bin`, and `base-rootfs.cpio.gz` under `bench/images/<ver>-<arch>/`.
- `bench/overlays/default/etc/uci-defaults/99-bench` expects `eth2` to be the dedicated `control-LAN` NIC and `bench/overlays/default/etc/init.d/bench-agent` emits `bench-agent: ready` on boot.

## 4. Proposed Changes

We extend `TopologyConfig` with `subnet_index`, add three Docker images under `bench/docker/`, and implement compose generation, UART multiplexing, U-Boot automation, and board drivers under `bench/lib/`.

### Structural Changes

Create and update the following files:

- `bench/lib/config.py`, `bench/config/{qemu-x86_64.toml,qemu-aarch64.toml}`, `bench/lib/images.py`, and `bench/overlays/default/`:
  - Add `subnet_index: int = 0` (`0..20`) to `TopologyConfig`. Set `subnet_index = 0` in `qemu-x86_64.toml` and `subnet_index = 1` in `qemu-aarch64.toml` so both profiles run concurrently without Docker subnet collisions.
  - Switch `ARCH_SPECS["x86_64"].disk_regex_by_fstype` in `bench/lib/images.py` to `generic-{fstype}-combined-efi\.img\.gz$` so U-Boot `qemu-x86_64` boots base disk images uniformly via UEFI (`bootflow`/`bootefi`), matching `aarch64`.
  - Add symlink `bench/overlays/default/etc/rc.d/S99bench-agent -> ../init.d/bench-agent` so `procd` executes `bench-agent` on boot, and update `bench/overlays/default/etc/init.d/bench-agent` to write `bench-agent: ready` to `/dev/console` (and `<5>` to `/dev/kmsg`) for reliable UART detection.
- `bench/docker/`:
  - `router-qemu/Dockerfile` and `router-qemu/entrypoint.sh` — multi-stage image compiling upstream U-Boot `v2024.10` (`qemu-x86_64` -> `/opt/u-boot/x86_64/u-boot.rom` and `qemu_arm64` -> `/opt/u-boot/aarch64/u-boot.bin`) with `CONFIG_VIRTIO_NET=y`, `CONFIG_VIRTIO_PCI=y`, `CONFIG_VIRTIO_BLK=y`, `CONFIG_CMD_TFTPBOOT=y`, and `CONFIG_BOOTDELAY=5`. Runtime stage installs QEMU (`qemu-system-x86`, `qemu-system-arm`, `qemu-utils`) and bridges container NICs to `tap` devices in strict `LAN -> WAN -> CTRL` order.
  - `wan-gw/Dockerfile` and `wan-gw/entrypoint.sh` — Alpine ISP gateway providing WAN DHCP/DNS (`dnsmasq`), optional outbound NAT (`iptables` MASQUERADE when `WAN_INTERNET=1`), and optional `tc netem`.
  - `test-host/Dockerfile` and `test-host/entrypoint.sh` — Alpine image serving three roles via `HOST_MODE`: `dhcp` (`lan-host-*`, `wan-host-*`), `static`, and `tftp-ctrl` (`dnsmasq` TFTP server + SSH `ProxyCommand` hop via `socat`).
- `bench/lib/compose.py`:
  - Pure-Python readable YAML serializer (`dump_yaml()`) without `PyYAML`.
  - `build_compose_spec()` and `write_compose_file()` generating `bench/run/<name>/docker-compose.yml`.
- `bench/lib/uart_mux.py`:
  - Non-blocking `selectors`-based `UartMuxServer` + CLI entrypoint (`python3 -m bench.lib.uart_mux`) + `UartMuxClient`.
- `bench/lib/uboot.py`:
  - `UBootController` intercepting autoboot over `UartMuxClient`, executing TFTP or disk boot, and waiting for OpenWrt readiness.
- `bench/lib/drivers/`:
  - `__init__.py` — factory `create_driver(cfg, run_dir, artifacts)`.
  - `base.py` — `BoardDriver` abstract base class.
  - `qemu_docker.py` — `QemuDockerDriver` managing `qcow2` snapshots, `docker compose`, and QMP `system_reset`.
  - `physical.py` — `PhysicalBoardDriver` skeleton raising `NotImplementedError`.

```mermaid
flowchart TD
    CFG[BenchConfig] --> DRV[BoardDriver / QemuDockerDriver]
    CFG --> CMP[bench/lib/compose.py]
    CMP --> YML[run/name/docker-compose.yml]
    DRV -->|docker compose & QMP| RQ[Container: router-qemu]
    DRV -->|spawns| MUX[bench/lib/uart_mux.py]
    RQ -->|sock/uart.sock| MUX
    MUX -->|logs/uart.log| LOG[UART Log]
    MUX -->|sock/mux.sock| UBOOT[bench/lib/uboot.py]
    MUX -->|sock/mux.sock| CON[Interactive Console Client]
    RQ --- NETL[net-lan internal]
    RQ --- NETW[net-wan internal]
    RQ --- NETC[net-ctrl internal]
    NETL --- LH[lan-host-*]
    NETW --- WH[wan-host-*]
    NETW --- WG[wan-gw + NAT]
    NETC --- TFTP[tftp-ctrl: dnsmasq TFTP + socat]
```

### Data and Type Changes

- `TopologyConfig` (`bench/lib/config.py`):
  - Add `subnet_index: int = 0` validated in range `0..20`.
- `ComposeLayout` (`bench/lib/compose.py`):
  - Frozen dataclass holding computed Docker IPAM prefixes (`wan_prefix`, `lan_prefix`, `ctrl_prefix`), derived `tftp_server_ip`, `router_mgmt_ip`, and container names (`project_name = f"openwrt-bench-{cfg.name}"`, `tftp_container_name`).
  - Docker IPAM subnets use `172.<30 + subnet_index>.10.0/24` (WAN), `172.<30 + subnet_index>.20.0/24` (LAN), and `172.<30 + subnet_index>.99.0/24` (CTRL). These Docker IPAM addresses serve solely for deterministic interface discovery inside `entrypoint.sh`. After discovery, `router-qemu` flushes container IPs and bridges L2 frames directly to QEMU, while logical bench addressing uses `192.168.1.0/24` (LAN), `10.20.0.0/24` (WAN), and `router.ctrl_ip`/`router.ctrl_netmask` (CTRL).
  - When `control_lan = true`, `tftp_server_ip` is derived from `ipaddress.IPv4Interface(f"{ctrl_ip}/{ctrl_netmask}")` as the first usable host address different from `ctrl_ip` (for default `10.99.0.2/24`, this yields `10.99.0.1`). When `control_lan = false`, `router_mgmt_ip` is `192.168.1.1` and `tftp_server_ip` is `192.168.1.2`.
- `BoardDriver` (`bench/lib/drivers/base.py`):
  - Abstract methods: `prepare()`, `start()`, `stop()`, `reset()`, `is_running() -> bool`, `uart_backend_path() -> Path`, `ssh_proxy_command() -> list[str] | None`, `router_mgmt_ip() -> str`, `tftp_server_ip() -> str`.
- `UartMuxClient` (`bench/lib/uart_mux.py`):
  - Context manager over `sock/mux.sock` with `send(data: bytes)`, `send_line(line: str)`, `read_until(patterns: Sequence[bytes | re.Pattern[bytes]], timeout: float) -> tuple[int, bytes]`.
- `UBootBootResult` (`bench/lib/uboot.py`):
  - Frozen dataclass recording `boot_mode`, `arch`, `ready_marker`, and `elapsed_seconds`.

### Concurrency and State Changes

- `UartMuxServer` runs in a single-threaded `selectors.DefaultSelector` event loop (no thread races or lock inversions). It broadcasts every byte received from the backend socket to `logs/uart.log` and all connected client sockets, drops slow/broken clients cleanly on `BrokenPipeError`/`BlockingIOError`, and forwards bytes written by any client to the backend.
- `router-qemu/entrypoint.sh` sets `umask 000` before `exec qemu-system-*` and passes `-serial unix:/run/bench/sock/uart.sock,server=on,wait=on` so QEMU pauses at instruction 0 until `UartMuxServer` connects (eliminating the container-startup vs `BOOTDELAY` race) and host sockets remain accessible without `sudo`.
- Each bench profile stores mutable runtime state under `bench/run/<cfg.name>/` (`docker-compose.yml`, `disk.qcow2`, `tftp/`, `sock/`, `logs/`, `uart_mux.pid`). Bind mounts inside `router-qemu` remain strictly disjoint: `run_dir/sock:/run/bench/sock`, `artifacts.disk_image:/images/base.img:ro`, and `run_dir/disk.qcow2:/images/disk.qcow2`.
- `QemuDockerDriver.prepare()` creates `bench/run/<name>/disk.qcow2` as a copy-on-write snapshot backed by `/images/base.img` via `docker run --rm --user <uid>:<gid> --entrypoint qemu-img ... create -f qcow2 -F raw -b /images/base.img /images/disk.qcow2` so `disk.qcow2` is owned by the host user and requires no host `qemu-utils`.

### Integration Changes

- **Docker Engine & Docker Compose v5:** `QemuDockerDriver` invokes `docker build` (on demand or when image missing) and `docker compose -p <project> -f <compose_file> up -d` / `down -v --remove-orphans`.
- **QEMU QMP Protocol:** `QemuDockerDriver.reset()` connects to `sock/qmp.sock`, performs the QMP greeting + `{"execute": "qmp_capabilities"}` handshake, and sends `{"execute": "system_reset"}`.
- **U-Boot TFTP Boot Commands (`bench/lib/uboot.py`):**
  - Control-LAN enabled (`control_lan = true`): `setenv ethact virtio#2`, `setenv ipaddr <ctrl_ip>`, `setenv netmask <ctrl_netmask>`, `setenv serverip <layout.tftp_server_ip>`.
  - Control-LAN disabled (`control_lan = false`): `setenv ethact virtio#0`, `setenv ipaddr 192.168.1.1`, `setenv netmask 255.255.255.0`, `setenv serverip 192.168.1.2`.
  - `aarch64` (`boot_mode = "tftp"`): `tftpboot 0x40200000 kernel.bin`, `tftpboot 0x44000000 initramfs.cpio.gz`, `setenv bootargs "console=ttyAMA0,115200"`, `booti 0x40200000 0x44000000:${filesize} ${fdtcontroladdr}`.
  - `x86_64` (`boot_mode = "tftp"`): `tftpboot 0x01000000 kernel.bin`, `tftpboot 0x04000000 initramfs.cpio.gz`, `setenv bootargs "console=ttyS0,115200"`, `zboot 0x01000000 - 0x04000000 ${filesize}`.
  - `boot_mode = "disk"`: executes `boot` from U-Boot prompt to boot the attached VirtIO disk image.

## 5. Trade-offs

### Benefits

- **Uniform `virtio-net-pci` and U-Boot behavior:** Compiling pinned U-Boot `v2024.10` for both `x86_64` and `aarch64` guarantees `virtio-net` support, identical `=> ` prompts, and reproducible `bootdelay` across architectures.
- **Zero host `sudo` and zero pip dependencies:** Docker Compose isolates all L2 bridges, NAT, and test hosts; the built-in YAML serializer avoids `PyYAML`.
- **Parallel console and automation:** `UartMuxServer` records every boot byte in `uart.log` while allowing `uboot.py` and interactive console clients to attach simultaneously.
- **Immutable base disks:** Per-run `qcow2` snapshots preserve read-only SquashFS base images across runs.
- **Hardware-ready boundary:** `BoardDriver` and `UartMuxServer` work identically when a physical `/dev/ttyUSB*` backend replaces `uart.sock`.

### Costs and Risks

- **First-time Docker build duration:** Compiling two U-Boot targets in `router-qemu/Dockerfile` takes 1–2 minutes on the first build. Mitigation: Docker layer caching makes subsequent builds instantaneous, and multi-stage copying keeps runtime image size minimal.
- **U-Boot `x86_64` `zboot` / KVM interaction:** Certain QEMU `x86_64` machine/CPU flag combinations with `u-boot.rom` and `-enable-kvm` can hang early boot or misdetect serial consoles. Mitigation: validate live `x86_64` (KVM) and `aarch64` boots in Tier 3 integration tests during implementation and document exact verified QEMU flags.
- **Docker Compose L2 MAC filtering:** Docker's Linux bridge drops frames if container NIC MAC does not match or promiscuous mode is missing. Mitigation: `router-qemu/entrypoint.sh` copies each container `ethX` MAC onto the corresponding QEMU `virtio-net-pci` device and enables `promisc on` on both bridge ports.

### Alternatives Considered

- **Ubuntu `u-boot-qemu` apt package:** Rejected because `qemu-x86_64` builds may omit `CONFIG_VIRTIO_NET`, forcing `e1000` fallback and introducing distro-version drift.
- **Writing JSON into `docker-compose.yml`:** Rejected because generated compose files are harder to read and debug than clean YAML.
- **Host `ip netns` + Linux bridges:** Rejected because creating host bridges, `tap` devices, and `iptables` NAT requires host `sudo`.

## 6. Implementation Plan

Execute this proposal using [agentic/WORKFLOW.md](agentic/WORKFLOW.md) under the **Standard change** plan tier in `project/PLAN_bench_docker_qemu_uboot.md` (local-only file; not tracked by Git).

- **High-Risk Categories triggered:** `high:infrastructure,concurrency,public-interface` (Docker network/NAT infrastructure, multi-client `uart_mux` concurrency, `TopologyConfig` schema update, and `BoardDriver` public interface).
- **Plan Verification Tier:** `dependency` (minimum gate for every task).

### Phase 1: `subnet_index`, `combined-efi`, `S99bench-agent`, & Readable YAML Compose Generator

- **Goal:** Add `subnet_index` to `TopologyConfig`, switch `x86_64` disk images to `combined-efi`, enable `bench-agent` in `etc/rc.d/`, and implement `bench/lib/compose.py` with a pure-Python readable YAML serializer.
- **Files to touch:** `bench/lib/config.py`, `bench/config/qemu-x86_64.toml`, `bench/config/qemu-aarch64.toml`, `bench/lib/images.py`, `bench/overlays/default/etc/init.d/bench-agent`, `bench/overlays/default/etc/rc.d/S99bench-agent`, `bench/lib/compose.py`, `tests/unit/test_bench_config.py`, `tests/unit/test_bench_images.py`, `tests/unit/test_bench_overlay.py`, `tests/unit/test_bench_compose.py`.
- **Approach:**
  1. Add `subnet_index: int = 0` (`0..20`) to `TopologyConfig` and validate it in `load_bench_config()`. Set `subnet_index = 0` in `qemu-x86_64.toml` and `subnet_index = 1` in `qemu-aarch64.toml`.
  2. Update `ARCH_SPECS["x86_64"].disk_regex_by_fstype` in `bench/lib/images.py` to `generic-{fstype}-combined-efi\.img\.gz$` and update `tests/unit/test_bench_images.py`.
  3. Add relative symlink `bench/overlays/default/etc/rc.d/S99bench-agent -> ../init.d/bench-agent`, update `bench-agent` to write `bench-agent: ready` to `/dev/console` and `<5>` to `/dev/kmsg`, and verify `etc/rc.d/S99bench-agent` in `tests/unit/test_bench_overlay.py`.
  4. Implement `dump_yaml(data: Any) -> str` in `bench/lib/compose.py` supporting nested `dict`, `list`, quoted scalars (handling YAML special chars like `:`, `#`, `true`, `false`, empty strings), `bool`, and `int`.
  5. Implement `compute_layout(cfg: BenchConfig) -> ComposeLayout` (deriving `tftp_server_ip` from `ctrl_ip`/`ctrl_netmask` when `control_lan = true`) and `build_compose_spec(cfg, run_dir, artifacts) -> dict[str, Any]` with strictly disjoint mounts (`run_dir/sock:/run/bench/sock`, `artifacts.disk_image:/images/base.img:ro`, `run_dir/disk.qcow2:/images/disk.qcow2`).
  6. Write `docker-compose.yml` atomically via `.tmp` + `Path.replace()`.
- **Tips and hints:**
  - Quote strings starting with digits, IP addresses, or `:` (like volume mounts `"./tftp:/tftp:ro"`) cleanly in `dump_yaml()` so Docker Compose never misparses strings as floats/booleans.
  - Assign deterministic static container IPv4 addresses on each Docker network (`router`: `.250`, `wan-gw`: `.254`, `tftp-ctrl`: `.253`) so `entrypoint.sh` prefix matching always succeeds.
- **References:** [bench/lib/config.py](bench/lib/config.py), [docs/SKETCH.md](docs/SKETCH.md) (Section 4).

### Phase 2: Docker Images (`router-qemu`, `wan-gw`, `test-host`) with Multi-Stage U-Boot Build

- **Goal:** Create the three Docker images and POSIX/Bash entrypoints, including pinned multi-stage U-Boot `v2024.10` compilation with `CONFIG_VIRTIO_NET=y` for `x86_64` and `aarch64`.
- **Files to touch:** `bench/docker/router-qemu/Dockerfile`, `bench/docker/router-qemu/entrypoint.sh`, `bench/docker/wan-gw/Dockerfile`, `bench/docker/wan-gw/entrypoint.sh`, `bench/docker/test-host/Dockerfile`, `bench/docker/test-host/entrypoint.sh`.
- **Approach:**
  1. In `router-qemu/Dockerfile` builder stage: install `build-essential`, `gcc-multilib`, `gcc-aarch64-linux-gnu`, `bison`, `flex`, `bc`, `device-tree-compiler`, `swig`, `libssl-dev`, `libgnutls28-dev`, `uuid-dev`, `python3`, `python3-dev`, `python3-setuptools`, `python3-pyelftools`, `curl`, `ca-certificates`. Download `https://github.com/u-boot/u-boot/archive/refs/tags/v2024.10.tar.gz`, verify SHA-256, configure `qemu-x86_64_defconfig` with `scripts/config --enable VIRTIO --enable VIRTIO_PCI --enable VIRTIO_NET --enable VIRTIO_BLK --enable CMD_TFTPBOOT --enable CMD_ZBOOT --set-val BOOTDELAY 5`, run `make olddefconfig && make -j$(nproc) u-boot.rom`; then configure `qemu_arm64_defconfig` with `CROSS_COMPILE=aarch64-linux-gnu-`, enable the same VirtIO/TFTP/BOOTI options (`BOOTDELAY 5`), and build `u-boot.bin`.
  2. Copy `/opt/u-boot/x86_64/u-boot.rom` and `/opt/u-boot/aarch64/u-boot.bin` into the Ubuntu 24.04 runtime stage alongside `qemu-system-x86`, `qemu-system-arm`, `qemu-utils`, `iproute2`, `socat`.
  3. Write `router-qemu/entrypoint.sh`: match `ethX` by `LAN_MATCH_PREFIX`, `WAN_MATCH_PREFIX`, optional `CTRL_MATCH_PREFIX`; flush IP, create `tap-*` + `br-*` bridges preserving MACs, set `umask 000`, and `exec qemu-system-{x86_64,aarch64}` with `-serial unix:/run/bench/sock/uart.sock,server=on,wait=on`, `-qmp unix:/run/bench/sock/qmp.sock,server=on,wait=off`, `-drive file=/images/disk.qcow2,if=virtio,format=qcow2`, and `virtio-net-pci` NICs in strict `LAN -> WAN -> CTRL` order.
  4. Write `wan-gw/{Dockerfile,entrypoint.sh}` (Alpine, NAT MASQUERADE when `WAN_INTERNET=1`, `dnsmasq` WAN DHCP/DNS on `10.20.0.1/24`, optional `tc netem`).
  5. Write `test-host/{Dockerfile,entrypoint.sh}` (Alpine, modes `tftp-ctrl`, `dhcp`, `static`).
- **Tips and hints:**
  - Verify `bash -n bench/docker/router-qemu/entrypoint.sh`, `sh -n bench/docker/wan-gw/entrypoint.sh`, and `sh -n bench/docker/test-host/entrypoint.sh`.
  - On `x86_64`, `qemu-x86_64_defconfig` builds a 64-bit SPL + U-Boot ROM (`u-boot.rom`) launched with `qemu-system-x86_64 -machine pc -bios /opt/u-boot/x86_64/u-boot.rom`. Check serial output (`-nographic`) during build verification; if `qemu-x86_64` requires `CONFIG_SYS_NS16550` serial settings, verify `=> ` appears on `uart.sock`.
  - When `qemu-system-x86_64` runs with `-enable-kvm`, pass `-cpu host`; without KVM, pass `-cpu qemu64`.
- **References:** [docs/SKETCH.md](docs/SKETCH.md) (Sections 4 and 5.2).

### Phase 3: Concurrent UART Multiplexer (`uart_mux.py`) and U-Boot Controller (`uboot.py`)

- **Goal:** Implement `bench/lib/uart_mux.py` and `bench/lib/uboot.py` with full offline Triad unit tests using fake Unix sockets.
- **Files to touch:** `bench/lib/uart_mux.py`, `bench/lib/uboot.py`, `tests/unit/test_bench_uart_mux.py`, `tests/unit/test_bench_uboot.py`.
- **Approach:**
  1. Implement `UartMuxServer(backend_path, mux_socket_path, log_path)` using `selectors.DefaultSelector`:
     - Supports Unix socket backends (retrying connect until QEMU creates `uart.sock`) and serial character devices (future physical hardware).
     - Broadcasts backend reads to `log_path` (flushed immediately) and all connected `mux.sock` clients; forwards client writes to backend.
     - Exposes `python3 -m bench.lib.uart_mux --backend <path> --socket <mux.sock> --log <uart.log>` for background daemon execution.
  2. Implement `UartMuxClient(mux_socket_path)` with `send()`, `send_line()`, and `read_until(patterns, timeout)` supporting both `bytes` substrings and compiled `re.Pattern[bytes]`.
  3. Implement `UBootController(client, cfg, layout)`:
     - `interrupt_autoboot(timeout=30.0)`: listens for `Hit any key to stop autoboot` (or sends periodic `\n` when U-Boot banner appears) until `=> ` prompt matches.
     - `boot_tftp(timeout=120.0)`: sends `setenv ethact`, `ipaddr`, `netmask`, `serverip`, runs `tftpboot` for `kernel.bin` and `initramfs.cpio.gz` checking for `Bytes transferred =` after each transfer, runs `booti` (`aarch64`) or `zboot` (`x86_64`), and waits for `bench-agent: ready` or OpenWrt console banner.
     - `boot_disk(timeout=120.0)`: runs `boot` and waits for OpenWrt console banner.
- **Tips and hints:**
  - Always send `\r` (or `\n` with short pacing) to U-Boot and wait for `=> ` after each `setenv` / `tftpboot` command so slow TCG `aarch64` emulation never drops characters.
  - Record full captured output in timeout error messages (`UBootError`) to make debugging boot failures trivial.
- **References:** [bench/overlays/default/etc/init.d/bench-agent](bench/overlays/default/etc/init.d/bench-agent), [docs/SKETCH.md](docs/SKETCH.md) (Section 6).

### Phase 4: Unified `BoardDriver` (`qemu_docker.py`, `physical.py`) & Tier 3 Live Boot Verification

- **Goal:** Implement `BoardDriver` ABC, `QemuDockerDriver`, `PhysicalBoardDriver` skeleton, offline driver unit tests, and Tier 3 live boot integration test for both `x86_64` and `aarch64`.
- **Files to touch:** `bench/lib/drivers/__init__.py`, `bench/lib/drivers/base.py`, `bench/lib/drivers/qemu_docker.py`, `bench/lib/drivers/physical.py`, `tests/unit/test_bench_drivers.py`, `tests/integration/__init__.py`, `tests/integration/test_qemu_uboot_boot.py`.
- **Approach:**
  1. Define `BoardDriver` ABC in `base.py` and `PhysicalBoardDriver` skeleton in `physical.py`.
  2. Implement `QemuDockerDriver` in `qemu_docker.py`:
     - `prepare()`: ensures Docker images are built (`openwrt-bench/{router-qemu,wan-gw,test-host}`), creates `run_dir/{tftp,sock,logs}`, copies `kernel.bin` and assembled `initramfs.cpio.gz` into `run_dir/tftp/`, creates CoW `run_dir/disk.qcow2` backed by read-only `artifacts.disk_image`, and writes `run_dir/docker-compose.yml`.
     - `start()`: runs `docker compose -p <project> -f <compose> up -d`, waits for `sock/uart.sock`, launches `uart_mux` background process (recording `uart_mux.pid`), and waits for `sock/mux.sock`.
     - `reset()`: sends QMP `qmp_capabilities` + `system_reset` over `sock/qmp.sock`.
     - `stop()`: stops `uart_mux` cleanly via PID file and runs `docker compose -p <project> -f <compose> down -v --remove-orphans`.
     - `ssh_proxy_command()`: returns `["docker", "exec", "-i", layout.tftp_container_name, "socat", "-", f"TCP:{mgmt_ip}:22"]`.
  3. Add offline Triad unit tests in `tests/unit/test_bench_drivers.py` (mocking `subprocess` and testing QMP `system_reset` against a fake Unix socket).
  4. Add Tier 3 integration test `tests/integration/test_qemu_uboot_boot.py` (gated by `BENCH_INTEGRATION=1` env var so default offline `unittest` runs stay < 1s) verifying live `x86_64` and `aarch64` U-Boot TFTP boot with overlay (`bench-agent: ready`), `disk` boot preserving base disk SHA-256, and clean teardown.
- **Tips and hints:**
  - Verify `qemu-img create` runs with `--user <uid>:<gid>` and backing path `/images/base.img` (mounted `:ro` inside `router-qemu`) writing `/images/disk.qcow2` so the file stays owned by the host user and resolves inside QEMU!
  - Always clean up containers and `uart_mux` in `try ... finally` blocks inside integration tests.
- **References:** [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tier 3), [docs/SKETCH.md](docs/SKETCH.md) (Sections 3 and 5).

## 7. Implementation Guidance

### Approach Rationale

- **Docker IPAM vs Logical Bench Subnets:** Docker bridge networks require non-overlapping IPAM subnets on the host, while OpenWrt tests expect canonical `192.168.1.0/24` LAN and `10.99.0.0/24` CTRL addressing. Using `172.<30+subnet_index>.{10,20,99}.0/24` strictly for interface discovery and flushing IPs at L2 lets parallel benches coexist without altering router configs.
- **CoW `qcow2` Backing Path Inside Container:** Creating `disk.qcow2` with backing file `/images/base.img` (mounted `:ro` inside `router-qemu`) avoids host `qemu-utils` dependency and guarantees QEMU always resolves the backing file path.
- **Multi-Stage U-Boot Source Build:** Guarantees identical `virtio-net-pci` support and CLI prompts on both `x86_64` and `aarch64` without relying on distro-specific `u-boot-qemu` defconfigs.
- **Single-Threaded `selectors` UART Mux:** Eliminates thread synchronization bugs while supporting simultaneous logging, U-Boot automation, and interactive user console attach/detach.

### Prerequisites

An implementer should understand:

- **QEMU QMP protocol:** Line-delimited JSON over Unix socket: read initial greeting banner, send `{"execute": "qmp_capabilities"}\n`, read `{"return": {}}`, then send `{"execute": "system_reset"}\n`.
- **U-Boot TFTP boot on QEMU:** `aarch64` loads raw `Image` (`kernel.bin`) + `initramfs.cpio.gz` and boots via `booti <kaddr> <raddr>:<size> ${fdtcontroladdr}`; `x86_64` loads `bzImage` (`kernel.bin`) + `initramfs.cpio.gz` and boots via `zboot <kaddr> - <raddr> <size>`.
- **Docker L2 bridging inside a container:** Requires `cap_add: [NET_ADMIN]` and `/dev/net/tun` (no `--privileged`, no host `sudo`).
- **Existing repo conventions:** Python 3 stdlib only, zero external packages, English for all docs/comments/logs (see [AGENTS.md](AGENTS.md)).

### Tips and Hints

- Run offline unit tests with `python3 -I -m unittest discover -s tests/unit -v`.
- Validate generated `docker-compose.yml` syntax directly with `docker compose -f <file> config --quiet` during integration verification.
- Check `logs/uart.log` immediately if U-Boot or OpenWrt boot times out — every serial byte is flushed there in real time.
- Remember that `aarch64` runs under TCG emulation on `x86_64` hosts, so allow a generous `boot_tftp` timeout (e.g. 120–180s) for `aarch64`.

### Reference Material

- [AGENTS.md](AGENTS.md) — Workflow rules, language convention, and `docs/proposals/done/` tracking override.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Current implemented bench foundation (`config.py`, `overlay.py`, `images.py`).
- [docs/SKETCH.md](docs/SKETCH.md) — Full virtual/HIL bench design.
- [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) — Tier 1–3 testing rules and clean teardown invariants.
- [bench/lib/config.py](bench/lib/config.py) — Existing config dataclasses and validation helpers.
- [bench/lib/overlay.py](bench/lib/overlay.py) — `assemble_initramfs()` and `build_overlay_cpio_gz()`.
- [bench/lib/images.py](bench/lib/images.py) — `BenchArtifacts` and `ensure_bench_artifacts()`.

## 8. Testing Strategy

Aligned with [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tiers 1–3):

### Unit Tests (Tiers 1–2, Offline, Fast)

- `tests/unit/test_bench_config.py` (extended): validates `subnet_index` defaults, valid bounds (`0..20`), and out-of-range rejection.
- `tests/unit/test_bench_compose.py`:
  - **Happy path:** Generates readable YAML for `qemu-x86_64` and `qemu-aarch64` with `control_lan = true`, verifying `net-wan`/`net-lan`/`net-ctrl` (`internal: true`), `subnet_index` IP offsets, `router`, `wan-gw`, `tftp-ctrl`, and host containers.
  - **Edge cases:** `control_lan = false` (omits `net-ctrl`, attaches `tftp-ctrl` to `net-lan`), `wan_internet = false`, empty `lan_hosts`/`wan_hosts`, special YAML characters in `wan_netem`.
  - **Negative cases:** Invalid YAML input or non-writable target path leaves no `.tmp` files.
- `tests/unit/test_bench_uart_mux.py`:
  - **Happy path:** Launches `UartMuxServer` against a fake backend Unix socket; verifies simultaneous reads by two `UartMuxClient` instances, writes forwarded to backend, and exact byte capture in `logs/uart.log`.
  - **Edge cases:** Client disconnect does not disrupt remaining clients; fragmented multi-chunk serial reads match `read_until()`.
  - **Negative cases:** `read_until()` timeout raises `TimeoutError` with captured output; missing backend socket times out cleanly.
- `tests/unit/test_bench_uboot.py`:
  - **Happy path:** Fake U-Boot responder over Unix socket verifies prompt interception, `setenv` commands, `tftpboot` + `booti` (`aarch64`) / `zboot` (`x86_64`), and `bench-agent: ready` detection.
  - **Edge cases:** `control_lan = false` selects `virtio#0` (`192.168.1.1`/`192.168.1.2`); `boot_mode = "disk"` runs `boot`.
  - **Negative cases:** TFTP failure (`TFTP error:` / timeout) or missing autoboot prompt raises `UBootError` cleanly.
- `tests/unit/test_bench_drivers.py`:
  - **Happy path:** `create_driver()` returns `QemuDockerDriver`; `QemuDockerDriver.reset()` completes QMP handshake + `system_reset` against a fake Unix socket; `ssh_proxy_command()` returns valid `docker exec ... socat` command.
  - **Edge cases:** `control_lan = false` returns `192.168.1.1` as management IP and `192.168.1.2` as TFTP IP.
  - **Negative cases:** `PhysicalBoardDriver` methods raise `NotImplementedError`; broken QMP socket raises `RuntimeError`.
- Shell syntax checks (`bash -n` / `sh -n`) on all three `bench/docker/*/entrypoint.sh` scripts.

### End-to-End / Integration Tests (Tier 3, `BENCH_INTEGRATION=1`)

- `tests/integration/test_qemu_uboot_boot.py`:
  - Builds Docker images (`router-qemu`, `wan-gw`, `test-host`).
  - Boots `qemu-x86_64` (KVM) and `qemu-aarch64` via U-Boot + TFTP with overlay; asserts `bench-agent: ready` appears in `uart.log` and `UartMuxClient` reads concurrently.
  - Resets via QMP `system_reset` into `boot_mode = "disk"`, asserts base disk SHA-256 in `bench/images/` is unchanged.
  - Verifies clean teardown (`docker compose down` leaves zero bench containers, networks, or `uart_mux` processes).

### Invariant Checks

- **Stdlib-only offline tests:** `python3 -I -m unittest discover -s tests/unit -v` exits `0` without Docker or network.
- **No host `sudo`:** All Docker/QEMU/networking steps run as the unprivileged user in the `docker` group.
- **Immutable base disk images:** Base disk SHA-256 under `bench/images/` never changes during VM runs.
- **Clean teardown:** Zero leftover containers, networks, or `uart_mux` processes after `driver.stop()`.

## 9. Open Questions

- `non-blocking`: Exact SHA-256 of `u-boot-v2024.10.tar.gz` (from GitHub) and any minor `qemu-x86_64_defconfig` kconfig tweaks required for serial console + `zboot` will be verified empirically when building `bench/docker/router-qemu/Dockerfile` during implementation Phase 2.

## Validation Record

- **Validated:** 2026-12-26 (per [VALIDATE.md](agentic/VALIDATE.md))
- **Findings:** 3 critical, 4 warnings — all 7 resolved in place:
  - `critical` (#1): Added `bench/overlays/default/etc/rc.d/S99bench-agent -> ../init.d/bench-agent` and direct `/dev/console` + `<5>/dev/kmsg` logging so `procd` actually executes `bench-agent` and emits `bench-agent: ready` on UART.
  - `critical` (#2): Changed QEMU serial to `wait=on` and `CONFIG_BOOTDELAY=5` so QEMU pauses at instruction 0 until `uart_mux` attaches, eliminating the `docker compose up` startup race.
  - `critical` (#3): Switched `ARCH_SPECS["x86_64"]` disk image regex in `bench/lib/images.py` to `combined-efi.img.gz` so U-Boot `qemu-x86_64` boots base disks via UEFI (`bootflow`/`bootefi`), matching `aarch64`.
  - `warning` (#4): Added `gcc-multilib` and `binman` dependencies (`uuid-dev`, `libgnutls28-dev`, `python3-pyelftools`, `python3-setuptools`, `swig`, `device-tree-compiler`, `python3-dev`) to `router-qemu/Dockerfile` builder stage.
  - `warning` (#5): Separated bind mounts inside `router-qemu` (`run_dir/sock:/run/bench/sock`, `artifacts.disk_image:/images/base.img:ro`, `run_dir/disk.qcow2:/images/disk.qcow2`).
  - `warning` (#6): Passed `--user <uid>:<gid>` to `docker run --rm --entrypoint qemu-img` so `disk.qcow2` is owned by the host user.
  - `warning` (#7): Derived `tftp_server_ip` dynamically from `router.ctrl_ip`/`router.ctrl_netmask` in `compute_layout()` instead of hardcoding `10.99.0.1`.
