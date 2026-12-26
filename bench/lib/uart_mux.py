"""Single-threaded selectors-based UART multiplexer and client (stdlib only)."""

from __future__ import annotations

import argparse
import os
import re
import selectors
import signal
import socket
import stat
import sys
import termios
import threading
import time
import tty
from collections.abc import Sequence
from pathlib import Path

PatternType = bytes | re.Pattern[bytes]


class UartMuxServer:
    """Multiplex one UART backend (Unix socket or serial char device) to many Unix socket clients."""

    def __init__(
        self,
        backend_path: Path,
        mux_socket_path: Path,
        log_path: Path,
        *,
        connect_timeout: float = 30.0,
    ) -> None:
        self.backend_path = Path(backend_path)
        self.mux_socket_path = Path(mux_socket_path)
        self.log_path = Path(log_path)
        self.connect_timeout = connect_timeout

        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._backend_sock: socket.socket | None = None
        self._backend_fd: int | None = None
        self._server_sock: socket.socket | None = None
        self._clients: list[socket.socket] = []

    def wait_ready(self, timeout: float = 10.0) -> bool:
        return self._ready_event.wait(timeout)

    def stop(self) -> None:
        self._stop_event.set()

    def _connect_backend(self) -> tuple[int, bool]:
        """Connect to a Unix socket or open a character device, retrying until connect_timeout."""
        deadline = time.monotonic() + self.connect_timeout
        last_err: Exception | None = None
        while not self._stop_event.is_set() and time.monotonic() < deadline:
            if self.backend_path.exists():
                try:
                    st = self.backend_path.stat()
                    if stat.S_ISCHR(st.st_mode):
                        fd = os.open(str(self.backend_path), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                        self._backend_fd = fd
                        return fd, False
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.connect(str(self.backend_path))
                    sock.setblocking(False)
                    self._backend_sock = sock
                    return sock.fileno(), True
                except OSError as exc:
                    last_err = exc
            time.sleep(0.05)
        raise TimeoutError(f"Timed out connecting to UART backend {self.backend_path}: {last_err}")

    def _read_backend(self, is_sock: bool) -> bytes:
        if is_sock:
            assert self._backend_sock is not None
            return self._backend_sock.recv(4096)
        assert self._backend_fd is not None
        return os.read(self._backend_fd, 4096)

    def _write_backend(self, data: bytes, is_sock: bool) -> None:
        if not data:
            return
        view = memoryview(data)
        total = 0
        while total < len(data):
            try:
                if is_sock:
                    assert self._backend_sock is not None
                    sent = self._backend_sock.send(view[total:])
                else:
                    assert self._backend_fd is not None
                    sent = os.write(self._backend_fd, view[total:])
                if sent <= 0:
                    break
                total += sent
            except BlockingIOError:
                time.sleep(0.005)
            except OSError:
                break

    def _drop_client(self, sel: selectors.BaseSelector, conn: socket.socket) -> None:
        try:
            sel.unregister(conn)
        except Exception:
            pass
        if conn in self._clients:
            self._clients.remove(conn)
        try:
            conn.close()
        except OSError:
            pass

    def serve_forever(self) -> None:
        """Open mux.sock, connect to backend, tee output to log_path, and multiplex clients."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.mux_socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.mux_socket_path.unlink(missing_ok=True)

        sel = selectors.DefaultSelector()
        log_fp = self.log_path.open("ab", buffering=0)
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.mux_socket_path))
            os.chmod(self.mux_socket_path, 0o600)
            srv.listen(16)
            srv.setblocking(False)
            self._server_sock = srv
            sel.register(srv, selectors.EVENT_READ, data="accept")

            backend_fd, is_sock = self._connect_backend()
            sel.register(backend_fd, selectors.EVENT_READ, data="backend")
            self._ready_event.set()

            while not self._stop_event.is_set():
                events = sel.select(timeout=0.1)
                for key, _mask in events:
                    role = key.data
                    if role == "accept":
                        try:
                            conn, _ = srv.accept()
                            conn.setblocking(False)
                            self._clients.append(conn)
                            sel.register(conn, selectors.EVENT_READ, data="client")
                        except OSError:
                            continue
                    elif role == "backend":
                        try:
                            chunk = self._read_backend(is_sock)
                        except BlockingIOError:
                            continue
                        except OSError:
                            self._stop_event.set()
                            break
                        if not chunk:
                            self._stop_event.set()
                            break
                        log_fp.write(chunk)
                        for client in list(self._clients):
                            try:
                                client.sendall(chunk)
                            except (BrokenPipeError, BlockingIOError, OSError):
                                self._drop_client(sel, client)
                    elif role == "client":
                        conn = key.fileobj
                        assert isinstance(conn, socket.socket)
                        try:
                            data = conn.recv(4096)
                        except BlockingIOError:
                            continue
                        except OSError:
                            self._drop_client(sel, conn)
                            continue
                        if not data:
                            self._drop_client(sel, conn)
                            continue
                        self._write_backend(data, is_sock)
        finally:
            for client in list(self._clients):
                self._drop_client(sel, client)
            sel.close()
            if self._server_sock is not None:
                try:
                    self._server_sock.close()
                except OSError:
                    pass
            if self._backend_sock is not None:
                try:
                    self._backend_sock.close()
                except OSError:
                    pass
            if self._backend_fd is not None:
                try:
                    os.close(self._backend_fd)
                except OSError:
                    pass
            log_fp.close()
            self.mux_socket_path.unlink(missing_ok=True)


class UartMuxClient:
    """Client for reading and writing over a UartMuxServer Unix socket."""

    def __init__(self, mux_socket_path: Path) -> None:
        self.mux_socket_path = Path(mux_socket_path)
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def connect(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self.mux_socket_path.exists():
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.connect(str(self.mux_socket_path))
                    sock.setblocking(False)
                    self._sock = sock
                    return
                except OSError as exc:
                    sock.close()
                    last_err = exc
            time.sleep(0.05)
        raise TimeoutError(f"Timed out connecting to UART mux socket {self.mux_socket_path}: {last_err}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> UartMuxClient:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def send(self, data: bytes) -> None:
        if self._sock is None:
            raise RuntimeError("UartMuxClient is not connected.")
        self._sock.setblocking(True)
        try:
            self._sock.sendall(data)
        finally:
            self._sock.setblocking(False)

    def send_line(self, line: str, *, eol: bytes = b"\n") -> None:
        self.send(line.encode("utf-8") + eol)

    def _match(self, patterns: Sequence[PatternType]) -> tuple[int, bytes] | None:
        raw = bytes(self._buf)
        best: tuple[int, int] | None = None
        for idx, pat in enumerate(patterns):
            if isinstance(pat, bytes):
                pos = raw.find(pat)
                if pos != -1:
                    end = pos + len(pat)
                    if best is None or end < best[1]:
                        best = (idx, end)
            else:
                m = pat.search(raw)
                if m is not None:
                    end = m.end()
                    if best is None or end < best[1]:
                        best = (idx, end)
        if best is None:
            return None
        idx, end = best
        matched = bytes(self._buf[:end])
        del self._buf[:end]
        return idx, matched

    def read_until(self, patterns: Sequence[PatternType], timeout: float = 30.0) -> tuple[int, bytes]:
        """Read until any pattern matches, or raise TimeoutError containing captured output."""
        if self._sock is None:
            raise RuntimeError("UartMuxClient is not connected.")

        hit = self._match(patterns)
        if hit is not None:
            return hit

        sel = selectors.DefaultSelector()
        sel.register(self._sock, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    tail = bytes(self._buf[-2048:]).decode("utf-8", errors="replace")
                    raise TimeoutError(f"UART read_until timed out after {timeout}s; captured:\n{tail}")
                events = sel.select(timeout=min(remaining, 0.2))
                if not events:
                    continue
                try:
                    chunk = self._sock.recv(4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    tail = bytes(self._buf[-2048:]).decode("utf-8", errors="replace")
                    raise EOFError(f"UART mux closed before matching pattern; captured:\n{tail}")
                self._buf.extend(chunk)
                hit = self._match(patterns)
                if hit is not None:
                    return hit
        finally:
            sel.close()


def attach_interactive_console(
    mux_socket_path: Path,
    *,
    escape_byte: int = 0x1D,
    stdin_fd: int | None = None,
    stdout_fd: int | None = None,
) -> None:
    """Attach an interactive raw-TTY terminal to mux.sock; press Ctrl-] (0x1D) to detach."""
    in_fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    out_fd = sys.stdout.fileno() if stdout_fd is None else stdout_fd

    if not os.isatty(in_fd):
        raise RuntimeError("Interactive UART console requires a TTY on stdin.")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(mux_socket_path))
    sock.setblocking(False)

    old_termios = termios.tcgetattr(in_fd)
    sel = selectors.DefaultSelector()
    try:
        tty.setraw(in_fd)
        sel.register(in_fd, selectors.EVENT_READ, data="stdin")
        sel.register(sock, selectors.EVENT_READ, data="sock")

        escape_bytes = bytes([escape_byte])
        while True:
            events = sel.select(timeout=0.2)
            for key, _mask in events:
                if key.data == "stdin":
                    data = os.read(in_fd, 1024)
                    if not data:
                        return
                    esc_pos = data.find(escape_bytes)
                    if esc_pos != -1:
                        if esc_pos > 0:
                            sock.setblocking(True)
                            sock.sendall(data[:esc_pos])
                            sock.setblocking(False)
                        return
                    sock.setblocking(True)
                    sock.sendall(data)
                    sock.setblocking(False)
                elif key.data == "sock":
                    try:
                        chunk = sock.recv(4096)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        return
                    os.write(out_fd, chunk)
    finally:
        sel.close()
        try:
            termios.tcsetattr(in_fd, termios.TCSADRAIN, old_termios)
        except termios.error:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _main() -> None:
    parser = argparse.ArgumentParser(description="Run OpenWrt-Bench UART multiplexer daemon.")
    parser.add_argument("--backend", required=True, type=Path, help="Backend Unix socket or serial device")
    parser.add_argument("--socket", required=True, type=Path, help="Client mux Unix socket path")
    parser.add_argument("--log", required=True, type=Path, help="UART log file path")
    parser.add_argument("--timeout", type=float, default=30.0, help="Backend connect timeout in seconds")
    args = parser.parse_args()

    server = UartMuxServer(args.backend, args.socket, args.log, connect_timeout=args.timeout)

    def _handle_signal(_signum: int, _frame: object) -> None:
        server.stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    server.serve_forever()


if __name__ == "__main__":
    _main()
