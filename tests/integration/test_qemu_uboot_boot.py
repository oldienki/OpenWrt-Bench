"""Tier 3 live integration tests: Docker + QEMU + U-Boot TFTP and disk boot (x86_64 & aarch64)."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@unittest.skipUnless(
    os.environ.get("BENCH_INTEGRATION") == "1",
    "Set BENCH_INTEGRATION=1 to run live Docker + QEMU + U-Boot integration tests.",
)
class TestQemuUBootBoot(unittest.TestCase):
    def _run_boot_cycle(self, profile_name: str, *, tftp_timeout: float, disk_timeout: float) -> None:
        from bench.lib.config import load_bench_config
        from bench.lib.drivers import create_driver
        from bench.lib.images import ensure_bench_artifacts
        from bench.lib.uart_mux import UartMuxClient
        from bench.lib.uboot import UBootController

        cfg = load_bench_config(profile_name)
        artifacts = ensure_bench_artifacts(cfg)
        base_disk_sha_before = _sha256(artifacts.disk_image)

        with tempfile.TemporaryDirectory(prefix=f"bench-it-{profile_name}-") as tmp:
            run_dir = Path(tmp)
            drv = create_driver(cfg, run_dir, artifacts)
            drv.prepare(rebuild_overlay=True)
            try:
                drv.start()
                self.assertTrue(drv.is_running())

                # 1. Boot initramfs + overlay over TFTP via U-Boot with concurrent console reader
                with (
                    UartMuxClient(drv.mux_socket_path()) as auto_client,
                    UartMuxClient(drv.mux_socket_path()) as observer_client,
                ):
                    uboot = UBootController(auto_client, cfg, drv.layout)  # type: ignore[attr-defined]
                    tftp_res = uboot.boot(boot_mode="tftp", timeout=tftp_timeout)
                    self.assertEqual(tftp_res.boot_mode, "tftp")
                    self.assertEqual(tftp_res.arch, cfg.router.arch)

                    # Confirm concurrent observer also received U-Boot/OpenWrt output
                    _, obs_data = observer_client.read_until([b"U-Boot"], timeout=5.0)
                    self.assertIn(b"U-Boot", obs_data)

                uart_log_text = drv.uart_log_path().read_text(encoding="utf-8", errors="replace")
                self.assertIn("bench-agent: ready", uart_log_text)

                # 2. QMP hard reset -> boot base SquashFS disk image via U-Boot
                with UartMuxClient(drv.mux_socket_path()) as disk_client:
                    drv.reset()
                    uboot_disk = UBootController(disk_client, cfg, drv.layout)  # type: ignore[attr-defined]
                    disk_res = uboot_disk.boot(boot_mode="disk", timeout=disk_timeout)
                    self.assertEqual(disk_res.boot_mode, "disk")
            finally:
                drv.stop()

            # 3. Verify clean teardown & immutable base disk
            self.assertFalse(drv.is_running())
            self.assertEqual(_sha256(artifacts.disk_image), base_disk_sha_before)
            ps = subprocess.run(
                ["docker", "ps", "-a", "--filter", f"name=openwrt-bench-{cfg.name}", "--format", "{{.Names}}"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(ps.stdout.strip(), "", f"Leftover containers: {ps.stdout}")

    def test_x86_64_tftp_and_disk_boot(self) -> None:
        self._run_boot_cycle("qemu-x86_64", tftp_timeout=90.0, disk_timeout=90.0)

    def test_aarch64_tftp_and_disk_boot(self) -> None:
        self._run_boot_cycle("qemu-aarch64", tftp_timeout=180.0, disk_timeout=180.0)


if __name__ == "__main__":
    unittest.main()
