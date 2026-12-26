# Architecture Proposal: Bench Configuration, Image Provisioning, and Overlay Builder
<!-- Link base: write relative links with the repository root as the base. -->

> **Note:** This proposal follows the workflow defined in [ARCHITECT.md](agentic/ARCHITECT.md).

- **Author:** Antigravity Agent
- **Created:** 2026-12-26
- **Status:** created
- **Implemented:** —

## 1. Summary

This proposal defines the foundational configuration, image provisioning, and initramfs overlay subsystem under `bench/`. It introduces self-contained TOML profiles in `bench/config/`, an OpenWrt artifact manager in `bench/lib/images.py`, and a pure-Python `cpio.gz` overlay builder in `bench/lib/overlay.py`. Together, these components produce verified disk images, kernels, and overlaid initramfs archives for both `x86_64` and `aarch64` virtual routers without root privileges.

## 2. Motivation

The current repository only supports cross-compilation and `virtme-ng` (`vng`) execution of an upstream kernel with an extracted rootfs (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)). That workflow does not emulate a router disk image, U-Boot bootloader, TFTP initramfs loading, or an injected management overlay.

To build the virtual and hardware-in-the-loop (HIL) router bench described in [docs/SKETCH.md](docs/SKETCH.md), we first need an offline-testable foundation that:

- Loads self-contained bench profiles from `bench/config/` with a `default.toml` symlink.
- Downloads and caches OpenWrt base disk images (`squashfs` default to preserve `/rom` + `/overlay` layers) alongside kernel and initramfs artifacts.
- Normalizes `x86_64` and `aarch64` initramfs pipelines into one uniform format (`base-rootfs.cpio.gz` + `overlay.cpio.gz`).
- Builds `overlay.cpio.gz` in under one second without `sudo` or external Python packages.

## 3. Current Architecture

Today, three executable Python scripts at the repository root (`bench-init`, `bench-add`, `bench-del`) share [_bench_lib.py](_bench_lib.py). They read [targets.toml](targets.toml), store downloaded archives in `.cache/`, and extract shared SDKs, rootfs trees, and kernels into root directories.

```mermaid
flowchart TD
    ADD[bench-add] --> LIB[_bench_lib.py]
    DEL[bench-del] --> LIB
    LIB --> CACHE[.cache/]
    ADD --> TOML[targets.toml]
    ADD --> ROOTFS[rootfs/]
    ADD --> SDK[sdk/]
```

Relevant current details and constraints:

- `_bench_lib.py` provides `fetch_and_verify()` (resumable `curl` with SHA-256 check), `parse_sha256sums()`, `remove_tree_force()`, and `target_slug()`.
- `resolve_openwrt_version()` currently lives inside [bench-add](bench-add#L39-L48) rather than `_bench_lib.py`.
- OpenWrt 24.10 releases differ across architectures:
  - `armsr/armv8` publishes `*-kernel.bin`, `*-rootfs.cpio.gz`, and `*-squashfs-combined-efi.img.gz`.
  - `x86/64` publishes `*-kernel.bin`, `*-rootfs.tar.gz`, and `*-squashfs-combined.img.gz`, but publishes no `rootfs.cpio.gz` and omits `/init` from `rootfs.tar.gz`.

## 4. Proposed Changes

We introduce a dedicated `bench/` subsystem that reuses `_bench_lib.py` and `.cache/` for downloads while storing unpacked bench images under `bench/images/` and runtime state under `bench/run/`.

### Structural Changes

Create the following layout under `bench/`:

- `bench/config/`:
  - `qemu-x86_64.toml` — default self-contained profile for `x86_64` (KVM, `squashfs`, `control_lan = true`).
  - `qemu-aarch64.toml` — self-contained profile for `aarch64` (`armsr/armv8`, `squashfs`, `control_lan = true`).
  - `default.toml` — relative symlink pointing to `qemu-x86_64.toml`.
- `bench/lib/`:
  - `__init__.py` — package marker and path constants (`BENCH_DIR`, `BENCH_CONFIG_DIR`, `BENCH_IMAGES_DIR`, `BENCH_RUN_DIR`, `BENCH_OVERLAYS_DIR`).
  - `config.py` — TOML loader, profile resolver (`default.toml`, name, or path), and typed dataclass validator.
  - `images.py` — OpenWrt release resolver, image fetcher, gunzip unpacker, and `rootfs.tar.gz` -> `base-rootfs.cpio.gz` converter.
  - `overlay.py` — pure-Python SVR4 `newc` `cpio.gz` writer and base+overlay concatenator.
- `bench/overlays/default/`:
  - `etc/uci-defaults/99-bench` — POSIX `sh` script configuring `ctrl` (`eth2` when `control_lan = true`) and management firewall rules.
  - `etc/init.d/bench-agent` — OpenWrt `procd` init script placeholder for future telemetry/tunneling services.
- `_bench_lib.py` and `bench-add`:
  - Move `resolve_openwrt_version()` from `bench-add` into `_bench_lib.py` and import it in both `bench-add` and `bench/lib/images.py`.
- `.gitignore`:
  - Ignore `/bench/images/` and `/bench/run/`.

```mermaid
flowchart TD
    CFG_FILE[bench/config/*.toml] --> CFG[bench/lib/config.py]
    CFG --> IMG[bench/lib/images.py]
    CFG --> OVL[bench/lib/overlay.py]
    IMG --> LIB[_bench_lib.py]
    LIB --> CACHE[.cache/]
    IMG --> BIMGS[bench/images/]
    OVL_SRC[bench/overlays/default/] --> OVL
    SSH_KEY[SSH pubkey] --> OVL
    BIMGS -->|base-rootfs.cpio.gz| OVL
    OVL -->|initramfs.cpio.gz| TFTP[Output TFTP dir]
```

### Data and Type Changes

Define frozen dataclasses in `bench/lib/config.py` with explicit validation errors (`ConfigError(ValueError)`):

- `BenchConfig(name: str, source_path: Path, router: RouterConfig, overlay: OverlayConfig, topology: TopologyConfig, tunnels: tuple[TunnelConfig, ...])`
- `RouterConfig(driver: Literal["qemu-docker", "physical"], arch: Literal["x86_64", "aarch64"], openwrt_version: str, boot_mode: Literal["tftp", "disk"], disk_fstype: Literal["squashfs", "ext4"], ram_mb: int, cpus: int, kvm: Literal["auto", "on", "off"], control_lan: bool)`
- `OverlayConfig(ssh_pubkey: Path | None, ssh_privkey: Path | None, extra_dirs: tuple[Path, ...], extra_kmods: tuple[Path, ...])`
- `TopologyConfig(wan_internet: bool, wan_netem: str, lan_hosts: tuple[str, ...], wan_hosts: tuple[str, ...])`
- `TunnelConfig(name: str, direction: Literal["local", "remote"], local_port: int, remote_port: int)`

Define a frozen artifact descriptor in `bench/lib/images.py`:

- `ArchArtifactSpec(openwrt_target: str, kernel_regex: str, rootfs_cpio_regex: str | None, rootfs_tar_regex: str | None, disk_regex_by_fstype: dict[str, str])`
- `BenchArtifacts(version: str, arch: str, disk_fstype: str, disk_image: Path, kernel_image: Path, base_initramfs: Path)`

Config resolution contract (`resolve_config_path(selector: str | None) -> Path`):

1. If `selector` is `None`, return `bench/config/default.toml`.
2. If `selector` contains `/` or ends with `.toml`, treat `selector` as a direct filesystem path.
3. Otherwise, resolve `bench/config/<selector>.toml`.
4. Raise `ConfigError` if the resolved file does not exist.

### Concurrency and State Changes

- All artifact unpack and conversion writes in `bench/lib/images.py` and `bench/lib/overlay.py` write to a sibling `.tmp` file and call `Path.replace()` for atomic promotion.
- No background daemons, sockets, or shared locks enter scope in this proposal.

### Integration Changes

- `bench/lib/images.py` reuses `_bench_lib.fetch_and_verify()` and `_bench_lib.parse_sha256sums()` against `https://downloads.openwrt.org/releases/<version>/targets/<openwrt_target>/`.
- Downloaded archives stay in `.cache/` so `bench-add` and `bench/lib/images.py` share `rootfs.tar.gz` without duplicate downloads.
- `bench/lib/overlay.py` writes standard Linux SVR4 `newc` (`070701`) cpio streams compressed with `gzip`. Linux unpacks concatenated `gzip`-compressed cpio streams sequentially, so `base-rootfs.cpio.gz + overlay.cpio.gz` overlays files cleanly onto the base initramfs.

## 5. Trade-offs

### Benefits

- **Fast iteration:** Generating `overlay.cpio.gz` and concatenating it with cached `base-rootfs.cpio.gz` takes under one second.
- **Zero external dependencies:** Python 3 stdlib handles TOML parsing, HTTP/SHA-256 reuse, `tarfile`, `gzip`, and `newc` cpio writing without `pip`, `sudo`, or `fakeroot`.
- **Realistic flash layout:** Defaulting `disk_fstype = "squashfs"` preserves OpenWrt `/rom` + `/overlay` layers, matching physical routers.
- **Offline testability:** Every module in this proposal runs under fast Triad unit tests without Docker, QEMU, or internet access.

### Costs and Risks

- **Custom `newc` cpio encoder:** Writing a `newc` cpio writer requires exact 4-byte NUL alignment, 8-hex-digit headers, and `TRAILER!!!` termination. Mitigation: validate output archives in unit tests using system `cpio -itv` and decompression checks.
- **Upstream filename drift:** Future OpenWrt releases may change archive filenames. Mitigation: match filenames via regexes against `sha256sums` and isolate patterns in `ARCH_SPECS`.
- **`_bench_lib.py` error message filter:** `_bench_lib.parse_sha256sums()` currently includes only `"rootfs"` and `"openwrt-sdk"` filenames in its failure hint list. Mitigation: broaden or parameterize the hint filter if needed, without breaking existing `bench-add` callers.

### Alternatives Considered

- **OpenWrt ImageBuilder in Phase 1:** Rejected because ImageBuilder requires large host downloads and 30–120 second rebuilds per overlay edit. ImageBuilder belongs in a later proposal for custom `kmod-*` packages.
- **Shelling out to `cpio` + `fakeroot`:** Rejected because `fakeroot` adds a host dependency and cannot synthesize arbitrary root-owned files cleanly without staging temp trees.
- **Defaulting to `ext4` disk images:** Rejected because `ext4` removes OpenWrt's read-only SquashFS + writable OverlayFS layering and breaks `firstboot` behavior.

## 6. Implementation Plan

Execute this proposal using [agentic/WORKFLOW.md](agentic/WORKFLOW.md) under the **Standard change** plan tier in `project/PLAN_bench_config_and_images.md` (local-only file; not tracked by Git).

### Phase 1: Shared Version Helper & Bench Config Loader

- **Goal:** Move `resolve_openwrt_version()` to `_bench_lib.py`, add `.gitignore` entries, create `bench/config/` profiles, and implement `bench/lib/config.py`.
- **Files to touch:** `_bench_lib.py`, `bench-add`, `.gitignore`, `bench/lib/__init__.py`, `bench/lib/config.py`, `bench/config/qemu-x86_64.toml`, `bench/config/qemu-aarch64.toml`, `bench/config/default.toml`, `tests/unit/test_bench_config.py`.
- **Approach:**
  1. Move `resolve_openwrt_version()` from `bench-add` into `_bench_lib.py` and import it in `bench-add`.
  2. Add `/bench/images/` and `/bench/run/` to `.gitignore`.
  3. Create `bench/lib/__init__.py` with repository/bench path constants.
  4. Implement dataclasses, `resolve_config_path()`, and `load_bench_config()` in `bench/lib/config.py` using `tomllib`. Validate enum fields (`driver`, `arch`, `boot_mode`, `disk_fstype`, `kvm`, tunnel `direction`), port ranges (`1..65535`), positive `ram_mb`/`cpus`, unique tunnel names, and non-empty host names.
  5. Create self-contained `bench/config/qemu-x86_64.toml`, `bench/config/qemu-aarch64.toml`, and symlink `bench/config/default.toml -> qemu-x86_64.toml`.
- **Tips and hints:**
  - Create `default.toml` as a **relative** symlink (`ln -s qemu-x86_64.toml bench/config/default.toml`), never an absolute path.
  - Expand `~` in `ssh_pubkey` / `ssh_privkey` via `Path.expanduser()`, and resolve relative `extra_dirs` / `extra_kmods` against `BENCH_ROOT`.
  - Run existing `tests/unit/test_rootfs_target.py` and `tests/unit/test_env_script.py` after moving `resolve_openwrt_version()` to confirm zero regressions.
- **References:** [_bench_lib.py](_bench_lib.py), [bench-add](bench-add#L39-L48), [docs/SKETCH.md](docs/SKETCH.md) (Sections 2 and 7).

### Phase 2: Pure-Python `newc` CPIO Overlay Builder & Default Overlay

- **Goal:** Implement `bench/lib/overlay.py` and create the default OpenWrt overlay in `bench/overlays/default/`.
- **Files to touch:** `bench/lib/overlay.py`, `bench/overlays/default/etc/uci-defaults/99-bench`, `bench/overlays/default/etc/init.d/bench-agent`, `tests/unit/test_bench_overlay.py`.
- **Approach:**
  1. Implement a `CpioNewcWriter` class writing SVR4 `newc` (`070701`) headers: 110-byte ASCII hex header (`ino`, `mode`, `uid=0`, `gid=0`, `nlink`, `mtime`, `filesize`, `devmajor=0`, `devminor=0`, `rdevmajor=0`, `rdevminor=0`, `namesize`, `check=0`), NUL-terminated relative path (no leading `/`), 4-byte NUL padding, file payload, 4-byte NUL padding, and final `TRAILER!!!` entry.
  2. Emit parent directory entries automatically (`0o040755`) before child files so the kernel creates missing directories (such as `etc/dropbear`).
  3. Implement `build_overlay_cpio_gz(cfg: BenchConfig, dest: Path)` to pack:
     - `extra_dirs` (preserving executable bits and symlinks, forcing `uid=0, gid=0`);
     - `etc/dropbear/authorized_keys` (`0o100600`) when `ssh_pubkey` is configured and exists;
     - `etc/bench-control-lan` marker (`"1"` or `"0"`) so `99-bench` knows whether to configure `eth2` as `ctrl`;
     - `extra_kmods` under `lib/modules/bench-extra/<filename>` (`0o100644`).
  4. Implement `assemble_initramfs(base_cpio_gz: Path, overlay_cpio_gz: Path, dest: Path)` to concatenate both gzip streams atomically via `.tmp` + `Path.replace()`.
  5. Write POSIX-compliant `bench/overlays/default/etc/uci-defaults/99-bench` and `bench/overlays/default/etc/init.d/bench-agent`.
- **Tips and hints:**
  - OpenWrt uses `ash` (BusyBox), not `bash`. Avoid bashisms (`[[`, arrays, `local -n`) in all overlay scripts and verify with `sh -n`.
  - Verify `CpioNewcWriter` output with `gzip -dc <file> | cpio -itv` in unit tests; Linux rejects headers with wrong `namesize` (must include the trailing NUL byte) or missing 4-byte alignment.
  - Set `mode = 0o120777` for symlinks and store the symlink target string as the entry payload.
- **References:** [docs/SKETCH.md](docs/SKETCH.md) (Section 5.3), [rootfs/24.10.8-armsr-armv8/init](rootfs/24.10.8-armsr-armv8/init) (if present locally).

### Phase 3: OpenWrt Image Provisioning & `x86_64` Rootfs Conversion

- **Goal:** Implement `bench/lib/images.py` to fetch, verify, unpack, and normalize base disk images, kernels, and `base-rootfs.cpio.gz` for `x86_64` and `aarch64`.
- **Files to touch:** `bench/lib/images.py`, `tests/unit/test_bench_images.py`.
- **Approach:**
  1. Define `ARCH_SPECS` for `x86_64` (`x86/64`) and `aarch64` (`armsr/armv8`) with regexes for `kernel.bin`, `squashfs`/`ext4` combined images, and `rootfs.cpio.gz` (`aarch64`) or `rootfs.tar.gz` (`x86_64`).
  2. Implement `convert_rootfs_tar_to_cpio_gz(tar_gz: Path, dest: Path)` using Python `tarfile` + `CpioNewcWriter` from `bench/lib/overlay.py`:
     - Stream regular files, directories, and symlinks with `uid=0, gid=0` (skip device nodes `./dev/*` and ensure `dev`, `proc`, `sys`, `tmp`, `work` directories exist).
     - Inject the standard OpenWrt `/init` `switch_root` script (`0o100755`) if the tarball does not contain `init`.
  3. Implement `ensure_bench_artifacts(cfg: BenchConfig, force: bool = False) -> BenchArtifacts`:
     - Resolve OpenWrt version via `_bench_lib.resolve_openwrt_version()`.
     - Fetch `sha256sums` once per target URL.
     - Use `_bench_lib.fetch_and_verify()` to download missing archives into `.cache/`.
     - Gunzip the base disk image atomically into `bench/images/<ver>-<arch>/disk-<fstype>.img`.
     - Copy `kernel.bin` into `bench/images/<ver>-<arch>/kernel.bin`.
     - Copy `rootfs.cpio.gz` (`aarch64`) or convert `rootfs.tar.gz` (`x86_64`) into `bench/images/<ver>-<arch>/base-rootfs.cpio.gz`.
- **Tips and hints:**
  - Verify `armsr/armv8` uses `combined-efi.img.gz` while `x86/64` offers both `combined.img.gz` and `combined-efi.img.gz`. Match `generic-{fstype}-combined-efi\.img\.gz$` for `aarch64` and `generic-{fstype}-combined\.img\.gz$` for `x86_64`.
  - Handle hardlinks in `tarfile` (`tarinfo.islnk()`) by copying the target file's bytes or deferring resolution so BusyBox multi-call symlinks/hardlinks never vanish.
  - Keep `parse_sha256sums` errors informative when kernel or combined disk images do not match.
- **References:** [_bench_lib.py](_bench_lib.py) (`fetch_and_verify`, `parse_sha256sums`), [bench-add](bench-add#L360-L420), [docs/SKETCH.md](docs/SKETCH.md) (Sections 5.1 and 5.3).

## 7. Implementation Guidance

### Approach Rationale

- **Concatenated `cpio.gz` initramfs:** The Linux kernel unpacks multiple concatenated gzip-compressed cpio archives sequentially into `rootfs`. Later entries overwrite earlier entries with the same path. Building a small `overlay.cpio.gz` and concatenating it onto a cached `base-rootfs.cpio.gz` avoids unpacking and repacking the entire rootfs on every test run.
- **Uniform `base-rootfs.cpio.gz` across architectures:** `armsr/armv8` ships `rootfs.cpio.gz`, while `x86/64` ships only `rootfs.tar.gz` without `/init`. Converting `x86_64`'s `rootfs.tar.gz` once into `base-rootfs.cpio.gz` with OpenWrt's standard `switch_root` `/init` makes downstream overlay assembly and U-Boot TFTP loading identical on both architectures.
- **Self-contained TOML configs:** Avoiding config inheritance keeps each profile readable as a single file and eliminates subtle override bugs when switching between virtual and physical targets.
- **`squashfs` default disk:** Physical OpenWrt routers run SquashFS (`/rom`) plus OverlayFS (`/overlay`). Matching that layer model on virtual disks catches filesystem and `firstboot` issues early.

### Prerequisites

An implementer should understand:

- **SVR4 `newc` cpio format:** Magic `"070701"`, 13 eight-character uppercase/lowercase hex fields (110 bytes total), NUL-terminated path without leading `/`, 4-byte NUL padding after header+name and after data, and `TRAILER!!!` sentinel. See `man 5 cpio` or Linux `Documentation/driver-api/early-userspace/buffer-format.rst`.
- **OpenWrt `/init` for initramfs:** Copies rootfs directories into a fresh `tmpfs` at `/new_root` and runs `exec switch_root /new_root /sbin/init` so `procd` jails work on initramfs boots.
- **OpenWrt `uci-defaults`:** Scripts in `/etc/uci-defaults/` run once at boot and get deleted automatically when they exit `0`.
- **Existing repo conventions:** Python 3 stdlib only, zero external packages, English for all docs/comments/logs (see [AGENTS.md](AGENTS.md)).

### Tips and Hints

- Always run unit tests with `python3 -I -m unittest discover -s tests/unit -v` to enforce the stdlib-only invariant.
- Check POSIX shell syntax on overlay scripts with `sh -n bench/overlays/default/etc/uci-defaults/99-bench` and `sh -n bench/overlays/default/etc/init.d/bench-agent`.
- Never write directly to final cache/image paths; write to `<dest>.tmp` and call `tmp.replace(dest)`.
- In `tarfile` -> `cpio` conversion, strip leading `./` and `/` from member names, and skip `.` / empty paths.

### Reference Material

- [AGENTS.md](AGENTS.md) — Mandatory agentic workflow, language convention, and technology split.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Current repository architecture and invariants.
- [docs/SKETCH.md](docs/SKETCH.md) — Full target design for the virtual/HIL bench.
- [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) — Four-tier testing strategy and Testing Triad rules.
- [_bench_lib.py](_bench_lib.py) — Shared download, SHA-256 verification, and atomic filesystem helpers.
- [tests/unit/test_rootfs_target.py](tests/unit/test_rootfs_target.py) — Example offline Triad unit test structure for this repository.

## 8. Testing Strategy

Aligned with [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tiers 1–2; offline, no Docker/QEMU/network):

### Unit Tests

- `tests/unit/test_bench_config.py`:
  - **Happy path:** Loads `default.toml`, `qemu-x86_64`, `qemu-aarch64`, and an explicit file path; validates typed fields.
  - **Edge cases:** Empty `lan_hosts`/`wan_hosts`/`tunnels`, `control_lan = false`, `disk_fstype = "ext4"`, `ssh_pubkey = ""` (disabled).
  - **Negative cases:** Missing config file, invalid `arch`/`disk_fstype`/`boot_mode`, out-of-range port (`0` or `70000`), duplicate tunnel names.
- `tests/unit/test_bench_overlay.py`:
  - **Happy path:** Builds `overlay.cpio.gz` with `extra_dirs`, `authorized_keys`, and `extra_kmods`; verifies archive listing via `gzip -dc | cpio -itv` (or Python reader) showing `uid=0/gid=0`, `authorized_keys` mode `0600`, and `bench-agent` mode `0755`.
  - **Edge cases:** Symlinks, nested directories, concatenated `base.cpio.gz + overlay.cpio.gz` where overlay overrides a file in base.
  - **Negative cases:** Missing `ssh_pubkey` path or missing `extra_dir` raises a clear error without leaving `.tmp` files behind.
- `tests/unit/test_bench_images.py`:
  - **Happy path:** Converts a synthetic `rootfs.tar.gz` (without `/init`) to `base-rootfs.cpio.gz` containing `/init` (`0755`) and preserves files/symlinks/hardlinks; mocked `ensure_bench_artifacts()` produces `disk-squashfs.img`, `kernel.bin`, and `base-rootfs.cpio.gz` for both `x86_64` and `aarch64`.
  - **Edge cases:** Reuses existing unpacked artifacts when `force = False`; handles `disk_fstype = "ext4"`; skips `dev/*` nodes safely.
  - **Negative cases:** Corrupted gzip/tar input or missing regex match in `sha256sums` fails cleanly without leaving partial files in `bench/images/`.

### Integration Tests

- Verify `bench-add` still imports `resolve_openwrt_version()` from `_bench_lib.py` cleanly via existing `tests/unit/test_rootfs_target.py` and `tests/unit/test_env_script.py`.
- Verify overlay shell scripts pass `sh -n`.

### End-to-End Tests

- No Tier 3 Docker/QEMU e2e tests apply to this proposal because Docker images and QEMU runners belong to Proposal 2.
- The generated `disk-squashfs.img`, `kernel.bin`, and concatenated `initramfs.cpio.gz` artifacts become direct inputs to Proposal 2's Tier 3 boot tests.

### Invariant Checks

- **Stdlib-only execution:** `python3 -I -m unittest discover -s tests/unit -v` exits `0`.
- **Atomic artifact writes:** No `.tmp` files remain after successful or failed builds in `bench/lib/images.py` and `bench/lib/overlay.py`.
- **Valid Linux initramfs cpio:** Every generated `.cpio.gz` decompresses cleanly and parses with system `cpio -it`.
- **Relative default symlink:** `bench/config/default.toml` is a relative symlink to `qemu-x86_64.toml`.

## 9. Open Questions

- `non-blocking`: Whether `bench/overlays/default/etc/uci-defaults/99-bench` should use a static `ctrl` IP configured in `bench/config/*.toml` (e.g., `10.99.0.2/24`) or a fixed default constant until Proposal 2 introduces `compose.py`. Defaulting to `10.99.0.2/24` with an optional TOML override keeps both proposals compatible.
