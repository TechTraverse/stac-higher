"""SFTP keep-alive and I/O timeouts (#224).

A firewall that silently drops an idle connection used to leave a transfer
waiting forever. ``asyncssh.connect`` is stubbed as in ``test_adapters.py``:
the suite has no SSH server, and keep-alive itself is asyncssh's — what is
tested here is that the adapter asks for it, bounds every metadata round trip,
and lets the connection loss keep-alive produces reach the caller.
"""

from __future__ import annotations

import asyncio

import asyncssh
import pytest

import pipeline.connections.adapters.sftp as sftp_mod
from pipeline.connections.adapters.sftp import SftpAdapter


async def _never() -> None:
    await asyncio.Event().wait()


class _File:
    def __init__(self, read_error: Exception | None = None):
        self._read_error = read_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        if self._read_error is not None:
            raise self._read_error
        return b"bytes"


class _SFTP:
    """Every call answers unless named in ``hang``."""

    def __init__(self, hang: set[str] = frozenset(), read_error: Exception | None = None):
        self._hang = hang
        self._read_error = read_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _call(self, op, result=None):
        if op in self._hang:
            await _never()
        return result

    async def stat(self, path):
        return await self._call("stat")

    async def readdir(self, path):
        return await self._call("readdir", [])

    async def open(self, path, mode):
        return await self._call("open", _File(self._read_error))

    async def makedirs(self, path, exist_ok=False):
        return await self._call("makedirs")

    async def remove(self, path):
        return await self._call("remove")

    async def posix_rename(self, src, dst):
        return await self._call("posix_rename")


class _Conn:
    def __init__(self, sftp):
        self._sftp = sftp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get_server_host_key(self):
        class _Key:
            def export_public_key(self, fmt):
                return b"ssh-ed25519 AAAAKEY"

        return _Key()

    def start_sftp_client(self):
        return self._sftp


@pytest.fixture
def dialed(monkeypatch):
    """Patch the dial; returns the kwargs of the last connect and a setter for
    the fake SFTP server the next connect reaches."""
    seen: dict = {}
    server = {"sftp": _SFTP()}

    async def _connect(**kwargs):
        seen.clear()
        seen.update(kwargs)
        return _Conn(server["sftp"])

    monkeypatch.setattr(sftp_mod, "resolve_pinned", lambda host, allow: [])
    monkeypatch.setattr(sftp_mod.asyncssh, "connect", _connect)
    monkeypatch.setattr(sftp_mod, "SFTP_IO_TIMEOUT_SECONDS", 0.05)
    return seen, server


def _adapter() -> SftpAdapter:
    return SftpAdapter(
        {"host": "sftp-test", "root_path": "/data"}, {"username": "u", "password": "p"}
    )


async def test_every_connection_asks_for_keepalive(dialed):
    seen, _ = dialed
    await _adapter().list("")
    assert seen["keepalive_interval"] == sftp_mod.KEEPALIVE_INTERVAL_SECONDS
    assert seen["keepalive_count_max"] == sftp_mod.KEEPALIVE_COUNT_MAX
    # about a minute from the last answer to a closed connection
    assert 30 <= sftp_mod.KEEPALIVE_INTERVAL_SECONDS * sftp_mod.KEEPALIVE_COUNT_MAX <= 120
    assert seen["connect_timeout"] == 15  # unchanged


@pytest.mark.parametrize(
    ("hang", "call"),
    [
        ("readdir", lambda a: a.list("in")),
        ("open", lambda a: a.get("in/a.tif")),
        ("makedirs", lambda a: a.put("out/item/a.tif", b"x")),
        ("open", lambda a: a.put("a.tif", b"x")),
        ("remove", lambda a: a.delete("a.tif")),
        ("posix_rename", lambda a: a.move("a.tif", "b.tif")),
    ],
)
async def test_a_metadata_call_that_never_answers_raises(dialed, hang, call):
    _, server = dialed
    server["sftp"] = _SFTP(hang={hang})
    with pytest.raises(TimeoutError, match="got no answer"):
        await asyncio.wait_for(call(_adapter()), timeout=5)


async def test_a_stalled_connection_test_reports_failure_instead_of_hanging(dialed):
    """The UI's "Test connection" (drain job) gets a verdict, not a spinner."""
    _, server = dialed
    server["sftp"] = _SFTP(hang={"stat"})
    result = await asyncio.wait_for(_adapter().test(), timeout=5)
    assert result["ok"] is False
    assert "got no answer" in result["message"]


async def test_a_connection_keepalive_closed_fails_the_read(dialed):
    """What keep-alive produces on a dead peer: the pending read fails."""
    _, server = dialed
    server["sftp"] = _SFTP(read_error=asyncssh.ConnectionLost("keepalive timeout"))
    with pytest.raises(asyncssh.ConnectionLost):
        await _adapter().get("in/a.tif")


async def test_calls_that_answer_are_unaffected(dialed):
    assert await _adapter().get("in/a.tif") == b"bytes"
    assert await _adapter().list("in") == []
