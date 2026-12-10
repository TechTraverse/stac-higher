"""#222: a run's log is read in bounded chunks, never whole.

The Engine API is stubbed at ``_open_stream`` with a transport that hands out
chunks on demand and records how much it was asked for, so "a log far larger
than ``max_bytes`` never materialises" is measured, not assumed.
"""

from __future__ import annotations

import contextlib
import struct

import pytest

from pipeline.process.docker_executor import (
    LOG_READ_CHUNK,
    DockerExecutor,
    EngineHTTPError,
)
from pipeline.process.executor import ExecutorUnavailable, RunHandle


def frame(payload: bytes, stream: int = 1) -> bytes:
    return bytes([stream, 0, 0, 0]) + struct.pack(">I", len(payload)) + payload


class Transport:
    """A log of ``total`` bytes of framed output, served lazily. Fails the test
    if a single read asks for more than ``LOG_READ_CHUNK`` or the reader pulls
    more than ``limit`` bytes in all (it should have stopped and closed)."""

    def __init__(self, raw: bytes | None = None, *, total: int = 0, limit: int | None = None,
                 line: bytes = b"0123456789abcdef\n", error: Exception | None = None):
        self.raw = raw
        self.total = total
        self.limit = limit
        self.line = line
        self.error = error
        self.served = 0
        self.closed = False
        self.paths: list[str] = []
        self._pending = b""
        self._produced = 0

    @contextlib.contextmanager
    def __call__(self, path, *, timeout=None):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        try:
            yield self
        finally:
            self.closed = True

    def read(self, n: int = -1) -> bytes:
        assert 0 < n <= LOG_READ_CHUNK, "an unbounded read"
        if self.raw is not None:
            out, self.raw = self.raw[:n], self.raw[n:]
        else:
            while len(self._pending) < n and self._produced < self.total:
                body = self.line * 64
                body = body[: self.total - self._produced]
                self._produced += len(body)
                self._pending += frame(body)
            out, self._pending = self._pending[:n], self._pending[n:]
        self.served += len(out)
        if self.limit is not None:
            assert self.served <= self.limit, f"read {self.served} bytes, bound is {self.limit}"
        return out


def executor_with(transport) -> DockerExecutor:
    ex = DockerExecutor(docker_host="tcp://proxy:2375")
    ex._open_stream = transport  # type: ignore[method-assign]
    return ex


H = RunHandle(id="c1")


def test_a_log_far_larger_than_max_bytes_is_never_buffered_whole():
    max_bytes = 1000
    t = Transport(total=500 * 1024 * 1024, limit=max_bytes + 4 * LOG_READ_CHUNK)
    out = executor_with(t).logs(H, max_bytes)
    # One byte over the cap, so the caller's cap() can tell it was truncated.
    assert len(out) == max_bytes + 1
    assert out == (b"0123456789abcdef\n" * 100)[: max_bytes + 1]
    assert t.closed  # stopped reading and hung up, did not drain 500 MiB


def test_a_short_log_is_returned_whole_with_the_framing_stripped():
    raw = frame(b"hello ", 1) + frame(b"err\n", 2) + frame(b"bye\n", 1)
    assert executor_with(Transport(raw)).logs(H, 1024) == b"hello err\nbye\n"


def test_frames_split_across_reads_are_reassembled():
    raw = frame(b"a" * 10) + frame(b"b" * 10)
    # Hand the stream out one byte at a time: headers and payloads straddle reads.
    t = Transport(raw)
    real = t.read
    t.read = lambda n=-1: real(1)  # type: ignore[method-assign]
    assert executor_with(t).logs(H, 1024) == b"a" * 10 + b"b" * 10


def test_a_frame_bigger_than_the_chunk_size_is_bounded_too():
    big = b"x" * (3 * LOG_READ_CHUNK)
    t = Transport(frame(big) + frame(b"tail"), limit=len(big) + 100)
    out = executor_with(t).logs(H, 100)
    assert out == b"x" * 101
    assert t.served < len(big)  # the rest of the frame was never pulled


def test_an_unframed_stream_is_returned_as_is():
    # A TTY container's log has no framing; do not mangle it.
    assert executor_with(Transport(b"plain text\n")).logs(H, 1024) == b"plain text\n"


def test_an_empty_log_is_empty():
    assert executor_with(Transport(b"")).logs(H, 1024) == b""


def test_the_request_asks_for_both_streams_without_timestamps():
    t = Transport(b"")
    executor_with(t).logs(H, 1024)
    assert t.paths == ["/containers/c1/logs?stdout=1&stderr=1&timestamps=0"]


def test_an_unavailable_daemon_loses_the_log_not_the_verdict():
    t = Transport(error=ExecutorUnavailable("gone"))
    assert executor_with(t).logs(H, 1024) == b""


def test_a_daemon_refusal_loses_the_log_not_the_verdict():
    err = EngineHTTPError("docker GET logs failed: 404", status=404, detail="no such container")
    assert executor_with(Transport(error=err)).logs(H, 1024) == b""


def test_a_connection_that_dies_mid_log_keeps_what_was_read():
    class Dying(Transport):
        def read(self, n=-1):
            out = super().read(n)
            if not out:
                raise OSError("reset")
            return out

    t = Dying(frame(b"partial output"))
    assert executor_with(t).logs(H, 1024) == b"partial output"


@pytest.mark.parametrize("max_bytes", [1, 17, 1024])
def test_the_result_never_exceeds_max_bytes_plus_one(max_bytes):
    t = Transport(total=1_000_000)
    assert len(executor_with(t).logs(H, max_bytes)) == max_bytes + 1


# -- the real transport, against a local socket (no Docker) -------------------


def _serve(handler_cls):
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_real_transport_hangs_up_on_a_huge_chunked_log():
    from http.server import BaseHTTPRequestHandler

    sent = {"bytes": 0, "broken": False}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            body = frame(b"0123456789abcdef\n" * 4096)  # 64 KiB of output
            try:
                for _ in range(4096):  # 256 MiB if nobody hangs up
                    self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                    sent["bytes"] += len(body)
            except OSError:
                sent["broken"] = True

    server = _serve(Handler)
    try:
        ex = DockerExecutor(docker_host=f"tcp://127.0.0.1:{server.server_port}")
        out = ex.logs(H, 1000)
    finally:
        server.shutdown()
    assert out == (b"0123456789abcdef\n" * 100)[:1001]
    assert sent["bytes"] < 64 * 1024 * 1024  # nowhere near the whole log


def test_the_real_transport_maps_a_404_to_a_lost_log_not_a_crash():
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    server = _serve(Handler)
    try:
        ex = DockerExecutor(docker_host=f"tcp://127.0.0.1:{server.server_port}")
        assert ex.logs(H, 1000) == b""
    finally:
        server.shutdown()
