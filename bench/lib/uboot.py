"""U-Boot UART automation controller for TFTP initramfs and disk boots."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from bench.lib.compose import ComposeLayout
from bench.lib.config import BenchConfig
from bench.lib.uart_mux import UartMuxClient

UBOOT_PROMPT = b"=> "
AUTOBOOT_PATTERNS = (
    b"Hit any key to stop autoboot",
    UBOOT_PROMPT,
)
TFTP_READY_PATTERNS = (
    b"bench-agent: ready",
)
DISK_READY_PATTERNS = (
    b"procd: - init complete -",
    b"Please press Enter to activate this console.",
)
TFTP_RESULT_PATTERNS = (
    b"Bytes transferred =",
    b"TFTP error:",
    b"Retry count exceeded",
    b"Abort",
    b"No ethernet found",
)
_NET_LIST_RE = re.compile(r"^(eth\d+)\s*:\s*(\S+)", re.MULTILINE)


class UBootError(RuntimeError):
    """Raised when U-Boot prompt interception, TFTP transfer, or Linux boot fails."""


@dataclass(frozen=True)
class UBootBootResult:
    boot_mode: str
    arch: str
    ready_marker: str
    elapsed_seconds: float


class UBootController:
    """Drive U-Boot over a multiplexed UART client to boot OpenWrt via TFTP or disk."""

    def __init__(
        self,
        client: UartMuxClient,
        cfg: BenchConfig,
        layout: ComposeLayout,
    ) -> None:
        self.client = client
        self.cfg = cfg
        self.layout = layout

    def interrupt_autoboot(self, timeout: float = 45.0) -> None:
        """Wait for U-Boot autoboot banner and stop at the '=> ' prompt."""
        try:
            idx, _ = self.client.read_until(AUTOBOOT_PATTERNS, timeout=timeout)
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"Failed waiting for U-Boot autoboot prompt: {exc}") from exc

        if idx == 1:
            return

        # Send newline to stop autoboot and wait for prompt
        self.client.send(b"\n")
        try:
            self.client.read_until([UBOOT_PROMPT], timeout=min(timeout, 10.0))
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"Failed stopping U-Boot autoboot at prompt: {exc}") from exc

    def _run_cmd(self, cmd: str, timeout: float = 15.0) -> bytes:
        self.client.send_line(cmd)
        try:
            _, out = self.client.read_until([UBOOT_PROMPT], timeout=timeout)
            return out
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"U-Boot command '{cmd}' failed waiting for prompt: {exc}") from exc

    def _discover_ethact(self, eth_alias: str) -> str:
        """Query U-Boot 'net list' and resolve the driver device name for eth0/eth2."""
        out = self._run_cmd("net list", timeout=15.0).decode("utf-8", errors="replace")
        mapping = {m.group(1): m.group(2) for m in _NET_LIST_RE.finditer(out)}
        if eth_alias not in mapping:
            raise UBootError(
                f"U-Boot 'net list' did not report '{eth_alias}'; discovered={mapping!r}, raw:\n{out}"
            )
        return mapping[eth_alias]

    def _tftp_load(self, addr: str, filename: str, timeout: float = 60.0) -> bytes:
        cmd = f"tftpboot {addr} {filename}"
        self.client.send_line(cmd)
        try:
            idx, out = self.client.read_until(TFTP_RESULT_PATTERNS, timeout=timeout)
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"U-Boot TFTP command '{cmd}' timed out: {exc}") from exc

        if idx != 0:
            text = out.decode("utf-8", errors="replace")
            raise UBootError(f"U-Boot TFTP transfer failed for '{filename}': {text}")

        try:
            _, tail = self.client.read_until([UBOOT_PROMPT], timeout=15.0)
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"U-Boot did not return to prompt after '{cmd}': {exc}") from exc
        return out + tail

    def _wait_openwrt_ready(self, patterns: tuple[bytes, ...], timeout: float) -> str:
        try:
            idx, _ = self.client.read_until(patterns, timeout=timeout)
        except (TimeoutError, EOFError) as exc:
            raise UBootError(f"OpenWrt did not reach ready state within {timeout}s: {exc}") from exc
        return patterns[idx].decode("ascii")

    def boot(self, *, boot_mode: str | None = None, timeout: float = 180.0) -> UBootBootResult:
        """Intercept U-Boot and boot either 'tftp' (kernel+initramfs) or 'disk' (base image)."""
        mode = boot_mode or self.cfg.router.boot_mode
        arch = self.cfg.router.arch
        started = time.monotonic()

        self.interrupt_autoboot(timeout=min(timeout, 45.0))

        if arch == "x86_64":
            self._run_cmd("pci enum")
            self._run_cmd("virtio scan")

        if mode == "disk":
            if arch == "x86_64":
                # Boot 64-bit OpenWrt bzImage directly from partition 1 of the VirtIO base disk
                load_out = self._run_cmd("load virtio 0:1 0x01000000 boot/vmlinuz", timeout=30.0)
                if b"bytes read" not in load_out:
                    raise UBootError(
                        f"Failed loading /boot/vmlinuz from virtio 0:1: {load_out.decode('utf-8', errors='replace')}"
                    )
                self._run_cmd('setenv bootargs "root=/dev/vda2 rootwait console=ttyS0,115200"')
                self.client.send_line("zboot 0x01000000")
            else:
                self.client.send_line("boot")
            remaining = max(15.0, timeout - (time.monotonic() - started))
            marker = self._wait_openwrt_ready(DISK_READY_PATTERNS, timeout=remaining)
            return UBootBootResult(
                boot_mode="disk",
                arch=arch,
                ready_marker=marker,
                elapsed_seconds=time.monotonic() - started,
            )

        if mode != "tftp":
            raise UBootError(f"Unsupported boot_mode: '{mode}'")

        eth_alias = "eth2" if self.cfg.router.control_lan else "eth0"
        ethact = self._discover_ethact(eth_alias)
        self._run_cmd(f"setenv ethact {ethact}")
        self._run_cmd(f"setenv ipaddr {self.layout.router_mgmt_ip}")
        self._run_cmd(f"setenv netmask {self.layout.router_mgmt_netmask}")
        self._run_cmd(f"setenv serverip {self.layout.tftp_server_ip}")

        if arch == "aarch64":
            self._tftp_load("0x40200000", "kernel.bin")
            self._tftp_load("0x44000000", "initramfs.cpio")
            self._run_cmd('setenv bootargs "console=ttyAMA0,115200"')
            self.client.send_line("booti 0x40200000 0x44000000:${filesize} ${fdtcontroladdr}")
        elif arch == "x86_64":
            self._tftp_load("0x01000000", "kernel.bin")
            self._tftp_load("0x04000000", "initramfs.cpio")
            self._run_cmd('setenv bootargs "console=ttyS0,115200"')
            self.client.send_line("zboot 0x01000000 - 0x04000000 ${filesize}")
        else:
            raise UBootError(f"Unsupported arch for U-Boot TFTP boot: '{arch}'")

        remaining = max(15.0, timeout - (time.monotonic() - started))
        marker = self._wait_openwrt_ready(TFTP_READY_PATTERNS, timeout=remaining)
        return UBootBootResult(
            boot_mode="tftp",
            arch=arch,
            ready_marker=marker,
            elapsed_seconds=time.monotonic() - started,
        )
