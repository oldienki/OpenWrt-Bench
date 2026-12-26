"""Abstract base interface for virtual (QEMU/Docker) and physical OpenWrt board drivers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class BoardDriver(ABC):
    """Unified control interface for virtual and physical OpenWrt routers."""

    @abstractmethod
    def prepare(self, *, rebuild_overlay: bool = True) -> None:
        """Prepare runtime files, TFTP payloads, snapshots, and topology manifests."""

    @abstractmethod
    def start(self) -> None:
        """Start the router, network topology, and UART multiplexer."""

    @abstractmethod
    def stop(self) -> None:
        """Stop the UART multiplexer, router, and network topology cleanly."""

    @abstractmethod
    def reset(self) -> None:
        """Trigger a hard reset of the router."""

    @abstractmethod
    def is_running(self) -> bool:
        """Return True if the router is currently running."""

    @abstractmethod
    def uart_backend_path(self) -> Path:
        """Return the raw UART backend path (Unix socket or /dev/ttyUSB*)."""

    @abstractmethod
    def mux_socket_path(self) -> Path:
        """Return the multiplexed UART Unix socket path."""

    @abstractmethod
    def uart_log_path(self) -> Path:
        """Return the UART log file path."""

    @abstractmethod
    def ssh_proxy_command(self) -> list[str] | None:
        """Return SSH ProxyCommand argv if transport traverses a container, or None for direct SSH."""

    @abstractmethod
    def router_mgmt_ip(self) -> str:
        """Return the router management IP address (control-LAN or LAN)."""

    @abstractmethod
    def tftp_server_ip(self) -> str:
        """Return the TFTP server IP address reachable from U-Boot."""
