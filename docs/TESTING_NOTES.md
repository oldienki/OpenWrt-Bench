# Testing Strategy for OpenWrt-Bench (`TESTING_NOTES.md`)

This document defines the testing strategy and practical verification rules for the infrastructure, tooling, and benches in `OpenWrt-Bench`.

---

## 1. Core Principles

- **Testing Triad** (per [agentic/AGENTS.md](../agentic/AGENTS.md)): every non-trivial module must be covered across three categories:
  - **Happy Path** — expected behavior under standard operating conditions.
  - **Edge Cases** — boundary values, empty lists, `control_lan = false`, `wan_internet = false`, special characters in paths or environment variables.
  - **Negative Cases** — invalid configs, corrupted checksums, U-Boot/UART timeouts, unreachable mirrors, firewall blocking inbound `WAN -> LAN` traffic.
- **Tiered Execution by Speed & Environment**: fast tests (Tiers 1–2) require no network, `sudo`, Docker, or QEMU, and serve as the mandatory gate for every atomic commit per [agentic/WORKFLOW.md](../agentic/WORKFLOW.md). Integration and HIL tests (Tiers 3–4) run explicitly via `pytest` markers.
- **Determinism & Clean Teardown**: integration tests must leave the host clean (no leftover containers, Docker networks, `uart_mux` processes, or SSH `ControlMaster` sockets).

---

## 2. Testing Pyramid

### Tier 1 — Unit Tests (Fast, < 2s, Offline, No Docker/QEMU)

Location: `tests/unit/` (Python `pytest`) and `cargo test` (for future Rust modules under `bench/tools/`).

**Existing Tooling (`_bench_lib.py`, `bench-add`, `bench-del`):**
- Parsing `targets.toml` and `sha256sums` (including `rootfs_target`, missing required fields, non-matching regexes).
- `fetch_and_verify` with a local HTTP mock server: cache hits, `.part` resume, SHA-256 mismatch handling, mirror fallback.
- Atomicity of `extract_archive`: `.tmp` cleanup on failure without corrupting an existing target directory.
- Reference-counted GC in `bench-del`: shared `sdk/`, `rootfs/`, and `kernels/` directories are retained while referenced by any remaining `env/*.sh`.

**Bench Controller (`bench/lib/`):**
- Loading and validating `bench/config/*.toml`, resolving `default.toml`, profile names (`-c qemu-aarch64`), and direct file paths (`-c ./custom.toml`).
- `overlay.cpio.gz` assembly and `rootfs.tar.gz -> base-rootfs.cpio.gz` conversion: archive validation (`cpio -it`), presence and permissions of `/init` (`0755`), `authorized_keys` (`0600`), `uci-defaults`, `uid/gid = 0`, and correct file override when concatenating `base + overlay`.
- `docker-compose.yml` generation: `control_lan = true/false`, `wan_internet = true/false`, empty/non-empty `lan_hosts`/`wan_hosts`, deterministic subnet assignments.
- `uboot.py` state machine and `uart_mux.py` over fake Unix sockets / `pty`: prompt interception, timeouts, noisy serial output, concurrent multi-client reads/writes without data loss.

### Tier 2 — Static Analysis & Shell Contract Tests (Seconds, Offline)

Location: `tests/unit/` (or `tests/contract/`) + linters.

- **Python**: `ruff check` / `ruff format --check` (or `python3 -m py_compile` if `ruff` is unavailable), plus isolated stdlib check (`python3 -I`).
- **Bash / POSIX `sh`**: `shellcheck` on container `entrypoint.sh` scripts, `bench/overlays/` scripts, and generated `env/<target>.sh`.
- **Rust** (as utilities are added under `bench/tools/`): `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test`.
- **`env/<target>.sh` Contract**: in a clean `bash` subshell, `source env/<t>.sh` -> verify `OPENWRT_*`, `CARGO_*`, `CMAKE_TOOLCHAIN_FILE`, `PATH` -> run `openwrt_deactivate` -> verify exact environment restoration (including pre-existing variables containing spaces or special characters).

### Tier 3 — Virtual Bench Integration Tests (`-m integration`)

Location: `tests/integration/`. Requires a running Docker daemon (and `/dev/kvm` for accelerated `x86_64`).

- **Boot Lifecycle (`x86_64` and `aarch64`)**:
  - `bench-ctl up` -> U-Boot prompt interception -> TFTP boot of `kernel + initramfs+overlay` -> OpenWrt readiness.
  - `bench-ctl reboot --boot disk` -> boot base image from disk; verify SHA-256 of the read-only base image backing file is unchanged.
- **Console & Tunnels**:
  - Concurrent `uart_mux` operation: `logs/uart.log` capture + interactive `console` client + automation command simultaneously.
  - SSH authentication via overlay key (over `control-LAN`) and reachability of forwarded `[[tunnels]]` port on host `127.0.0.1:<local_port>`.
  - `control_lan = false` mode: TFTP boot over `LAN` and control via UART.
- **Network Topology (E2E)**:
  - `lan1` obtains a DHCP lease from OpenWrt and reaches `lan2`.
  - `lan1` -> `wan1` succeeds through router NAT; unsolicited `wan1` -> `lan1` traffic is blocked by the OpenWrt firewall (negative case).
  - Outbound internet from `lan1` via `wan-gw` works when `wan_internet = true` and fails when `wan_internet = false` or after `bench-ctl wan down`.
  - `bench-ctl wan netem delay 50ms` produces measurable RTT increase between `lan1` and `wan1`.
- **Clean Teardown**: after `bench-ctl down`, no bench containers, Docker networks, `uart_mux` processes, or SSH `ControlMaster` processes remain.

### Tier 4 — Real Hardware / HIL Tests (`-m hil`)

Location: `tests/hil/` (or reusing Tier 3 scenarios with a physical hardware profile).

- Run manually with an explicit physical device profile (e.g., `-c flint2-hw`).
- Execute the same end-to-end checks (U-Boot TFTP, UART, SSH, tunnels, `LAN -> WAN`), verifying uniform behavior across virtual and physical benches.

---

## 3. Test Layout & Execution Commands

```text
tests/
├── unit/              # Tiers 1–2: fast offline tests (no Docker/QEMU)
├── integration/       # Tier 3: virtual bench E2E tests (Docker + QEMU + U-Boot)
└── hil/               # Tier 4: physical router tests
```

### Commands

```bash
# Fast gate (mandatory for atomic commits and WORKFLOW.md)
pytest -m "not integration and not hil"

# Full virtual bench integration suite (x86_64 + aarch64)
pytest -m integration

# Integration test for a single architecture
pytest -m integration -k x86_64

# Manual HIL run on physical hardware
pytest -m hil --bench-config flint2-hw
```

### Verification Matrix

| Trigger | Required Checks |
| :--- | :--- |
| Any Python/Bash/Rust code change (atomic commit) | Tiers 1 + 2 (`pytest -m "not integration and not hil"`, linters) |
| Changes to Docker images, U-Boot, `overlay.py`, `compose.py`, or network scripts | Tiers 1 + 2 + 3 (`pytest -m integration`) |
| Changes to `drivers/physical.py` or physical target bring-up | Tiers 1 + 2 + 3 + 4 (`pytest -m hil`) |
