"""Triad unit tests for bench/bench-ctl CLI."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_CTL_PATH = REPO_ROOT / "bench/bench-ctl"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_bench_ctl():
    loader = importlib.machinery.SourceFileLoader("bench_ctl", str(BENCH_CTL_PATH))
    spec = importlib.util.spec_from_loader("bench_ctl", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestBenchCtl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_fake_driver(self, running: bool = True) -> mock.MagicMock:
        drv = mock.MagicMock()
        drv.is_running.return_value = running
        drv.mux_socket_path.return_value = self.root / "sock/mux.sock"
        drv.uart_log_path.return_value = self.root / "logs/uart.log"
        drv.router_mgmt_ip.return_value = "10.99.0.2"
        drv.tftp_server_ip.return_value = "10.99.0.1"
        drv.ssh_proxy_command.return_value = [
            "docker",
            "exec",
            "-i",
            "openwrt-bench-qemu-x86_64-tftp-ctrl",
            "socat",
            "-",
            "TCP:10.99.0.2:22",
        ]
        return drv

    def test_happy_path_all_subcommands_dispatch(self) -> None:
        """All 9 bench-ctl subcommands dispatch correctly with mocked subsystems."""
        from bench.lib.config import TunnelConfig
        from bench.lib.images import BenchArtifacts
        from bench.lib.tunnel import TunnelStatus
        from bench.lib.uboot import UBootBootResult

        ctl = _load_bench_ctl()
        fake_drv = self._make_fake_driver(running=True)
        fake_artifacts = BenchArtifacts(
            version="24.10.8",
            arch="x86_64",
            disk_fstype="squashfs",
            disk_image=self.root / "disk.img",
            kernel_image=self.root / "kernel.bin",
            base_initramfs=self.root / "base.cpio.gz",
        )
        fake_tun = mock.MagicMock()
        fake_tun.status.return_value = TunnelStatus(
            active=True,
            control_socket=self.root / "sock/ssh.sock",
            forwards=(TunnelConfig("telemetry", "local", 9100, 9100),),
        )
        fake_tun.exec_ssh.return_value = 0

        fake_uboot_inst = mock.MagicMock()
        fake_uboot_inst.boot.return_value = UBootBootResult("tftp", "x86_64", "bench-agent: ready", 4.2)

        fake_mux_cm = mock.MagicMock()
        fake_mux_cm.__enter__.return_value = mock.MagicMock()
        fake_mux_cm.__exit__.return_value = False

        fake_wan = mock.MagicMock()

        with (
            mock.patch.object(ctl, "BENCH_RUN_DIR", self.root / "run"),
            mock.patch.object(ctl, "ensure_bench_artifacts", return_value=fake_artifacts) as mock_art,
            mock.patch.object(ctl, "create_driver", return_value=fake_drv),
            mock.patch.object(ctl, "SshTunnelProvider", return_value=fake_tun),
            mock.patch.object(ctl, "UartMuxClient", return_value=fake_mux_cm),
            mock.patch.object(ctl, "UBootController", return_value=fake_uboot_inst),
            mock.patch.object(ctl, "WanController", return_value=fake_wan),
            mock.patch.object(ctl, "attach_interactive_console") as mock_console,
            mock.patch.object(
                ctl.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["docker"], 0, stdout="openwrt-bench-qemu-x86_64-router\tUp\n"),
            ) as mock_subproc,
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                # 1. up
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "up"]), 0)
                mock_art.assert_called_once()
                fake_drv.prepare.assert_called_with(rebuild_overlay=True)
                fake_drv.start.assert_called_once()
                fake_uboot_inst.boot.assert_called_with(boot_mode="tftp")
                fake_tun.wait_ready.assert_called()
                fake_tun.start.assert_called_once()

                # 2. status
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "status"]), 0)
                self.assertIn("qemu-x86_64", out.getvalue())
                self.assertIn("telemetry", out.getvalue())

                # 3. reboot
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "reboot"]), 0)
                fake_tun.stop.assert_called()
                fake_drv.reset.assert_called_once()

                # 4. console
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "console"]), 0)
                mock_console.assert_called_once_with(fake_drv.mux_socket_path.return_value)

                # 5. ssh (interactive and non-interactive)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "ssh"]), 0)
                fake_tun.exec_ssh.assert_called_with(None, interactive=True)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "ssh", "uname", "-a"]), 0)
                fake_tun.exec_ssh.assert_called_with(["uname", "-a"], interactive=False)

                # 6. exec router + exec lan1
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "exec", "router", "id"]), 0)
                fake_tun.exec_ssh.assert_called_with(["id"], interactive=False)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "exec", "lan1", "ip", "-br", "addr"]), 0)
                docker_exec_cmd = mock_subproc.call_args_list[-1].args[0]
                self.assertEqual(docker_exec_cmd[:2], ["docker", "exec"])
                self.assertIn("openwrt-bench-qemu-x86_64-lan-lan1", docker_exec_cmd)
                self.assertEqual(docker_exec_cmd[-3:], ["ip", "-br", "addr"])

                # 7. tunnels up / status / down
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "tunnels", "up"]), 0)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "tunnels", "status"]), 0)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "tunnels", "down"]), 0)

                # 8. wan internet / link / netem
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "internet", "off"]), 0)
                fake_wan.set_internet.assert_called_with(False)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "internet", "on"]), 0)
                fake_wan.set_internet.assert_called_with(True)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "link", "down"]), 0)
                fake_wan.set_link.assert_called_with(False)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "link", "up"]), 0)
                fake_wan.set_link.assert_called_with(True)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "netem", "delay", "50ms"]), 0)
                fake_wan.set_netem.assert_called_with(["delay", "50ms"])
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "wan", "netem", "clear"]), 0)
                fake_wan.clear_netem.assert_called_once()

                # 9. down (must stop tunnels before driver.stop)
                order: list[str] = []
                fake_tun.stop.side_effect = lambda: order.append("tunnels.stop")
                fake_drv.stop.side_effect = lambda: order.append("driver.stop")
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "down"]), 0)
                self.assertEqual(order, ["tunnels.stop", "driver.stop"])

                # 10. kernel info & kernel build
                self.assertEqual(ctl.main(["-c", "qemu-x86_64-custom-kernel", "kernel", "info"]), 0)
                self.assertIn("Source       : build", out.getvalue())
                from bench.lib.kernel import ResolvedKernel

                fake_rk = ResolvedKernel(
                    kernel_image=self.root / "k.bin",
                    kernel_release="6.6.144",
                    modules_dir=self.root / "mods",
                    config_path=None,
                    source="build",
                )
                with (
                    mock.patch.object(ctl, "_find_cached_base_initramfs", return_value=self.root / "base.cpio.gz"),
                    mock.patch.object(ctl, "resolve_bench_kernel", return_value=fake_rk) as mock_rk,
                ):
                    self.assertEqual(ctl.main(["-c", "qemu-x86_64-custom-kernel", "kernel", "build", "--force"]), 0)
                    mock_rk.assert_called_once()
                    self.assertTrue(mock_rk.call_args.kwargs["force"])

    def test_edge_cases_disk_boot_skips_tunnels_and_exit_code_propagation(self) -> None:
        """up --boot disk or ssh_pubkey=None skips tunnels; ssh/exec propagate remote exit code."""
        from bench.lib.images import BenchArtifacts
        from bench.lib.uboot import UBootBootResult

        ctl = _load_bench_ctl()
        fake_drv = self._make_fake_driver(running=True)
        fake_artifacts = BenchArtifacts(
            version="24.10.8",
            arch="x86_64",
            disk_fstype="squashfs",
            disk_image=self.root / "disk.img",
            kernel_image=self.root / "kernel.bin",
            base_initramfs=self.root / "base.cpio.gz",
        )
        fake_tun = mock.MagicMock()
        fake_tun.exec_ssh.return_value = 42
        fake_uboot_inst = mock.MagicMock()
        fake_uboot_inst.boot.return_value = UBootBootResult("disk", "x86_64", "procd", 3.1)
        fake_mux_cm = mock.MagicMock()
        fake_mux_cm.__enter__.return_value = mock.MagicMock()
        fake_mux_cm.__exit__.return_value = False

        # Profile with ssh_pubkey disabled
        no_ssh_cfg = self.root / "no-ssh.toml"
        base_toml = (REPO_ROOT / "bench/config/qemu-x86_64.toml").read_text(encoding="utf-8")
        no_ssh_toml = (
            base_toml.replace('name = "qemu-x86_64"', 'name = "no-ssh"')
            .replace('ssh_pubkey = ".secure_env/ssh/id_ed25519.pub"', 'ssh_pubkey = ""')
            .replace('ssh_privkey = ".secure_env/ssh/id_ed25519"', 'ssh_privkey = ""')
        )
        no_ssh_cfg.write_text(no_ssh_toml, encoding="utf-8")

        with (
            mock.patch.object(ctl, "BENCH_RUN_DIR", self.root / "run"),
            mock.patch.object(ctl, "ensure_bench_artifacts", return_value=fake_artifacts),
            mock.patch.object(ctl, "create_driver", return_value=fake_drv),
            mock.patch.object(ctl, "SshTunnelProvider", return_value=fake_tun),
            mock.patch.object(ctl, "UartMuxClient", return_value=fake_mux_cm),
            mock.patch.object(ctl, "UBootController", return_value=fake_uboot_inst),
            mock.patch.object(
                ctl.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["docker"], 7),
            ),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                # --boot disk skips tunnels
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "up", "--boot", "disk"]), 0)
                fake_tun.start.assert_not_called()
                fake_tun.wait_ready.assert_not_called()

                # ssh_pubkey = "" skips tunnels even in tftp mode
                self.assertEqual(ctl.main(["-c", str(no_ssh_cfg), "up", "--boot", "tftp"]), 0)
                fake_tun.start.assert_not_called()

                # Remote exit codes propagate verbatim
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "ssh", "exit 42"]), 42)
                self.assertEqual(ctl.main(["-c", "qemu-x86_64", "exec", "wan1", "false"]), 7)

    def test_negative_cases_unknown_node_and_missing_config(self) -> None:
        """Unknown exec node or missing config profile exits non-zero cleanly."""
        ctl = _load_bench_ctl()
        err = io.StringIO()
        with redirect_stderr(err):
            rc_missing = ctl.main(["-c", "nonexistent-profile-xyz", "status"])
        self.assertNotEqual(rc_missing, 0)
        self.assertIn("Error:", err.getvalue())

        err2 = io.StringIO()
        with redirect_stderr(err2):
            rc_node = ctl.main(["-c", "qemu-x86_64", "exec", "bogus-node", "true"])
        self.assertNotEqual(rc_node, 0)
        self.assertIn("bogus-node", err2.getvalue())
        self.assertIn("lan1", err2.getvalue())

        # Works from an arbitrary CWD under python3 -I
        proc = subprocess.run(
            [sys.executable, "-I", str(BENCH_CTL_PATH), "--help"],
            cwd="/tmp",
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bench-ctl", proc.stdout)


if __name__ == "__main__":
    unittest.main()
