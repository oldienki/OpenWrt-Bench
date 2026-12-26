"""Triad unit tests for bench/lib/kernel.py."""

from __future__ import annotations

import gzip
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _write_synthetic_rootfs_cpio_gz(dest: Path, kernel_ver: str = "6.6.144") -> Path:
    from bench.lib.overlay import CpioNewcWriter

    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dest, "wb") as gz:
        w = CpioNewcWriter(gz)
        w.add_dir(f"lib/modules/{kernel_ver}", mode=0o755)
        w.add_file(f"lib/modules/{kernel_ver}/dummy.ko", b"ELF-STUB", mode=0o644)
        w.finish()
    return dest


class TestBenchKernel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(
        self,
        *,
        arch: str = "x86_64",
        target: str | None = "x86_64",
        source: str = "build",
        version: str = "auto",
        localversion: str = "",
        fragments: tuple[Path, ...] = (),
        options: tuple[str, ...] = ("CONFIG_DUMMY=m",),
        image: Path | None = None,
        modules_dir: Path | None = None,
    ):
        from bench.lib.config import (
            BenchConfig,
            KernelConfig,
            OverlayConfig,
            RouterConfig,
            TopologyConfig,
        )

        return BenchConfig(
            name="test-k",
            source_path=self.root / "test.toml",
            router=RouterConfig(
                driver="qemu-docker",
                arch=arch,  # type: ignore[arg-type]
                openwrt_version="24.10",
                boot_mode="tftp",
                disk_fstype="squashfs",
                ram_mb=512,
                cpus=2,
                kvm="auto",
                control_lan=True,
                target=target,
            ),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", ("lan1",), ("wan1",), subnet_index=0),
            tunnels=(),
            kernel=KernelConfig(
                source=source,  # type: ignore[arg-type]
                version=version,
                localversion=localversion,
                kconfig_fragments=fragments,
                kconfig_options=options,
                image=image,
                modules_dir=modules_dir,
            ),
        )

    def _create_fake_targets_and_sdk(self) -> tuple[Path, Path, Path]:
        targets_file = self.root / "targets.toml"
        targets_file.write_text(
            """
[targets.x86_64]
openwrt_target = "x86/64"
staging_arch = "x86_64"
linux_arch = "x86_64"
kernel_image = "bzImage"

[targets.armsr_armv8]
openwrt_target = "armsr/armv8"
staging_arch = "aarch64_generic"
linux_arch = "arm64"
kernel_image = "Image"
""",
            encoding="utf-8",
        )
        sdk_base = self.root / "sdk"
        env_dir = self.root / "env"
        env_dir.mkdir(parents=True, exist_ok=True)

        arm_tc_bin = sdk_base / "24.10.8-armsr-armv8/staging_dir/toolchain-aarch64_generic_gcc-13.3.0_musl/bin"
        arm_tc_bin.mkdir(parents=True, exist_ok=True)
        (arm_tc_bin / "aarch64-openwrt-linux-musl-gcc").write_text("#!/bin/sh\n", encoding="utf-8")
        (sdk_base / "24.10.8-armsr-armv8/staging_dir/target-aarch64_generic_musl").mkdir(parents=True, exist_ok=True)
        return targets_file, sdk_base, env_dir

    def test_happy_path_version_detect_toolchain_and_mocked_build_with_modules(self) -> None:
        """Detects rootfs kernel version, resolves offline SDK toolchain, and builds kernel + modules."""
        from bench.lib.kernel import (
            detect_rootfs_kernel_version,
            resolve_bench_kernel,
            resolve_target_toolchain,
        )

        base_cpio = _write_synthetic_rootfs_cpio_gz(self.root / "base-rootfs.cpio.gz", "6.6.144")
        self.assertEqual(detect_rootfs_kernel_version(base_cpio), "6.6.144")

        targets_file, sdk_base, env_dir = self._create_fake_targets_and_sdk()
        arm_cfg = self._make_cfg(arch="aarch64", target="armsr_armv8")
        tc_arm = resolve_target_toolchain(
            arm_cfg,
            targets_file=targets_file,
            sdk_base_dir=sdk_base,
            env_dir=env_dir,
            host_machine="x86_64",
        )
        self.assertEqual(tc_arm.linux_arch, "arm64")
        self.assertEqual(tc_arm.kernel_image_name, "Image")
        self.assertEqual(tc_arm.cross_prefix, "aarch64-openwrt-linux-musl")
        self.assertIsNotNone(tc_arm.toolchain_bin)

        frag = self.root / "bench.fragment"
        frag.write_text("CONFIG_MODULES=y\nCONFIG_RD_GZIP=y\n", encoding="utf-8")
        src_dir = self.root / "src/linux-6.6.144"
        (src_dir / "scripts/kconfig").mkdir(parents=True, exist_ok=True)
        (src_dir / "Makefile").write_text("# fake\n", encoding="utf-8")
        (src_dir / "scripts/kconfig/merge_config.sh").write_text("#!/bin/sh\n", encoding="utf-8")

        cfg = self._make_cfg(arch="x86_64", target="x86_64", fragments=(frag,), options=("CONFIG_DUMMY=m",))
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            argv = [str(c) for c in cmd]
            calls.append(argv)
            if "kernelrelease" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="6.6.144\n", stderr="")
            if "defconfig" in argv:
                o_arg = next(a for a in argv if a.startswith("O="))
                bdir = Path(o_arg.split("=", 1)[1])
                (bdir / ".config").write_text("CONFIG_MODULES=y\nCONFIG_DUMMY=m\n", encoding="utf-8")
            elif "bzImage" in argv:
                o_arg = next(a for a in argv if a.startswith("O="))
                bdir = Path(o_arg.split("=", 1)[1])
                img = bdir / "arch/x86/boot/bzImage"
                img.parent.mkdir(parents=True, exist_ok=True)
                img.write_bytes(b"FAKE-BZIMAGE")
            elif "modules_install" in argv:
                mod_arg = next(a for a in argv if a.startswith("INSTALL_MOD_PATH="))
                mdir = Path(mod_arg.split("=", 1)[1])
                ko = mdir / "lib/modules/6.6.144/kernel/drivers/net/dummy.ko"
                ko.parent.mkdir(parents=True, exist_ok=True)
                ko.write_bytes(b"FAKE-DUMMY-KO")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        kernels_dir = self.root / "bench_kernels"
        with (
            mock.patch("bench.lib.kernel.subprocess.run", side_effect=fake_run),
            mock.patch("bench.lib.kernel.prepare_kernel_source", return_value=src_dir),
        ):
            res = resolve_bench_kernel(
                cfg,
                base_initramfs=base_cpio,
                release_kernel_image=self.root / "unused.bin",
                kernels_dir=kernels_dir,
                targets_file=targets_file,
                sdk_base_dir=sdk_base,
                env_dir=env_dir,
                host_machine="x86_64",
            )

        self.assertEqual(res.source, "build")
        self.assertEqual(res.kernel_release, "6.6.144")
        self.assertTrue(res.kernel_image.is_file())
        self.assertEqual(res.kernel_image.read_bytes(), b"FAKE-BZIMAGE")
        self.assertIsNotNone(res.modules_dir)
        assert res.modules_dir is not None
        self.assertTrue((res.modules_dir / "lib/modules/6.6.144/kernel/drivers/net/dummy.ko").is_file())
        self.assertTrue(any("merge_config.sh" in c[0] for c in calls))
        self.assertTrue(any("modules_install" in c for c in calls))
        self.assertTrue(any("INSTALL_MOD_STRIP=1" in c for c in calls))

        # Cache hit skips make completely when force=False
        calls.clear()
        with (
            mock.patch("bench.lib.kernel.subprocess.run", side_effect=fake_run),
            mock.patch("bench.lib.kernel.prepare_kernel_source", return_value=src_dir),
        ):
            res2 = resolve_bench_kernel(
                cfg,
                base_initramfs=base_cpio,
                release_kernel_image=self.root / "unused.bin",
                kernels_dir=kernels_dir,
                targets_file=targets_file,
                sdk_base_dir=sdk_base,
                env_dir=env_dir,
                host_machine="x86_64",
            )
        self.assertEqual(calls, [])
        self.assertEqual(res2.kernel_image, res.kernel_image)
        self.assertEqual(res2.kernel_release, "6.6.144")

    def test_edge_cases_path_source_no_modules_and_release_passthrough(self) -> None:
        """Supports release passthrough, path source with modules_dir, and CONFIG_MODULES=n."""
        from bench.lib.kernel import resolve_bench_kernel

        rel_img = self.root / "release-kernel.bin"
        rel_img.write_bytes(b"REL")
        cfg_rel = self._make_cfg(source="release")
        r_rel = resolve_bench_kernel(cfg_rel, base_initramfs=None, release_kernel_image=rel_img)
        self.assertEqual(r_rel.kernel_image, rel_img)
        self.assertIsNone(r_rel.modules_dir)
        self.assertIsNone(r_rel.kernel_release)

        custom_img = self.root / "custom/Image"
        custom_img.parent.mkdir(parents=True, exist_ok=True)
        custom_img.write_bytes(b"CUSTOM")
        mods_dir = self.root / "custom/mods"
        (mods_dir / "lib/modules/6.12.1/kernel/net").mkdir(parents=True, exist_ok=True)
        cfg_path = self._make_cfg(source="path", image=custom_img, modules_dir=mods_dir)
        r_path = resolve_bench_kernel(cfg_path, base_initramfs=None, release_kernel_image=rel_img)
        self.assertEqual(r_path.kernel_image, custom_img)
        self.assertEqual(r_path.modules_dir, mods_dir)
        self.assertEqual(r_path.kernel_release, "6.12.1")

        # CONFIG_MODULES=n skips modules_install
        targets_file, sdk_base, env_dir = self._create_fake_targets_and_sdk()
        frag = self.root / "nomod.fragment"
        frag.write_text("# CONFIG_MODULES is not set\n", encoding="utf-8")
        src_dir = self.root / "src/linux-6.6.144"
        (src_dir / "scripts/kconfig").mkdir(parents=True, exist_ok=True)
        (src_dir / "Makefile").write_text("# fake\n", encoding="utf-8")
        (src_dir / "scripts/kconfig/merge_config.sh").write_text("#!/bin/sh\n", encoding="utf-8")

        cfg_nomod = self._make_cfg(version="6.6.144", fragments=(frag,), options=())
        calls: list[list[str]] = []

        def fake_nomod(cmd, **_kwargs):
            argv = [str(c) for c in cmd]
            calls.append(argv)
            if "kernelrelease" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="6.6.144\n", stderr="")
            if "defconfig" in argv:
                o_arg = next(a for a in argv if a.startswith("O="))
                Path(o_arg.split("=", 1)[1], ".config").write_text("# CONFIG_MODULES is not set\n", encoding="utf-8")
            elif "bzImage" in argv:
                o_arg = next(a for a in argv if a.startswith("O="))
                img = Path(o_arg.split("=", 1)[1], "arch/x86/boot/bzImage")
                img.parent.mkdir(parents=True, exist_ok=True)
                img.write_bytes(b"NOMOD-IMG")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with (
            mock.patch("bench.lib.kernel.subprocess.run", side_effect=fake_nomod),
            mock.patch("bench.lib.kernel.prepare_kernel_source", return_value=src_dir),
        ):
            r_nomod = resolve_bench_kernel(
                cfg_nomod,
                base_initramfs=None,
                release_kernel_image=rel_img,
                kernels_dir=self.root / "nomod_kernels",
                targets_file=targets_file,
                sdk_base_dir=sdk_base,
                env_dir=env_dir,
                host_machine="x86_64",
            )
        self.assertIsNone(r_nomod.modules_dir)
        self.assertFalse(any("modules_install" in c for c in calls))

    def test_negative_cases_missing_cross_sdk_arch_mismatch_and_failed_make(self) -> None:
        """Missing cross SDK mentions ./bench-add; arch mismatch & missing path image fail cleanly."""
        from bench.lib.kernel import resolve_bench_kernel, resolve_target_toolchain

        targets_file, _sdk_base, env_dir = self._create_fake_targets_and_sdk()
        empty_sdk = self.root / "empty_sdk"
        empty_sdk.mkdir()

        # Missing arm64 cross SDK on x86_64 host
        cfg_arm = self._make_cfg(arch="aarch64", target="armsr_armv8")
        with self.assertRaises(FileNotFoundError) as ctx:
            resolve_target_toolchain(
                cfg_arm,
                targets_file=targets_file,
                sdk_base_dir=empty_sdk,
                env_dir=env_dir,
                host_machine="x86_64",
            )
        self.assertIn("./bench-add armsr_armv8", str(ctx.exception))

        # Arch mismatch between router.arch and targets.toml linux_arch
        cfg_mismatch = self._make_cfg(arch="aarch64", target="x86_64")
        with self.assertRaises(ValueError):
            resolve_target_toolchain(
                cfg_mismatch,
                targets_file=targets_file,
                sdk_base_dir=empty_sdk,
                env_dir=env_dir,
                host_machine="x86_64",
            )

        # Missing path image
        cfg_bad_path = self._make_cfg(source="path", image=self.root / "nope.bin")
        with self.assertRaises(FileNotFoundError):
            resolve_bench_kernel(cfg_bad_path, base_initramfs=None, release_kernel_image=self.root / "u.bin")

        # Failed make leaves no kernel.bin
        frag = self.root / "f.fragment"
        frag.write_text("CONFIG_RD_GZIP=y\n", encoding="utf-8")
        src_dir = self.root / "src/linux-6.6.144"
        (src_dir / "scripts/kconfig").mkdir(parents=True, exist_ok=True)
        (src_dir / "Makefile").write_text("# fake\n", encoding="utf-8")
        (src_dir / "scripts/kconfig/merge_config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        cfg_fail = self._make_cfg(version="6.6.144", fragments=(frag,), options=())
        kdir = self.root / "fail_kernels"

        def fail_on_bzimage(cmd, **_kwargs):
            argv = [str(c) for c in cmd]
            if "bzImage" in argv:
                raise subprocess.CalledProcessError(2, argv)
            if "kernelrelease" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="6.6.144\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with (
            mock.patch("bench.lib.kernel.subprocess.run", side_effect=fail_on_bzimage),
            mock.patch("bench.lib.kernel.prepare_kernel_source", return_value=src_dir),
        ):
            with self.assertRaises(RuntimeError):
                resolve_bench_kernel(
                    cfg_fail,
                    base_initramfs=None,
                    release_kernel_image=self.root / "u.bin",
                    kernels_dir=kdir,
                    targets_file=targets_file,
                    sdk_base_dir=empty_sdk,
                    env_dir=env_dir,
                    host_machine="x86_64",
                )
        self.assertEqual(list(kdir.rglob("kernel.bin")), [])


if __name__ == "__main__":
    unittest.main()
