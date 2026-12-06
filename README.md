# OpenWrt-Bench

A local cross-compilation and `virtme-ng` (`vng`) testing workbench for OpenWrt targets.

`OpenWrt-Bench` automates provisioning OpenWrt SDKs, target root filesystems, matching upstream Linux kernels built for fast VM booting, CMake toolchain files, and reversible shell environment scripts for C/C++ and Rust development.

---

## Repository Structure

```text
OpenWrt-Bench/
├── bench-init                 # Verify/install host dependencies & KVM/Starship setup
├── bench-add                  # Provision a target defined in targets.toml
├── bench-del                  # Remove a target & garbage-collect unreferenced artifacts
├── _bench_lib.py              # Shared paths, download/resume, extraction, and helpers
├── targets.toml               # Target definitions & default OpenWrt version / kconfig
├── kconfig/
│   └── openwrt-virtme.fragment # Kernel config fragment for virtme-ng + netfilter/QoS
│
│  # Generated / downloaded locally (git-ignored):
├── .cache/                    # Downloaded OpenWrt & Linux archives (+ .part resumes)
├── sdk/                       # Shared extracted OpenWrt SDKs (<version>-<slug>)
├── rootfs/                    # Shared extracted OpenWrt rootfs trees (<version>-<slug>)
├── src/                       # Shared extracted Linux kernel sources (linux-<kver>)
├── kernels/                   # Shared built kernels (<kver>-<arch>-<frag_hash>)
├── cmake/                     # Per-target CMake toolchain files (<target>.cmake)
└── env/                       # Per-target shell activation scripts (<target>.sh)
```

Shared artifacts (`sdk/`, `rootfs/`, `src/`, `kernels/`) are deduplicated across targets that share the same OpenWrt version/subtarget or kernel version/architecture/kconfig fragment.

---

## Quick Start

1. **Check and install host dependencies:**
   ```bash
   ./bench-init
   # Or verify without installing apt packages:
   ./bench-init --check-only
   ```

2. **List configured targets and their status:**
   ```bash
   ./bench-add --list
   ```

3. **Provision a target (e.g. `x86_64`):**
   ```bash
   ./bench-add x86_64
   ```

4. **Activate the target environment in your shell:**
   ```bash
   source env/x86_64.sh
   ```

5. **Restore your normal shell environment when done:**
   ```bash
   openwrt_deactivate
   ```

---

## Scripts Reference

### `bench-init`

Checks and prepares the host machine:

- **APT packages**: Checks `REQUIRED_APT_PACKAGES` in `_bench_lib.py` via `dpkg-query` (build tools, `clang`/`libclang-dev`, `cmake`, `ninja-build`, `ccache`, kernel build headers, `qemu-user-static`, `qemu-system-arm`, `qemu-system-x86`, `qemu-kvm`, etc.) and installs missing ones with `sudo apt-get` unless `--check-only` is passed.
- **CLI binaries**: Verifies `rustup`, `cargo`, `rustc`, `vng`, `qemu-aarch64-static`, `qemu-system-aarch64`, `qemu-system-x86_64`, `cmake`, `ninja`, and `ccache` are in `PATH`.
- **KVM check**: Verifies `/dev/kvm` existence and R/W permissions for accelerated `x86_64` VM runs.
- **Starship prompt (optional)**: If `starship` is installed, appends an `[env_var.OPENWRT_TARGET_NAME]` badge to `~/.config/starship.toml` (or `$STARSHIP_CONFIG`) if not already present.

### `bench-add`

Provisions a target from `targets.toml`:

```text
./bench-add <target> [--version VER] [--force]
./bench-add --list
```

How it works step by step:

1. **Version resolution**: Takes `--version`, target `openwrt_version`, or `[defaults].openwrt_version`. If given as `MAJOR.MINOR` (e.g., `24.10`), queries `https://downloads.openwrt.org/releases/` and resolves it to the latest patch release (e.g., `24.10.8`).
2. **Rust target**: Runs `rustup target add <rust_target>`.
3. **SDK & Rootfs**: Fetches `sha256sums` from `https://downloads.openwrt.org/releases/<version>/targets/<openwrt_target>/`, downloads matching SDK and rootfs archives into `.cache/` (with `curl` resume support via `.part` files and SHA-256 verification), and atomically extracts them into `sdk/<version>-<slug>/` and `rootfs/<version>-<slug>/`. Empty `dev`, `proc`, `sys`, `tmp`, and `work` directories are ensured in the rootfs.
4. **Toolchain discovery**: Locates `staging_dir/target-<staging_arch>_*`, `staging_dir/toolchain-<staging_arch>_*`, and the `*-openwrt-linux-*-gcc` cross-compiler prefix inside the SDK.
5. **Kernel version detection & build**:
   - Uses `kernel_version` from `targets.toml` if set, otherwise detects it from `rootfs/lib/modules/*` or `sdk/include/kernel-*`.
   - Fetches and verifies `linux-<kver>.tar.xz` from `cdn.kernel.org` (falling back to `sources.openwrt.org`) into `src/linux-<kver>/`.
   - Merges `defconfig` with the kconfig fragment (defaulting to `kconfig/openwrt-virtme.fragment`, which enables built-in VirtIO/9P/OverlayFS for `vng` alongside Netfilter, `nftables`, `NFQUEUE`, conntrack, and HTB/TC QoS) and builds the kernel image into `kernels/<kver>-<linux_arch>-<frag_sha8>/` using `ccache`. If `kconfig/openwrt-virtme.fragment` does not exist, `bench-add` creates it from `DEFAULT_KERNEL_FRAGMENT`.
6. **File generation**:
   - Writes `cmake/<target>.cmake` configured for cross-compiling against the SDK sysroot and toolchain.
   - Writes `env/<target>.sh` (executable) with activation and `openwrt_deactivate`.

Flags:
- `--version VER`: Override the OpenWrt release or branch (e.g., `24.10` or `24.10.8`).
- `--force`: Re-download/re-extract SDK and rootfs and rebuild the kernel even if the target is already installed.
- `--list`: List all targets in `targets.toml` and whether they are currently installed.

### `bench-del`

Removes a provisioned target and cleans up unused shared artifacts:

```text
./bench-del <target> [--purge-cache] [--purge-unused-src]
```

How it works:

1. Deletes `env/<target>.sh` and `cmake/<target>.cmake`.
2. Scans all remaining `env/*.sh` files to collect still-referenced `OPENWRT_SDK`, `OPENWRT_ROOTFS`, `OPENWRT_KERNEL`, and `OPENWRT_KERNEL_VERSION` values.
3. Removes any directories in `sdk/`, `rootfs/`, and `kernels/` that are no longer referenced by any remaining target.
4. Optional flags:
   - `--purge-cache`: Removes cached archives in `.cache/` for the target's `openwrt_target` subtarget if no remaining installed target uses that subtarget (or clears `.cache/` completely if no targets remain).
   - `--purge-unused-src`: Removes extracted kernel trees in `src/linux-*` whose version is no longer referenced by any remaining target.

---

## Environment Script (`env/<target>.sh`)

Sourcing `env/<target>.sh` configures your current shell for cross-compiling and running `vng`:

- **Reversible state**: Saves existing values of `PATH` and all `_OPENWRT_MANAGED_VARS` before modifying them. Sourcing another `env/<other>.sh` automatically calls `openwrt_deactivate --silent` first; calling `openwrt_deactivate` restores the previous environment.
- **Target metadata variables**:
  - `OPENWRT_TARGET_NAME` — Target key from `targets.toml` (e.g. `x86_64`)
  - `OPENWRT_VERSION` — Resolved OpenWrt version (e.g. `24.10.8`)
  - `OPENWRT_SDK` — Path to the extracted SDK
  - `OPENWRT_ROOTFS` — Path to the extracted rootfs
  - `OPENWRT_KERNEL` — Path to the built kernel image
  - `OPENWRT_KERNEL_VERSION` — Linux kernel version (e.g. `6.6.144`)
  - `OPENWRT_VNG_ARCH` — Architecture value for `vng` (`linux_arch`, e.g. `x86_64`, `arm64`, `mips`)
  - `OPENWRT_PROMPT` — Formatted label `"${OPENWRT_VERSION}:${OPENWRT_TARGET_NAME}/${OPENWRT_KERNEL_VERSION}"` (e.g. `24.10.8:x86_64/6.6.144`) for shell prompts
- **Cross-compilation variables**:
  - `STAGING_DIR`, `TOOLCHAIN_DIR`, `PATH` (prepended with `$TOOLCHAIN_DIR/bin`)
  - `CMAKE_TOOLCHAIN_FILE` (points to `cmake/<target>.cmake`)
  - `TARGET_CFLAGS`, `TARGET_CXXFLAGS`
  - `CC_<rust_target>`, `CXX_<rust_target>`, `AR_<rust_target>`, `RANLIB_<rust_target>`, `CFLAGS_<rust_target>`, `CXXFLAGS_<rust_target>` (for `cc` crate / C build scripts)
  - `CARGO_BUILD_TARGET`, `CARGO_TARGET_<RUST_TARGET>_LINKER`, `CARGO_TARGET_<RUST_TARGET>_RUSTFLAGS` (`-C target-feature=-crt-static` for dynamic musl linking matching OpenWrt)
  - `PKG_CONFIG_ALLOW_CROSS=1`, `PKG_CONFIG_SYSROOT_DIR`, `PKG_CONFIG_PATH`, `PKG_CONFIG_LIBDIR`
  - `BINDGEN_EXTRA_CLANG_ARGS`

### Example Usage

```bash
source env/x86_64.sh

# Rust / Cargo
cargo build --release

# CMake
cmake -B build -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_FILE"
cmake --build build

# Boot kernel + OpenWrt rootfs with virtme-ng
vng --arch "$OPENWRT_VNG_ARCH" --root "$OPENWRT_ROOTFS" --run "$OPENWRT_KERNEL"
```

---

## Preconfigured Targets

| Target name | `openwrt_target` | `staging_arch` | `rust_target` | `linux_arch` | `kernel_image` |
|---|---|---|---|---|---|
| `flint2` | `mediatek/filogic` | `aarch64_cortex-a53` | `aarch64-unknown-linux-musl` | `arm64` | `Image` |
| `x86_64` | `x86/64` | `x86_64` | `x86_64-unknown-linux-musl` | `x86_64` | `bzImage` |
| `armsr_armv8` | `armsr/armv8` | `aarch64_generic` | `aarch64-unknown-linux-musl` | `arm64` | `Image` |
| `mt7621` | `ramips/mt7621` | `mipsel_24kc` | `mipsel-unknown-linux-musl` | `mips` | `vmlinux` |

---

## Creating New Targets

Targets are declared in `targets.toml` under `[targets.<name>]`. Global defaults live under `[defaults]`:

```toml
[defaults]
openwrt_version = "24.10"
kernel_fragment = "kconfig/openwrt-virtme.fragment"
```

### Target Fields

| Field | Required | Description |
|---|---|---|
| `openwrt_target` | Yes | OpenWrt `<target>/<subtarget>` path under `releases/<ver>/targets/` (e.g. `ath79/generic`, `ipq40xx/generic`, `bcm27xx/bcm2711`). |
| `staging_arch` | Yes | Architecture suffix used in the SDK's `staging_dir/target-<staging_arch>_*` and `toolchain-<staging_arch>_*` directories (e.g. `aarch64_cortex-a53`, `arm_cortex-a7_neon-vfpv4`, `mips_24kc`). |
| `rust_target` | Yes | Rust target triple installed via `rustup target add` (e.g. `aarch64-unknown-linux-musl`, `armv7-unknown-linux-musleabihf`, `mips-unknown-linux-musl`). |
| `cpu_cflags` | Yes | CPU tuning flags passed to GCC/Clang, `TARGET_CFLAGS`, `BINDGEN_EXTRA_CLANG_ARGS`, and `CMAKE_*_FLAGS_INIT` (e.g. `-mcpu=cortex-a53`, `-march=24kc`). |
| `linux_arch` | Yes | Kernel `ARCH=` value and `OPENWRT_VNG_ARCH` (e.g. `x86_64`, `arm64`, `arm`, `mips`). |
| `kernel_image` | Yes | Kernel make target and output image filename (e.g. `bzImage` for x86_64, `Image` for arm64, `zImage` for 32-bit arm, `vmlinux` for mips). |
| `rootfs_regex` | Yes | Python regex matched against filenames in the OpenWrt target's `sha256sums` file to select the rootfs tarball. |
| `sdk_regex` | Yes | Python regex matched against filenames in the OpenWrt target's `sha256sums` file to select the SDK archive. |
| `openwrt_version` | No | Overrides `[defaults].openwrt_version` for this target (branch like `"24.10"` or exact release like `"23.05.5"`). |
| `kernel_version` | No | Explicit Linux kernel version (e.g. `"6.6.73"`). Normally omitted so `bench-add` auto-detects it from the downloaded rootfs/SDK. |
| `kernel_fragment` | No | Relative path to a custom kconfig fragment overriding `[defaults].kernel_fragment`. |

### Step-by-Step: Adding a New Target

1. **Find the OpenWrt target/subtarget and archive filenames:**
   Browse `https://downloads.openwrt.org/releases/<version>/targets/<target>/<subtarget>/` (or inspect its `sha256sums` file) to verify the exact rootfs and SDK archive names.
   For example, for `bcm27xx/bcm2711` (Raspberry Pi 4):
   - Rootfs: `openwrt-24.10.x-bcm27xx-bcm2711-rootfs.tar.gz`
   - SDK: `openwrt-sdk-24.10.x-bcm27xx-bcm2711_gcc-13.3.0_musl.Linux-x86_64.tar.zst`

2. **Check `staging_arch` and `cpu_cflags`:**
   Look at the OpenWrt target profile / SDK `staging_dir` name:
   - `staging_dir/target-aarch64_cortex-a72_musl` → `staging_arch = "aarch64_cortex-a72"`
   - Corresponding GCC flag → `cpu_cflags = "-mcpu=cortex-a72"`
   - Check available Rust triples with `rustup target list` (for 64-bit musl ARM: `aarch64-unknown-linux-musl`).

3. **Add the entry to `targets.toml`:**
   ```toml
   [targets.rpi4]
   openwrt_target = "bcm27xx/bcm2711"
   staging_arch = "aarch64_cortex-a72"
   rust_target = "aarch64-unknown-linux-musl"
   cpu_cflags = "-mcpu=cortex-a72"
   linux_arch = "arm64"
   kernel_image = "Image"
   rootfs_regex = 'openwrt-.*-bcm27xx-bcm2711-rootfs\.tar\.gz$'
   sdk_regex = 'openwrt-sdk-.*-bcm27xx-bcm2711_gcc-.*\.(tar\.zst|tar\.xz)$'
   ```

4. **Provision and verify:**
   ```bash
   ./bench-add --list
   ./bench-add rpi4
   source env/rpi4.sh
   ```

> **Note on `virtme-ng` kernels:** `bench-add` builds a generic upstream `defconfig` kernel merged with `kernel_fragment` so `vng` can boot the OpenWrt rootfs in QEMU without needing target-specific hardware drivers or OpenWrt kernel patches. If a target needs additional kernel symbols, create a custom fragment file (e.g. `kconfig/my-target.fragment`) and point `kernel_fragment` to it in `targets.toml` — the fragment's SHA-256 prefix is included in `kernels/<kver>-<arch>-<frag_hash>/` so multiple kernel configurations coexist cleanly.
