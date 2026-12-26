"""Triad unit tests for bench/lib/tunnel.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeDriver:
    def __init__(self, *, mgmt_ip: str = "10.99.0.2", proxy: list[str] | None = None) -> None:
        self._mgmt_ip = mgmt_ip
        self._proxy = proxy

    def router_mgmt_ip(self) -> str:
        return self._mgmt_ip

    def ssh_proxy_command(self) -> list[str] | None:
        return self._proxy


class TestBenchTunnel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.privkey = self.root / "id_ed25519"
        self.privkey.write_text("PRIVATE KEY STUB\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(self, *, privkey: Path | None, tunnels=()):
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig

        return BenchConfig(
            name="test-tun",
            source_path=self.root / "test.toml",
            router=RouterConfig("qemu-docker", "x86_64", "24.10.8", "tftp", "squashfs", 512, 2, "auto", True),
            overlay=OverlayConfig(
                ssh_pubkey=privkey.with_suffix(".pub") if privkey else None,
                ssh_privkey=privkey,
                extra_dirs=(),
                extra_kmods=(),
            ),
            topology=TopologyConfig(True, "", ("lan1",), ("wan1",), subnet_index=0),
            tunnels=tunnels,
        )

    def test_happy_path_start_status_exec_stop_with_proxy_and_forwards(self) -> None:
        """Builds ControlMaster + ProxyCommand + loopback-only -L and -R forwards."""
        from bench.lib.config import TunnelConfig
        from bench.lib.tunnel import SshTunnelProvider

        cfg = self._make_cfg(
            privkey=self.privkey,
            tunnels=(
                TunnelConfig("telemetry", "local", 9100, 9100),
                TunnelConfig("collector", "remote", 9200, 9201),
            ),
        )
        driver = _FakeDriver(
            mgmt_ip="10.99.0.2",
            proxy=["docker", "exec", "-i", "openwrt-bench-test-tftp-ctrl", "socat", "-", "TCP:10.99.0.2:22"],
        )
        run_dir = self.root / "r"
        prov = SshTunnelProvider(cfg, driver, run_dir)  # type: ignore[arg-type]

        calls: list[tuple[list[str], dict]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("bench.lib.tunnel.subprocess.run", side_effect=fake_run):
            prov.start()
            st = prov.status()
            self.assertTrue(st.active)
            self.assertEqual(len(st.forwards), 2)
            rc = prov.exec_ssh(["uname", "-a"])
            self.assertEqual(rc, 0)
            prov.stop()

        start_cmd, start_kwargs = next((c, kw) for c, kw in calls if "-M" in c and "-fN" in c)
        self.assertFalse(start_kwargs.get("capture_output", False))
        self.assertEqual(start_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(start_kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertIn("-L", start_cmd)
        self.assertIn("127.0.0.1:9100:127.0.0.1:9100", start_cmd)
        self.assertIn("-R", start_cmd)
        self.assertIn("9201:127.0.0.1:9200", start_cmd)
        self.assertTrue(any(arg.startswith("ProxyCommand=docker exec -i ") for arg in start_cmd))
        self.assertTrue(any("-O" in c and "check" in c for c, _ in calls))
        self.assertTrue(any("-O" in c and "exit" in c for c, _ in calls))

    def test_edge_cases_long_socket_path_fallback_and_direct_physical_ssh(self) -> None:
        """Long run_dir falls back to /tmp/owrt-ssh-<sha8>.sock; physical driver omits ProxyCommand."""
        from bench.lib.tunnel import SshTunnelProvider

        cfg = self._make_cfg(privkey=self.privkey, tunnels=())
        driver = _FakeDriver(mgmt_ip="192.168.1.1", proxy=None)
        long_dir = self.root / ("a" * 90) / "run"
        prov = SshTunnelProvider(cfg, driver, long_dir)  # type: ignore[arg-type]

        self.assertLessEqual(len(str(prov.control_socket)), 95)
        self.assertTrue(str(prov.control_socket).startswith("/tmp/owrt-ssh-"))

        base = prov.ssh_base_argv()
        self.assertFalse(any("ProxyCommand=" in arg for arg in base))

    def test_negative_cases_missing_privkey_and_wait_ready_timeout(self) -> None:
        """Missing privkey raises FileNotFoundError; failed probes raise TimeoutError."""
        from bench.lib.tunnel import SshTunnelProvider

        cfg_missing = self._make_cfg(privkey=self.root / "missing_key", tunnels=())
        prov_missing = SshTunnelProvider(cfg_missing, _FakeDriver(), self.root / "run")  # type: ignore[arg-type]
        with self.assertRaises(FileNotFoundError):
            prov_missing.start()

        cfg_ok = self._make_cfg(privkey=self.privkey, tunnels=())
        prov_ok = SshTunnelProvider(cfg_ok, _FakeDriver(), self.root / "run2")  # type: ignore[arg-type]
        with mock.patch(
            "bench.lib.tunnel.subprocess.run",
            return_value=subprocess.CompletedProcess(["ssh"], 255, "", "Connection refused"),
        ):
            with self.assertRaises(TimeoutError):
                prov_ok.wait_ready(timeout=0.2, interval=0.05)


if __name__ == "__main__":
    unittest.main()
