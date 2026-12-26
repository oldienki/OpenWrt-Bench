# Architecture Proposal: Bench CLI Controller, SSH Tunnel Provider, Interactive Console, and WAN Controls
<!-- Link base: write relative links with the repository root as the base. -->

> **Note:** This proposal follows the workflow defined in [ARCHITECT.md](agentic/ARCHITECT.md).

- **Author:** Antigravity Agent
- **Created:** 2026-12-26
- **Status:** implemented
- **Implemented:** 2026-12-26

## 1. Summary

This proposal completes the user-facing MVP control plane for the OpenWrt virtual/HIL router bench under `bench/`. It introduces an executable Python CLI (`bench/bench-ctl`), a pluggable port-tunneling provider (`bench/lib/tunnel.py` using OpenSSH `ControlMaster` and `ProxyCommand`), an interactive raw-TTY UART console client in `bench/lib/uart_mux.py`, runtime WAN link/NAT/`tc netem` controls (`bench/lib/wan.py`), and full end-to-end tests covering SSH, port forwarding, DHCP, NAT, firewall isolation, and clean teardown.

## 2. Motivation

Proposals 1 and 2 implemented configuration loading, image provisioning, fast overlay assembly, rootless Docker Compose topology, multi-stage U-Boot compilation, UART multiplexing, U-Boot boot automation, and `BoardDriver` (`015891d`, `6ecdcac`, `2151719`, `77b8894`, `429fce8`, `187a7a3`, `b7e7eff`; see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)). Currently, users and test scripts can only drive these components via Python imports rather than a unified CLI, and SSH port tunneling plus runtime WAN controls do not yet exist.

To make the bench usable for daily OpenWrt development and automated testing (see [docs/SKETCH.md](docs/SKETCH.md)), we need:

- A single CLI (`bench/bench-ctl [-c <name|path>] <command>`) managing the full router lifecycle (`up`, `down`, `status`, `reboot`, `console`, `ssh`, `exec`, `tunnels`, `wan`).
- Automated SSH `ControlMaster` port forwarding (`[[tunnels]]`) bound to host `127.0.0.1` while keeping Docker networks isolated (`internal: true`).
- A clean `TunnelProvider` abstraction so a future Rust `bench-agent` replaces OpenSSH forwarding without changing `bench-ctl`.
- Full Tier 3 end-to-end verification of `LAN <-> router <-> WAN <-> Internet`, firewall enforcement, SSH, and tunnels.

## 3. Current Architecture

The bench currently provides Python library modules under `bench/lib/` without a CLI entrypoint or SSH/WAN control layer.

```mermaid
flowchart TD
    CFG[bench/lib/config.py] --> DRV[bench/lib/drivers/qemu_docker.py]
    IMG[bench/lib/images.py] --> DRV
    OVL[bench/lib/overlay.py] --> DRV
    CMP[bench/lib/compose.py] --> DRV
    DRV --> MUX[bench/lib/uart_mux.py]
    MUX --> UBT[bench/lib/uboot.py]
```

Existing contracts this proposal consumes directly:

- `BoardDriver` ([bench/lib/drivers/base.py](bench/lib/drivers/base.py)) exposes `prepare()`, `start()`, `stop()`, `reset()`, `is_running()`, `mux_socket_path()`, `uart_log_path()`, `ssh_proxy_command()`, `router_mgmt_ip()`, and `tftp_server_ip()`.
- `QemuDockerDriver.ssh_proxy_command()` returns `["docker", "exec", "-i", "<tftp-ctrl>", "socat", "-", "TCP:<router_mgmt_ip>:22"]`.
- `bench/overlays/default/etc/uci-defaults/99-bench` configures `eth2` (`ctrl`) and `firewall.ctrl` (`input=ACCEPT`), and `ensure_ssh_keypair()` injects `.secure_env/ssh/id_ed25519.pub` into `/etc/dropbear/authorized_keys`.

## 4. Proposed Changes

We add four cohesive components under `bench/`: the `TunnelProvider` module, interactive console attach inside `uart_mux.py`, the `wan.py` runtime helper, and the `bench/bench-ctl` executable CLI.

### Structural Changes

Create and update the following files:

- `bench/lib/tunnel.py`:
  - `TunnelProvider` ABC (`wait_ready()`, `start()`, `stop()`, `is_active()`, `ssh_command()`, `exec_ssh()`).
  - `SshTunnelProvider`: manages an OpenSSH `ControlMaster` background connection (`sock/ssh.sock`) using `cfg.overlay.ssh_privkey`, `driver.ssh_proxy_command()`, and `-L`/`-R` flags for every entry in `cfg.tunnels`.
- `bench/lib/uart_mux.py`:
  - Add `attach_interactive_console(mux_socket_path: Path, *, escape_byte: int = 0x1D) -> None` using `termios`/`tty.setraw` and `selectors` to bridge `stdin`/`stdout` with `sock/mux.sock` until `Ctrl-]` (`0x1D`) detaches, always restoring terminal attributes in a `finally` block.
- `bench/lib/wan.py`:
  - `WanController(layout: ComposeLayout)` operating on `layout.wan_gw_container_name` via `docker exec`:
    - `set_internet(enabled: bool)` — enables or disables outbound NAT/forwarding rules between `WAN_IFACE` and `UPLINK_IFACE` while preserving local `router <-> wan-host-*` connectivity.
    - `set_link(up: bool)` — brings `WAN_IFACE` inside `wan-gw` up or down (`ip link set dev <iface> up|down`) to simulate physical WAN link loss.
    - `set_netem(args: Sequence[str])` — runs `tc qdisc replace dev <iface> root netem <args...>`.
    - `clear_netem()` — runs `tc qdisc del dev <iface> root` (ignoring "Cannot delete qdisc" when already clear).
- `bench/bench-ctl` (mode `0755`, `#!/usr/bin/env python3`):
  - Single CLI entrypoint supporting `-c / --config <name|path>` (default `bench/config/default.toml`) and subcommands:
    - `up [--boot tftp|disk] [--no-tunnels] [--force-images]`
    - `down`
    - `status`
    - `reboot [--boot tftp|disk] [--no-tunnels]`
    - `console`
    - `ssh [cmd...]`
    - `exec <node> <cmd...>` (`router` via SSH; `lan1`, `wan1`, `wan-gw`, `tftp-ctrl`, etc. via `docker exec`)
    - `tunnels [up|down|status]`
    - `wan internet <on|off>` | `wan link <up|down>` | `wan netem <clear|args...>`

```mermaid
flowchart TD
    USER[Developer / Test Runner] --> CTL[bench/bench-ctl]
    CTL --> CFG[bench/lib/config.py]
    CTL --> IMG[bench/lib/images.py]
    CTL --> DRV[BoardDriver / QemuDockerDriver]
    CTL --> UBT[bench/lib/uboot.py]
    CTL --> TUN[bench/lib/tunnel.py - SshTunnelProvider]
    CTL --> WAN[bench/lib/wan.py - WanController]
    CTL --> CON[uart_mux.attach_interactive_console]
    TUN -->|ProxyCommand docker exec socat| TFTP[tftp-ctrl]
    TFTP -->|net-ctrl or net-lan| ROUTER[OpenWrt Dropbear SSH]
    WAN -->|docker exec iptables / ip / tc| WG[wan-gw]
    CON -->|sock/mux.sock| MUX[UartMuxServer]
```

### Data and Type Changes

- `TunnelStatus` (`bench/lib/tunnel.py`):
  - Frozen dataclass `(active: bool, control_socket: Path, forwards: tuple[TunnelConfig, ...])`.
- `BenchStatus` (`bench/bench-ctl` or `bench/lib/`):
  - Structured status readout reporting profile name, arch, driver running state, container names and IPs, UART mux status (`mux.sock` + PID), and `TunnelStatus`.
- Node name resolution contract in `bench-ctl exec <node> <cmd...>`:
  - `router` -> runs command over SSH via `SshTunnelProvider.exec_ssh()`.
  - `wan-gw` -> `docker exec` into `layout.wan_gw_container_name`.
  - `tftp-ctrl` -> `docker exec` into `layout.tftp_container_name`.
  - `<host>` matching `cfg.topology.lan_hosts` -> `docker exec` into `f"{layout.project_name}-lan-{host}"`.
  - `<host>` matching `cfg.topology.wan_hosts` -> `docker exec` into `f"{layout.project_name}-wan-{host}"`.
  - Unknown node name -> exits non-zero with list of valid nodes.

### Concurrency and State Changes

- OpenSSH `ControlMaster` runs in the background (`ssh -M -S <run_dir>/sock/ssh.sock -fN ...`), keeping all `-L`/`-R` port forwards alive alongside `uart_mux` and interactive `ssh` commands.
- `bench-ctl down` stops tunnels (`ssh -S <sock> -O exit`) before calling `driver.stop()`, ensuring zero orphaned `ssh` master processes.
- When `boot_mode == "disk"` or `cfg.overlay.ssh_pubkey is None` or `--no-tunnels` is passed, `bench-ctl up` and `bench-ctl reboot` skip SSH tunnel startup with an informative message while keeping UART `console` operational.
- `SshTunnelProvider` rejects `local` tunnel binds on non-loopback addresses and binds host ports strictly on `127.0.0.1:<local_port>`.

### Integration Changes

- **OpenSSH client (`ssh`)**: Uses `BatchMode=yes`, `StrictHostKeyChecking=no`, `UserKnownHostsFile=/dev/null`, `ServerAliveInterval=15`, `ServerAliveCountMax=3`, `ExitOnForwardFailure=yes`, `-i <ssh_privkey>`, and `-o ProxyCommand=<quoted argv>` when `driver.ssh_proxy_command()` is not `None`. When `PhysicalBoardDriver` returns `None`, `SshTunnelProvider` connects directly to `root@<router_mgmt_ip>` without code changes.
- **`wan-gw` runtime controls**: `wan-gw/entrypoint.sh` persists the resolved `WAN_IFACE` and `UPLINK_IFACE` names to `/run/wan-gw.env` at startup and initializes dedicated `BENCH_INTERNET` (`filter/FORWARD`) and `BENCH_NAT` (`nat/POSTROUTING`) iptables chains. `WanController` sources `/run/wan-gw.env` so `wan internet on|off` (explicit `DROP` on `off`, `MASQUERADE` + `ACCEPT` on `on`), `wan link up|down`, and `wan netem` work reliably even after `ip addr flush` or `wan link down`.
- **Host terminal (`termios`)**: `attach_interactive_console()` checks `sys.stdin.isatty()` and raises a clear error if stdin is not a TTY.

## 5. Trade-offs

### Benefits

- **Complete single-command workflow:** `./bench/bench-ctl up` brings up networking, U-Boot, OpenWrt initramfs, SSH, and telemetry port forwards in one command.
- **Zero host `sudo` and zero pip packages:** OpenSSH `ControlMaster` + `ProxyCommand` + stdlib `termios`/`argparse`/`subprocess` keep the dependency footprint minimal.
- **Swappable tunneling plane:** `TunnelProvider` isolates SSH mechanics from `bench-ctl`, making future replacement by a Rust `bench-agent` straightforward.
- **Granular WAN fault injection:** Separating `wan internet on|off`, `wan link up|down`, and `wan netem` covers both ISP upstream loss and physical link drop test scenarios.

### Costs and Risks

- **OpenSSH `ControlPath` length limit (108 bytes on Linux):** Unix domain socket paths over 104–108 characters fail in OpenSSH `ControlMaster`. Mitigation: place `ssh.sock` under `bench/run/<name>/sock/ssh.sock` and fall back to a short `/tmp/owrt-ssh-<sha8>.sock` path if `len(str(sock_path)) > 95`.
- **Dropbear readiness timing after `bench-agent: ready`:** Even after `S99bench-agent` prints ready, `eth2` (`ctrl`) IP assignment or Dropbear key generation may take 1–3 additional seconds on slow TCG `aarch64`. Mitigation: `SshTunnelProvider.wait_ready()` retries `ssh ... true` with short backoff up to 30 seconds.
- **Stale `iptables` rules on repeated `wan internet on|off`:** Duplicate MASQUERADE/FORWARD rules could accumulate if toggled repeatedly. Mitigation: use a dedicated `BENCH_INTERNET` iptables chain in `wan-gw` (or check with `iptables -C` before adding and delete in a loop on `off`).

### Alternatives Considered

- **Paramiko / AsyncSSH Python libraries:** Rejected to preserve the stdlib-only invariant and avoid third-party cryptographic dependencies when system `ssh` already supports `ControlMaster`, `ProxyCommand`, and interactive TTYs natively.
- **Publishing container SSH ports on host Docker bindings:** Rejected because `ProxyCommand` via `docker exec socat` avoids host port conflicts across concurrent benches and keeps `net-ctrl` strictly `internal: true`.

## 6. Implementation Plan

Execute this proposal using [agentic/WORKFLOW.md](agentic/WORKFLOW.md) under the **Standard change** plan tier in `project/PLAN_bench_ctl_and_tunnels.md` (local-only file; not tracked by Git).

- **High-Risk Categories triggered:** `high:security,infrastructure,public-interface` (SSH key authentication, port forwarding on `127.0.0.1`, runtime `iptables`/`tc` mutation on `wan-gw`, and the public `bench/bench-ctl` CLI interface).
- **Plan Verification Tier:** `dependency` (minimum gate for every task).

### Phase 1: `TunnelProvider` & `SshTunnelProvider` (`bench/lib/tunnel.py`)

- **Goal:** Implement `TunnelProvider` ABC and `SshTunnelProvider` managing `ControlMaster`, `ProxyCommand`, `wait_ready()`, `exec_ssh()`, and `-L`/`-R` port forwards.
- **Files to touch:** `bench/lib/tunnel.py`, `tests/unit/test_bench_tunnel.py`.
- **Approach:**
  1. Define `TunnelStatus` and `TunnelProvider` ABC (`wait_ready`, `start`, `stop`, `status`, `ssh_base_argv`, `exec_ssh`).
  2. Implement `SshTunnelProvider(cfg, driver, run_dir)`:
     - Select `control_socket`: `run_dir/sock/ssh.sock`, or `/tmp/owrt-ssh-<sha8>.sock` if path length exceeds 95 characters.
     - Build base SSH options (`-i <privkey>`, `-o BatchMode=yes`, `-o StrictHostKeyChecking=no`, `-o UserKnownHostsFile=/dev/null`, `-o ConnectTimeout=5`, `-o ServerAliveInterval=15`, `-o ServerAliveCountMax=3`, plus `-o ProxyCommand=<shlex.join(proxy)>` when `driver.ssh_proxy_command()` is not `None`).
     - `wait_ready(timeout=30.0)`: poll `ssh <base> root@<ip> true` until exit code `0`.
     - `start()`: ensure `ssh_privkey` exists, stop any stale master, launch `ssh -M -S <sock> -fN -o ExitOnForwardFailure=yes` with `-L 127.0.0.1:<local>:127.0.0.1:<remote>` (or `-R <remote>:127.0.0.1:<local>`) for each `TunnelConfig`.
     - `status()`: probe `ssh -S <sock> -O check root@<ip>` (exit `0` => active).
     - `stop()`: run `ssh -S <sock> -O exit root@<ip>` and unlink `<sock>`.
     - `exec_ssh(cmd, interactive=False)`: reuse `-S <sock>` if active, else run direct with `<base>`.
- **Tips and hints:**
  - Always pass `-o ControlPersist=no` on one-off `wait_ready` probes so failed probes never leave stray sockets.
  - Use `shlex.join(proxy_argv)` inside `-o ProxyCommand=...` so OpenSSH parses the command safely.
- **References:** [bench/lib/drivers/qemu_docker.py](bench/lib/drivers/qemu_docker.py) (`ssh_proxy_command`), [bench/lib/config.py](bench/lib/config.py) (`TunnelConfig`).

### Phase 2: Interactive UART Console & Runtime WAN Controller (`uart_mux.py`, `wan.py`)

- **Goal:** Add raw-TTY interactive console attach to `bench/lib/uart_mux.py` and implement `bench/lib/wan.py` for runtime `wan internet`, `wan link`, and `wan netem` controls.
- **Files to touch:** `bench/lib/uart_mux.py`, `bench/lib/wan.py`, `bench/docker/wan-gw/entrypoint.sh`, `tests/unit/test_bench_wan.py`, `tests/unit/test_bench_uart_mux.py`.
- **Approach:**
  1. In `bench/lib/uart_mux.py`, implement `attach_interactive_console(mux_socket_path, escape_byte=0x1D)`:
     - Connect to `mux_socket_path`, save `termios.tcgetattr(fd)`, switch stdin to raw mode (`tty.setraw(fd)`), run a `selectors` loop forwarding stdin bytes (detaching immediately on `escape_byte` `Ctrl-]`) to the socket and socket bytes to `stdout`, and restore `termios.tcsetattr(fd, termios.TCSADRAIN, old)` in `finally`.
  2. In `bench/docker/wan-gw/entrypoint.sh`, write `WAN_IFACE` and `UPLINK_IFACE` to `/run/wan-gw.env` before flushing Docker IPs, and initialize dedicated `BENCH_INTERNET` (`filter/FORWARD`, explicit `DROP` when internet is off) and `BENCH_NAT` (`nat/POSTROUTING`) iptables chains so runtime toggling is idempotent.
  3. Implement `WanController(layout)` in `bench/lib/wan.py` sourcing `/run/wan-gw.env` inside `docker exec <wan_gw_container> sh -ec ...` for `set_internet(enabled)`, `set_link(up)`, `set_netem(args)`, and `clear_netem()`.
- **Tips and hints:**
  - In `WanController.set_netem(args)`, validate `args` is non-empty and reject shell metacharacters by passing arguments directly (`["docker", "exec", container, "sh", "-ec", 'iface=$(...); tc qdisc replace dev "$iface" root netem "$@"', "--", *args]`) — zero shell injection!
  - Rebuild `openwrt-bench/wan-gw` after updating `wan-gw/entrypoint.sh`.
- **References:** [bench/docker/wan-gw/entrypoint.sh](bench/docker/wan-gw/entrypoint.sh), [bench/lib/uart_mux.py](bench/lib/uart_mux.py).

### Phase 3: Executable `bench/bench-ctl` CLI & Unit Tests

- **Goal:** Implement `bench/bench-ctl` wiring all bench subsystems together with complete subcommand parsing, status reporting, and offline Triad unit tests.
- **Files to touch:** `bench/bench-ctl`, `tests/unit/test_bench_ctl.py`.
- **Approach:**
  1. Implement `bench/bench-ctl` (`0755`) with `argparse` subcommands: `up`, `down`, `status`, `reboot`, `console`, `ssh`, `exec`, `tunnels`, `wan`.
  2. Resolve profile via `load_bench_config(args.config)` and runtime dir `BENCH_RUN_DIR / cfg.name`.
  3. Wire `up`: `ensure_bench_artifacts()` -> `create_driver()` -> `driver.prepare()` -> `driver.start()` -> `UBootController.boot()` -> if `boot_mode == "tftp"` and `cfg.overlay.ssh_pubkey` and not `--no-tunnels`, `tunnels.wait_ready()` + `tunnels.start()`.
  4. Wire `reboot`: stop tunnels -> if `tftp`, `driver.prepare(rebuild_overlay=True)` -> `driver.reset()` -> `UBootController.boot()` -> restart tunnels if applicable.
  5. Wire `exec <node> <cmd...>`, `ssh [cmd...]`, `console`, `tunnels [up|down|status]`, `wan ...`, `status`, and `down`.
- **Tips and hints:**
  - Make `bench/bench-ctl` insert `REPO_ROOT` onto `sys.path` before importing `bench.lib.*` so `./bench/bench-ctl` works from any current working directory (even under `python3 -I`).
  - Propagate remote command exit codes from `bench-ctl ssh <cmd>` and `bench-ctl exec <node> <cmd>` directly via `sys.exit(rc)` so test harnesses can assert on exit status.
- **References:** [docs/SKETCH.md](docs/SKETCH.md) (Section 8), [bench/lib/drivers/qemu_docker.py](bench/lib/drivers/qemu_docker.py).

### Phase 4: Tier 3 Full End-to-End Integration Tests (`tests/integration/test_bench_e2e.py`)

- **Goal:** Add and execute live E2E integration tests validating `bench-ctl` end-to-end across SSH, port tunnels, LAN/WAN routing, OpenWrt firewall isolation, internet NAT, `wan netem`, and clean teardown.
- **Files to touch:** `tests/integration/test_bench_e2e.py`.
- **Approach:**
  1. Gate the suite with `BENCH_INTEGRATION=1` matching `tests/integration/test_qemu_uboot_boot.py`.
  2. Drive `./bench/bench-ctl -c qemu-x86_64` through the full scenario:
     - `up` -> verify `status` reports running router, mux, and active tunnels.
     - `ssh uname -a` -> verify SSH auth with `.secure_env/ssh/id_ed25519`.
     - Start OpenWrt's built-in `/usr/sbin/uhttpd -p 127.0.0.1:9100 -h /tmp/bench-test` responder on the router and request `http://127.0.0.1:9100/ping` from the host through the active SSH tunnel!
     - Verify `lan1` obtains a `192.168.1.x` DHCP lease from OpenWrt and pings `lan2`.
     - Verify `lan1` reaches `wan1` (`10.20.0.x`) through OpenWrt NAT; verify unsolicited connection from `wan1` to `lan1` is blocked by the OpenWrt firewall (negative case).
     - Verify `wan netem delay 50ms` increases ping RTT from `lan1` to `10.20.0.1` (`wan-gw`, traversing OpenWrt NAT and `wan-gw`'s `WAN_IFACE`), then `wan netem clear` restores low RTT.
     - Verify `wan internet off` blocks outbound forwarding through `wan-gw` while keeping `lan1 -> wan1` working, then `wan internet on` restores it.
     - `down` in `finally` -> assert zero leftover containers, networks, `uart_mux`, or SSH `ControlMaster` sockets.
- **Tips and hints:**
  - OpenWrt 24.10 BusyBox `nc` omits `-l` server mode (`CONFIG_NC_SERVER=n`), whereas `/usr/sbin/uhttpd` is preinstalled on both `x86/64` and `armsr/armv8` and cleanly serves files over TCP port `9100`.
- **References:** [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tier 3), [tests/integration/test_qemu_uboot_boot.py](tests/integration/test_qemu_uboot_boot.py).

## 7. Implementation Guidance

### Approach Rationale

- **OpenSSH `ControlMaster` + `ProxyCommand`:** Gives native multiplexed SSH, `-L`/`-R` port forwarding, and interactive shells without extra host ports or Python crypto dependencies, while seamlessly transitioning to direct SSH on physical routers (`ssh_proxy_command() == None`).
- **Dedicated `BENCH_INTERNET` iptables chain in `wan-gw`:** Keeps runtime `wan internet on|off` toggling idempotent without disturbing `dnsmasq` DHCP/DNS or local `wan1` traffic.
- **`Ctrl-]` raw-TTY console detach:** Matches standard `telnet`/`picocom`/`virsh console` muscle memory and runs concurrently with `uart.log` capture and background automation via `sock/mux.sock`.

### Prerequisites

An implementer should understand:

- **OpenSSH `ControlMaster` options:** `-M -S <path> -fN`, `-O check`, `-O exit`, and the 108-byte Unix socket `sun_path` limit on Linux.
- **POSIX `termios` raw mode:** `tty.setraw()` + restoring saved `termios.tcgetattr()` settings in `finally`.
- **OpenWrt default networking:** `lan` (`br-lan`, `192.168.1.1/24`, DHCP `100..249`), `wan` (`eth1`, DHCP from `wan-gw` `10.20.0.1/24`), `ctrl` (`eth2`, `10.99.0.2/24`, Dropbear listening on port 22).

### Tips and Hints

- Always run unit tests with `python3 -I -m unittest discover -s tests/unit -v`.
- Remember `bench/docker/wan-gw/entrypoint.sh` is POSIX `sh` on Alpine (`ash`); verify with `sh -n` and rebuild `openwrt-bench/wan-gw` before running Tier 3 E2E tests.
- In `tests/integration/test_bench_e2e.py`, wait briefly for `lan1`/`lan2`/`wan1` `udhcpc` leases after `bench-ctl up` (up to ~15s) since `test-host` retries DHCP every 2 seconds.

### Reference Material

- [AGENTS.md](AGENTS.md) — Workflow rules, language convention, and `docs/proposals/done/` tracking override.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Current implemented bench architecture.
- [docs/SKETCH.md](docs/SKETCH.md) — Full target design including CLI reference (Section 8).
- [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) — Tier 1–3 testing rules and E2E verification scenarios.
- [bench/lib/drivers/base.py](bench/lib/drivers/base.py) & [bench/lib/drivers/qemu_docker.py](bench/lib/drivers/qemu_docker.py) — `BoardDriver` contract.

## 8. Testing Strategy

Aligned with [docs/TESTING_NOTES.md](docs/TESTING_NOTES.md) (Tiers 1–3):

### Unit Tests (Tiers 1–2, Offline, Fast)

- `tests/unit/test_bench_tunnel.py`:
  - **Happy path:** Verifies `SshTunnelProvider` builds correct `ControlMaster`, `ProxyCommand`, `-i <privkey>`, and `-L`/`-R` arguments; verifies `start()`, `status()`, `stop()`, `exec_ssh()`.
  - **Edge cases:** Long `run_dir` path triggers short `/tmp/owrt-ssh-<sha8>.sock` fallback; `ssh_proxy_command() == None` (physical driver) omits `ProxyCommand`; empty `tunnels` still opens `ControlMaster`.
  - **Negative cases:** Missing `ssh_privkey` raises `FileNotFoundError`; `wait_ready()` timeout raises `TimeoutError`.
- `tests/unit/test_bench_wan.py`:
  - **Happy path:** Verifies `docker exec` commands for `set_internet(True/False)`, `set_link(True/False)`, `set_netem(["delay", "50ms"])`, `clear_netem()`.
  - **Edge cases:** `clear_netem()` succeeds even when no qdisc is attached.
  - **Negative cases:** Empty `set_netem([])` raises `ValueError`; non-zero `docker exec` raises `RuntimeError`.
- `tests/unit/test_bench_uart_mux.py` (extended): verifies `attach_interactive_console()` rejects non-TTY stdin cleanly and detaches cleanly on `Ctrl-]` (`0x1D`) using a `pty.openpty()` pair.
- `tests/unit/test_bench_ctl.py`:
  - **Happy path:** Dispatches `up`, `down`, `status`, `reboot`, `ssh`, `exec`, `tunnels`, `wan` with `-c` profile selection (mocked driver/tunnel/uboot).
  - **Edge cases:** `up --boot disk` or `ssh_pubkey=None` skips tunnels cleanly; `exec lan1 ...` maps to `openwrt-bench-<name>-lan-lan1`.
  - **Negative cases:** Unknown `exec <node>` or invalid `-c <missing>` exits non-zero cleanly.

### End-to-End Tests (Tier 3, `BENCH_INTEGRATION=1`)

- `tests/integration/test_bench_e2e.py`: executes the full `./bench/bench-ctl` lifecycle on `qemu-x86_64` verifying SSH key auth, active `127.0.0.1` port tunnel, LAN DHCP + `lan1 -> lan2`, `lan1 -> wan1` NAT, firewall blocking `wan1 -> lan1`, `wan internet off/on`, `wan netem delay 50ms`, and clean teardown.

### Invariant Checks

- **Stdlib-only isolated execution:** `python3 -I -m unittest discover -s tests/unit -v` exits `0`.
- **Loopback-only local tunnel binding:** All `-L` forwards bind strictly to `127.0.0.1`.
- **Terminal safety:** `attach_interactive_console()` always restores `termios` state on exit or exception.
- **Clean teardown:** Zero leftover containers, Docker networks, `uart_mux`, or SSH `ControlMaster` processes after `bench-ctl down`.

## 9. Open Questions

None.

## Validation Record

- **Validated:** 2026-12-26 (per [VALIDATE.md](agentic/VALIDATE.md))
- **Findings:** 1 critical, 2 warnings, 1 note — all 4 resolved in place:
  - `critical` (#1): Persisted resolved `WAN_IFACE` and `UPLINK_IFACE` to `/run/wan-gw.env` in `wan-gw/entrypoint.sh` because `ip addr flush` removes `WAN_MATCH_PREFIX` at startup.
  - `warning` (#2): Added dedicated `BENCH_INTERNET` (`filter/FORWARD`, explicit `DROP` on `off`) and `BENCH_NAT` (`nat/POSTROUTING`) iptables chains so `wan internet off` blocks forwarding despite Docker's default `ACCEPT` policy.
  - `warning` (#3): Clarified that `wan netem` on `wan-gw` applies to `router <-> wan-gw <-> internet` traffic (not direct L2 `router <-> wan1`); E2E RTT verification measures `lan1 -> 10.20.0.1` (`wan-gw`).
  - `note` (#4): Standardized the E2E tunnel listener on OpenWrt's built-in `/usr/sbin/uhttpd` since OpenWrt BusyBox `nc` lacks `-l` server mode.
