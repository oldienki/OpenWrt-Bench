"""Triad unit tests for bench/lib/drivers/ (QemuDockerDriver, PhysicalBoardDriver, QMP)."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeQmpServer:
    def __init__(self, sock_path: Path, *, fail_command: bool = False) -> None:
        self.commands: list[str] = []
        self._fail = fail_command
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(2)
        self._srv.settimeout(0.5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b'{"QMP": {"version": {"qemu": {"major": 8}}, "capabilities": []}}\n')
                reader = conn.makefile("rb")
                for line in reader:
                    req = json.loads(line.decode("utf-8"))
                    cmd = req.get("execute", "")
                    self.commands.append(cmd)
                    if cmd == "qmp_capabilities":
                        conn.sendall(b'{"return": {}}\n')
                    elif self._fail:
                        conn.sendall(b'{"error": {"class": "GenericError", "desc": "reset failed"}}\n')
                    else:
                        conn.sendall(b'{"event": "RESET"}\n{"return": {}}\n')

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class TestBenchDrivers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_artifacts(self):
        from bench.lib.images import BenchArtifacts

        d = self.root / "images"
        d.mkdir(parents=True, exist_ok=True)
        for name in ("disk.img", "kernel.bin", "base.cpio.gz"):
            (d / name).write_bytes(b"stub")
        return BenchArtifacts(
            version="24.10.8",
            arch="x86_64",
            disk_fstype="squashfs",
            disk_image=d / "disk.img",
            kernel_image=d / "kernel.bin",
            base_initramfs=d / "base.cpio.gz",
        )

    def test_happy_path_factory_qmp_reset_and_ssh_proxy(self) -> None:
        """create_driver builds QemuDockerDriver, QMP reset completes handshake, and proxy command targets tftp-ctrl."""
        from bench.lib.config import load_bench_config
        from bench.lib.drivers import create_driver
        from bench.lib.drivers.qemu_docker import QemuDockerDriver

        cfg = load_bench_config("qemu-x86_64")
        run_dir = self.root / "run/x86"
        (run_dir / "sock").mkdir(parents=True)
        drv = create_driver(cfg, run_dir, self._make_artifacts())
        self.assertIsInstance(drv, QemuDockerDriver)

        self.assertEqual(drv.router_mgmt_ip(), "10.99.0.2")
        self.assertEqual(drv.tftp_server_ip(), "10.99.0.1")
        proxy = drv.ssh_proxy_command()
        self.assertIsNotNone(proxy)
        assert proxy is not None
        self.assertIn("openwrt-bench-qemu-x86_64-tftp-ctrl", proxy)
        self.assertIn("TCP:10.99.0.2:22", proxy)

        qmp_srv = _FakeQmpServer(run_dir / "sock/qmp.sock")
        try:
            drv.reset()
            self.assertEqual(qmp_srv.commands, ["qmp_capabilities", "system_reset"])
        finally:
            qmp_srv.close()

    def test_edge_case_no_control_lan_management_and_tftp_ips(self) -> None:
        """control_lan=false routes management to 192.168.1.1 and TFTP to 192.168.1.2."""
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig
        from bench.lib.drivers import create_driver

        cfg = BenchConfig(
            name="no-ctrl",
            source_path=self.root / "no-ctrl.toml",
            router=RouterConfig("qemu-docker", "aarch64", "24.10.8", "tftp", "squashfs", 512, 2, "off", False),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", (), (), subnet_index=4),
            tunnels=(),
        )
        drv = create_driver(cfg, self.root / "run/no-ctrl", self._make_artifacts())
        self.assertEqual(drv.router_mgmt_ip(), "192.168.1.1")
        self.assertEqual(drv.tftp_server_ip(), "192.168.1.2")

    def test_negative_cases_physical_skeleton_and_broken_qmp(self) -> None:
        """PhysicalBoardDriver raises NotImplementedError and QMP errors/missing sockets raise RuntimeError."""
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig
        from bench.lib.drivers import create_driver
        from bench.lib.drivers.physical import PhysicalBoardDriver
        from bench.lib.drivers.qemu_docker import send_qmp_command

        cfg_phys = BenchConfig(
            name="flint2-hw",
            source_path=self.root / "flint2.toml",
            router=RouterConfig("physical", "aarch64", "24.10.8", "tftp", "squashfs", 512, 2, "off", True),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", (), (), subnet_index=5),
            tunnels=(),
        )
        phys = create_driver(cfg_phys, self.root / "run/flint2")
        self.assertIsInstance(phys, PhysicalBoardDriver)
        self.assertIsNone(phys.ssh_proxy_command())
        with self.assertRaises(NotImplementedError):
            phys.start()
        with self.assertRaises(NotImplementedError):
            phys.reset()

        with self.assertRaises(RuntimeError):
            send_qmp_command(self.root / "missing.sock", "system_reset")

        bad_sock = self.root / "bad_qmp.sock"
        qmp_err = _FakeQmpServer(bad_sock, fail_command=True)
        try:
            with self.assertRaises(RuntimeError):
                send_qmp_command(bad_sock, "system_reset")
        finally:
            qmp_err.close()


if __name__ == "__main__":
    unittest.main()
