"""Triad unit tests for bench/lib/uart_mux.py."""

from __future__ import annotations

import os
import pty
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeUartBackend:
    """Fake QEMU-like Unix socket server echoing or injecting serial bytes."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self.received = bytearray()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(2)
        self._srv.settimeout(0.2)
        self._conn: socket.socket | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._connected = threading.Event()

    def start(self) -> None:
        self._thread.start()

    def wait_connected(self, timeout: float = 3.0) -> bool:
        return self._connected.wait(timeout)

    def send_to_mux(self, data: bytes) -> None:
        assert self._conn is not None
        self._conn.sendall(data)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._conn = conn
            self._conn.settimeout(0.1)
            self._connected.set()
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    self.received.extend(chunk)
                except TimeoutError:
                    continue
                except OSError:
                    break
            conn.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


class TestBenchUartMux(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_happy_path_concurrent_clients_write_forwarding_and_log(self) -> None:
        """Broadcasts backend bytes to multiple clients and uart.log while forwarding client writes."""
        from bench.lib.uart_mux import UartMuxClient, UartMuxServer

        backend_sock = self.root / "uart.sock"
        mux_sock = self.root / "mux.sock"
        log_path = self.root / "logs/uart.log"

        backend = _FakeUartBackend(backend_sock)
        backend.start()
        mux = UartMuxServer(backend_sock, mux_sock, log_path)
        mux_thread = threading.Thread(target=mux.serve_forever, daemon=True)
        mux_thread.start()

        try:
            self.assertTrue(backend.wait_connected(timeout=3.0))
            self.assertTrue(mux.wait_ready(timeout=3.0))

            with UartMuxClient(mux_sock) as c1, UartMuxClient(mux_sock) as c2:
                time.sleep(0.05)
                backend.send_to_mux(b"U-Boot 2024.10\r\n=> ")

                idx1, buf1 = c1.read_until([b"=> "], timeout=2.0)
                idx2, buf2 = c2.read_until([b"=> "], timeout=2.0)
                self.assertEqual(idx1, 0)
                self.assertEqual(idx2, 0)
                self.assertIn(b"U-Boot 2024.10", buf1)
                self.assertIn(b"U-Boot 2024.10", buf2)

                c1.send_line("printenv")
                deadline = time.monotonic() + 2.0
                while b"printenv\n" not in backend.received and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIn(b"printenv\n", backend.received)

            self.assertIn(b"U-Boot 2024.10\r\n=> ", log_path.read_bytes())
        finally:
            mux.stop()
            mux_thread.join(timeout=2.0)
            backend.close()

    def test_edge_case_client_disconnect_and_fragmented_reads(self) -> None:
        """Disconnecting one client does not disrupt remaining clients receiving fragmented chunks."""
        from bench.lib.uart_mux import UartMuxClient, UartMuxServer

        backend_sock = self.root / "uart.sock"
        mux_sock = self.root / "mux.sock"
        log_path = self.root / "uart.log"

        backend = _FakeUartBackend(backend_sock)
        backend.start()
        mux = UartMuxServer(backend_sock, mux_sock, log_path)
        mux_thread = threading.Thread(target=mux.serve_forever, daemon=True)
        mux_thread.start()

        try:
            self.assertTrue(backend.wait_connected(timeout=3.0))
            self.assertTrue(mux.wait_ready(timeout=3.0))

            c1 = UartMuxClient(mux_sock)
            c1.connect()
            with UartMuxClient(mux_sock) as c2:
                c1.close()
                time.sleep(0.05)
                backend.send_to_mux(b"bench-")
                time.sleep(0.02)
                backend.send_to_mux(b"agent: ")
                time.sleep(0.02)
                backend.send_to_mux(b"ready\r\n")
                idx, data = c2.read_until([b"bench-agent: ready"], timeout=2.0)
                self.assertEqual(idx, 0)
                self.assertIn(b"bench-agent: ready", data)
        finally:
            mux.stop()
            mux_thread.join(timeout=2.0)
            backend.close()

    def test_negative_case_read_until_timeout_includes_captured_output(self) -> None:
        """read_until raises TimeoutError containing captured bytes when pattern never arrives."""
        from bench.lib.uart_mux import UartMuxClient, UartMuxServer

        backend_sock = self.root / "uart.sock"
        mux_sock = self.root / "mux.sock"
        log_path = self.root / "uart.log"

        backend = _FakeUartBackend(backend_sock)
        backend.start()
        mux = UartMuxServer(backend_sock, mux_sock, log_path)
        mux_thread = threading.Thread(target=mux.serve_forever, daemon=True)
        mux_thread.start()

        try:
            self.assertTrue(backend.wait_connected(timeout=3.0))
            self.assertTrue(mux.wait_ready(timeout=3.0))

            with UartMuxClient(mux_sock) as c1:
                time.sleep(0.05)
                backend.send_to_mux(b"noise-without-prompt")
                with self.assertRaises(TimeoutError) as ctx:
                    c1.read_until([b"=> "], timeout=0.25)
                self.assertIn("noise-without-prompt", str(ctx.exception))
        finally:
            mux.stop()
            mux_thread.join(timeout=2.0)
            backend.close()

    def test_interactive_console_pty_detach_and_non_tty_error(self) -> None:
        """attach_interactive_console bridges PTY bytes, detaches on Ctrl-], and rejects non-TTY stdin."""
        from bench.lib.uart_mux import UartMuxServer, attach_interactive_console

        r_pipe, w_pipe = os.pipe()
        try:
            with self.assertRaises(RuntimeError):
                attach_interactive_console(self.root / "unused.sock", stdin_fd=r_pipe, stdout_fd=w_pipe)
        finally:
            os.close(r_pipe)
            os.close(w_pipe)

        backend_sock = self.root / "uart.sock"
        mux_sock = self.root / "mux.sock"
        log_path = self.root / "uart.log"

        backend = _FakeUartBackend(backend_sock)
        backend.start()
        mux = UartMuxServer(backend_sock, mux_sock, log_path)
        mux_thread = threading.Thread(target=mux.serve_forever, daemon=True)
        mux_thread.start()

        master_fd, slave_fd = pty.openpty()
        errors: list[BaseException] = []
        try:
            import select
            import termios

            self.assertTrue(backend.wait_connected(timeout=3.0))
            self.assertTrue(mux.wait_ready(timeout=3.0))
            orig_attrs = termios.tcgetattr(slave_fd)

            def _run_console() -> None:
                try:
                    attach_interactive_console(mux_sock, stdin_fd=slave_fd, stdout_fd=slave_fd)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            con_thread = threading.Thread(target=_run_console, daemon=True)
            con_thread.start()

            # Wait until attach_interactive_console is connected and forwarding bytes.
            deadline = time.monotonic() + 2.0
            rx_from_mux = bytearray()
            while b"hello-tty" not in rx_from_mux and time.monotonic() < deadline:
                backend.send_to_mux(b"hello-tty")
                rlist, _, _ = select.select([master_fd], [], [], 0.1)
                if rlist:
                    rx_from_mux.extend(os.read(master_fd, 4096))
            self.assertIn(b"hello-tty", rx_from_mux)

            os.write(master_fd, b"abc\x1d")
            con_thread.join(timeout=2.0)
            self.assertFalse(con_thread.is_alive())
            self.assertEqual(errors, [])

            deadline = time.monotonic() + 2.0
            while b"abc" not in backend.received and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn(b"abc", backend.received)
            self.assertNotIn(b"\x1d", backend.received)
            self.assertEqual(termios.tcgetattr(slave_fd), orig_attrs)
        finally:
            os.close(master_fd)
            os.close(slave_fd)
            mux.stop()
            mux_thread.join(timeout=2.0)
            backend.close()


if __name__ == "__main__":
    unittest.main()
