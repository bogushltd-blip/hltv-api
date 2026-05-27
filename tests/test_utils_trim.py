"""Regression guard for the trim(None) AttributeError fix.

The 2026-05-28 incident: HLTV templates frequently render optional
fields (coach nickname, role, country, etc.) as missing — the page
xpath returns None — and the resulting `text.strip()` raised
AttributeError for the common case. Each one became a
ResponseValidationError 500, spammed the worker log, and pushed
sidecar CPU to ~67% busy on exception handling. Easy to regress
if someone refactors trim() back to a plain `text.strip()` call.

Pure-unit, no fixtures, runs in <10ms.
"""

from __future__ import annotations

import pytest

from app.utils.utils import trim


def test_trim_none_returns_empty_string():
    """The whole point of the fix — None must not raise."""
    assert trim(None) == ""


def test_trim_plain_string_keeps_existing_behaviour():
    """Strip whitespace, drop \\xa0 and quotes — unchanged from upstream."""
    assert trim("  hello  ") == "hello"
    assert trim("foo\xa0bar") == "foobar"
    assert trim("it's") == "its"


def test_trim_empty_string():
    assert trim("") == ""


def test_trim_list_joins_then_strips():
    """Lists are concatenated before stripping (existing behaviour)."""
    assert trim(["  hello", " world  "]) == "hello world"


def test_trim_list_with_none_entries_skips_them():
    """Defensive: HLTV xpath can return [text, None, text] for partial
    matches. Don't blow up on the None — drop it from the join."""
    assert trim(["  hello  ", None, "world"]) == "hello  world"


def test_trim_list_all_none_returns_empty_string():
    """All-None list collapses to '' the same way None alone does."""
    assert trim([None, None]) == ""


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, ""),
        ("", ""),
        ("abc", "abc"),
        ("\xa0\xa0\xa0", ""),
        ("'quoted'", "quoted"),
    ],
)
def test_trim_parametrised_edge_cases(value, expected):
    assert trim(value) == expected
