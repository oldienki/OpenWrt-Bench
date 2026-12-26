"""Triad unit tests for bench/lib/compose.py (readable YAML compose generator)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestBenchCompose(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_artifacts(self, arch: str = "x86_64"):
        from bench.lib.images import BenchArtifacts

        img_dir = self.root / f"images/{arch}"
        img_dir.mkdir(parents=True, exist_ok=True)
        disk = img_dir / "disk-squashfs.img"
        kernel = img_dir / "kernel.bin"
        initramfs = img_dir / "base-rootfs.cpio.gz"
        for p in (disk, kernel, initramfs):
            p.write_bytes(b"stub")
        return BenchArtifacts(
            version="24.10.8",
            arch=arch,
            disk_fstype="squashfs",
            disk_image=disk,
            kernel_image=kernel,
            base_initramfs=initramfs,
        )

    def test_happy_path_readable_yaml_both_arches_and_docker_compose_validation(self) -> None:
        """Generates readable YAML for qemu-x86_64 and qemu-aarch64 with distinct subnet_index and disjoint mounts."""
        from bench.lib.compose import build_compose_spec, compute_layout, write_compose_file
        from bench.lib.config import load_bench_config

        cfg_x86 = load_bench_config("qemu-x86_64")
        cfg_arm = load_bench_config("qemu-aarch64")

        lay_x86 = compute_layout(cfg_x86)
        lay_arm = compute_layout(cfg_arm)

        self.assertEqual(lay_x86.wan_subnet, "172.30.10.0/24")
        self.assertEqual(lay_x86.lan_subnet, "172.30.20.0/24")
        self.assertEqual(lay_x86.ctrl_subnet, "172.30.99.0/24")
        self.assertEqual(lay_x86.tftp_server_ip, "10.99.0.1")
        self.assertEqual(lay_x86.router_mgmt_ip, "10.99.0.2")

        self.assertEqual(lay_arm.wan_subnet, "172.31.10.0/24")
        self.assertEqual(lay_arm.lan_subnet, "172.31.20.0/24")
        self.assertEqual(lay_arm.ctrl_subnet, "172.31.99.0/24")

        run_dir = self.root / "run/qemu-x86_64"
        artifacts = self._make_artifacts("x86_64")
        spec = build_compose_spec(cfg_x86, run_dir, artifacts)

        self.assertIn("net-ctrl", spec["networks"])
        self.assertTrue(spec["networks"]["net-lan"]["internal"])
        self.assertTrue(spec["networks"]["net-wan"]["internal"])
        self.assertTrue(spec["networks"]["net-ctrl"]["internal"])
        self.assertIn("lan-lan1", spec["services"])
        self.assertIn("lan-lan2", spec["services"])
        self.assertIn("wan-wan1", spec["services"])

        # Disjoint mounts inside router-qemu
        router_vols = spec["services"]["router"]["volumes"]
        self.assertTrue(any(v.endswith(":/run/bench/sock") for v in router_vols))
        self.assertTrue(any(v.endswith(":/images/base.img:ro") for v in router_vols))
        self.assertTrue(any(v.endswith(":/images/disk.qcow2") for v in router_vols))

        compose_file = write_compose_file(cfg_x86, run_dir, artifacts)
        yaml_text = compose_file.read_text(encoding="utf-8")
        # Readable YAML (not JSON)
        self.assertFalse(yaml_text.lstrip().startswith("{"))
        self.assertIn("services:\n", yaml_text)
        self.assertIn("networks:\n", yaml_text)
        self.assertFalse((run_dir / ".docker-compose.yml.tmp").exists())

        if shutil.which("docker"):
            res = subprocess.run(
                ["docker", "compose", "-f", str(compose_file), "config", "--quiet"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"docker compose config failed:\n{res.stderr}\n{yaml_text}")

    def test_edge_cases_no_control_lan_custom_ctrl_subnet_and_special_yaml_chars(self) -> None:
        """Handles control_lan=false, custom ctrl_ip subnet derivation, empty hosts, and special netem strings."""
        from bench.lib.compose import build_compose_spec, compute_layout, dump_yaml
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig

        cfg_no_ctrl = BenchConfig(
            name="no-ctrl",
            source_path=self.root / "no-ctrl.toml",
            router=RouterConfig(
                driver="qemu-docker",
                arch="aarch64",
                openwrt_version="24.10.8",
                boot_mode="tftp",
                disk_fstype="squashfs",
                ram_mb=512,
                cpus=2,
                kvm="off",
                control_lan=False,
            ),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(
                wan_internet=False,
                wan_netem="delay 25ms 5ms loss 0.5% # comment-like",
                lan_hosts=(),
                wan_hosts=(),
                subnet_index=2,
            ),
            tunnels=(),
        )
        lay = compute_layout(cfg_no_ctrl)
        self.assertEqual(lay.router_mgmt_ip, "192.168.1.1")
        self.assertEqual(lay.tftp_server_ip, "192.168.1.2")

        spec = build_compose_spec(cfg_no_ctrl, self.root / "run/no-ctrl", self._make_artifacts("aarch64"))
        self.assertNotIn("net-ctrl", spec["networks"])
        self.assertIn("net-lan", spec["services"]["tftp-ctrl"]["networks"])
        self.assertEqual(spec["services"]["wan-gw"]["environment"]["WAN_INTERNET"], "0")
        rendered = dump_yaml(spec)
        self.assertIn('"delay 25ms 5ms loss 0.5% # comment-like"', rendered)

        # Custom ctrl_ip subnet (10.88.0.1 -> serverip must become 10.88.0.2, not collide with .1)
        cfg_custom_ctrl = BenchConfig(
            name="custom-ctrl",
            source_path=self.root / "custom.toml",
            router=RouterConfig(
                driver="qemu-docker",
                arch="x86_64",
                openwrt_version="24.10.8",
                boot_mode="tftp",
                disk_fstype="squashfs",
                ram_mb=512,
                cpus=2,
                kvm="auto",
                control_lan=True,
                ctrl_ip="10.88.0.1",
                ctrl_netmask="255.255.255.0",
            ),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", (), (), subnet_index=3),
            tunnels=(),
        )
        lay_custom = compute_layout(cfg_custom_ctrl)
        self.assertEqual(lay_custom.tftp_server_ip, "10.88.0.2")

    def test_negative_cases_unwritable_target_leaves_no_tmp(self) -> None:
        """Non-writable or invalid destination fails cleanly without leaving .tmp files."""
        from bench.lib.compose import write_compose_file
        from bench.lib.config import load_bench_config

        cfg = load_bench_config("qemu-x86_64")
        bad_run_dir = self.root / "file_not_dir"
        bad_run_dir.write_text("blocker", encoding="utf-8")
        with self.assertRaises(OSError):
            write_compose_file(cfg, bad_run_dir, self._make_artifacts("x86_64"))
        self.assertFalse((self.root / ".docker-compose.yml.tmp").exists())


if __name__ == "__main__":
    unittest.main()
