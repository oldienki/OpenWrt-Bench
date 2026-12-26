"""Tier 3 live E2E integration tests driving bench/bench-ctl end-to-end."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_CTL = REPO_ROOT / "bench/bench-ctl"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_IPV4_RE = re.compile(r"inet\s+(\d+\.\d+\.\d+\.\d+)/")
_PING_AVG_RE = re.compile(r"min/avg/max(?:/mdev)?\s*=\s*[\d.]+/([\d.]+)/")


def _run_ctl(*args: str, timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(BENCH_CTL), "-c", "qemu-x86_64", *args],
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
        res = _run_ctl("exec", node, "ip", "-4", "-o", "addr", "show")
        last_out = res.stdout + res.stderr
        if res.returncode == 0:
            for m in _IPV4_RE.finditer(res.stdout):
                ip = m.group(1)
                if ip.startswith(prefix):
                    return ip
        time.sleep(1.0)
    raise AssertionError(f"Node '{node}' did not obtain an IPv4 starting with '{prefix}' within {timeout}s:\n{last_out}")


def _measure_ping_avg_ms(node: str, target_ip: str, count: int = 4) -> float:
    res = _run_ctl("exec", node, "ping", "-c", str(count), "-W", "2", target_ip)
    if res.returncode != 0:
        raise AssertionError(f"ping from {node} to {target_ip} failed:\n{res.stdout}\n{res.stderr}")
    m = _PING_AVG_RE.search(res.stdout)
    if not m:
        raise AssertionError(f"Could not parse ping avg RTT from output:\n{res.stdout}")
    return float(m.group(1))


@unittest.skipUnless(
    os.environ.get("BENCH_INTEGRATION") == "1",
    "Set BENCH_INTEGRATION=1 to run live bench-ctl E2E integration tests.",
)
class TestBenchCtlE2E(unittest.TestCase):
    def test_full_bench_lifecycle_ssh_tunnel_routing_firewall_wan_and_teardown(self) -> None:
        """Full E2E: up, status, SSH, port tunnel, DHCP, NAT, firewall, netem, internet off/on, down."""
        from bench.lib import BENCH_RUN_DIR
        from bench.lib.compose import compute_layout
        from bench.lib.config import load_bench_config
        from bench.lib.drivers import create_driver
        from bench.lib.images import BenchArtifacts
        from bench.lib.tunnel import SshTunnelProvider

        cfg = load_bench_config("qemu-x86_64")
        layout = compute_layout(cfg)
        run_dir = BENCH_RUN_DIR / cfg.name

        try:
            # 1. bench-ctl up
            up_res = _run_ctl("up", timeout=240.0)
            self.assertEqual(up_res.returncode, 0, f"bench-ctl up failed:\n{up_res.stdout}\n{up_res.stderr}")

            # 2. bench-ctl status
            st_res = _run_ctl("status")
            self.assertEqual(st_res.returncode, 0, st_res.stderr)
            self.assertIn("Profile    : qemu-x86_64", st_res.stdout)
            self.assertIn("Router     : running", st_res.stdout)
            self.assertIn("Tunnels    : active", st_res.stdout)

            # 3. bench-ctl ssh uname -a (key auth)
            ssh_res = _run_ctl("ssh", "uname", "-a")
            self.assertEqual(ssh_res.returncode, 0, f"SSH failed:\n{ssh_res.stdout}\n{ssh_res.stderr}")
            self.assertIn("Linux", ssh_res.stdout)

            # 4. SSH local tunnel (127.0.0.1:9100 -> router 127.0.0.1:9100 via uhttpd)
            start_uhttpd = _run_ctl(
                "ssh",
                "mkdir -p /tmp/bench-test && printf 'pong-from-openwrt' > /tmp/bench-test/ping "
                "&& /usr/sbin/uhttpd -p 127.0.0.1:9100 -h /tmp/bench-test </dev/null >/dev/null 2>&1",
            )
            self.assertEqual(start_uhttpd.returncode, 0, start_uhttpd.stderr)

            body = ""
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen("http://127.0.0.1:9100/ping", timeout=2.0) as resp:
                        body = resp.read().decode("utf-8")
                        break
                except OSError:
                    time.sleep(0.5)
            self.assertEqual(body, "pong-from-openwrt")

            # 5. DHCP leases on lan1, lan2, wan1 and router WAN IP
            lan1_ip = _wait_node_ipv4("lan1", "192.168.1.")
            lan2_ip = _wait_node_ipv4("lan2", "192.168.1.")
            wan1_ip = _wait_node_ipv4("wan1", "10.20.0.")
            router_wan_ip = _wait_node_ipv4("router", "10.20.0.")

            # 6. LAN <-> LAN connectivity
            p_lan = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", lan2_ip)
            self.assertEqual(p_lan.returncode, 0, f"lan1 -> lan2 ping failed:\n{p_lan.stdout}\n{p_lan.stderr}")

            # 7. LAN -> WAN through OpenWrt NAT
            p_nat = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", wan1_ip)
            self.assertEqual(p_nat.returncode, 0, f"lan1 -> wan1 NAT ping failed:\n{p_nat.stdout}\n{p_nat.stderr}")

            # 8. Negative firewall check: unsolicited wan1 -> lan1 (even with route via router WAN) is blocked
            route_res = _run_ctl("exec", "wan1", "ip", "route", "replace", "192.168.1.0/24", "via", router_wan_ip)
            self.assertEqual(route_res.returncode, 0, route_res.stderr)
            p_fw_lan = _run_ctl("exec", "wan1", "ping", "-c", "1", "-W", "1", lan1_ip)
            self.assertNotEqual(p_fw_lan.returncode, 0, "Expected OpenWrt WAN firewall to block wan1 -> lan1!")
            p_fw_ssh = _run_ctl("exec", "wan1", "nc", "-z", "-w", "1", router_wan_ip, "22")
            self.assertNotEqual(p_fw_ssh.returncode, 0, "Expected OpenWrt WAN firewall to block wan1 -> router:22!")

            # 9. wan netem delay 50ms increases RTT from lan1 to wan-gw (10.20.0.1), clear restores it
            base_rtt = _measure_ping_avg_ms("lan1", "10.20.0.1", count=3)
            netem_on = _run_ctl("wan", "netem", "delay", "50ms")
            self.assertEqual(netem_on.returncode, 0, netem_on.stderr)
            delayed_rtt = _measure_ping_avg_ms("lan1", "10.20.0.1", count=4)
            self.assertGreater(
                delayed_rtt,
                base_rtt + 35.0,
                f"Expected netem delay 50ms to increase RTT (base={base_rtt:.2f}ms, delayed={delayed_rtt:.2f}ms)",
            )

            netem_clear = _run_ctl("wan", "netem", "clear")
            self.assertEqual(netem_clear.returncode, 0, netem_clear.stderr)
            cleared_rtt = _measure_ping_avg_ms("lan1", "10.20.0.1", count=3)
            self.assertLess(
                cleared_rtt,
                base_rtt + 25.0,
                f"Expected cleared netem RTT to drop back near baseline (base={base_rtt:.2f}ms, cleared={cleared_rtt:.2f}ms)",
            )

            # 10. wan internet off blocks forwarding through wan-gw uplink while keeping lan1 -> wan1 alive
            gw_route = _run_ctl("exec", "wan-gw", "sh", "-c", "ip route show default | awk '{print $3; exit}'")
            self.assertEqual(gw_route.returncode, 0, gw_route.stderr)
            uplink_gw_ip = gw_route.stdout.strip()
            self.assertTrue(uplink_gw_ip, "wan-gw has no default uplink gateway")

            p_up_on = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", uplink_gw_ip)
            self.assertEqual(p_up_on.returncode, 0, f"Expected lan1 -> wan-gw uplink ({uplink_gw_ip}) to succeed")

            inet_off = _run_ctl("wan", "internet", "off")
            self.assertEqual(inet_off.returncode, 0, inet_off.stderr)

            p_up_off = _run_ctl("exec", "lan1", "ping", "-c", "1", "-W", "1", uplink_gw_ip)
            self.assertNotEqual(p_up_off.returncode, 0, "Expected wan internet off to block outbound forwarding")

            p_local_wan = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", wan1_ip)
            self.assertEqual(p_local_wan.returncode, 0, "Expected lan1 -> wan1 to stay reachable when internet is off")

            inet_on = _run_ctl("wan", "internet", "on")
            self.assertEqual(inet_on.returncode, 0, inet_on.stderr)

            p_up_restored = _run_ctl("exec", "lan1", "ping", "-c", "2", "-W", "2", uplink_gw_ip)
            self.assertEqual(p_up_restored.returncode, 0, "Expected wan internet on to restore outbound forwarding")
        finally:
            down_res = _run_ctl("down", timeout=120.0)
            self.assertEqual(down_res.returncode, 0, f"bench-ctl down failed:\n{down_res.stdout}\n{down_res.stderr}")

        # 11. Verify clean teardown: zero leftover containers, networks, uart_mux, or ssh sockets
        ps_res = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={layout.project_name}"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(ps_res.stdout.strip(), "", f"Leftover containers: {ps_res.stdout}")

        net_res = subprocess.run(
            ["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={layout.project_name}"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(net_res.stdout.strip(), "", f"Leftover Docker networks: {net_res.stdout}")

        self.assertFalse((run_dir / "sock/mux.sock").exists())
        self.assertFalse((run_dir / "sock/uart-mux.pid").exists())

        placeholder = BenchArtifacts(
            version=cfg.router.openwrt_version,
            arch=cfg.router.arch,
            disk_fstype=cfg.router.disk_fstype,
            disk_image=Path(),
            kernel_image=Path(),
            base_initramfs=Path(),
        )
        drv = create_driver(cfg, run_dir, placeholder)
        tun = SshTunnelProvider(cfg, drv, run_dir)
        self.assertFalse(tun.control_socket.exists())
        self.assertFalse(tun.status().active)


if __name__ == "__main__":
    unittest.main()
