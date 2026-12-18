"""Worked examples: NOAA-style products built with extractors and processes
only (GitHub #352). See README.md next to this file.

Like `pipeline.demo.goes`, the scripts here are ORDINARY process code written
against `docs/processes.md`, loaded as text because that is what a revision
carries. Tokens the seeder substitutes are spelled `__LIKE_THIS__`.
"""

from __future__ import annotations

from pathlib import Path

_HERE = Path(__file__).resolve().parent


def code(filename: str, **tokens: str) -> str:
    """The script `filename`, with each `__TOKEN__` replaced."""
    source = (_HERE / filename).read_text()
    for token, value in tokens.items():
        marker = f"__{token.upper()}__"
        if marker not in source:
            raise ValueError(f"{filename} has no {marker} token")
        source = source.replace(marker, value)
    return source
