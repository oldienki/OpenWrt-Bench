"""Triad unit tests for rootfs_target handling in bench-add and bench-del."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_script(name: str):
    path = REPO_ROOT / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestRootfsTarget(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bench_add = _load_script("bench-add")
        self.bench_del = _load_script("bench-del")

        for mod in (self.bench_add, self.bench_del):
            mod.CACHE_DIR = self.root / ".cache"
            mod.CMAKE_DIR = self.root / "cmake"
            mod.ENV_DIR = self.root / "env"
            mod.KERNEL_BASE_DIR = self.root / "kernels"
            mod.ROOTFS_BASE_DIR = self.root / "rootfs"
            mod.SDK_BASE_DIR = self.root / "sdk"
            mod.SRC_BASE_DIR = self.root / "src"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _fake_extract(self, archive: Path, dest_dir: Path, *_args, **_kwargs) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if "sdk" in archive.name:
            (dest_dir / "staging_dir/target-aarch64_cortex-a53_musl").mkdir(parents=True, exist_ok=True)
            tc_bin = dest_dir / "staging_dir/toolchain-aarch64_cortex-a53_gcc/bin"
            tc_bin.mkdir(parents=True, exist_ok=True)
            (tc_bin / "aarch64-openwrt-linux-musl-gcc").write_text("#!/bin/sh\n", encoding="utf-8")
        else:
            (dest_dir / "lib/modules/6.6.144").mkdir(parents=True, exist_ok=True)

    def test_happy_path_distinct_rootfs_target_add_and_del(self) -> None:
        """bench-add fetches SDK from openwrt_target and rootfs from rootfs_target."""
        cfg = {
            "defaults": {"openwrt_version": "24.10.8"},
            "targets": {
                "flint2": {
                    "openwrt_target": "mediatek/filogic",
                    "rootfs_target": "armsr/armv8",
                    "staging_arch": "aarch64_cortex-a53",
                    "rust_target": "aarch64-unknown-linux-musl",
                    "cpu_cflags": "-mcpu=cortex-a53",
                    "linux_arch": "arm64",
                    "kernel_image": "Image",
                    "rootfs_regex": r"openwrt-.*-armsr-armv8-rootfs\.tar\.gz$",
                    "sdk_regex": r"openwrt-sdk-.*-mediatek-filogic_gcc-.*\.tar\.zst$",
                },
                "armsr_armv8": {
                    "openwrt_target": "armsr/armv8",
                    "staging_arch": "aarch64_generic",
                    "rust_target": "aarch64-unknown-linux-musl",
                    "cpu_cflags": "-march=armv8-a",
                    "linux_arch": "arm64",
                    "kernel_image": "Image",
                    "rootfs_regex": r"openwrt-.*-armsr-armv8-rootfs\.tar\.gz$",
                    "sdk_regex": r"openwrt-sdk-.*-armsr-armv8_gcc-.*\.tar\.zst$",
                },
            },
        }

        sums_by_url = {
            "https://downloads.openwrt.org/releases/24.10.8/targets/mediatek/filogic/sha256sums": (
                "aaa111 *openwrt-sdk-24.10.8-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64.tar.zst\n"
            ),
            "https://downloads.openwrt.org/releases/24.10.8/targets/armsr/armv8/sha256sums": (
                "bbb222 *openwrt-24.10.8-armsr-armv8-rootfs.tar.gz\n"
            ),
        }
        fetched_urls: list[str] = []

        def fake_urlopen(url: str, timeout: int = 30):
            self.assertIn(url, sums_by_url)
            return io.BytesIO(sums_by_url[url].encode("utf-8"))

        def fake_fetch(url: str, dest: Path, expected_sha256: str, force: bool = False) -> None:
            fetched_urls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"stub")

        fake_kernel = self.root / "kernels/6.6.144-arm64-deadbeef/Image"
        fake_kernel.parent.mkdir(parents=True, exist_ok=True)
        fake_kernel.write_bytes(b"kernel")

        with (
            mock.patch.object(self.bench_add, "is_target_installed", return_value=False),
            mock.patch.object(self.bench_add, "run"),
            mock.patch.object(self.bench_add.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(self.bench_add, "fetch_and_verify", side_effect=fake_fetch),
            mock.patch.object(self.bench_add, "extract_archive", side_effect=self._fake_extract),
            mock.patch.object(self.bench_add, "ensure_kernel", return_value=fake_kernel),
        ):
            self.bench_add.add_target(cfg, "flint2", None, force=False)

        self.assertTrue((self.root / "sdk/24.10.8-mediatek-filogic").is_dir())
        self.assertTrue((self.root / "rootfs/24.10.8-armsr-armv8").is_dir())
        self.assertFalse((self.root / "rootfs/24.10.8-mediatek-filogic").exists())
        self.assertEqual(
            fetched_urls,
            [
                "https://downloads.openwrt.org/releases/24.10.8/targets/mediatek/filogic/"
                "openwrt-sdk-24.10.8-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64.tar.zst",
                "https://downloads.openwrt.org/releases/24.10.8/targets/armsr/armv8/"
                "openwrt-24.10.8-armsr-armv8-rootfs.tar.gz",
            ],
        )

        # Simulate a second installed target sharing the armsr/armv8 rootfs_target
        other_sdk = self.root / "sdk/24.10.8-armsr-armv8"
        other_sdk.mkdir(parents=True, exist_ok=True)
        (self.root / "env/armsr_armv8.sh").write_text(
            f'export OPENWRT_TARGET_NAME="armsr_armv8"\n'
            f'export OPENWRT_SDK="{other_sdk}"\n'
            f'export OPENWRT_ROOTFS="{self.root / "rootfs/24.10.8-armsr-armv8"}"\n'
            f'export OPENWRT_KERNEL="{fake_kernel}"\n',
            encoding="utf-8",
        )

        # Removing flint2 with --purge-cache must delete mediatek-filogic SDK cache
        # but RETAIN armsr-armv8 rootfs cache since armsr_armv8 still uses it.
        self.bench_del.remove_target("flint2", cfg, purge_cache=True, purge_unused_src=False)
        self.assertFalse(
            (self.root / ".cache/openwrt-sdk-24.10.8-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64.tar.zst").exists()
        )
        self.assertTrue((self.root / ".cache/openwrt-24.10.8-armsr-armv8-rootfs.tar.gz").exists())
        self.assertTrue((self.root / "rootfs/24.10.8-armsr-armv8").is_dir())

    def test_edge_case_same_target_fetches_sha256sums_once(self) -> None:
        """When rootfs_target is omitted, sha256sums is fetched only once."""
        cfg = {
            "defaults": {"openwrt_version": "24.10.8"},
            "targets": {
                "armsr_armv8": {
                    "openwrt_target": "armsr/armv8",
                    "staging_arch": "aarch64_cortex-a53",
                    "rust_target": "aarch64-unknown-linux-musl",
                    "cpu_cflags": "-march=armv8-a",
                    "linux_arch": "arm64",
                    "kernel_image": "Image",
                    "rootfs_regex": r"openwrt-.*-armsr-armv8-rootfs\.tar\.gz$",
                    "sdk_regex": r"openwrt-sdk-.*-armsr-armv8_gcc-.*\.tar\.zst$",
                },
            },
        }
        sums_body = (
            "aaa111 *openwrt-sdk-24.10.8-armsr-armv8_gcc-13.3.0_musl.Linux-x86_64.tar.zst\n"
            "bbb222 *openwrt-24.10.8-armsr-armv8-rootfs.tar.gz\n"
        )
        urlopen_calls: list[str] = []

        def fake_urlopen(url: str, timeout: int = 30):
            urlopen_calls.append(url)
            return io.BytesIO(sums_body.encode("utf-8"))

        fake_kernel = self.root / "kernels/6.6.144-arm64-deadbeef/Image"
        fake_kernel.parent.mkdir(parents=True, exist_ok=True)
        fake_kernel.write_bytes(b"kernel")

        with (
            mock.patch.object(self.bench_add, "is_target_installed", return_value=False),
            mock.patch.object(self.bench_add, "run"),
            mock.patch.object(self.bench_add.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(self.bench_add, "fetch_and_verify"),
            mock.patch.object(self.bench_add, "extract_archive", side_effect=self._fake_extract),
            mock.patch.object(self.bench_add, "ensure_kernel", return_value=fake_kernel),
        ):
            self.bench_add.add_target(cfg, "armsr_armv8", None, force=False)

        self.assertEqual(len(urlopen_calls), 1)
        self.assertTrue((self.root / "sdk/24.10.8-armsr-armv8").is_dir())
        self.assertTrue((self.root / "rootfs/24.10.8-armsr-armv8").is_dir())

    def test_negative_missing_rootfs_in_rootfs_target_fails(self) -> None:
        """Missing rootfs archive in rootfs_target sha256sums exits non-zero cleanly."""
        cfg = {
            "defaults": {"openwrt_version": "24.10.8"},
            "targets": {
                "flint2": {
                    "openwrt_target": "mediatek/filogic",
                    "rootfs_target": "armsr/armv8",
                    "staging_arch": "aarch64_cortex-a53",
                    "rust_target": "aarch64-unknown-linux-musl",
                    "cpu_cflags": "-mcpu=cortex-a53",
                    "linux_arch": "arm64",
                    "kernel_image": "Image",
                    "rootfs_regex": r"openwrt-.*-nonexistent-rootfs\.tar\.gz$",
                    "sdk_regex": r"openwrt-sdk-.*-mediatek-filogic_gcc-.*\.tar\.zst$",
                },
            },
        }
        sums_by_url = {
            "https://downloads.openwrt.org/releases/24.10.8/targets/mediatek/filogic/sha256sums": (
                "aaa111 *openwrt-sdk-24.10.8-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64.tar.zst\n"
            ),
            "https://downloads.openwrt.org/releases/24.10.8/targets/armsr/armv8/sha256sums": (
                "bbb222 *openwrt-24.10.8-armsr-armv8-rootfs.tar.gz\n"
            ),
        }

        with (
            mock.patch.object(self.bench_add, "is_target_installed", return_value=False),
            mock.patch.object(self.bench_add, "run"),
            mock.patch.object(
                self.bench_add.urllib.request,
                "urlopen",
                side_effect=lambda url, timeout=30: io.BytesIO(sums_by_url[url].encode("utf-8")),
            ),
            mock.patch.object(self.bench_add, "fetch_and_verify"),
            mock.patch.object(self.bench_add, "extract_archive", side_effect=self._fake_extract),
        ):
            with self.assertRaises(SystemExit) as ctx:
                self.bench_add.add_target(cfg, "flint2", None, force=False)
            self.assertNotEqual(ctx.exception.code, 0)

        self.assertFalse((self.root / "rootfs/24.10.8-armsr-armv8").exists())


if __name__ == "__main__":
    unittest.main()
