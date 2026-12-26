"""Pluggable port-tunneling abstraction and OpenSSH ControlMaster implementation."""

from __future__ import annotations

import hashlib
import shlex
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bench.lib.config import BenchConfig, TunnelConfig
from bench.lib.drivers.base import BoardDriver

_MAX_CONTROL_PATH_LEN = 95


@dataclass(frozen=True)
class TunnelStatus:
    active: bool
    control_socket: Path
    forwards: tuple[TunnelConfig, ...]


class TunnelProvider(ABC):
    """Unified interface for router SSH/telemetry port forwarding (SSH now, Rust agent later)."""

    @abstractmethod
    def wait_ready(self, *, timeout: float = 30.0, interval: float = 1.0) -> None:
        """Block until the router control transport accepts connections."""

    @abstractmethod
    def start(self) -> None:
        """Establish background control connection and configured port forwards."""

    @abstractmethod
    def stop(self) -> None:
        """Terminate background control connection and port forwards cleanly."""

    @abstractmethod
    def status(self) -> TunnelStatus:
        """Return current tunnel status and active forward definitions."""

    @abstractmethod
    def exec_ssh(self, cmd: Sequence[str] | None = None, *, interactive: bool = False) -> int:
        """Run a remote command or open an interactive SSH shell, returning exit code."""


class SshTunnelProvider(TunnelProvider):
    """Manage OpenSSH ControlMaster, ProxyCommand, and -L/-R port forwards."""

    def __init__(self, cfg: BenchConfig, driver: BoardDriver, run_dir: Path) -> None:
        self.cfg = cfg
        self.driver = driver
        self.run_dir = Path(run_dir).resolve()
        self.control_socket = self._select_control_socket()

    def _select_control_socket(self) -> Path:
        candidate = self.run_dir / "sock/ssh.sock"
        if len(str(candidate)) <= _MAX_CONTROL_PATH_LEN:
            return candidate
        digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:8]
        return Path(f"/tmp/owrt-ssh-{digest}.sock")

    def _require_privkey(self) -> Path:
        privkey = self.cfg.overlay.ssh_privkey
        if privkey is None or not privkey.is_file():
            raise FileNotFoundError(f"SSH private key not found: {privkey}")
        return privkey

    @property
    def target_host(self) -> str:
        return f"root@{self.driver.router_mgmt_ip()}"

    def ssh_base_argv(self, *, include_identity: bool = True) -> list[str]:
        argv = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
        ]
        if include_identity:
            privkey = self._require_privkey()
            argv.extend(["-i", str(privkey), "-o", "IdentitiesOnly=yes"])
        proxy = self.driver.ssh_proxy_command()
        if proxy:
            argv.extend(["-o", f"ProxyCommand={shlex.join(proxy)}"])
        return argv

    def wait_ready(self, *, timeout: float = 30.0, interval: float = 1.0) -> None:
        cmd = [
            *self.ssh_base_argv(),
            "-o",
            "BatchMode=yes",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            self.target_host,
            "true",
        ]
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0:
                return
            last_err = (res.stderr or res.stdout).strip()
            time.sleep(interval)
        raise TimeoutError(
            f"SSH on {self.target_host} did not become ready within {timeout}s (last error: {last_err})"
        )

    def start(self) -> None:
        self._require_privkey()
        self.stop()
        self.control_socket.parent.mkdir(parents=True, exist_ok=True)

        cmd = [
            *self.ssh_base_argv(),
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-M",
            "-S",
            str(self.control_socket),
            "-fN",
        ]
        for tun in self.cfg.tunnels:
            if tun.direction == "local":
                cmd.extend(["-L", f"127.0.0.1:{tun.local_port}:127.0.0.1:{tun.remote_port}"])
            elif tun.direction == "remote":
                cmd.extend(["-R", f"{tun.remote_port}:127.0.0.1:{tun.local_port}"])
        cmd.append(self.target_host)

        log_path = self.run_dir / "logs/ssh-tunnel.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as err_file:
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_file,
                check=False,
            )
        if res.returncode != 0:
            self.control_socket.unlink(missing_ok=True)
            err_text = log_path.read_text(encoding="utf-8", errors="replace").strip()
            raise RuntimeError(f"Failed to start SSH ControlMaster: {err_text}")

    def status(self) -> TunnelStatus:
        res = subprocess.run(
            ["ssh", "-S", str(self.control_socket), "-O", "check", self.target_host],
            capture_output=True,
            text=True,
        )
        return TunnelStatus(
            active=(res.returncode == 0),
            control_socket=self.control_socket,
            forwards=self.cfg.tunnels,
        )

    def stop(self) -> None:
        subprocess.run(
            ["ssh", "-S", str(self.control_socket), "-O", "exit", self.target_host],
            capture_output=True,
            text=True,
            check=False,
        )
        self.control_socket.unlink(missing_ok=True)

    def exec_ssh(self, cmd: Sequence[str] | None = None, *, interactive: bool = False) -> int:
        if self.status().active:
            argv = [
                "ssh",
                "-S",
                str(self.control_socket),
                "-o",
                "ControlMaster=no",
            ]
        else:
            argv = [
                *self.ssh_base_argv(),
                "-o",
                "ControlMaster=no",
                "-o",
                "ControlPath=none",
            ]
        if not interactive:
            argv.extend(["-o", "BatchMode=yes"])
        argv.append(self.target_host)
        if cmd:
            argv.extend(cmd)
        res = subprocess.run(argv, check=False)
        return res.returncode
