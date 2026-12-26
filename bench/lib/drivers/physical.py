"""Skeleton BoardDriver for future physical OpenWrt hardware targets."""

from __future__ import annotations

from pathlib import Path

from bench.lib.compose import compute_layout
from bench.lib.config import BenchConfig
from bench.lib.drivers.base import BoardDriver


class PhysicalBoardDriver(BoardDriver):
    """Placeholder driver for physical routers (UART /dev/ttyUSB*, external power relay)."""

    def __init__(self, cfg: BenchConfig, run_dir: Path) -> None:
        self.cfg = cfg
        self.run_dir = Path(run_dir).resolve()
        self.layout = compute_layout(cfg)

    def prepare(self, *, rebuild_overlay: bool = True) -> None:
        raise NotImplementedError("PhysicalBoardDriver.prepare() is not implemented yet; see docs/SKETCH.md.")

    def start(self) -> None:
        raise NotImplementedError("PhysicalBoardDriver.start() is not implemented yet; see docs/SKETCH.md.")

    def stop(self) -> None:
        raise NotImplementedError("PhysicalBoardDriver.stop() is not implemented yet; see docs/SKETCH.md.")

    def reset(self) -> None:
        raise NotImplementedError("PhysicalBoardDriver.reset() is not implemented yet; see docs/SKETCH.md.")

    def is_running(self) -> bool:
        raise NotImplementedError("PhysicalBoardDriver.is_running() is not implemented yet; see docs/SKETCH.md.")

    def uart_backend_path(self) -> Path:
        raise NotImplementedError("PhysicalBoardDriver.uart_backend_path() is not implemented yet.")

    def mux_socket_path(self) -> Path:
        return self.run_dir / "sock/mux.sock"

    def uart_log_path(self) -> Path:
        return self.run_dir / "logs/uart.log"

    def ssh_proxy_command(self) -> list[str] | None:
        return None

    def router_mgmt_ip(self) -> str:
        return self.layout.router_mgmt_ip

    def tftp_server_ip(self) -> str:
        return self.layout.tftp_server_ip
