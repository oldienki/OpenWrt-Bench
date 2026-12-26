"""Triad unit tests for bench/lib/uboot.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeMuxClient:
    """In-memory scripted UART client simulating U-Boot prompt and OpenWrt boot output."""

    def __init__(self, responses: dict[str, bytes], initial: bytes = b"Hit any key to stop autoboot:  5\r\n") -> None:
        self._buf = bytearray(initial)
        self._responses = responses
        self.sent: list[bytes] = []

    def send(self, data: bytes) -> None:
        self.sent.append(data)
        if data in (b"\n", b"\r", b"\r\n"):
            self._buf.extend(b"\r\n=> ")

    def send_line(self, line: str) -> None:
        self.sent.append((line + "\n").encode("utf-8"))
        for prefix, reply in self._responses.items():
            if line.startswith(prefix):
                self._buf.extend(reply)
                return
        self._buf.extend(b"\r\n=> ")

    def read_until(self, patterns, timeout: float = 10.0):
        raw = bytes(self._buf)
        for idx, pat in enumerate(patterns):
            if isinstance(pat, bytes):
                pos = raw.find(pat)
                if pos != -1:
                    end = pos + len(pat)
                    out = bytes(self._buf[:end])
                    del self._buf[:end]
                    return idx, out
            else:
                m = pat.search(raw)
                if m is not None:
                    out = bytes(self._buf[: m.end()])
                    del self._buf[: m.end()]
                    return idx, out
        raise TimeoutError(f"Pattern not found in fake UART buffer: {raw!r}")


class TestBenchUBoot(unittest.TestCase):
    def _make_cfg(self, *, arch: str, boot_mode: str = "tftp", control_lan: bool = True):
        from bench.lib.config import BenchConfig, OverlayConfig, RouterConfig, TopologyConfig

        return BenchConfig(
            name=f"test-{arch}",
            source_path=Path("/tmp/test.toml"),
            router=RouterConfig(
                driver="qemu-docker",
                arch=arch,  # type: ignore[arg-type]
                openwrt_version="24.10.8",
                boot_mode=boot_mode,  # type: ignore[arg-type]
                disk_fstype="squashfs",
                ram_mb=512,
                cpus=2,
                kvm="auto",
                control_lan=control_lan,
                ctrl_ip="10.99.0.2",
                ctrl_netmask="255.255.255.0",
            ),
            overlay=OverlayConfig(None, None, (), ()),
            topology=TopologyConfig(True, "", ("lan1",), ("wan1",), subnet_index=0),
            tunnels=(),
        )

    def test_happy_path_tftp_boot_x86_64_and_aarch64(self) -> None:
        """Intercepts autoboot, discovers eth2 via net list, loads kernel+initramfs via TFTP, runs zboot/booti."""
        from bench.lib.compose import compute_layout
        from bench.lib.uboot import UBootController

        cases = (
            (
                "x86_64",
                "zboot ",
                b"\r\neth0 : virtio-net#0 52:54:00:12:34:56 active\r\neth1 : virtio-net#1 52:54:00:12:34:57\r\neth2 : virtio-net#2 52:54:00:12:34:58\r\n=> ",
                "virtio-net#2",
            ),
            (
                "aarch64",
                "booti ",
                b"\r\neth0 : virtio-net#32 52:54:00:12:34:56 active\r\neth1 : virtio-net#33 52:54:00:12:34:57\r\neth2 : virtio-net#34 52:54:00:12:34:58\r\n=> ",
                "virtio-net#34",
            ),
        )
        for arch, expected_cmd, net_list_out, expected_ethact in cases:
            with self.subTest(arch=arch):
                cfg = self._make_cfg(arch=arch, boot_mode="tftp", control_lan=True)
                layout = compute_layout(cfg)
                client = _FakeMuxClient(
                    responses={
                        "net list": net_list_out,
                        "tftpboot ": b"\r\nBytes transferred = 123456 (1e240 hex)\r\n=> ",
                        "zboot ": b"\r\nStarting kernel ...\r\nbench-agent: ready\r\n",
                        "booti ": b"\r\nStarting kernel ...\r\nbench-agent: ready\r\n",
                    }
                )
                ctrl = UBootController(client, cfg, layout)  # type: ignore[arg-type]
                res = ctrl.boot(timeout=5.0)
                self.assertEqual(res.boot_mode, "tftp")
                self.assertEqual(res.arch, arch)
                self.assertEqual(res.ready_marker, "bench-agent: ready")

                sent_text = b"".join(client.sent).decode("utf-8")
                self.assertIn(f"setenv ethact {expected_ethact}", sent_text)
                self.assertIn("setenv ipaddr 10.99.0.2", sent_text)
                self.assertIn("setenv serverip 10.99.0.1", sent_text)
                self.assertIn(expected_cmd, sent_text)

    def test_edge_cases_no_control_lan_and_disk_boot(self) -> None:
        """control_lan=false selects eth0; boot_mode=disk uses load+zboot on x86_64 and boot on aarch64."""
        from bench.lib.compose import compute_layout
        from bench.lib.uboot import UBootController

        cfg_no_ctrl = self._make_cfg(arch="aarch64", boot_mode="tftp", control_lan=False)
        client_no_ctrl = _FakeMuxClient(
            responses={
                "net list": b"\r\neth0 : virtio-net#32 52:54:00:12:34:56 active\r\neth1 : virtio-net#33 52:54:00:12:34:57\r\n=> ",
                "tftpboot ": b"\r\nBytes transferred = 1000 (3e8 hex)\r\n=> ",
                "booti ": b"\r\nbench-agent: ready\r\n",
            }
        )
        UBootController(client_no_ctrl, cfg_no_ctrl, compute_layout(cfg_no_ctrl)).boot(timeout=5.0)  # type: ignore[arg-type]
        sent_text = b"".join(client_no_ctrl.sent).decode("utf-8")
        self.assertIn("setenv ethact virtio-net#32", sent_text)
        self.assertIn("setenv ipaddr 192.168.1.1", sent_text)
        self.assertIn("setenv serverip 192.168.1.2", sent_text)

        cfg_disk_x86 = self._make_cfg(arch="x86_64", boot_mode="disk", control_lan=True)
        client_disk_x86 = _FakeMuxClient(
            responses={
                "load virtio 0:1": b"\r\n6123456 bytes read in 12 ms\r\n=> ",
                "zboot ": b"\r\nOpenWrt 24.10.8\r\nPlease press Enter to activate this console.\r\n",
            }
        )
        res_disk = UBootController(client_disk_x86, cfg_disk_x86, compute_layout(cfg_disk_x86)).boot(timeout=5.0)  # type: ignore[arg-type]
        self.assertEqual(res_disk.boot_mode, "disk")
        self.assertIn("Please press Enter", res_disk.ready_marker)

        cfg_disk_arm = self._make_cfg(arch="aarch64", boot_mode="disk", control_lan=True)
        client_disk_arm = _FakeMuxClient(
            responses={
                "boot": b"\r\nOpenWrt 24.10.8\r\nPlease press Enter to activate this console.\r\n",
            }
        )
        res_arm = UBootController(client_disk_arm, cfg_disk_arm, compute_layout(cfg_disk_arm)).boot(timeout=5.0)  # type: ignore[arg-type]
        self.assertEqual(res_arm.boot_mode, "disk")

    def test_negative_cases_tftp_error_and_missing_prompt_raise_uboot_error(self) -> None:
        """TFTP failure or missing autoboot prompt raises UBootError with diagnostic context."""
        from bench.lib.compose import compute_layout
        from bench.lib.uboot import UBootController, UBootError

        cfg = self._make_cfg(arch="x86_64", boot_mode="tftp", control_lan=True)
        client_tftp_err = _FakeMuxClient(
            responses={
                "net list": b"\r\neth0 : virtio-net#0 52:54:00:12:34:56\r\neth2 : virtio-net#2 52:54:00:12:34:58\r\n=> ",
                "tftpboot ": b"\r\nTFTP error: 'File not found' (1)\r\n=> ",
            }
        )
        with self.assertRaises(UBootError) as ctx:
            UBootController(client_tftp_err, cfg, compute_layout(cfg)).boot(timeout=5.0)  # type: ignore[arg-type]
        self.assertIn("TFTP", str(ctx.exception))

        client_hang = _FakeMuxClient(responses={}, initial=b"silent-boot-hang")
        with self.assertRaises(UBootError):
            UBootController(client_hang, cfg, compute_layout(cfg)).boot(timeout=0.5)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
