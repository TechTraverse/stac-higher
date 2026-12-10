"""#221: the pipeline refuses to start without a usable credentials key.

Without it, every job that needs the key skipped its tick and the queue
counted that as success, so deliveries vanished. The settings never change at
runtime, so the check runs once, before the worker starts.
"""

from __future__ import annotations

import base64
import logging
import os

import pytest

from pipeline import main as main_module
from pipeline.config import Settings
from pipeline.main import StartupConfigError, require_master_key

VALID = base64.b64encode(bytes(range(32))).decode()


def _settings(key: str | None) -> Settings:
    env = {} if key is None else {"CREDENTIALS_MASTER_KEY": key}
    return Settings.from_env(env=env)


def _base64url_only_key() -> str:
    """A 32-byte key whose base64url form differs from standard base64."""
    raw = os.urandom(32)
    while True:
        url = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        if "-" in url or "_" in url:
            return url
        raw = os.urandom(32)


def test_a_valid_key_is_returned():
    assert require_master_key(_settings(VALID)) == bytes(range(32))


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        (None, "is not set"),
        ("", "is not set"),
        ("not base64!", "not valid base64"),
        (base64.b64encode(b"short").decode(), "must decode to 32 bytes"),
        (_base64url_only_key(), "not valid base64"),
    ],
    ids=["missing", "blank", "garbage", "wrong-length", "base64url"],
)
def test_an_unusable_key_refuses_to_start(key, reason):
    with pytest.raises(StartupConfigError) as caught:
        require_master_key(_settings(key))
    message = str(caught.value)
    assert reason in message
    assert "CREDENTIALS_MASTER_KEY" in message
    assert "npm run setup" in message


def test_main_exits_before_the_worker_starts(monkeypatch, caplog):
    started = []
    settings = _settings(None)  # before patching: from_env is the same class method
    monkeypatch.setattr(main_module.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(main_module, "configure_logging", lambda _level: None)
    monkeypatch.setattr(main_module.asyncio, "run", lambda *_a, **_k: started.append(True))

    with (
        caplog.at_level(logging.CRITICAL, logger="pipeline.main"),
        pytest.raises(SystemExit) as exit_,
    ):
        main_module.main()

    assert exit_.value.code == 2
    assert started == []
    assert "Refusing to start" in caplog.text


def test_main_runs_with_a_valid_key(monkeypatch):
    started = []
    settings = _settings(VALID)
    monkeypatch.setattr(main_module.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(main_module, "configure_logging", lambda _level: None)

    def _run(coro, *_a, **_k):
        coro.close()  # never awaited: only that the worker would start
        started.append(True)

    monkeypatch.setattr(main_module.asyncio, "run", _run)

    main_module.main()

    assert started == [True]


def test_the_key_is_never_in_the_message():
    wrong_length = base64.b64encode(b"x" * 31).decode()
    with pytest.raises(StartupConfigError) as caught:
        require_master_key(_settings(wrong_length))
    assert wrong_length not in str(caught.value)
