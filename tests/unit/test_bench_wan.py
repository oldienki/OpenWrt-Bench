"""Triad unit tests for bench/lib/wan.py."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestBenchWan(unittest.TestCase):
    def _make_controller(self):
        from bench.lib.compose import compute_layout
        from bench.lib.config import load_bench_config
        from bench.lib.wan import WanController

        cfg = load_bench_config("qemu-x86_64")
        return WanController(compute_layout(cfg))

    def test_happy_path_internet_link_and_netem_commands(self) -> None:
        """Dispatches docker exec commands sourcing /run/wan-gw.env for internet, link, and netem."""
        ctrl = self._make_controller()
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("bench.lib.wan.subprocess.run", side_effect=fake_run):
            ctrl.set_internet(True)
            ctrl.set_internet(False)
            ctrl.set_link(False)
            ctrl.set_link(True)
            ctrl.set_netem(["delay", "50ms", "loss", "1%"])
            ctrl.clear_netem()

        self.assertEqual(len(calls), 6)
        self.assertIn("MASQUERADE", calls[0][5])
        self.assertIn("-j DROP", calls[1][5])
        self.assertIn("down", calls[2][5])
        self.assertIn("up", calls[3][5])
        self.assertEqual(calls[4][-4:], ["delay", "50ms", "loss", "1%"])
        self.assertIn("tc qdisc del", calls[5][5])

    def test_edge_case_clear_netem_ignores_absent_qdisc(self) -> None:
        """clear_netem uses '|| true' so repeated clears succeed cleanly."""
        ctrl = self._make_controller()
        with mock.patch(
            "bench.lib.wan.subprocess.run",
            return_value=subprocess.CompletedProcess(["docker"], 0, "", ""),
        ) as m:
            ctrl.clear_netem()
        script = m.call_args[0][0][5]
        self.assertIn("|| true", script)

    def test_negative_cases_empty_netem_and_docker_exec_failure(self) -> None:
        """Empty netem raises ValueError; non-zero docker exec raises RuntimeError."""
        ctrl = self._make_controller()
        with self.assertRaises(ValueError):
            ctrl.set_netem([])

        with mock.patch(
            "bench.lib.wan.subprocess.run",
            return_value=subprocess.CompletedProcess(["docker"], 1, "", "container not running"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                ctrl.set_link(False)
            self.assertIn("container not running", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
