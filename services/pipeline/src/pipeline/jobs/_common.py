"""Shared helpers for the connection jobs (drain + health sweep)."""

from __future__ import annotations

import logging

from pipeline.config import Settings
from pipeline.connections.envelope import CredentialKeyError, load_master_key

logger = logging.getLogger(__name__)


def load_key_or_skip(settings: Settings, job_name: str) -> bytes | None:
    """Load the credential master key, or log and return ``None`` so the caller
    degrades instead of crashing the worker.

    Since #221 the service refuses to start without a usable key
    (``main.require_master_key``), so in a running worker this only returns
    ``None`` in tests. A caller must never let ``None`` lose work silently:
    ``deliver`` records its rows first and settles them as retryable failures.
    """
    try:
        return load_master_key({"CREDENTIALS_MASTER_KEY": settings.credentials_master_key})
    except CredentialKeyError as exc:
        logger.error("%s skipped: %s", job_name, exc, extra={"job": job_name})
        return None
