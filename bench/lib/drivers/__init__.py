"""BoardDriver factory selecting virtual (QEMU/Docker) or physical router backends."""

from __future__ import annotations

from pathlib import Path

from bench.lib.config import BenchConfig
from bench.lib.drivers.base import BoardDriver
from bench.lib.drivers.physical import PhysicalBoardDriver
from bench.lib.drivers.qemu_docker import QemuDockerDriver
from bench.lib.images import BenchArtifacts


def create_driver(
    cfg: BenchConfig,
    run_dir: Path,
    artifacts: BenchArtifacts | None = None,
) -> BoardDriver:
    """Instantiate the configured BoardDriver for cfg.router.driver."""
    if cfg.router.driver == "qemu-docker":
        if artifacts is None:
            raise ValueError("QemuDockerDriver requires prepared BenchArtifacts.")
        return QemuDockerDriver(cfg, run_dir, artifacts)
    if cfg.router.driver == "physical":
        return PhysicalBoardDriver(cfg, run_dir)
    raise ValueError(f"Unsupported router driver: '{cfg.router.driver}'")
