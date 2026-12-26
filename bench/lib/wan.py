"""Runtime WAN link, outbound internet NAT, and tc netem controller for wan-gw."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence

from bench.lib.compose import ComposeLayout


class WanController:
    """Control wan-gw outbound internet, WAN link state, and tc netem impairments."""

    def __init__(self, layout: ComposeLayout) -> None:
        self.layout = layout

    def _exec(self, script: str, extra_args: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
        cmd = [
            "docker",
            "exec",
            self.layout.wan_gw_container_name,
            "sh",
            "-ec",
            script,
            "--",
            *extra_args,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"wan-gw command failed (exit {res.returncode}): {err}")
        return res

    def set_internet(self, enabled: bool) -> None:
        """Toggle outbound internet NAT and forwarding on wan-gw while preserving local WAN L2."""
        if enabled:
            script = (
                ". /run/wan-gw.env; "
                '[ -n "$UPLINK_IFACE" ] || { echo "No uplink interface" >&2; exit 1; }; '
                "iptables -t nat -F BENCH_NAT; "
                "iptables -F BENCH_INTERNET; "
                'iptables -t nat -A BENCH_NAT -o "$UPLINK_IFACE" -j MASQUERADE; '
                'iptables -A BENCH_INTERNET -i "$WAN_IFACE" -o "$UPLINK_IFACE" -j ACCEPT; '
                'iptables -A BENCH_INTERNET -i "$UPLINK_IFACE" -o "$WAN_IFACE" '
                "-m state --state RELATED,ESTABLISHED -j ACCEPT"
            )
        else:
            script = (
                ". /run/wan-gw.env; "
                "iptables -t nat -F BENCH_NAT; "
                "iptables -F BENCH_INTERNET; "
                '[ -n "$UPLINK_IFACE" ] && iptables -A BENCH_INTERNET -i "$WAN_IFACE" -o "$UPLINK_IFACE" -j DROP || true'
            )
        self._exec(script)

    def set_link(self, up: bool) -> None:
        """Bring WAN_IFACE inside wan-gw up or down to simulate WAN link loss."""
        state = "up" if up else "down"
        script = f'. /run/wan-gw.env; ip link set dev "$WAN_IFACE" {state}'
        self._exec(script)

    def set_netem(self, args: Sequence[str]) -> None:
        """Apply tc netem impairment parameters (e.g. ['delay', '50ms', 'loss', '1%'])."""
        clean = [a for a in args if a]
        if not clean:
            raise ValueError("tc netem arguments must not be empty.")
        script = '. /run/wan-gw.env; tc qdisc replace dev "$WAN_IFACE" root netem "$@"'
        self._exec(script, extra_args=clean)

    def clear_netem(self) -> None:
        """Remove root netem qdisc from WAN_IFACE (succeeds cleanly if already absent)."""
        script = '. /run/wan-gw.env; tc qdisc del dev "$WAN_IFACE" root 2>/dev/null || true'
        self._exec(script)
