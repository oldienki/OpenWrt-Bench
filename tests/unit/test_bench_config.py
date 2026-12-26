"""Triad unit tests for bench/lib/config.py and bench/config/*.toml profiles."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestBenchConfig(unittest.TestCase):
    def test_happy_path_default_and_named_profiles(self) -> None:
        """default.toml symlink, named profiles, and explicit paths load with typed defaults."""
        from bench.lib import BENCH_CONFIG_DIR, SECURE_SSH_DIR
        from bench.lib.config import load_bench_config, resolve_config_path

        default_path = BENCH_CONFIG_DIR / "default.toml"
        self.assertTrue(default_path.is_symlink())
        self.assertEqual(os.readlink(default_path), "qemu-x86_64.toml")
        self.assertEqual(resolve_config_path(None), default_path)

        cfg_default = load_bench_config()
        self.assertEqual(cfg_default.name, "qemu-x86_64")
        self.assertEqual(cfg_default.router.arch, "x86_64")
        self.assertEqual(cfg_default.router.target, "x86_64")
        self.assertEqual(cfg_default.router.disk_fstype, "squashfs")
        self.assertTrue(cfg_default.router.control_lan)
        self.assertEqual(cfg_default.router.ctrl_ip, "10.99.0.2")
        self.assertEqual(cfg_default.router.ctrl_netmask, "255.255.255.0")
        self.assertEqual(cfg_default.overlay.ssh_privkey, SECURE_SSH_DIR / "id_ed25519")
        self.assertEqual(cfg_default.overlay.ssh_pubkey, SECURE_SSH_DIR / "id_ed25519.pub")
        self.assertEqual(cfg_default.topology.subnet_index, 0)
        self.assertEqual(cfg_default.kernel.source, "release")

        cfg_arm = load_bench_config("qemu-aarch64")
        self.assertEqual(cfg_arm.name, "qemu-aarch64")
        self.assertEqual(cfg_arm.router.arch, "aarch64")
        self.assertEqual(cfg_arm.router.target, "armsr_armv8")
        self.assertEqual(cfg_arm.router.disk_fstype, "squashfs")
        self.assertEqual(cfg_arm.topology.subnet_index, 1)
        self.assertEqual(cfg_arm.kernel.source, "release")

        cfg_custom = load_bench_config("qemu-x86_64-custom-kernel")
        self.assertEqual(cfg_custom.router.target, "x86_64")
        self.assertEqual(cfg_custom.kernel.source, "build")
        self.assertEqual(cfg_custom.kernel.version, "auto")
        self.assertEqual(cfg_custom.kernel.localversion, "")
        self.assertIn("CONFIG_DUMMY=m", cfg_custom.kernel.kconfig_options)
        self.assertEqual(cfg_custom.overlay.autoload_kmods, ("dummy",))
        self.assertEqual(cfg_custom.topology.subnet_index, 2)

        explicit_path = str(BENCH_CONFIG_DIR / "qemu-aarch64.toml")
        cfg_explicit = load_bench_config(explicit_path)
        self.assertEqual(cfg_explicit.router.arch, "aarch64")

    def test_edge_cases_minimal_config_ext4_and_disabled_ssh(self) -> None:
        """Supports ext4, control_lan=false, empty host/tunnel lists, and disabled ssh_pubkey."""
        from bench.lib.config import load_bench_config

        raw = """
[bench]
name = "minimal"

[router]
driver = "qemu-docker"
arch = "aarch64"
openwrt_version = "24.10.8"
boot_mode = "disk"
disk_fstype = "ext4"
ram_mb = 256
cpus = 1
kvm = "off"
control_lan = false

[overlay]
ssh_pubkey = ""
ssh_privkey = ""
extra_dirs = []
extra_kmods = []

[topology]
wan_internet = false
wan_netem = ""
lan_hosts = []
wan_hosts = []
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "minimal.toml"
            p.write_text(raw, encoding="utf-8")
            cfg = load_bench_config(str(p))

        self.assertEqual(cfg.router.disk_fstype, "ext4")
        self.assertFalse(cfg.router.control_lan)
        self.assertIsNone(cfg.overlay.ssh_pubkey)
        self.assertIsNone(cfg.overlay.ssh_privkey)
        self.assertEqual(cfg.topology.lan_hosts, ())
        self.assertEqual(cfg.topology.wan_hosts, ())
        self.assertEqual(cfg.tunnels, ())

    def test_negative_cases_invalid_configs_raise_config_error(self) -> None:
        """Missing files, invalid enums, invalid IPs, bad ports, and duplicate tunnels fail."""
        from bench.lib.config import ConfigError, load_bench_config, resolve_config_path

        with self.assertRaises(ConfigError):
            resolve_config_path("does-not-exist")

        base = """
[bench]
name = "bad"

[router]
driver = "qemu-docker"
arch = "{arch}"
openwrt_version = "24.10"
boot_mode = "{boot_mode}"
disk_fstype = "{disk_fstype}"
ram_mb = 512
cpus = 2
kvm = "auto"
control_lan = true
ctrl_ip = "{ctrl_ip}"
ctrl_netmask = "255.255.255.0"

[overlay]
ssh_pubkey = ""
ssh_privkey = ""
extra_dirs = []
extra_kmods = []

[topology]
wan_internet = true
wan_netem = ""
lan_hosts = ["lan1"]
wan_hosts = ["wan1"]

{tunnels}
"""
        invalid_cases = [
            {"arch": "mips", "boot_mode": "tftp", "disk_fstype": "squashfs", "ctrl_ip": "10.99.0.2", "tunnels": ""},
            {"arch": "x86_64", "boot_mode": "pxe", "disk_fstype": "squashfs", "ctrl_ip": "10.99.0.2", "tunnels": ""},
            {"arch": "x86_64", "boot_mode": "tftp", "disk_fstype": "btrfs", "ctrl_ip": "10.99.0.2", "tunnels": ""},
            {"arch": "x86_64", "boot_mode": "tftp", "disk_fstype": "squashfs", "ctrl_ip": "999.1.1.1", "tunnels": ""},
            {
                "arch": "x86_64",
                "boot_mode": "tftp",
                "disk_fstype": "squashfs",
                "ctrl_ip": "10.99.0.2",
                "tunnels": '[[tunnels]]\nname="t1"\ndirection="local"\nlocal_port=0\nremote_port=9100\n',
            },
            {
                "arch": "x86_64",
                "boot_mode": "tftp",
                "disk_fstype": "squashfs",
                "ctrl_ip": "10.99.0.2",
                "tunnels": (
                    '[[tunnels]]\nname="dup"\ndirection="local"\nlocal_port=9100\nremote_port=9100\n'
                    '[[tunnels]]\nname="dup"\ndirection="remote"\nlocal_port=9101\nremote_port=9101\n'
                ),
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, params in enumerate(invalid_cases):
                p = Path(tmp) / f"bad_{idx}.toml"
                p.write_text(base.format(**params), encoding="utf-8")
                with self.subTest(case=idx, params=params):
                    with self.assertRaises(ConfigError):
                        load_bench_config(str(p))

            bad_subnet = Path(tmp) / "bad_subnet.toml"
            bad_subnet.write_text(
                base.format(
                    arch="x86_64",
                    boot_mode="tftp",
                    disk_fstype="squashfs",
                    ctrl_ip="10.99.0.2",
                    tunnels="",
                ).replace('wan_netem = ""', 'wan_netem = ""\nsubnet_index = 25'),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_bench_config(str(bad_subnet))

    def test_kernel_config_edge_and_negative_cases(self) -> None:
        """Validates [kernel] path/build options, '# CONFIG_... is not set', and rejects invalid entries."""
        from bench.lib.config import ConfigError, load_bench_config

        base = """
[bench]
name = "ktest"

[router]
driver = "qemu-docker"
arch = "x86_64"
openwrt_version = "24.10"
boot_mode = "tftp"
disk_fstype = "squashfs"
ram_mb = 512
cpus = 2
kvm = "auto"
control_lan = true

[overlay]
ssh_pubkey = ""
ssh_privkey = ""
extra_dirs = []
extra_kmods = []
{overlay_extra}

[topology]
wan_internet = true
wan_netem = ""
lan_hosts = []
wan_hosts = []

{kernel_block}
"""
        with tempfile.TemporaryDirectory() as tmp:
            # Valid path + inline '# CONFIG_... is not set'
            p_ok = Path(tmp) / "ok.toml"
            p_ok.write_text(
                base.format(
                    overlay_extra='autoload_kmods = ["dummy", "wireguard_test"]',
                    kernel_block=(
                        '[kernel]\nsource = "path"\nimage = "bench/images/custom.bin"\n'
                        'modules_dir = "bench/images/mods"\n'
                        'kconfig_options = ["CONFIG_BPF_SYSCALL=y", "# CONFIG_DEBUG_INFO is not set"]\n'
                    ),
                ),
                encoding="utf-8",
            )
            cfg_ok = load_bench_config(str(p_ok))
            self.assertEqual(cfg_ok.kernel.source, "path")
            self.assertIsNotNone(cfg_ok.kernel.image)
            self.assertIsNotNone(cfg_ok.kernel.modules_dir)
            self.assertEqual(cfg_ok.overlay.autoload_kmods, ("dummy", "wireguard_test"))

            # Invalid cases
            bad_specs = [
                ("", '[kernel]\nsource = "ftp"\n'),
                ("", '[kernel]\nsource = "path"\n'),  # missing image
                ("", '[kernel]\nsource = "build"\nkconfig_options = ["CONFIG_FOO=y; rm -rf /"]\n'),
                ("", '[kernel]\nsource = "build"\nlocalversion = "bad space"\n'),
                ('autoload_kmods = ["../evil"]', ""),
            ]
            for idx, (ovl_extra, k_blk) in enumerate(bad_specs):
                p_bad = Path(tmp) / f"bad_k_{idx}.toml"
                p_bad.write_text(base.format(overlay_extra=ovl_extra, kernel_block=k_blk), encoding="utf-8")
                with self.subTest(bad_idx=idx):
                    with self.assertRaises(ConfigError):
                        load_bench_config(str(p_bad))

    def test_shared_resolve_openwrt_version_in_bench_lib(self) -> None:
        """resolve_openwrt_version() and prepare_kernel_source() are exported from _bench_lib."""
        import _bench_lib

        self.assertEqual(_bench_lib.resolve_openwrt_version("24.10.8"), "24.10.8")
        self.assertTrue(callable(_bench_lib.prepare_kernel_source))


if __name__ == "__main__":
    unittest.main()
