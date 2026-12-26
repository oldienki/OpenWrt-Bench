"""QEMU-in-Docker BoardDriver implementation with CoW qcow2 snapshots and QMP reset."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from bench.lib import BENCH_DIR, REPO_ROOT
from bench.lib.compose import (
    ROUTER_QEMU_IMAGE,
    TEST_HOST_IMAGE,
    WAN_GW_IMAGE,
    ComposeLayout,
    compute_layout,
    write_compose_file,
)
from bench.lib.config import BenchConfig
from bench.lib.drivers.base import BoardDriver
from bench.lib.images import BenchArtifacts
from bench.lib.overlay import assemble_initramfs, build_overlay_cpio_gz

_DOCKER_IMAGES: tuple[tuple[str, str], ...] = (
    (ROUTER_QEMU_IMAGE, "router-qemu"),
    (WAN_GW_IMAGE, "wan-gw"),
    (TEST_HOST_IMAGE, "test-host"),
)


def send_qmp_command(qmp_sock_path: Path, command: str, *, timeout: float = 10.0) -> dict:
    """Execute a single QMP command over a QEMU QMP Unix socket."""
    if not qmp_sock_path.exists():
        raise RuntimeError(f"QMP socket not found: {qmp_sock_path}")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(qmp_sock_path))
        reader = sock.makefile("rb")

        def read_json() -> dict:
            line = reader.readline()
            if not line:
                raise RuntimeError("QMP socket closed unexpectedly.")
            return json.loads(line.decode("utf-8"))

        greeting = read_json()
        if "QMP" not in greeting:
            raise RuntimeError(f"Unexpected QMP greeting: {greeting!r}")

        sock.sendall(b'{"execute": "qmp_capabilities"}\n')
        cap_resp = read_json()
        while "event" in cap_resp:
            cap_resp = read_json()
        if "error" in cap_resp:
            raise RuntimeError(f"QMP qmp_capabilities failed: {cap_resp!r}")

        payload = json.dumps({"execute": command}).encode("utf-8") + b"\n"
        sock.sendall(payload)
        resp = read_json()
        while "event" in resp:
            resp = read_json()
        if "error" in resp:
            raise RuntimeError(f"QMP command '{command}' failed: {resp!r}")
        return resp
    except OSError as exc:
        raise RuntimeError(f"QMP communication error on {qmp_sock_path}: {exc}") from exc
    finally:
        sock.close()


class QemuDockerDriver(BoardDriver):
    """Manage a virtual OpenWrt router running QEMU + U-Boot inside Docker Compose."""

    def __init__(
        self,
        cfg: BenchConfig,
        run_dir: Path,
        artifacts: BenchArtifacts,
        *,
        docker_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.run_dir = Path(run_dir).resolve()
        self.artifacts = artifacts
        self.layout: ComposeLayout = compute_layout(cfg)
        self.docker_dir = docker_dir or (BENCH_DIR / "docker")

    @property
    def compose_file(self) -> Path:
        return self.run_dir / "docker-compose.yml"

    @property
    def sock_dir(self) -> Path:
        return self.run_dir / "sock"

    @property
    def tftp_dir(self) -> Path:
        return self.run_dir / "tftp"

    @property
    def logs_dir(self) -> Path:
        return self.run_dir / "logs"

    @property
    def qcow2_path(self) -> Path:
        return self.run_dir / "disk.qcow2"

    @property
    def qmp_socket_path(self) -> Path:
        return self.sock_dir / "qmp.sock"

    @property
    def uart_mux_pid_path(self) -> Path:
        return self.run_dir / "uart_mux.pid"

    def uart_backend_path(self) -> Path:
        return self.sock_dir / "uart.sock"

    def mux_socket_path(self) -> Path:
        return self.sock_dir / "mux.sock"

    def uart_log_path(self) -> Path:
        return self.logs_dir / "uart.log"

    def ssh_proxy_command(self) -> list[str] | None:
        return [
            "docker",
            "exec",
            "-i",
            self.layout.tftp_container_name,
            "socat",
            "-",
            f"TCP:{self.layout.router_mgmt_ip}:22",
        ]

    def router_mgmt_ip(self) -> str:
        return self.layout.router_mgmt_ip

    def tftp_server_ip(self) -> str:
        return self.layout.tftp_server_ip

    def ensure_images(self) -> None:
        for image_tag, subdir in _DOCKER_IMAGES:
            res = subprocess.run(
                ["docker", "image", "inspect", image_tag],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                subprocess.run(
                    ["docker", "build", "-t", image_tag, str(self.docker_dir / subdir)],
                    check=True,
                )

    def _create_qcow2_snapshot(self) -> None:
        """Create a host-user-owned CoW qcow2 snapshot backed by /images/base.img."""
        self.qcow2_path.unlink(missing_ok=True)
        uid_gid = f"{os.getuid()}:{os.getgid()}"
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                uid_gid,
                "-v",
                f"{self.artifacts.disk_image.resolve()}:/images/base.img:ro",
                "-v",
                f"{self.run_dir}:/work",
                "--entrypoint",
                "qemu-img",
                ROUTER_QEMU_IMAGE,
                "create",
                "-f",
                "qcow2",
                "-F",
                "raw",
                "-b",
                "/images/base.img",
                "/work/disk.qcow2",
            ],
            check=True,
        )

    def prepare(self, *, rebuild_overlay: bool = True) -> None:
        self.ensure_images()
        self.sock_dir.mkdir(parents=True, exist_ok=True)
        self.tftp_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        shutil.copy2(self.artifacts.kernel_image, self.tftp_dir / "kernel.bin")
        initramfs_tftp = self.tftp_dir / "initramfs.cpio"
        if rebuild_overlay or not initramfs_tftp.is_file():
            overlay_gz = self.run_dir / "overlay.cpio.gz"
            build_overlay_cpio_gz(
                self.cfg,
                overlay_gz,
                modules_dir=self.artifacts.modules_dir,
                kernel_release=self.artifacts.kernel_release,
            )
            assemble_initramfs(
                self.artifacts.base_initramfs,
                overlay_gz,
                initramfs_tftp,
                compress=False,
            )

        if not self.qcow2_path.is_file():
            self._create_qcow2_snapshot()

        write_compose_file(self.cfg, self.run_dir, self.artifacts)

    def _stop_uart_mux(self) -> None:
        if not self.uart_mux_pid_path.is_file():
            return
        try:
            pid = int(self.uart_mux_pid_path.read_text(encoding="utf-8").strip())
        except ValueError:
            self.uart_mux_pid_path.unlink(missing_ok=True)
            return

        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            self.uart_mux_pid_path.unlink(missing_ok=True)
            self.mux_socket_path().unlink(missing_ok=True)

    def _start_uart_mux(self, *, timeout: float = 30.0) -> None:
        self._stop_uart_mux()
        self.mux_socket_path().unlink(missing_ok=True)

        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{REPO_ROOT}:{existing_pp}" if existing_pp else str(REPO_ROOT)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "bench.lib.uart_mux",
                "--backend",
                str(self.uart_backend_path()),
                "--socket",
                str(self.mux_socket_path()),
                "--log",
                str(self.uart_log_path()),
                "--timeout",
                str(timeout),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.uart_mux_pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"uart_mux exited prematurely with code {proc.returncode}.")
            if self.mux_socket_path().exists():
                return
            time.sleep(0.05)
        raise TimeoutError(f"Timed out waiting for UART mux socket {self.mux_socket_path()}.")

    def start(self) -> None:
        if not self.compose_file.is_file():
            raise RuntimeError(f"Compose file missing; call prepare() before start(): {self.compose_file}")

        self.uart_backend_path().unlink(missing_ok=True)
        self.qmp_socket_path.unlink(missing_ok=True)

        subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.layout.project_name,
                "-f",
                str(self.compose_file),
                "up",
                "-d",
            ],
            check=True,
        )

        # Wait for QEMU to create uart.sock (QEMU pauses on wait=on until uart_mux connects)
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if self.uart_backend_path().exists():
                break
            time.sleep(0.05)
        else:
            raise TimeoutError(f"Timed out waiting for QEMU UART socket {self.uart_backend_path()}.")

        self._start_uart_mux(timeout=30.0)

    def stop(self) -> None:
        self._stop_uart_mux()
        if self.compose_file.is_file():
            subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    self.layout.project_name,
                    "-f",
                    str(self.compose_file),
                    "down",
                    "-v",
                    "--remove-orphans",
                ],
                check=False,
            )

    def reset(self) -> None:
        send_qmp_command(self.qmp_socket_path, "system_reset")

    def is_running(self) -> bool:
        res = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.layout.router_container_name],
            capture_output=True,
            text=True,
        )
        return res.returncode == 0 and res.stdout.strip() == "true"
