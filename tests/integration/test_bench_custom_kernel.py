"""Tier 3 live E2E test: build and boot a custom kernel with injected .ko modules."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_CTL = REPO_ROOT / "bench/bench-ctl"
PROFILE = "qemu-x86_64-custom-kernel"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_IPV4_RE = re.compile(r"inet\s+(\d+\.\d+\.\d+\.\d+)/")


def _run_ctl(*args: str, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(BENCH_CTL), "-c", PROFILE, *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _wait_node_ipv4(node: str, prefix: str, *, timeout: float = 25.0) -> str:
    deadline = time.monotonic() + timeout
    last_out = ""
    while time.monotonic() < deadline:
        res = _run_ctl("exec", node, "ip", "-4", "-o", "addr", "show", timeout=30.0)
        last_out = res.stdout + res.stderr
        if res.returncode == 0:
            for m in _IPV4_RE.finditer(res.stdout):
                if m.group(1).startswith(prefix):
                    return m.group(1)
        time.sleep(1.0)
    raise AssertionError(f"Node '{node}' did not obtain IPv4 '{prefix}*' within {timeout}s:\n{last_out}")


@unittest.skipUnless(
    os.environ.get("BENCH_INTEGRATION") == "1",
    "Set BENCH_INTEGRATION=1 to run live custom kernel build & boot E2E tests.",
)
class TestBenchCustomKernelE2E(unittest.TestCase):
    def test_build_and_boot_custom_kernel_with_autoloaded_module(self) -> None:
        """Builds custom kernel + dummy.ko, verifies cache hit, boots via U-Boot TFTP, checks lsmod & NAT/fw4."""
        from bench.lib.compose import compute_layout
        from bench.lib.config import load_bench_config

        cfg = load_bench_config(PROFILE)
        layout = compute_layout(cfg)

        # 1. Inspect kernel info offline
        info_res = _run_ctl("kernel", "info", timeout=30.0)
        self.assertEqual(info_res.returncode, 0, info_res.stderr)
        self.assertIn("Source       : build", info_res.stdout)
        self.assertIn("Target       : x86_64", info_res.stdout)

        # 2. Build custom kernel & modules (first run compiles; second run hits cache)
        build_res = _run_ctl("kernel", "build", timeout=600.0)
        self.assertEqual(build_res.returncode, 0, f"kernel build failed:\n{build_res.stdout}\n{build_res.stderr}")
        self.assertIn("Kernel ready:", build_res.stdout)

        cached_res = _run_ctl("kernel", "build", timeout=60.0)
        self.assertEqual(cached_res.returncode, 0, cached_res.stderr)
        self.assertIn("Reusing cached custom kernel:", cached_res.stdout)

        try:
            # 3. Boot router with custom kernel + injected modules
            up_res = _run_ctl("up", timeout=240.0)
            self.assertEqual(up_res.returncode, 0, f"bench-ctl up failed:\n{up_res.stdout}\n{up_res.stderr}")

            # 4. Verify uname -r, autoloaded dummy module, functional dummy0 interface, and no build/source symlinks
            uname_res = _run_ctl("ssh", "uname -r", timeout=30.0)
            self.assertEqual(uname_res.returncode, 0, uname_res.stderr)
            krel = uname_res.stdout.strip()
            self.assertRegex(krel, r"^6\.6\.\d+$")

            lsmod_res = _run_ctl("ssh", "lsmod", timeout=30.0)
            self.assertEqual(lsmod_res.returncode, 0, lsmod_res.stderr)
            self.assertRegex(lsmod_res.stdout, r"(?m)^dummy\s+", f"dummy module not autoloaded:\n{lsmod_res.stdout}")

            dummy_if = _run_ctl(
                "ssh",
                "ip link show dummy0 && ip link add benchdummy0 type dummy "
                "&& ip link set benchdummy0 up && ip link show benchdummy0",
                timeout=30.0,
            )
            self.assertEqual(dummy_if.returncode, 0, f"benchdummy0 creation failed:\n{dummy_if.stdout}\n{dummy_if.stderr}")
            self.assertIn("benchdummy0", dummy_if.stdout)

            no_symlinks = _run_ctl(
                "ssh",
                f"test ! -e /lib/modules/{krel}/build && test ! -e /lib/modules/{krel}/source",
                timeout=30.0,
            )
            self.assertEqual(no_symlinks.returncode, 0, "Host build/source symlinks leaked into initramfs!")

            # 5. Verify OpenWrt networking (DHCP, LAN->LAN, LAN->WAN NAT, WAN firewall isolation) on custom kernel
            lan1_ip = _wait_node_ipv4("lan1", "192.168.1.")
            lan2_ip = _wait_node_ipv4("lan2", "192.168.1.")
            wan1_ip = _wait_node_ipv4("wan1", "10.20.0.")
            router_wan_ip = _wait_node_ipv4("router", "10.20.0.")

            p_lan = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", lan2_ip, timeout=30.0)
            self.assertEqual(p_lan.returncode, 0, f"lan1 -> lan2 failed:\n{p_lan.stdout}\n{p_lan.stderr}")

            p_nat = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", wan1_ip, timeout=30.0)
            self.assertEqual(p_nat.returncode, 0, f"lan1 -> wan1 NAT failed:\n{p_nat.stdout}\n{p_nat.stderr}")

            _run_ctl("exec", "wan1", "ip", "route", "replace", "192.168.1.0/24", "via", router_wan_ip, timeout=30.0)
            p_fw = _run_ctl("exec", "wan1", "ping", "-c", "1", "-W", "1", lan1_ip, timeout=30.0)
            self.assertNotEqual(p_fw.returncode, 0, "Expected OpenWrt fw4 firewall to block wan1 -> lan1!")
        finally:
            down_res = _run_ctl("down", timeout=120.0)
            self.assertEqual(down_res.returncode, 0, f"bench-ctl down failed:\n{down_res.stdout}\n{down_res.stderr}")

        ps_res = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={layout.project_name}"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(ps_res.stdout.strip(), "", f"Leftover containers: {ps_res.stdout}")


if __name__ == "__main__":
    unittest.main()
