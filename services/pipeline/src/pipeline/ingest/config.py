"""Typed view over an ingest association's ``config`` jsonb (ROADMAP §5.1).

This is the Python side of the cross-runtime contract: the app writes the config
through ``app/src/lib/associations/schemas.ts`` (Zod, which applies every
default), and the pipeline reads the same JSON back out of
``collection_connections.config``. We re-apply the §5.1 defaults here so the
pipeline is robust even if a row predates a default or was written by hand — the
field names and default values MUST NOT drift from the Zod schema.

Only the fields the poll → DISCOVER → GROUP → FETCH chain needs are modelled as
typed attributes; ``metadata`` (an EXTRACT-stage concern, Slice B4) is carried
through as a raw dict.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pipeline.ingest.window import WindowError, resolve_window, validate_template

# Defaults mirror app/src/lib/associations/schemas.ts (§5.1). Keep in sync.
DEFAULT_POLL_FREQUENCY_SECONDS = 300
DEFAULT_GROUPING_TIMEOUT_SECONDS = 900
GROUPING_RULES = ("none", "shared_basename")
ITEM_ID_SOURCES = ("stem", "path")
ON_TIMEOUT = ("ingest_partial", "discard")
STORAGE_MODES = ("copy", "reference")


class IngestConfigError(ValueError):
    """The stored ``config`` jsonb is not a usable ingest config."""


@dataclass(frozen=True)
class Grouping:
    rule: str = "none"
    timeout_seconds: int = DEFAULT_GROUPING_TIMEOUT_SECONDS
    on_timeout: str = "ingest_partial"
    #: Where GROUP takes the item id from: the primary file's ``stem`` (default)
    #: or its ``path`` (directory + stem), for sources whose filenames repeat
    #: across dated directories (HRRR). #323.
    item_id: str = "stem"


SETTLE_MODES = ("auto", "two_polls", "immediate")


@dataclass(frozen=True)
class IngestConfig:
    source_path: str
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    poll_frequency_seconds: int = DEFAULT_POLL_FREQUENCY_SECONDS
    #: When a discovered file becomes eligible for FETCH (G-3):
    #: ``two_polls`` waits for an unchanged second poll, ``immediate`` takes it
    #: on first sight, ``auto`` decides from the connection's protocol.
    settle: str = "auto"
    storage_mode: str = "copy"
    grouping: Grouping = field(default_factory=Grouping)
    #: post-FETCH source action (leave|delete|move:<path>) — applied by the
    #: ITEMIZE/post-ingest step (Slice B4); parsed and carried through here.
    post_ingest: str = "leave"
    #: EXTRACT-stage config (Slice B4) — carried through untouched.
    metadata: dict[str, Any] = field(default_factory=dict)
    #: W-1 (spec §3). Raw strings, resolved against `now` on every poll by
    #: `ingest.window.resolve_window` — storing them resolved would freeze a
    #: rolling window at the moment its config was parsed.
    window_begin: str | None = None
    window_end: str | None = None
    path_template: str | None = None
    max_files_per_poll: int | None = None


def _str_list(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise IngestConfigError("glob list must be an array of strings")
    return tuple(str(item) for item in raw)


def _enum(raw: Any, allowed: Sequence[str], default: str, field_name: str) -> str:
    if raw is None:
        return default
    value = str(raw)
    if value not in allowed:
        raise IngestConfigError(f"{field_name} must be one of {allowed}, got {value!r}")
    return value


def extractor_process_id(metadata: dict[str, Any] | None) -> str | None:
    """The normalised ``metadata.extractor.process_id``, or ``None`` when
    absent/empty (G-6). A pure extraction with no strategy opinion — whether
    the id is *required* (only when ``metadata.strategy == "extractor"``) is
    the caller's call: :func:`parse_ingest_config` raises
    :class:`IngestConfigError` off it here, and
    :func:`pipeline.ingest.extract.parse_metadata` raises its own
    :class:`~pipeline.ingest.extract.ExtractError` off the same result — one
    definition of the id-extraction rule, two error types."""
    if not isinstance(metadata, dict):
        return None
    extractor = metadata.get("extractor") or {}
    if not isinstance(extractor, dict):
        return None
    return str(extractor.get("process_id") or "") or None


def parse_ingest_config(raw: dict[str, Any]) -> IngestConfig:
    """Parse a ``collection_connections.config`` dict into an :class:`IngestConfig`.

    Raises :class:`IngestConfigError` when a required field is missing/invalid.
    Optional fields fall back to the §5.1 defaults.
    """
    source_path = raw.get("source_path")
    if not isinstance(source_path, str) or not source_path.strip():
        raise IngestConfigError("source_path is required")

    grouping_raw = raw.get("grouping") or {}
    grouping = Grouping(
        rule=_enum(grouping_raw.get("rule"), GROUPING_RULES, "none", "grouping.rule"),
        timeout_seconds=int(
            grouping_raw.get("timeout_seconds", DEFAULT_GROUPING_TIMEOUT_SECONDS)
        ),
        on_timeout=_enum(
            grouping_raw.get("on_timeout"), ON_TIMEOUT, "ingest_partial", "grouping.on_timeout"
        ),
        item_id=_enum(grouping_raw.get("item_id"), ITEM_ID_SOURCES, "stem", "grouping.item_id"),
    )

    poll = int(raw.get("poll_frequency_seconds", DEFAULT_POLL_FREQUENCY_SECONDS))
    metadata = raw.get("metadata")
    # G-6: fail at config-parse time, not on the first EXTRACT of a group — the
    # same "config error, not a runtime surprise" reasoning as the
    # window/path_template checks below. `extract.parse_metadata` applies the
    # identical rule (off the same `extractor_process_id` helper) at EXTRACT
    # time, for a config written before this check existed.
    if (
        isinstance(metadata, dict)
        and str(metadata.get("strategy", "raster_auto")) == "extractor"
        and extractor_process_id(metadata) is None
    ):
        raise IngestConfigError("metadata.strategy 'extractor' needs extractor.process_id")

    window_raw = raw.get("window") or {}
    if not isinstance(window_raw, dict):
        raise IngestConfigError("window must be an object")
    window_begin = window_raw.get("begin")
    window_end = window_raw.get("end")
    if window_end is not None and window_begin is None:
        raise IngestConfigError("window.end without window.begin")

    path_template = raw.get("path_template")
    if path_template is not None:
        if not isinstance(path_template, str) or not path_template.strip():
            raise IngestConfigError("path_template must be a non-empty string")
        if window_begin is None:
            raise IngestConfigError("path_template needs a window to expand")
        try:
            validate_template(path_template)
        except WindowError as err:
            raise IngestConfigError(str(err)) from err

    # Fail on a bad bound HERE, not on the first poll: a config that cannot
    # produce a window is a configuration error, and the association's writer
    # should learn about it at write time. This is a parse check, not the
    # resolution DISCOVER does — the window is recomputed per poll there.
    if window_begin is not None:
        try:
            resolve_window(window_begin, window_end, dt.datetime.now(dt.UTC))
        except WindowError as err:
            raise IngestConfigError(str(err)) from err

    max_files = raw.get("max_files_per_poll")
    if max_files is not None:
        max_files = int(max_files)
        if max_files < 1:
            raise IngestConfigError("max_files_per_poll must be >= 1")

    return IngestConfig(
        source_path=source_path,
        include=_str_list(raw.get("include")),
        exclude=_str_list(raw.get("exclude")),
        poll_frequency_seconds=poll,
        settle=_enum(raw.get("settle"), SETTLE_MODES, "auto", "settle"),
        storage_mode=_enum(raw.get("storage_mode"), STORAGE_MODES, "copy", "storage_mode"),
        grouping=grouping,
        post_ingest=str(raw.get("post_ingest", "leave")),
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
        window_begin=window_begin,
        window_end=window_end,
        path_template=path_template,
        max_files_per_poll=max_files,
    )


# --------------------------------------------------------------------------- #
# glob matching (include / exclude), evaluated against source-relative paths
# --------------------------------------------------------------------------- #


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob to a regex.

    ``**`` matches across path segments (``**/`` also matches zero leading
    segments), ``*`` matches within a segment, ``?`` one non-slash char. This
    covers the §5.1 examples (``**/*.tif``, ``**/*.tmp``) without pulling in a
    glob dependency; ``fnmatch`` alone can't express ``**``.
    """
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i + 1 : i + 2] == "*":
                if pattern[i + 2 : i + 3] == "/":
                    out.append("(?:.*/)?")  # any leading dirs, or none
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def path_matches(relpath: str, include: Iterable[str], exclude: Iterable[str]) -> bool:
    """True if ``relpath`` (source-relative) survives the include/exclude globs.

    Empty ``include`` includes everything; any ``exclude`` match drops the path.
    Exclude is evaluated after include, so an excluded file is never ingested
    even if it also matched an include.
    """
    include = list(include)
    if include and not any(_glob_to_regex(p).match(relpath) for p in include):
        return False
    return not any(_glob_to_regex(p).match(relpath) for p in exclude)


def effective_settle(config: IngestConfig, protocol: str) -> str:
    """Resolve ``auto`` against the source protocol (G-3).

    An S3 key exists only once its PUT completed, so a partially written object
    is never listed and the second poll buys nothing but a poll interval of
    latency. FTP and SFTP uploads ARE visible while still being written, which
    is what the settled window was built for — so they keep it.
    """
    if config.settle != "auto":
        return config.settle
    return "immediate" if protocol == "s3" else "two_polls"
