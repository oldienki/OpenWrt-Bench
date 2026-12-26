"""Triad unit tests for bench/lib/overlay.py and bench/overlays/default/."""

from __future__ import annotations

import gzip
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestBenchOverlay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(
        self,
        *,
        ssh_privkey: Path | None,
        ssh_pubkey: Path | None,
        extra_dirs: tuple[Path, ...],
        extra_kmods: tuple[Path, ...] = (),
        control_lan: bool = True,
    ):
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig

        return BenchConfig(
            name="test-bench",
            source_path=self.root / "test.toml",
            router=RouterConfig(
                driver="qemu-docker",
                arch="x86_64",
                openwrt_version="24.10.8",
                boot_mode="tftp",
                disk_fstype="squashfs",
                ram_mb=512,
                cpus=2,
                kvm="auto",
                control_lan=control_lan,
                ctrl_ip="10.99.0.2",
                ctrl_netmask="255.255.255.0",
            ),
            overlay=OverlayConfig(
                ssh_pubkey=ssh_pubkey,
                ssh_privkey=ssh_privkey,
                extra_dirs=extra_dirs,
                extra_kmods=extra_kmods,
            ),
            topology=TopologyConfig(
                wan_internet=True,
                wan_netem="",
                lan_hosts=("lan1",),
                wan_hosts=("wan1",),
            ),
            tunnels=(),
        )

    def test_happy_path_managed_keygen_overlay_and_cpio_itv(self) -> None:
        """Auto-generates Ed25519 key in managed dir, builds overlay.cpio.gz, validates with cpio -itv and sh -n."""
        from bench.lib import BENCH_OVERLAYS_DIR
        from bench.lib.overlay import build_overlay_cpio_gz

        default_overlay = BENCH_OVERLAYS_DIR / "default"
        for script in (
            default_overlay / "etc/uci-defaults/99-bench",
            default_overlay / "etc/init.d/bench-agent",
        ):
            self.assertTrue(script.is_file(), f"Missing default overlay script: {script}")
            res = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"sh -n failed for {script}: {res.stderr}")

        managed_ssh = self.root / ".secure_env/ssh"
        privkey = managed_ssh / "id_ed25519"
        pubkey = managed_ssh / "id_ed25519.pub"
        kmod = self.root / "dummy.ko"
        kmod.write_bytes(b"\x7fELFdummy")

        cfg = self._make_cfg(
            ssh_privkey=privkey,
            ssh_pubkey=pubkey,
            extra_dirs=(default_overlay,),
            extra_kmods=(kmod,),
            control_lan=True,
        )
        out_cpio = self.root / "overlay.cpio.gz"
        build_overlay_cpio_gz(cfg, out_cpio, managed_ssh_dir=managed_ssh)

        self.assertTrue(privkey.is_file())
        self.assertTrue(pubkey.is_file())
        self.assertEqual(stat.S_IMODE(managed_ssh.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(privkey.stat().st_mode), 0o600)
        self.assertTrue(out_cpio.is_file())
        self.assertFalse((self.root / ".overlay.cpio.gz.tmp").exists())

        # Validate single archive with system GNU cpio -itv
        listing = subprocess.run(
            ["cpio", "-itv", "--quiet"],
            input=gzip.decompress(out_cpio.read_bytes()),
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")

        self.assertIn("etc/dropbear/authorized_keys", listing)
        self.assertIn("etc/bench-ctrl.env", listing)
        self.assertIn("etc/uci-defaults/99-bench", listing)
        self.assertIn("etc/init.d/bench-agent", listing)
        self.assertIn("etc/rc.d/S99bench-agent -> ../init.d/bench-agent", listing)
        self.assertIn("lib/modules/bench-extra/dummy.ko", listing)
        # Verify permissions and uid/gid=0 (root/root)
        for line in listing.splitlines():
            if "etc/dropbear/authorized_keys" in line:
                self.assertTrue(line.startswith("-rw-------"), line)
                self.assertIn("root", line)
            if "etc/init.d/bench-agent" in line:
                self.assertTrue(line.startswith("-rwxr-xr-x"), line)

    def test_edge_cases_symlinks_disabled_ssh_and_concatenated_initramfs(self) -> None:
        """Handles symlinks, control_lan=false, disabled SSH, and multi-stream initramfs override past TRAILER!!!."""
        from bench.lib.overlay import (
            CpioNewcWriter,
            assemble_initramfs,
            build_overlay_cpio_gz,
            read_concatenated_cpio_gz,
        )

        # Build a base initramfs containing etc/banner and a symlink
        base_cpio = self.root / "base.cpio.gz"
        with gzip.open(base_cpio, "wb") as gz:
            w = CpioNewcWriter(gz)
            w.add_file("etc/banner", b"BASE_BANNER\n", mode=0o644)
            w.add_file("bin/busybox", b"ELF", mode=0o755)
            w.add_symlink("bin/sh", "busybox")
            w.finish()

        # Build an overlay overriding etc/banner and adding a symlink
        ovl_dir = self.root / "custom_overlay"
        (ovl_dir / "etc").mkdir(parents=True)
        (ovl_dir / "etc/banner").write_text("OVERLAY_BANNER\n", encoding="utf-8")
        os.symlink("/etc/banner", ovl_dir / "etc/banner.link")

        cfg = self._make_cfg(
            ssh_privkey=None,
            ssh_pubkey=None,
            extra_dirs=(ovl_dir,),
            control_lan=False,
        )
        ovl_cpio = self.root / "overlay.cpio.gz"
        build_overlay_cpio_gz(cfg, ovl_cpio)

        combined = self.root / "initramfs.cpio.gz"
        assemble_initramfs(base_cpio, ovl_cpio, combined)

        entries = read_concatenated_cpio_gz(combined)
        final_map: dict[str, tuple[int, bytes]] = {}
        for name, mode, data in entries:
            final_map[name] = (mode, data)

        self.assertEqual(final_map["etc/banner"][1], b"OVERLAY_BANNER\n")
        self.assertEqual(final_map["bin/sh"][1], b"busybox")
        self.assertTrue(stat.S_ISLNK(final_map["etc/banner.link"][0]))
        self.assertEqual(final_map["etc/banner.link"][1], b"/etc/banner")
        self.assertNotIn("etc/dropbear/authorized_keys", final_map)
        self.assertIn(b"CONTROL_LAN=0", final_map["etc/bench-ctrl.env"][1])

        # Also verify uncompressed mode (for kernels without CONFIG_RD_GZIP like OpenWrt armsr/armv8)
        raw_combined = self.root / "initramfs.cpio"
        assemble_initramfs(base_cpio, ovl_cpio, raw_combined, compress=False)
        raw_bytes = raw_combined.read_bytes()
        self.assertTrue(raw_bytes.startswith(b"070701"))
        self.assertEqual(len(raw_bytes) % 4, 0)
        self.assertIn(b"OVERLAY_BANNER\n", raw_bytes)

    def test_negative_cases_missing_external_pubkey_or_extra_dir_fails_cleanly(self) -> None:
        """Missing external ssh_pubkey or extra_dir raises FileNotFoundError and leaves no .tmp files."""
        from bench.lib.overlay import build_overlay_cpio_gz

        # External missing pubkey (outside managed_ssh_dir)
        cfg_bad_key = self._make_cfg(
            ssh_privkey=self.root / "external/id_ed25519",
            ssh_pubkey=self.root / "external/id_ed25519.pub",
            extra_dirs=(),
        )
        out_cpio = self.root / "fail_key.cpio.gz"
        with self.assertRaises(FileNotFoundError):
            build_overlay_cpio_gz(cfg_bad_key, out_cpio, managed_ssh_dir=self.root / ".secure_env/ssh")
        self.assertFalse(out_cpio.exists())
        self.assertFalse((self.root / ".fail_key.cpio.gz.tmp").exists())

        # Missing extra_dir
        cfg_bad_dir = self._make_cfg(
            ssh_privkey=None,
            ssh_pubkey=None,
            extra_dirs=(self.root / "no_such_dir",),
        )
        out_dir = self.root / "fail_dir.cpio.gz"
        with self.assertRaises(FileNotFoundError):
            build_overlay_cpio_gz(cfg_bad_dir, out_dir)
        self.assertFalse(out_dir.exists())
        self.assertFalse((self.root / ".fail_dir.cpio.gz.tmp").exists())

        # Missing modules_dir
        cfg_ok = self._make_cfg(ssh_privkey=None, ssh_pubkey=None, extra_dirs=())
        with self.assertRaises(FileNotFoundError):
            build_overlay_cpio_gz(cfg_ok, self.root / "fail_mods.cpio.gz", modules_dir=self.root / "no_mods")

    def test_kernel_modules_flat_symlinks_extra_kmods_and_autoload(self) -> None:
        """Packs modules_dir omitting build/source, adds flat kmodloader symlinks, extra_kmods, and autoload."""
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig
        from bench.lib.overlay import build_overlay_cpio_gz, read_concatenated_cpio_gz

        mods_root = self.root / "staged_mods"
        ver_dir = mods_root / "lib/modules/6.6.144"
        ko_nested = ver_dir / "kernel/drivers/net/dummy.ko"
        ko_nested.parent.mkdir(parents=True)
        ko_nested.write_bytes(b"DUMMY_KO_BYTES")
        (ver_dir / "modules.dep").write_text("kernel/drivers/net/dummy.ko:\n", encoding="utf-8")
        os.symlink("/host/src/linux-6.6.144", ver_dir / "source")
        os.symlink("/host/build", ver_dir / "build")

        extra_ko = self.root / "my_out_of_tree.ko"
        extra_ko.write_bytes(b"EXTRA_KO_BYTES")

        cfg = BenchConfig(
            name="mod-test",
            source_path=self.root / "mod.toml",
            router=RouterConfig("qemu-docker", "x86_64", "24.10.8", "tftp", "squashfs", 512, 2, "auto", True),
            overlay=OverlayConfig(
                ssh_pubkey=None,
                ssh_privkey=None,
                extra_dirs=(),
                extra_kmods=(extra_ko,),
                autoload_kmods=("dummy", "my_out_of_tree"),
            ),
            topology=TopologyConfig(True, "", (), ()),
            tunnels=(),
        )

        out_cpio = self.root / "mods_overlay.cpio.gz"
        build_overlay_cpio_gz(cfg, out_cpio, modules_dir=mods_root, kernel_release="6.6.144")

        entries = dict((name, (mode, data)) for name, mode, data in read_concatenated_cpio_gz(out_cpio))
        self.assertIn("lib/modules/6.6.144/kernel/drivers/net/dummy.ko", entries)
        self.assertIn("lib/modules/6.6.144/dummy.ko", entries)
        self.assertTrue(stat.S_ISLNK(entries["lib/modules/6.6.144/dummy.ko"][0]))
        self.assertEqual(entries["lib/modules/6.6.144/dummy.ko"][1], b"kernel/drivers/net/dummy.ko")
        self.assertIn("lib/modules/6.6.144/extra/my_out_of_tree.ko", entries)
        self.assertEqual(entries["lib/modules/6.6.144/my_out_of_tree.ko"][1], b"extra/my_out_of_tree.ko")
        self.assertNotIn("lib/modules/6.6.144/build", entries)
        self.assertNotIn("lib/modules/6.6.144/source", entries)
        self.assertEqual(entries["etc/modules.d/99-bench-kmods"][1], b"dummy\nmy_out_of_tree\n")


if __name__ == "__main__":
    unittest.main()
