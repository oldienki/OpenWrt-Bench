"""Triad contract tests for generated env/<target>.sh scripts."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_bench_add():
    path = REPO_ROOT / "bench-add"
    loader = importlib.machinery.SourceFileLoader("bench_add_env_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestEnvScript(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bench_add = _load_bench_add()
        self.bench_add.ENV_DIR = self.root / "env"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _generate(self, target_name: str, rust_target: str = "x86_64-unknown-linux-musl") -> Path:
        return self.bench_add.write_env_script(
            target_name=target_name,
            version="24.10.8",
            rust_target=rust_target,
            cpu_cflags="-march=x86-64",
            linux_arch="x86_64",
            kernel_ver="6.6.144",
            sdk_dir=self.root / f"sdk/{target_name}",
            rootfs_dir=self.root / f"rootfs/{target_name}",
            kernel_image=self.root / f"kernels/{target_name}/bzImage",
            staging_dir=self.root / f"sdk/{target_name}/staging",
            toolchain_dir=self.root / f"sdk/{target_name}/toolchain",
            cross_prefix="x86_64-openwrt-linux-musl",
            cmake_file=self.root / f"cmake/{target_name}.cmake",
        )

    def test_happy_path_activate_and_deactivate(self) -> None:
        """Sourcing env/<target>.sh sets vars and openwrt_deactivate restores them."""
        env_file = self._generate("x86_64")
        text = env_file.read_text(encoding="utf-8")
        self.assertNotIn("eval ", text)

        syntax = subprocess.run(["bash", "-n", str(env_file)], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        cmd = (
            f'orig_path="$PATH"\n'
            f'source "{env_file}" >/dev/null\n'
            f'printf "ACTIVE=%s|%s|%s\\n" "$OPENWRT_TARGET_NAME" "$OPENWRT_PROMPT" "$CARGO_BUILD_TARGET"\n'
            f'openwrt_deactivate --silent\n'
            f'printf "RESTORED=%s|%s\\n" "${{OPENWRT_TARGET_NAME:-UNSET}}" "$([ "$PATH" = "$orig_path" ] && echo SAME || echo DIFF)"\n'
        )
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True)
        self.assertIn("ACTIVE=x86_64|24.10.8:x86_64/6.6.144|x86_64-unknown-linux-musl", res.stdout)
        self.assertIn("RESTORED=UNSET|SAME", res.stdout)

    def test_edge_case_special_chars_not_evaluated(self) -> None:
        """Pre-existing managed vars with quotes, $(), and backticks are preserved verbatim."""
        env_file = self._generate("x86_64")
        marker = self.root / "pwned"
        tricky_value = f'-O2 "quoted" $(touch {marker}) `touch {marker}` $HOME'

        env = os.environ.copy()
        env["TARGET_CFLAGS"] = tricky_value

        cmd = (
            f'source "{env_file}" >/dev/null\n'
            f'openwrt_deactivate --silent\n'
            f'printf "%s" "$TARGET_CFLAGS"\n'
        )
        res = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, check=True)
        self.assertFalse(marker.exists(), "Shell command inside pre-existing env var was executed!")
        self.assertEqual(res.stdout, tricky_value)

    def test_negative_resourcing_switches_targets_cleanly(self) -> None:
        """Sourcing a second target env script deactivates the first without leaking vars."""
        env_a = self._generate("x86_64", rust_target="x86_64-unknown-linux-musl")
        env_b = self._generate("flint2", rust_target="aarch64-unknown-linux-musl")

        cmd = (
            f'orig_path="$PATH"\n'
            f'source "{env_a}" >/dev/null\n'
            f'source "{env_b}" >/dev/null\n'
            f'printf "SECOND=%s|%s\\n" "$OPENWRT_TARGET_NAME" "${{CC_x86_64_unknown_linux_musl:-UNSET}}"\n'
            f'openwrt_deactivate --silent\n'
            f'printf "FINAL=%s|%s\\n" "${{OPENWRT_TARGET_NAME:-UNSET}}" "$([ "$PATH" = "$orig_path" ] && echo SAME || echo DIFF)"\n'
        )
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True)
        self.assertIn("SECOND=flint2|UNSET", res.stdout)
        self.assertIn("FINAL=UNSET|SAME", res.stdout)


if __name__ == "__main__":
    unittest.main()
