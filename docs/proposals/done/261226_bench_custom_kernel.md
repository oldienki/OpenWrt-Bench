# Architecture Proposal: Custom Kernel Building, Target Toolchain Integration, and Module Injection
<!-- Link base: write relative links with the repository root as the base. -->

> **Note:** This proposal follows the workflow defined in [ARCHITECT.md](agentic/ARCHITECT.md).

- **Author:** Antigravity Agent
- **Created:** 2026-12-26
- **Status:** implemented
- **Implemented:** 2026-12-26

## 1. Summary

This proposal extends the OpenWrt virtual/HIL router bench under `bench/` to support building or supplying custom Linux kernels and kernel modules (`.ko`) per bench profile. It links each bench profile to a target entry in the repository-level `targets.toml` via `[router].target` (reusing the OpenWrt SDK cross-compiler and shared `src/linux-<kver>` kernel sources), adds an optional `[kernel]` configuration table (`source = "release" | "build" | "path"` with `kconfig_fragments` and inline `kconfig_options`), adds a bench-specific `kconfig/openwrt-bench.fragment`, packs built and extra `.ko` modules into `initramfs` in a layout compatible with both OpenWrt `kmodloader` and `modprobe`, and exposes `bench-ctl kernel build|info` and `bench-ctl up --force-kernel`.

## 2. Motivation

Today, `bench/lib/images.py` always downloads and boots the stock OpenWrt release `kernel.bin` (`2151719`, `77b8894`), and `bench/lib/overlay.py` only copies `overlay.extra_kmods` into `/lib/modules/bench-extra/<name>.ko` without module-tree layout, `kmodloader` discovery, or autoload entries (`6ecdcac`; see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)).

This limits realistic kernel and networking development on the bench:

- **Missing kernel options in release kernels:** Stock OpenWrt kernels omit debugging, BPF, `CONFIG_RD_GZIP` (missing on `armsr/armv8`), or experimental netfilter/tc features needed by developers.
- **Arbitrary kernel + rootfs pairing:** Developers need to boot either a rebuilt kernel matching the OpenWrt rootfs version (adding extra options such as gzip initramfs or BPF) or a different kernel version paired with its own `.ko` modules injected into `initramfs`.
- **Toolchain duplication risk:** Root `targets.toml` and `bench-add` already manage OpenWrt SDK cross-toolchains (`sdk/<version>-<slug>`) and upstream Linux sources (`src/linux-<kver>`). Reusing `[router].target -> targets.toml` keeps toolchain discovery consistent across `vng` and `bench/` without duplicating paths.

## 3. Current Architecture

Currently, `bench/lib/images.py` downloads `kernel.bin`, `disk-<fstype>.img`, and `base-rootfs.cpio.gz` solely from `downloads.openwrt.org`, while `bench-add` independently manages `prepare_kernel_source()` and `ensure_kernel()` for `virtme-ng` kernels in root `kernels/`.

```mermaid
flowchart TD
    TOML[targets.toml] --> ADD[bench-add]
    ADD --> SRC[src/linux-kver]
    ADD --> SDK[sdk/ver-slug]
    ADD --> VNGK[kernels/kver-arch-hash]

    BCFG[bench/config/*.toml] --> CFG[bench/lib/config.py]
    CFG --> IMG[bench/lib/images.py]
    IMG -->|release kernel.bin only| BIMGS[bench/images/ver-arch/]
    IMG --> DRV[QemuDockerDriver]
    DRV --> OVL[bench/lib/overlay.py]
```

Key existing invariants and constraints that this proposal interacts with:

- `bench/images/24.10.8-{x86_64,aarch64}/base-rootfs.cpio.gz` stores OpenWrt's built-in modules flat under `lib/modules/<ver>/*.ko` (e.g., `lib/modules/6.6.144/*.ko`), because OpenWrt's `/sbin/kmodloader` scans only the top level of `/lib/modules/$(uname -r)/` and loads module names listed in `/etc/modules-boot.d/*` and `/etc/modules.d/*`.
- `bench-del` garbage-collects root `kernels/` and `src/` based on active `env/*.sh` references; bench-built kernels must live under `bench/images/kernels/` so `bench-del` never deletes bench artifacts.
- `_bench_lib.py` is the shared stdlib module imported by both root tools (`bench-add`, `bench-del`, `bench-init`) and `bench/lib/*`.

## 4. Proposed Changes

We introduce target-linked kernel resolution, host kernel compilation with `ccache` and OpenWrt SDK cross-compilers, and `kmodloader`+`modprobe`-compatible module packaging into `initramfs`.

### Structural Changes

Create and update the following modules:

- **`_bench_lib.py` & `bench-add`**:
  - Move `prepare_kernel_source(kernel_ver: str) -> Path` from `bench-add` into `_bench_lib.py` so both `bench-add` and `bench/lib/kernel.py` share a single atomic downloader/verifier/extractor for `src/linux-<kver>`.
- **`kconfig/openwrt-bench.fragment`**:
  - Add a reusable base kernel config fragment tailored for QEMU + OpenWrt (`x86_64` and `aarch64`): `CONFIG_BLK_DEV_INITRD=y`, `CONFIG_RD_GZIP=y`, VirtIO PCI/MMIO/NET/BLK/CONSOLE/RNG, 8250 + PL011 serial consoles, `TMPFS`, `DEVTMPFS`, `OVERLAY_FS`, `SQUASHFS` (+ `XZ`), `EXT4_FS`, `VFAT_FS`, `BRIDGE`, `VLAN_8021Q`, full `NF_TABLES`/`fw4` (`NF_CONNTRACK_MARK`, `NF_CONNTRACK_EVENTS`, `NF_NAT`, `NFT_CT`, `NFT_FIB*`, `NFT_NAT`, `NFT_MASQ`, `NFT_REJECT*`, `NFT_FLOW_OFFLOAD`, `NF_FLOW_TABLE*`, `NFT_LIMIT`, `NFT_LOG`, `NFT_QUEUE`, `NFT_HASH`), `NET_SCHED` (`HTB`, `FQ_CODEL`, `INGRESS`, `NETEM`, `CLS_FW`, `CLS_U32`, `CLS_BPF`, `ACT_*`), `IFB`, `VETH`, `PPP`/`PPPOE`, `MODULES`, and `MODULE_UNLOAD`.
- **`bench/lib/config.py`**:
  - Extend `RouterConfig` with optional `target: str | None = None` (referencing `[targets.<target>]` in root `targets.toml`).
  - Add frozen dataclass `KernelConfig`:
    - `source: Literal["release", "build", "path"] = "release"`
    - `version: str = "auto"` (`"auto"` detects version from `base-rootfs.cpio.gz`, or explicit `"6.6.144"`, etc.)
    - `localversion: str = ""` (empty by default; no forced suffix)
    - `kconfig_fragments: tuple[Path, ...] = (REPO_ROOT / "kconfig/openwrt-bench.fragment",)`
    - `kconfig_options: tuple[str, ...] = ()` (e.g. `("CONFIG_BPF_SYSCALL=y", "CONFIG_DUMMY=m")`, validated against `^CONFIG_[A-Z0-9_]+=(y|m|n|"[^"]*"|[0-9]+|0x[0-9a-fA-F]+)$` or `# CONFIG_... is not set`)
    - `image: Path | None = None` (required when `source == "path"`)
    - `modules_dir: Path | None = None` (optional when `source == "path"`)
  - Extend `OverlayConfig` with `autoload_kmods: tuple[str, ...] = ()`.
  - Add `kernel: KernelConfig = field(default_factory=KernelConfig)` to `BenchConfig` (defaulting to `source = "release"` when `[kernel]` is omitted or when callers instantiate `BenchConfig` programmatically, preserving 100% backward compatibility).
- **`bench/lib/kernel.py`** (new module):
  - `ResolvedKernel(kernel_image: Path, kernel_release: str | None, modules_dir: Path | None, config_path: Path | None, source: str)`.
  - `detect_rootfs_kernel_version(base_cpio_gz: Path) -> str`: inspects `lib/modules/<ver>/` entries inside `base-rootfs.cpio.gz` using `read_concatenated_cpio_gz()`.
  - `resolve_target_toolchain(target_name: str, openwrt_version: str, *, targets_file: Path, sdk_base_dir: Path, env_dir: Path) -> TargetToolchain`: loads `targets.toml`, validates `target_name`, locates the installed OpenWrt SDK toolchain offline-first (checking `env/<target>.sh` `TOOLCHAIN_DIR`/`STAGING_DIR`, then exact `sdk/<openwrt_version>-<slug>`, then version-sorted `sdk/<branch>.*-<slug>` matches), and returns `(linux_arch, kernel_image_name, cross_prefix, toolchain_bin, staging_dir)`.
  - `compute_kernel_config_digest(fragments, options, localversion) -> str`: deterministic 8-hex-char SHA-256 over fragment file contents, normalized `kconfig_options`, and `localversion`.
  - `build_bench_kernel(cfg, *, kernel_ver, openwrt_version, force=False, ...) -> ResolvedKernel`:
    - Output directory: `bench/images/kernels/<kernel_ver>-<linux_arch>-<cfg_sha8>/` containing `kernel.bin`, `utsrelease`, `.config`, `build/`, and optional `modules/lib/modules/<utsrelease>/`.
    - Reuses cached `kernel.bin` + `utsrelease` + `modules/` when `not force` and `kernel.bin` exists.
    - Runs `make defconfig`, merges `kconfig_fragments` plus a generated inline fragment (`kconfig_options` + optional `CONFIG_LOCALVERSION`) via `scripts/kconfig/merge_config.sh`, runs `make olddefconfig`, reads `make -s kernelrelease` (`utsrelease`), builds `<kernel_image>`, and if `CONFIG_MODULES=y` in `.config` runs `make modules` and `make INSTALL_MOD_PATH=<out>/modules INSTALL_MOD_STRIP=1 modules_install` (ensuring `/usr/sbin:/sbin` is in `PATH` for `depmod`).
    - Atomically installs `kernel.bin` and `utsrelease` via `.tmp` + `Path.replace()` so interrupted builds never poison the cache.
  - `resolve_bench_kernel(cfg, *, base_initramfs, release_kernel_image, openwrt_version, force=False, ...) -> ResolvedKernel`: dispatches `"release"`, `"build"`, and `"path"`.
- **`bench/lib/images.py`**:
  - Extend `BenchArtifacts` with optional `modules_dir: Path | None = None` and `kernel_release: str | None = None`.
  - Update `ensure_bench_artifacts(cfg, *, force=False, force_kernel=False, ...)` to skip downloading release `kernel.bin` when `cfg.kernel.source != "release"` and invoke `resolve_bench_kernel()`.
- **`bench/lib/overlay.py`**:
  - Update `build_overlay_cpio_gz(cfg, dest, *, modules_dir=None, kernel_release=None, managed_ssh_dir=SECURE_SSH_DIR)`:
    - Packs `modules_dir` into `lib/modules/<utsrelease>/` (skipping host-only `build` and `source` symlinks) and adds relative flat symlinks `lib/modules/<utsrelease>/<name>.ko -> <relpath>` for every nested `.ko` so both OpenWrt `kmodloader` and `modprobe` work.
    - Places `cfg.overlay.extra_kmods` into `lib/modules/<utsrelease>/extra/<kmod.name>` plus flat symlink `lib/modules/<utsrelease>/<kmod.name> -> extra/<kmod.name>` when `utsrelease` is known (falling back to `lib/modules/bench-extra/<kmod.name>` when `utsrelease` is `None`).
    - Writes `/etc/modules.d/99-bench-kmods` when `cfg.overlay.autoload_kmods` is non-empty.
- **`bench/lib/drivers/qemu_docker.py`**:
  - Pass `modules_dir=self.artifacts.modules_dir` and `kernel_release=self.artifacts.kernel_release` into `build_overlay_cpio_gz()`.
- **`bench/bench-ctl`**:
  - Add `--force-kernel` to `bench-ctl up` and `bench-ctl reboot`.
  - Add `bench-ctl kernel [build|info]` (`build [--force]` builds/resolves the configured kernel without booting the router; `info` prints resolved source, target, version, image path, and modules status).
- **`bench/config/`**:
  - Add `target = "x86_64"` to `bench/config/qemu-x86_64.toml` and `target = "armsr_armv8"` to `bench/config/qemu-aarch64.toml` (keeping default `source = "release"`).
  - Add example profile `bench/config/qemu-x86_64-custom-kernel.toml` (`source = "build"`, `kconfig_options = ["CONFIG_DUMMY=m"]`, `autoload_kmods = ["dummy"]`, `subnet_index = 2`).

```mermaid
flowchart TD
    BTOML[bench/config/*.toml] --> CFG[bench/lib/config.py]
    TOML[targets.toml] --> KRN[bench/lib/kernel.py]
    SDK[sdk/ver-slug] --> KRN
    SRC[src/linux-kver] --> KRN
    KFRAG[kconfig/openwrt-bench.fragment] --> KRN
    CFG --> IMG[bench/lib/images.py]
    IMG -->|base-rootfs.cpio.gz| KRN
    KRN -->|kernel.bin + modules_dir + utsrelease| IMG
    IMG --> DRV[QemuDockerDriver]
    DRV -->|modules_dir + extra_kmods + autoload_kmods| OVL[bench/lib/overlay.py]
    OVL --> TFTP[tftp/initramfs.cpio]
    DRV --> TFTP2[tftp/kernel.bin]
```

### Data and Type Changes

- `RouterConfig`: adds `target: str | None = None`.
- `KernelConfig`: new frozen dataclass (`source`, `version`, `localversion`, `kconfig_fragments`, `kconfig_options`, `image`, `modules_dir`).
- `OverlayConfig`: adds `autoload_kmods: tuple[str, ...] = ()`.
- `BenchConfig`: adds `kernel: KernelConfig = field(default_factory=KernelConfig)`.
- `BenchArtifacts`: adds `modules_dir: Path | None = None` and `kernel_release: str | None = None`.
- `ResolvedKernel` & `TargetToolchain`: new frozen dataclasses in `bench/lib/kernel.py`.

### Concurrency and State Changes

- Built kernels live in `bench/images/kernels/<kver>-<linux_arch>-<cfg_sha8>/` (git-ignored under `/bench/images/`), isolated from `bench-del` GC on root `kernels/`.
- Kernel output promotion writes `kernel.bin` and `utsrelease` via `.tmp` + `Path.replace()` only after `make` and `modules_install` complete, preventing partially built kernels from being reused as valid cache entries.
- Shared `src/linux-<kver>` extraction continues using `_bench_lib.extract_archive()` atomic `.tmp` staging.

### Integration Changes

- **Root `targets.toml` & `sdk/`:** `bench/lib/kernel.py` reads `targets.toml` via `_bench_lib.load_config()` and locates the OpenWrt SDK cross-compiler for `[router].target`. When compiling for a non-native architecture (e.g., `arm64` on an `x86_64` host), missing SDK raises a clear error directing the user to run `./bench-add <target>`. When compiling natively (`x86_64` on `x86_64`), it uses the SDK toolchain if installed or falls back to `ccache gcc` (matching `bench-add`).
- **OpenWrt `kmodloader` & `modprobe`:** Flat symlinks under `lib/modules/<utsrelease>/*.ko` + `/etc/modules.d/99-bench-kmods` integrate directly with OpenWrt's boot-time module loader without patching OpenWrt scripts.

## 5. Trade-offs

### Benefits

- **Full kernel customization per bench profile:** Any kconfig option (e.g., `CONFIG_RD_GZIP=y`, `CONFIG_BPF_SYSCALL=y`, custom netfilter/tc schedulers, debug options) or alternate kernel version can be tested on any OpenWrt rootfs with one profile edit.
- **Zero toolchain duplication:** Reusing `[router].target -> targets.toml` and shared `src/linux-<kver>` keeps `bench/` aligned with `bench-add` and eliminates manual cross-compiler path management.
- **Fast incremental rebuilds:** Reusing host `ccache`, `src/linux-<kver>`, and `bench/images/kernels/<ver>-<arch>-<sha8>/` makes repeated `bench-ctl up` invocations instant and option tweaks fast.
- **Zero breaking changes:** Existing profiles without `[kernel]` default to `source = "release"` and behave identically to today.

### Costs and Risks

- **Initial host kernel compilation time (~1–3 minutes):** Compiling Linux from source takes noticeably longer than downloading a release `kernel.bin`. Mitigation: default profiles stay on `source = "release"`, built kernels are cached by `(version, arch, config_sha8)`, and `ccache` + `-j<nproc>` accelerate rebuilds.
- **Host build tool dependency (`flex`, `bison`, `bc`, `libssl-dev`, `libelf-dev`, `depmod`):** Missing host kernel build prerequisites fail compilation. Mitigation: `bench-init` already installs all kernel build packages; `build_bench_kernel()` validates required binaries before running `make`.
- **Initramfs size growth if many `=m` modules are enabled:** Packing hundreds of unstripped `.ko` files could bloat `initramfs.cpio` and slow TFTP transfers. Mitigation: `kconfig/openwrt-bench.fragment` builds core bench drivers `=y`, `modules_install` runs with `INSTALL_MOD_STRIP=1`, and `build`/`source` symlinks are excluded from `initramfs`.
- **OpenWrt `kmodloader` vs `vermagic` mismatch when `version = "auto"`:** When rebuilding the same kernel version as the rootfs (`6.6.144`) with custom kconfig, OpenWrt's pre-existing `/lib/modules/6.6.144/*.ko` in `base-rootfs.cpio.gz` will have OpenWrt's original vermagic and will fail to load if not rebuilt or built-in. Mitigation: `kconfig/openwrt-bench.fragment` builds all required OpenWrt router drivers `=y`, and any modules built as `=m` in the custom kernel overwrite the matching paths in the overlay cpio stream (later cpio entries win during Linux initramfs extraction).

### Alternatives Considered

- **Docker-based `kernel-builder` container:** Rejected because the user prefers host compilation with `ccache` and the existing OpenWrt SDK cross-compilers already managed by `targets.toml` and `bench-add`.
- **Mandatory `CONFIG_LOCALVERSION="-bench"`:** Rejected because users rebuilding the same kernel version as `base-rootfs` want matching kernel release identity unless they explicitly opt into `localversion`.

## 6. Implementation Plan

Execute this proposal using [agentic/WORKFLOW.md](agentic/WORKFLOW.md) under the **Standard change** plan tier in `project/PLAN_bench_custom_kernel.md` (local-only file; not tracked by Git).

- **High-Risk Categories triggered:** `high:infrastructure,public-interface` (shared `_bench_lib.py` refactor touching `bench-add`, new `bench/config/*.toml` schema fields, `bench/bench-ctl` CLI additions, and host kernel build / initramfs module injection).
- **Plan Verification Tier:** `dependency` (minimum gate for every task).

### Phase 1: Shared Kernel Source Helper, `kconfig/openwrt-bench.fragment`, & Config Schema

- **Goal:** Share `prepare_kernel_source()` in `_bench_lib.py`, add `kconfig/openwrt-bench.fragment`, and extend `bench/lib/config.py` with `RouterConfig.target`, `KernelConfig`, and `OverlayConfig.autoload_kmods`.
- **Files to touch:** `_bench_lib.py`, `bench-add`, `kconfig/openwrt-bench.fragment`, `bench/lib/config.py`, `bench/config/qemu-x86_64.toml`, `bench/config/qemu-aarch64.toml`, `bench/config/qemu-x86_64-custom-kernel.toml`, `tests/unit/test_bench_config.py`.
- **Approach:**
  1. Move `prepare_kernel_source()` from `bench-add` to `_bench_lib.py` and re-import it in `bench-add` without changing `bench-add` behavior.
  2. Create `kconfig/openwrt-bench.fragment` with built-in VirtIO, serial (`8250` + `PL011`), `BLK_DEV_INITRD`, `RD_GZIP`, filesystems (`squashfs`, `overlayfs`, `ext4`, `vfat`), `bridge`, `8021q`, full `nftables`/`fw4`, `tc`/`netem`/`htb`/`fq_codel`, and `MODULES`.
  3. Add `RouterConfig.target`, `KernelConfig`, `OverlayConfig.autoload_kmods`, and `BenchConfig.kernel` in `bench/lib/config.py` with strict validation:
     - `source` in `("release", "build", "path")`.
     - `source == "path"` requires non-empty `image`.
     - `kconfig_options` entries must match valid `CONFIG_...=...` or `# CONFIG_... is not set` lines (rejecting newlines or shell metacharacters).
     - `autoload_kmods` entries must match `^[A-Za-z0-9_-]+$`.
  4. Add `target = "x86_64"` to `qemu-x86_64.toml`, `target = "armsr_armv8"` to `qemu-aarch64.toml`, and create `bench/config/qemu-x86_64-custom-kernel.toml` (`source = "build"`, `kconfig_options = ["CONFIG_DUMMY=m"]`, `autoload_kmods = ["dummy"]`, `subnet_index = 2`).
- **Tips and hints:**
  - Keep `[kernel]` completely optional in TOML so existing minimal configs in `test_bench_config.py` and `test_bench_compose.py` keep passing without modification.
  - Validate `kconfig_options` carefully so user typos fail at config load time rather than silently being ignored by `merge_config.sh`.
- **References:** [_bench_lib.py](_bench_lib.py), [bench-add](bench-add) (`prepare_kernel_source`), [kconfig/openwrt-virtme.fragment](kconfig/openwrt-virtme.fragment), [bench/lib/config.py](bench/lib/config.py).

### Phase 2: Kernel Resolution & Builder Module (`bench/lib/kernel.py`)

- **Goal:** Implement `bench/lib/kernel.py` to detect rootfs kernel version, resolve `targets.toml` SDK toolchains, and build/cache custom kernels + stripped modules.
- **Files to touch:** `bench/lib/kernel.py`, `tests/unit/test_bench_kernel.py`.
- **Approach:**
  1. Implement `detect_rootfs_kernel_version(base_cpio_gz)` using `read_concatenated_cpio_gz()` to extract sorted semantic version directory names under `lib/modules/<ver>/`.
  2. Implement `resolve_target_toolchain()` loading `targets.toml` via `_bench_lib.load_config()`, verifying target architecture compatibility with `cfg.router.arch` (`x86_64` <-> `x86_64`, `aarch64` <-> `arm64`), and locating `TOOLCHAIN_DIR`/`STAGING_DIR` in `sdk/<version>-<slug>` (or `env/<target>.sh`).
  3. Implement `compute_kernel_config_digest()` and `build_bench_kernel()`:
     - Resolve `kernel_ver` (`detect_rootfs_kernel_version` when `version == "auto"`).
     - Prepare `src/linux-<kernel_ver>` via `_bench_lib.prepare_kernel_source()`.
     - Run `make defconfig`, merge `kconfig_fragments` + generated inline options fragment (`kconfig_options` and optional `CONFIG_LOCALVERSION`), run `make olddefconfig`.
     - Capture `utsrelease` from `make -s kernelrelease`.
     - Build `<kernel_image>` (`bzImage` or `Image`).
     - Inspect `.config` for `CONFIG_MODULES=y`: if enabled, run `make modules` and `make INSTALL_MOD_PATH=<out>/modules INSTALL_MOD_STRIP=1 modules_install` (with `/usr/sbin:/sbin` appended to `PATH`).
     - Atomically write `kernel.bin` and `utsrelease` via `.tmp` + `Path.replace()`.
  4. Implement `resolve_bench_kernel()` supporting `"release"`, `"build"`, and `"path"` (detecting `utsrelease` from `modules_dir/lib/modules/<ver>` or `modules_dir/<ver>` when `modules_dir` is provided).
- **Tips and hints:**
  - Always check `os.uname().machine` to decide native (`CC=ccache gcc` when host matches `linux_arch` and no forced cross-compiler) vs cross (`CROSS_COMPILE=ccache <cross_prefix>-` from OpenWrt SDK, with `STAGING_DIR` exported and `toolchain_bin` prepended to `PATH`).
  - Never assume `ccache` is mandatory if absent: check `shutil.which("ccache")` and gracefully omit the `ccache ` prefix if not installed.
- **References:** [bench-add](bench-add) (`ensure_kernel`), [targets.toml](targets.toml), [bench/lib/overlay.py](bench/lib/overlay.py) (`read_concatenated_cpio_gz`).

### Phase 3: Module Injection (`overlay.py`), Artifact Wiring (`images.py`, `qemu_docker.py`), & CLI (`bench-ctl`)

- **Goal:** Wire `ResolvedKernel` through `images.py`, `qemu_docker.py`, `overlay.py` (with `kmodloader` flat symlinks and `autoload_kmods`), and `bench/bench-ctl`.
- **Files to touch:** `bench/lib/overlay.py`, `bench/lib/images.py`, `bench/lib/drivers/qemu_docker.py`, `bench/bench-ctl`, `tests/unit/test_bench_overlay.py`, `tests/unit/test_bench_images.py`, `tests/unit/test_bench_ctl.py`.
- **Approach:**
  1. In `bench/lib/overlay.py`, extend `build_overlay_cpio_gz()` with `modules_dir: Path | None = None` and `kernel_release: str | None = None`:
     - Walk `modules_dir`: support `modules_dir/lib/modules/<ver>/`, direct `<ver>/` tree, or flat directory containing `*.ko`.
     - Skip `build` and `source` entries.
     - Add files/dirs/symlinks into `lib/modules/<utsrelease>/...`, and for every nested `.ko` add a relative symlink `lib/modules/<utsrelease>/<basename>.ko -> <relpath>` if not already present at top level.
     - Place `extra_kmods` under `lib/modules/<utsrelease>/extra/<name>` + top-level symlink when `utsrelease` is known (else `lib/modules/bench-extra/<name>`).
     - If `cfg.overlay.autoload_kmods` is non-empty, write `etc/modules.d/99-bench-kmods` (`"\n".join(autoload_kmods) + "\n"`).
  2. In `bench/lib/images.py`, add `modules_dir` and `kernel_release` to `BenchArtifacts` and call `resolve_bench_kernel()` in `ensure_bench_artifacts(cfg, *, force=False, force_kernel=False, ...)`.
  3. In `bench/lib/drivers/qemu_docker.py`, pass `modules_dir` and `kernel_release` from `self.artifacts` into `build_overlay_cpio_gz()`.
  4. In `bench/bench-ctl`, add `up --force-kernel`, `reboot --force-kernel`, and `kernel [build [--force]|info]`.
- **Tips and hints:**
  - In `CpioNewcWriter`, remember that parent directories must be added before child files/symlinks (or ensure unique directory creation tracking so duplicate directory headers aren't emitted).
  - Verify `bench-ctl kernel info` works offline without triggering compilation or network downloads when artifacts already exist (or prints planned paths cleanly).
- **References:** [bench/lib/overlay.py](bench/lib/overlay.py), [bench/lib/images.py](bench/lib/images.py), [bench/lib/drivers/qemu_docker.py](bench/lib/drivers/qemu_docker.py), [bench/bench-ctl](bench/bench-ctl).

### Phase 4: Tier 3 Live Custom Kernel E2E Test (`tests/integration/test_bench_custom_kernel.py`)

- **Goal:** Verify building and booting a custom kernel (`source = "build"` with `CONFIG_DUMMY=m` and `autoload_kmods = ["dummy"]`) end-to-end on QEMU/KVM via `bench-ctl`.
- **Files to touch:** `tests/integration/test_bench_custom_kernel.py`.
- **Approach:**
  1. Gate the suite with `BENCH_INTEGRATION=1` (matching `test_bench_e2e.py`).
  2. Run `./bench/bench-ctl -c qemu-x86_64-custom-kernel kernel build` and verify `bench/images/kernels/<ver>-x86_64-<sha8>/kernel.bin` and `modules/` exist.
  3. Run `./bench/bench-ctl -c qemu-x86_64-custom-kernel up`, then verify over SSH:
     - `uname -r` matches the built kernel's `utsrelease`.
     - `lsmod` shows `dummy` autoloaded via `/etc/modules.d/99-bench-kmods` (and `ip link add dummy0 type dummy` succeeds).
     - OpenWrt networking (`lan1 -> lan2`, `lan1 -> wan1` NAT, firewall rules) operates cleanly on the custom kernel.
  4. Always run `./bench/bench-ctl -c qemu-x86_64-custom-kernel down` in `finally`.
- **Tips and hints:**
  - Since `src/linux-6.6.144` is already present locally and `ccache` is installed, the x86_64 custom kernel build completes quickly on the host.
- **References:** [tests/integration/test_bench_e2e.py](tests/integration/test_bench_e2e.py), [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md).

## 7. Implementation Guidance

### Approach Rationale

- **Target reference in `targets.toml`:** Rather than adding another compiler-path config section in `bench/config/*.toml`, `[router].target` directly reuses `targets.toml` and `sdk/<ver>-<slug>`, guaranteeing the bench and cross-compilation workbench share one source of truth.
- **Hybrid built-in + `.ko` strategy:** Putting the core QEMU + OpenWrt network/firewall stack in `kconfig/openwrt-bench.fragment` as `=y` guarantees OpenWrt boots reliably even when pairing an arbitrary kernel version with any OpenWrt rootfs, while `modules_install` + flat symlinks let users build and autoload any `=m` or out-of-tree `.ko` modules seamlessly.
- **Isolated kernel cache (`bench/images/kernels/`):** Prevents `bench-del` from deleting bench kernels while still sharing heavy immutable downloads (`src/linux-<kver>` and `.cache/linux-<kver>.tar.xz`).

### Prerequisites

An implementer should understand:

- **Linux `kconfig` fragment merging:** `scripts/kconfig/merge_config.sh -m -O <build_dir> <base_.config> <frag1> [frag2 ...]` followed by `make olddefconfig` resolves dependencies and applies overrides cleanly.
- **OpenWrt `kmodloader`:** Unlike standard `modprobe`, OpenWrt's `/sbin/kmodloader` reads `/etc/modules.d/*` and loads `/lib/modules/$(uname -r)/<name>.ko` from the top level of that directory without recursing into `kernel/.../` subdirectories.
- **Linux initramfs cpio override semantics:** When multiple cpio archives are concatenated (`base-rootfs` + `overlay`), Linux unpacks them sequentially in memory, so later files at the same path overwrite earlier ones.

### Tips and Hints

- Always run unit tests under `python3 -I -m unittest discover -s tests/unit -v`.
- In `modules_install`, always pass `INSTALL_MOD_STRIP=1` and ensure `/usr/sbin:/sbin` is in `PATH` so `depmod` succeeds on Debian/Ubuntu where `/usr/sbin` may not be in non-root `PATH`.
- Exclude `build` and `source` symlinks from `modules_dir` before packing `overlay.cpio.gz` — otherwise dangling host symlinks pollute the router filesystem.
- Watch out for `x86_64` vs `arm64` architecture names: `bench/config/*.toml` uses `arch = "aarch64"` while Linux Kbuild and `targets.toml` use `linux_arch = "arm64"`.

### Reference Material

- [AGENTS.md](AGENTS.md) — Workflow rules, language convention, and `docs/proposals/done/` tracking override.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Current implemented architecture.
- [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) — Testing tiers and Triad requirements.
- [_bench_lib.py](_bench_lib.py) & [bench-add](bench-add) — Existing kernel source download and Kbuild workflow.
- [targets.toml](targets.toml) — Target toolchain definitions.
- [bench/lib/config.py](bench/lib/config.py), [bench/lib/images.py](bench/lib/images.py), [bench/lib/overlay.py](bench/lib/overlay.py) — Bench config, artifacts, and initramfs assembly.

## 8. Testing Strategy

Aligned with [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tiers 1–3):

### Unit Tests (Tiers 1–2, Offline, Fast)

- `tests/unit/test_bench_config.py` (extended):
  - **Happy path:** Parses `[router].target`, `[kernel]` (`release`, `build`, `path`), and `[overlay].autoload_kmods`; verifies existing profiles without `[kernel]` default to `source = "release"`.
  - **Edge cases:** Inline `kconfig_options` including `# CONFIG_FOO is not set`, empty `localversion`, `version = "auto"`.
  - **Negative cases:** Invalid `source`, `source = "path"` without `image`, malformed `kconfig_options` (shell metacharacters/newlines), invalid `autoload_kmods` names.
- `tests/unit/test_bench_kernel.py` (new):
  - **Happy path:** `detect_rootfs_kernel_version()` extracts `6.6.144` from synthetic `base-rootfs.cpio.gz`; `resolve_target_toolchain()` resolves `x86_64` and `armsr_armv8` from synthetic `targets.toml` + `sdk/`; `build_bench_kernel()` invokes `defconfig`, `merge_config.sh`, `olddefconfig`, `kernelrelease`, `<kernel_image>`, `modules`, `modules_install` (mocked subprocess) and writes atomic `kernel.bin` + `utsrelease`.
  - **Edge cases:** Cache hit skips rebuild when `force=False`; `CONFIG_MODULES=y` absent skips `modules` / `modules_install`; `source = "path"` resolves custom image and optional `modules_dir`; native `x86_64` works with `ccache gcc` without requiring SDK.
  - **Negative cases:** Missing cross-compiler SDK for `arm64` on `x86_64` raises clear `FileNotFoundError`/`RuntimeError` mentioning `./bench-add <target>`; arch mismatch between `[router].arch` and `targets.toml` `linux_arch` raises `ConfigError`/`ValueError`; missing `path` image raises `FileNotFoundError`; failed `make` leaves no stale `kernel.bin` or `.tmp` files.
- `tests/unit/test_bench_overlay.py` (extended):
  - Verifies `modules_dir` packing creates `lib/modules/<utsrelease>/...`, omits `build`/`source` symlinks, generates flat symlinks `lib/modules/<utsrelease>/<name>.ko -> ...`, places `extra_kmods` under `extra/` + flat symlink, and writes `/etc/modules.d/99-bench-kmods`.
- `tests/unit/test_bench_images.py` & `tests/unit/test_bench_ctl.py` (extended):
  - Verifies `ensure_bench_artifacts()` skips release kernel download when `source != "release"`, and `bench-ctl kernel build|info` + `up --force-kernel` dispatch cleanly.

### End-to-End Tests (Tier 3, `BENCH_INTEGRATION=1`)

- `tests/integration/test_bench_custom_kernel.py`: builds and boots `qemu-x86_64-custom-kernel` (`source = "build"`, `CONFIG_DUMMY=m`, `autoload_kmods = ["dummy"]`), verifying `uname -r`, autoloaded `dummy` module (`lsmod` + `ip link add dummy0 type dummy`), LAN/WAN NAT + firewall routing, and clean `down`.

### Invariant Checks

- **Stdlib-only isolated execution:** `python3 -I -m unittest discover -s tests/unit -v` exits `0`.
- **Backward compatibility:** Existing `qemu-x86_64.toml` and `qemu-aarch64.toml` continue defaulting to `source = "release"` with zero forced compilation.
- **Cache isolation & atomicity:** Built bench kernels stay under `bench/images/kernels/` (never touched by `bench-del`) and never leave partial `kernel.bin` or `.tmp` files on build failure.
- **No dangling host symlinks in initramfs:** `build` and `source` symlinks from `make modules_install` never enter `overlay.cpio.gz`.

## 9. Open Questions

None.

## Validation Record

- **Validated:** 2026-12-26 (per [VALIDATE.md](agentic/VALIDATE.md))
- **Findings:** 1 critical, 2 warnings, 1 note — all 4 resolved in place:
  - `critical` (#1): Added `field(default_factory=KernelConfig)` default on `BenchConfig.kernel` (plus defaults on `RouterConfig.target`, `OverlayConfig.autoload_kmods`, and `BenchArtifacts.{modules_dir,kernel_release}`) so existing callers and 6 unit test suites constructing `BenchConfig` remain backward compatible.
  - `warning` (#2): Verified all Kconfig symbols against `src/linux-6.6.144`; removed non-existent `CONFIG_NFT_SET_{HASH,RBTREE,PIPAPO}` symbols (built directly into `CONFIG_NF_TABLES`) and explicitly added `CONFIG_NF_NAT=y`, `CONFIG_NF_CONNTRACK_MARK=y`, and `CONFIG_NF_CONNTRACK_EVENTS=y`.
  - `warning` (#3): Specified offline-first SDK lookup in `resolve_target_toolchain()` (`env/<target>.sh` -> `sdk/<ver>-<slug>` -> newest `sdk/<branch>.*-<slug>`) so `bench-ctl kernel build|info` works cleanly offline when `openwrt_version` is a branch (`"24.10"`).
  - `note` (#4): Added `--force-kernel` to `bench-ctl reboot` in addition to `bench-ctl up`.
