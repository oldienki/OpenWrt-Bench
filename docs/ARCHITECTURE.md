<!-- Generated: 2026-12-26 | Base commit: 41ca2a6 -->

# Project Architecture: OpenWrt-Bench

## 1. Overview & Domain Model

`OpenWrt-Bench` is a local cross-compilation and `virtme-ng` (`vng`) testing workbench for OpenWrt targets. It automates:

- Verifying and installing host build/virtualization dependencies (`bench-init`).
- Provisioning deduplicated OpenWrt SDKs, target root filesystems, and matching upstream Linux kernels built for fast `vng` VM execution (`bench-add`).
- Generating per-target CMake toolchain files (`cmake/<target>.cmake`) and reversible Bash environment activation scripts (`env/<target>.sh`).
- Removing targets and garbage-collecting unreferenced shared artifacts (`bench-del`).
- Managing self-contained virtual/HIL router bench profiles (`bench/config/*.toml`), OpenWrt release disk/kernel/initramfs artifacts (`bench/lib/images.py`), dedicated Ed25519 SSH keys (`.secure_env/ssh/`), and fast pure-Python `newc` `cpio.gz` / uncompressed `initramfs.cpio` overlays (`bench/lib/overlay.py`) (`015891d`, `6ecdcac`, `2151719`).
- Running isolated multi-NIC OpenWrt QEMU/KVM routers (`x86_64` and `aarch64`) with pinned multi-stage U-Boot `v2024.10` (`CONFIG_VIRTIO_NET=y`) inside Docker Compose without host `sudo`, driven through a concurrent `selectors`-based UART multiplexer (`uart_mux.py`), U-Boot boot controller (`uboot.py`), and unified `BoardDriver` abstraction (`bench/lib/drivers/`) (`77b8894`, `429fce8`, `187a7a3`, `b7e7eff`).
- Controlling the router bench via a single CLI (`bench/bench-ctl`) with OpenSSH `ControlMaster` + `ProxyCommand` port tunneling (`bench/lib/tunnel.py`), raw-TTY interactive UART console attach (`Ctrl-]` detach), and runtime `wan-gw` internet NAT / link / `tc netem` controls (`bench/lib/wan.py`) (`4837406`, `792e97f`, `bc569dc`, `7c65c56`).
- Building or supplying custom Linux kernels and stripped `.ko` modules per bench profile (`[kernel]` + `[router].target -> targets.toml`), caching builds in `bench/images/kernels/`, and injecting module trees with flat OpenWrt `kmodloader` symlinks and `/etc/modules.d/99-bench-kmods` autoloading into `initramfs` (`cc7a544`, `9988afd`, `39fa529`, `8907c5f`).

All CLI scripts and bench library modules are written in Python 3 (standard library only, sharing `_bench_lib.py`). Cross-compilation targets are configured via `targets.toml` and `kconfig/*.fragment`; router bench profiles live in `bench/config/*.toml`.

```mermaid
classDiagram
    class TargetsConfig {
        +defaults: DefaultsSpec
        +targets: map~string, TargetSpec~
    }

    class DefaultsSpec {
        +openwrt_version: string
        +kernel_fragment: string
    }

    class TargetSpec {
        +openwrt_target: string
        +rootfs_target: string?
        +staging_arch: string
        +rust_target: string
        +cpu_cflags: string
        +linux_arch: string
        +kernel_image: string
        +rootfs_regex: string
        +sdk_regex: string
        +openwrt_version: string?
        +kernel_version: string?
        +kernel_fragment: string?
    }

    class InstalledTarget {
        +name: string
        +env_script: Path
        +cmake_file: Path
        +sdk_dir: Path
        +rootfs_dir: Path
        +kernel_image: Path
        +kernel_version: string
    }

    class SharedArtifacts {
        +cache_archives: .cache/*
        +sdk_trees: sdk/ver-slug
        +rootfs_trees: rootfs/ver-slug
        +kernel_sources: src/linux-kver
        +built_kernels: kernels/kver-arch-hash
    }

    class BenchConfig {
        +name: string
        +source_path: Path
        +router: RouterConfig
        +overlay: OverlayConfig
        +topology: TopologyConfig
        +tunnels: tuple~TunnelConfig~
    }

    class BenchArtifacts {
        +version: string
        +arch: string
        +disk_fstype: string
        +disk_image: Path
        +kernel_image: Path
        +base_initramfs: Path
    }

    TargetsConfig "1" *-- "1" DefaultsSpec
    TargetsConfig "1" *-- "*" TargetSpec
    TargetSpec "1" ..> "0..1" InstalledTarget : provisioned by bench-add
    InstalledTarget "*" --> "1" SharedArtifacts : references via env/*.sh
    BenchConfig "1" ..> "1" BenchArtifacts : resolved by bench/lib/images.py
```

---

## 2. Component Architecture

The codebase is organized as three executable CLI entrypoints backed by a shared library module, declarative configuration, and generated per-target shell/CMake artifacts.

```mermaid
flowchart TD
    USER[Developer Shell]

    subgraph CLI[CLI Entrypoints]
        INIT[bench-init]
        ADD[bench-add]
        DEL[bench-del]
    end

    subgraph CORE[Shared Library & Config]
        LIB[_bench_lib.py]
        TOML[targets.toml]
        KFRAG[kconfig/openwrt-virtme.fragment]
    end

    subgraph GEN[Per-Target Generated Artifacts]
        ENV[env/target.sh]
        CMAKE[cmake/target.cmake]
    end

    subgraph SHARED[Deduplicated Local Storage]
        CACHE[.cache/]
        SDK[sdk/]
        ROOTFS[rootfs/]
        SRC[src/]
        KERN[kernels/]
    end

    subgraph BENCH[Router Bench - bench/]
        BCTL[bench/bench-ctl]
        BCFG[bench/lib/config.py]
        BIMG[bench/lib/images.py]
        BKRN[bench/lib/kernel.py]
        BOVL[bench/lib/overlay.py]
        BCMP[bench/lib/compose.py]
        BMUX[bench/lib/uart_mux.py]
        BUBT[bench/lib/uboot.py]
        BTUN[bench/lib/tunnel.py]
        BWAN[bench/lib/wan.py]
        BDRV[bench/lib/drivers/]
        BDOCK[bench/docker/ router-qemu, wan-gw, test-host]
        BTOML[bench/config/*.toml]
        BDEF[bench/overlays/default/]
        BIMGS[bench/images/ & .cache/ & kernels/]
        BSSH[.secure_env/ssh/]
    end

    USER --> INIT
    USER --> ADD
    USER --> DEL
    USER -->|source| ENV
    USER --> BCTL

    INIT --> LIB
    ADD --> LIB
    DEL --> LIB

    LIB --> TOML
    ADD --> KFRAG
    ADD --> CACHE
    ADD --> SDK
    ADD --> ROOTFS
    ADD --> SRC
    ADD --> KERN
    ADD --> ENV
    ADD --> CMAKE

    DEL -->|reads refs| ENV
    DEL -->|removes| CMAKE
    DEL -->|GC unreferenced| SDK
    DEL -->|GC unreferenced| ROOTFS
    DEL -->|GC unreferenced| KERN
    DEL -->|optional purge| CACHE
    DEL -->|optional purge| SRC

    BTOML --> BCFG
    BCTL --> BCFG
    BCTL --> BIMG
    BCTL --> BDRV
    BCTL --> BUBT
    BCTL --> BTUN
    BCTL --> BWAN
    BCTL --> BMUX
    BCFG --> BIMG
    BCFG --> BOVL
    BCFG --> BCMP
    BCFG --> BDRV
    BIMG --> LIB
    BIMG --> BIMGS
    BIMG --> BKRN
    BKRN --> TOML
    BKRN --> SDK
    BKRN --> SRC
    BKRN --> BIMGS
    BCTL --> BKRN
    BDEF --> BOVL
    BSSH --> BOVL
    BIMGS --> BOVL
    BDRV --> BCMP
    BDRV --> BOVL
    BDRV --> BMUX
    BDRV --> BDOCK
    BTUN --> BDRV
    BWAN --> BDOCK
    BMUX --> BUBT
```

### Component Responsibilities

- **`bench-init`**: Verifies host APT packages (`dpkg-query` / `sudo apt-get install`), required CLI binaries (`rustup`, `cargo`, `rustc`, `vng`, QEMU, `cmake`, `ninja`, `ccache`), `/dev/kvm` R/W access, and optionally appends `[env_var.OPENWRT_PROMPT]` to Starship config.
- **`bench-add`**: Resolves OpenWrt release version via `_bench_lib.resolve_openwrt_version()`, installs Rust target via `rustup`, downloads/verifies/extracts SDK and rootfs (honoring `rootfs_target`), detects Linux kernel version, fetches/builds upstream Linux kernel with `defconfig` + kconfig fragment, and generates `cmake/<target>.cmake` and `env/<target>.sh` (using `printf -v` instead of `eval`).
- **`bench-del`**: Removes `env/<target>.sh` and `cmake/<target>.cmake`, scans remaining `env/*.sh` files to build the live reference set, and deletes unreferenced directories in `sdk/`, `rootfs/`, `kernels/` (plus optional `--purge-cache` tracking `openwrt_target` and `rootfs_target` independently, and `--purge-unused-src`).
- **`_bench_lib.py`**: Centralizes workspace paths, APT/binary requirements, `DEFAULT_KERNEL_FRAGMENT`, `targets.toml` loading, `resolve_openwrt_version()`, `prepare_kernel_source()`, resumable multi-mirror `curl` download with SHA-256 verification (`fetch_and_verify`), atomic `tar` extraction (`extract_archive`), `sha256sums` parsing, and `env/*.sh` export inspection (`parse_env_exports`).
- **`env/<target>.sh`**: Reversible Bash environment script that saves previous values of `PATH` and managed cross-compilation variables via `printf -v`, exports SDK/toolchain/Cargo/CMake/pkg-config/bindgen variables, and defines `openwrt_deactivate`.
- **`bench/lib/config.py`** (`015891d`, `77b8894`, `cc7a544`): Loads and validates self-contained TOML profiles in `bench/config/` (`qemu-x86_64.toml` `subnet_index=0`, `qemu-aarch64.toml` `subnet_index=1`, `qemu-x86_64-custom-kernel.toml` `subnet_index=2`, relative symlink `default.toml -> qemu-x86_64.toml`) into frozen dataclasses (`BenchConfig`, `RouterConfig` with optional `target`, `KernelConfig`, `OverlayConfig` with `autoload_kmods`, `TopologyConfig`, `TunnelConfig`).
- **`bench/lib/kernel.py`** & **`kconfig/openwrt-bench.fragment`** (`cc7a544`, `9988afd`, `8907c5f`): Detects OpenWrt rootfs kernel versions from `base-rootfs.cpio.gz`, resolves OpenWrt SDK cross-compilers offline-first from `targets.toml`/`env/`/`sdk/`, builds and caches custom Linux kernels and `INSTALL_MOD_STRIP=1` modules in `bench/images/kernels/<kver>-<arch>-<sha8>/` (reusing shared `src/linux-<kver>` and `ccache`), and supports `source = "release" | "build" | "path"`.
- **`bench/lib/overlay.py`** (`6ecdcac`, `b7e7eff`, `39fa529`): Auto-generates dedicated Ed25519 SSH keypairs inside git-ignored `.secure_env/ssh/` (`ensure_ssh_keypair`), writes SVR4 `newc` `cpio.gz` overlays (`CpioNewcWriter`, `build_overlay_cpio_gz`) including kernel module trees (excluding host `build`/`source` symlinks, adding flat `lib/modules/<ver>/<mod>.ko` symlinks for OpenWrt `kmodloader`, placing `extra_kmods`, and generating `/etc/modules.d/99-bench-kmods`), and concatenates `base + overlay` atomically (`assemble_initramfs`).
- **`bench/overlays/default/`** (`6ecdcac`, `77b8894`): POSIX `sh` OpenWrt overlay scripts (`etc/uci-defaults/99-bench` configuring `network.ctrl` on `eth2` and `firewall.ctrl` when `CONTROL_LAN=1`; `etc/init.d/bench-agent` enabled via `etc/rc.d/S99bench-agent` writing `bench-agent: ready` to `/dev/console` and `<5>/dev/kmsg`).
- **`bench/lib/images.py`** (`2151719`, `77b8894`, `b7e7eff`): Fetches OpenWrt release `combined-efi` disk images (`squashfs` default or `ext4`), `kernel.bin`, and initramfs artifacts into isolated `bench/images/.cache/`, unpacks gzipped disk images via `zlib.decompressobj` (cleanly ignoring trailing OpenWrt `fwtool` metadata), and converts `x86/64` `rootfs.tar.gz` into `base-rootfs.cpio.gz` with OpenWrt's standard `switch_root` `/init`.
- **`bench/lib/compose.py`** (`77b8894`, `b7e7eff`): Computes non-overlapping Docker IPAM subnets (`172.<30+subnet_index>.{10,20,99}.0/24`) and derived `tftp_server_ip`, and writes readable YAML `docker-compose.yml` using a pure-Python stdlib serializer (`dump_yaml`).
- **`bench/docker/{router-qemu,wan-gw,test-host}`** (`429fce8`, `b7e7eff`): Container images for QEMU + pinned multi-stage U-Boot `v2024.10` (`qemu-x86_defconfig` under full KVM + `qemu_arm64_defconfig`, both with `CONFIG_VIRTIO_NET=y`, `BOOTDELAY=5`, `-serial ...,wait=on`, and distinct QEMU MACs `52:54:00:be:<subnet_idx>:<nic_idx>`), Alpine ISP gateway (`wan-gw`), and Alpine test hosts / TFTP server (`test-host`).
- **`bench/lib/uart_mux.py`** (`187a7a3`, `792e97f`): Single-threaded `selectors` UART multiplexer logging all serial output to `logs/uart.log` while broadcasting to concurrent clients on `sock/mux.sock` and forwarding client writes to QEMU `uart.sock` (or future `/dev/ttyUSB*`), plus `attach_interactive_console()` for raw-TTY interactive attachment (`Ctrl-]` detach, guaranteed `termios` restore).
- **`bench/lib/uboot.py`** (`187a7a3`, `b7e7eff`): U-Boot UART state machine (`UBootController`) performing autoboot interception, `pci enum; virtio scan` (`x86_64`), dynamic `ethact` discovery via `net list`, TFTP `booti`/`zboot` (`bench-agent: ready`), and disk boot (`load virtio 0:1` + `zboot` on `x86_64`, UEFI `boot` on `aarch64`).
- **`bench/lib/drivers/`** (`b7e7eff`): Unified `BoardDriver` ABC (`base.py`), `QemuDockerDriver` (`qemu_docker.py`, host-user-owned CoW `qcow2` snapshot via `--user uid:gid`, `docker compose`, `uart_mux`, QMP `system_reset`), and `PhysicalBoardDriver` skeleton (`physical.py`).
- **`bench/lib/tunnel.py`** (`4837406`, `7c65c56`): `TunnelProvider` ABC and `SshTunnelProvider` managing OpenSSH `ControlMaster` (`sock/ssh.sock` with `/tmp/owrt-ssh-<sha8>.sock` fallback when path exceeds 95 chars), `ProxyCommand` via `tftp-ctrl` `socat`, loopback-only `-L 127.0.0.1:...` and `-R` port forwards, and multiplexed `exec_ssh()`.
- **`bench/lib/wan.py`** (`792e97f`): `WanController` executing runtime `wan-gw` operations via `/run/wan-gw.env` and dedicated `BENCH_INTERNET`/`BENCH_NAT` iptables chains (`set_internet`, `set_link`, `set_netem`, `clear_netem`).
- **`bench/bench-ctl`** (`bc569dc`, `39fa529`): Executable CLI controller (`-c/--config <name|path>`) exposing `up [--force-kernel]`, `down`, `status`, `reboot [--force-kernel]`, `console`, `ssh`, `exec`, `tunnels`, `wan` (`internet`, `link`, `netem`), and `kernel [build [--force]|info]`.

---

## 3. External Integrations & Trust Boundaries

All network downloads occur over HTTPS with SHA-256 checksum verification prior to extraction. Host privilege escalation is isolated exclusively to `bench-init` (`sudo apt-get`).

```mermaid
flowchart LR
    subgraph HOST[Host Trust Boundary - Unprivileged User]
        INIT[bench-init]
        ADD[bench-add]
        ENV[env/target.sh]
        BUILD[cargo / cmake / make / vng]
    end

    subgraph ROOT[Elevated Host Boundary - sudo]
        APT[apt-get / dpkg-query]
    end

    subgraph EXT[External HTTPS Sources]
        OWRT[downloads.openwrt.org]
        KORG[cdn.kernel.org]
        OSRC[sources.openwrt.org]
        RUSTUP[rustup / crates.io]
    end

    INIT -->|sudo apt-get| APT
    ADD -->|HTTPS: release list, sha256sums, SDK, rootfs| OWRT
    ADD -->|HTTPS: sha256sums.asc, linux-kver.tar.xz| KORG
    ADD -->|HTTPS fallback: linux-kver.tar.xz| OSRC
    ADD -->|rustup target add| RUSTUP
    ENV --> BUILD
```

### Boundary Notes

- **Integrity Verification**: `fetch_and_verify` (`_bench_lib.py:185-384`) verifies SHA-256 against upstream `sha256sums` / `sha256sums.asc` before atomically promoting `.part` files into `.cache/`. Note: `sha256sums` and `sha256sums.asc` themselves rely on TLS transport security (GPG signatures are not verified).
- **Extraction Safety**: `extract_archive` (`_bench_lib.py:387-409`) extracts into a sibling `.tmp` directory and atomically replaces the target directory only after extraction and `post_extract` hooks succeed; rootfs extraction excludes `dev/*` and uses `--no-same-owner`.
- **Credential & Cache Isolation**: Bench SSH keypairs are generated locally inside `.secure_env/ssh/` (`0700` dir, `0600` private key, excluded in `.gitignore`). Bench release downloads live in `bench/images/.cache/` so `bench-del --purge-cache` on root `.cache/` cannot delete bench artifacts.
- **Shell Boundary**: `env/<target>.sh` runs inside the user's interactive shell via `source` and mutates environment variables reversibly using `printf -v`.

---

## 4. Data Flow, Concurrency & State Management

State is stored entirely on the local filesystem without daemons or databases. **`env/*.sh` acts as the source of truth** for installed targets and reference counting during garbage collection.

- **Deduplication keys**:
  - SDK: `sdk/<version>-<target_slug>/`
  - Rootfs: `rootfs/<version>-<target_slug>/`
  - Kernel source: `src/linux-<kver>/`
  - Built kernel: `kernels/<kver>-<linux_arch>-<frag_sha8>/<kernel_image>`
- **Concurrency**: No file locking is implemented across `bench-add` / `bench-del` invocations; concurrent runs targeting shared directories (`.cache/`, `sdk/`, `rootfs/`, `src/`, `kernels/`) may race on `.tmp` directories or `.part` files. Kernel compilation itself uses parallel `make -j<nproc>` with `ccache`.

```mermaid
stateDiagram-v2
    [*] --> Configured: Defined in targets.toml
    Configured --> Provisioning: bench-add target
    Provisioning --> Provisioning: Resume .part on network retry
    Provisioning --> Configured: Failure (tmp cleaned, .part kept)
    Provisioning --> Installed: env/target.sh & cmake written
    Installed --> ActiveShell: source env/target.sh
    ActiveShell --> Installed: openwrt_deactivate
    Installed --> Provisioning: bench-add --force
    Installed --> Removing: bench-del target
    Removing --> Configured: env/cmake deleted & unreferenced artifacts GC'd
```

---

## 5. Key Sequence Diagrams

### 5.1 Target Provisioning (`bench-add <target>`)

```mermaid
sequenceDiagram
    actor Dev as Developer
    participant Add as bench-add
    participant Lib as _bench_lib.py
    participant Net as OpenWrt / kernel.org
    participant FS as Local Storage

    Dev->>Add: ./bench-add x86_64
    Add->>Lib: load_config() & is_target_installed()
    Add->>Net: GET /releases/ (if MAJOR.MINOR)
    Add->>FS: rustup target add <rust_target>
    Add->>Net: GET targets/<target>/sha256sums
    Add->>Lib: fetch_and_verify(SDK & rootfs -> .cache/)
    Lib->>Net: curl -fL [-C -] with retries
    Add->>Lib: extract_archive() atomically to sdk/ & rootfs/
    Add->>FS: detect_kernel_version() from rootfs/ or sdk/
    alt Kernel image missing or --force
        Add->>Net: GET kernel sha256sums.asc & linux-<kver>.tar.xz
        Add->>FS: extract src/linux-<kver> & make defconfig + merge_config + build
    end
    Add->>FS: write cmake/<target>.cmake & env/<target>.sh
    Add-->>Dev: Print paths & activation command
```

### 5.2 Target Removal & Reference-Counted GC (`bench-del <target>`)

```mermaid
sequenceDiagram
    actor Dev as Developer
    participant Del as bench-del
    participant Lib as _bench_lib.py
    participant FS as Local Storage

    Dev->>Del: ./bench-del x86_64 [--purge-cache] [--purge-unused-src]
    Del->>FS: Remove env/x86_64.sh & cmake/x86_64.cmake
    Del->>Lib: parse_env_exports() for all remaining env/*.sh
    Lib-->>Del: Active sets (SDKs, rootfses, kernel dirs, kernel versions)
    Del->>FS: Delete unreferenced dirs in sdk/, rootfs/, kernels/
    opt --purge-unused-src
        Del->>FS: Delete src/linux-* not in active kernel versions
    end
    opt --purge-cache
        Del->>FS: Delete matching archives in .cache/ if subtarget unused
    end
    Del-->>Dev: Target removed
```

---

## 6. Architectural Invariants

| Invariant | Level | Verification Mechanism | Status |
| :--- | :--- | :--- | :--- |
| Zero external Python dependencies (stdlib only) | Runtime / Lint | `python3 -I -m unittest discover -s tests/unit -v` | Enforced |
| Atomic artifact installation (no partial `sdk/`/`rootfs/`/`src/`/`bench/images/` trees or `.tmp` leftovers) | Runtime / Test | `extract_archive()` (`_bench_lib.py`) & `.tmp` + `Path.replace()` in `bench/lib/{images,overlay}.py` (`test_bench_overlay.py`, `test_bench_images.py`) | Enforced |
| SHA-256 verification before any archive enters `.cache/` or `bench/images/.cache/` | Runtime | `fetch_and_verify()` checks `_sha256_file()` before `part.replace(dest)` (`_bench_lib.py`) | Enforced |
| Reversible shell activation (`source env/<t>.sh` + `openwrt_deactivate` restores `PATH` and managed vars without `eval`) | Test | `python3 -I -m unittest tests/unit/test_env_script.py` | Enforced |
| Shared artifact GC never deletes directories or cached archives referenced by another installed target's `env/*.sh` | Test | `python3 -I -m unittest tests/unit/test_rootfs_target.py` | Enforced |
| All `targets.toml` fields documented in `README.md` are honored by `bench-add` and `bench-del` | Test | `python3 -I -m unittest tests/unit/test_rootfs_target.py` (`rootfs_target` verified) | Enforced |
| Valid Linux `newc` `cpio.gz` initramfs and multi-stream `base + overlay` concatenation | Test | `gzip -dc \| cpio -itv` & `read_concatenated_cpio_gz()` (`test_bench_overlay.py`, `test_bench_images.py`) | Enforced |
| Bench credential & cache isolation (`.secure_env/` git-ignored, `bench/images/.cache/` isolated from root `.cache/`) | Config / Test | `.gitignore`, `test_bench_config.py`, `test_bench_overlay.py`, `test_bench_images.py` | Enforced |
| Relative default bench profile symlink (`bench/config/default.toml -> qemu-x86_64.toml`) | Test | `test_bench_config.py` | Enforced |
| Rootless Docker Compose bench execution (zero host `sudo`, readable stdlib YAML) | Test | `test_bench_compose.py`, `tests/integration/test_qemu_uboot_boot.py` | Enforced |
| Immutable read-only base SquashFS disk images across QEMU runs (CoW `qcow2` snapshot owned by host user) | Test | `tests/integration/test_qemu_uboot_boot.py` (SHA-256 before/after) | Enforced |
| Zero-race UART capture & concurrent console multiplexing (`wait=on`, `uart.log` + `mux.sock`, raw-TTY `termios` restore) | Test | `test_bench_uart_mux.py`, `tests/integration/test_qemu_uboot_boot.py` | Enforced |
| Loopback-only local SSH port forwarding (`127.0.0.1:<port>`) and clean ControlMaster/Docker teardown | Test | `test_bench_tunnel.py`, `tests/integration/test_bench_e2e.py` | Enforced |
| Full bench network & security invariants (LAN DHCP/L2, LAN->WAN NAT, WAN firewall isolation, `wan netem`, `wan internet off/on`) | Test | `test_bench_wan.py`, `tests/integration/test_bench_e2e.py` | Enforced |
| Isolated bench kernel cache (`bench/images/kernels/`), atomic promotion, and no leaked host `build`/`source` symlinks in `initramfs` | Test | `test_bench_kernel.py`, `test_bench_overlay.py`, `tests/integration/test_bench_custom_kernel.py` | Enforced |

---

## 7. Architectural Debt & Bottlenecks

- **Partial unit test coverage for legacy CLI**: `tests/unit/` now has 43 offline tests covering `rootfs_target`, `env/<target>.sh`, `bench/bench-ctl`, and all implemented `bench/lib/*` modules, while `_bench_lib.py` (`fetch_and_verify`, `extract_archive`) and `bench-init` still lack dedicated unit tests.
- **No concurrency locking on shared directories**: Concurrent `bench-add` or `bench-del` invocations can collide on `.cache/*.part` and `.<dir>.tmp` paths (`_bench_lib.py:201,395`). Remediation: add `fcntl.flock` lockfile under `.cache/` or per-artifact lock.
- **Post-MVP bench features pending**: The full virtual bench MVP including custom kernel building and `.ko` module injection is implemented and live-verified (`4837406`..`8907c5f`); OpenWrt ImageBuilder integration, Rust `bench-agent`, and `PhysicalBoardDriver` remain planned in [SKETCH.md](SKETCH.md).
