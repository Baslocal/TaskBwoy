"""ULID generation."""

from __future__ import annotations

import pytest

from app.ulid import new_ulid

_CROCKFORD = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def test_length_and_charset() -> None:
    value = new_ulid()
    assert len(value) == 26
    assert set(value) <= _CROCKFORD


def test_uniqueness() -> None:
    assert len({new_ulid() for _ in range(1000)}) == 1000


def test_time_ordering() -> None:
    earlier = new_ulid(ts_ms=1_000_000_000_000)
    later = new_ulid(ts_ms=2_000_000_000_000)
    assert earlier < later


def test_timestamp_out_of_range() -> None:
    with pytest.raises(ValueError, match="out of ULID range"):
        new_ulid(ts_ms=1 << 48)
