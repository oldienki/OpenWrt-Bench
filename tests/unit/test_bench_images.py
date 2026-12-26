"""Triad unit tests for bench/lib/images.py."""

from __future__ import annotations

import gzip
import io
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _build_synthetic_rootfs_tar_gz(dest: Path, *, include_init: bool = False) -> None:
    with tarfile.open(dest, "w:gz") as tf:
        # Directory + regular file + symlink + hardlink + dev node (to be skipped)
        for dname in ("./bin", "./etc", "./dev"):
            ti = tarfile.TarInfo(dname)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            tf.addfile(ti)

        busybox = b"\x7fELFbusybox"
        ti_bb = tarfile.TarInfo("./bin/busybox")
        ti_bb.size = len(busybox)
        ti_bb.mode = 0o755
        tf.addfile(ti_bb, io.BytesIO(busybox))

        ti_sym = tarfile.TarInfo("./bin/sh")
        ti_sym.type = tarfile.SYMTYPE
        ti_sym.linkname = "busybox"
        tf.addfile(ti_sym)

        ti_hard = tarfile.TarInfo("./bin/ash")
        ti_hard.type = tarfile.LNKTYPE
        ti_hard.linkname = "./bin/busybox"
        tf.addfile(ti_hard)

        ti_dev = tarfile.TarInfo("./dev/console")
        ti_dev.type = tarfile.CHRTYPE
        ti_dev.devmajor = 5
        ti_dev.devminor = 1
        tf.addfile(ti_dev)

        if include_init:
            custom_init = b"#!/bin/sh\necho custom\n"
            ti_init = tarfile.TarInfo("./init")
            ti_init.size = len(custom_init)
            ti_init.mode = 0o755
            tf.addfile(ti_init, io.BytesIO(custom_init))


class TestBenchImages(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(self, *, arch: str = "x86_64", disk_fstype: str = "squashfs"):
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig

        return BenchConfig(
            name=f"test-{arch}",
            source_path=self.root / "test.toml",
            router=RouterConfig(
                driver="qemu-docker",
                arch=arch,  # type: ignore[arg-type]
                openwrt_version="24.10.8",
                boot_mode="tftp",
                disk_fstype=disk_fstype,  # type: ignore[arg-type]
                ram_mb=512,
                cpus=2,
                kvm="auto",
                control_lan=True,
            ),
            overlay=OverlayConfig(
                ssh_pubkey=None,
                ssh_privkey=None,
                extra_dirs=(),
                extra_kmods=(),
            ),
            topology=TopologyConfig(
                wan_internet=True,
                wan_netem="",
                lan_hosts=("lan1",),
                wan_hosts=("wan1",),
            ),
            tunnels=(),
        )

    def test_happy_path_convert_tar_to_cpio_and_provision_both_arches(self) -> None:
        """Converts synthetic rootfs.tar.gz with injected /init and provisions x86_64 and aarch64 into isolated cache."""
        from bench.lib import images
        from bench.lib.overlay import CpioNewcWriter, read_concatenated_cpio_gz

        # 1. Direct rootfs.tar.gz -> base-rootfs.cpio.gz conversion check
        tar_path = self.root / "openwrt-24.10.8-x86-64-rootfs.tar.gz"
        _build_synthetic_rootfs_tar_gz(tar_path, include_init=False)
        cpio_out = self.root / "base-rootfs.cpio.gz"
        images.convert_rootfs_tar_to_cpio_gz(tar_path, cpio_out)

        listing = subprocess.run(
            ["cpio", "-itv", "--quiet"],
            input=gzip.decompress(cpio_out.read_bytes()),
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")

        self.assertIn("bin/busybox", listing)
        self.assertIn("bin/sh -> busybox", listing)
        self.assertIn("bin/ash", listing)
        self.assertIn("init", listing)
        self.assertNotIn("dev/console", listing)

        parsed = {name: (mode, data) for name, mode, data in read_concatenated_cpio_gz(cpio_out)}
        self.assertIn(b"switch_root", parsed["init"][1])
        self.assertEqual(parsed["bin/ash"][1], b"\x7fELFbusybox")
        for req_dir in ("dev", "proc", "sys", "tmp", "work"):
            self.assertIn(req_dir, parsed)

        # 2. Mocked ensure_bench_artifacts for x86_64 and aarch64
        images_dir = self.root / "bench_images"
        cache_dir = images_dir / ".cache"

        sums_map = {
            "https://downloads.openwrt.org/releases/24.10.8/targets/x86/64/sha256sums": (
                "111 *openwrt-24.10.8-x86-64-generic-kernel.bin\n"
                "222 *openwrt-24.10.8-x86-64-rootfs.tar.gz\n"
                "333 *openwrt-24.10.8-x86-64-generic-squashfs-combined-efi.img.gz\n"
            ),
            "https://downloads.openwrt.org/releases/24.10.8/targets/armsr/armv8/sha256sums": (
                "444 *openwrt-24.10.8-armsr-armv8-generic-kernel.bin\n"
                "555 *openwrt-24.10.8-armsr-armv8-rootfs.cpio.gz\n"
                "666 *openwrt-24.10.8-armsr-armv8-generic-squashfs-combined-efi.img.gz\n"
            ),
        }

        def fake_fetch(url: str, dest: Path, expected_sha256: str, force: bool = False) -> None:
            self.assertEqual(dest.parent, cache_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.name.endswith("-rootfs.tar.gz"):
                _build_synthetic_rootfs_tar_gz(dest, include_init=False)
            elif dest.name.endswith("-rootfs.cpio.gz"):
                with gzip.open(dest, "wb") as gz:
                    w = CpioNewcWriter(gz)
                    w.add_file("init", b"#!/bin/sh\n", mode=0o755)
                    w.finish()
            elif dest.name.endswith(".img.gz"):
                # Append OpenWrt-style trailing fwtool metadata after gzip EOF to verify _gunzip_atomic ignores it
                dest.write_bytes(gzip.compress(b"SQUASHFS_DISK_BYTES") + b"# fwtool trailing metadata\x00")
            else:
                dest.write_bytes(b"KERNEL_BYTES")

        with (
            mock.patch.object(
                images.urllib.request,
                "urlopen",
                side_effect=lambda url, timeout=30: io.BytesIO(sums_map[url].encode("utf-8")),
            ),
            mock.patch.object(images, "fetch_and_verify", side_effect=fake_fetch),
        ):
            art_x86 = images.ensure_bench_artifacts(
                self._make_cfg(arch="x86_64", disk_fstype="squashfs"),
                images_dir=images_dir,
                cache_dir=cache_dir,
            )
            art_arm = images.ensure_bench_artifacts(
                self._make_cfg(arch="aarch64", disk_fstype="squashfs"),
                images_dir=images_dir,
                cache_dir=cache_dir,
            )

        for art in (art_x86, art_arm):
            self.assertEqual(art.disk_image.read_bytes(), b"SQUASHFS_DISK_BYTES")
            self.assertEqual(art.kernel_image.read_bytes(), b"KERNEL_BYTES")
            self.assertTrue(art.base_initramfs.is_file())
            self.assertEqual(list(art.disk_image.parent.glob(".*.tmp")), [])

    def test_edge_cases_reuse_cached_artifacts_and_ext4(self) -> None:
        """Skips HTTP fetch when artifacts already exist (force=False) and supports disk_fstype='ext4'."""
        from bench.lib import images

        images_dir = self.root / "bench_images"
        cache_dir = images_dir / ".cache"
        arch_dir = images_dir / "24.10.8-x86_64"
        arch_dir.mkdir(parents=True)
        (arch_dir / "disk-ext4.img").write_bytes(b"EXISTING_EXT4")
        (arch_dir / "kernel.bin").write_bytes(b"EXISTING_KERNEL")
        (arch_dir / "base-rootfs.cpio.gz").write_bytes(b"EXISTING_CPIO")

        with mock.patch.object(images.urllib.request, "urlopen") as mock_open:
            art = images.ensure_bench_artifacts(
                self._make_cfg(arch="x86_64", disk_fstype="ext4"),
                force=False,
                images_dir=images_dir,
                cache_dir=cache_dir,
            )

        mock_open.assert_not_called()
        self.assertEqual(art.disk_fstype, "ext4")
        self.assertEqual(art.disk_image.read_bytes(), b"EXISTING_EXT4")

        # source='path' skips release kernel download and returns custom image + modules_dir
        from bench.lib.config import BenchConfig, KernelConfig, OverlayConfig, RouterConfig, TopologyConfig

        custom_img = self.root / "custom_kernel.bin"
        custom_img.write_bytes(b"CUSTOM_KERNEL")
        custom_mods = self.root / "custom_mods"
        (custom_mods / "lib/modules/6.6.144").mkdir(parents=True)
        (arch_dir / "kernel.bin").unlink()

        cfg_path = BenchConfig(
            name="custom-path",
            source_path=self.root / "p.toml",
            router=RouterConfig("qemu-docker", "x86_64", "24.10.8", "tftp", "ext4", 512, 2, "auto", True),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", (), ()),
            tunnels=(),
            kernel=KernelConfig(source="path", image=custom_img, modules_dir=custom_mods),
        )
        with mock.patch.object(images.urllib.request, "urlopen") as mock_open2:
            art_custom = images.ensure_bench_artifacts(
                cfg_path,
                force=False,
                images_dir=images_dir,
                cache_dir=cache_dir,
            )
        mock_open2.assert_not_called()
        self.assertEqual(art_custom.kernel_image, custom_img)
        self.assertEqual(art_custom.modules_dir, custom_mods)
        self.assertEqual(art_custom.kernel_release, "6.6.144")

    def test_negative_cases_corrupt_tar_and_missing_sha256_entry(self) -> None:
        """Corrupted tar.gz fails without leaving .tmp files; missing sha256sums regex exits via SystemExit(1)."""
        from bench.lib import images

        bad_tar = self.root / "corrupt.tar.gz"
        bad_tar.write_bytes(b"not-a-valid-gzip-tar")
        dest_cpio = self.root / "out.cpio.gz"
        with self.assertRaises((tarfile.TarError, gzip.BadGzipFile, OSError)):
            images.convert_rootfs_tar_to_cpio_gz(bad_tar, dest_cpio)
        self.assertFalse(dest_cpio.exists())
        self.assertFalse((self.root / ".out.cpio.gz.tmp").exists())

        images_dir = self.root / "bench_images_fail"
        cache_dir = images_dir / ".cache"
        with mock.patch.object(
            images.urllib.request,
            "urlopen",
            return_value=io.BytesIO(b"deadbeef *unrelated-file.bin\n"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                images.ensure_bench_artifacts(
                    self._make_cfg(arch="x86_64", disk_fstype="squashfs"),
                    images_dir=images_dir,
                    cache_dir=cache_dir,
                )
            self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(list(images_dir.rglob(".*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
