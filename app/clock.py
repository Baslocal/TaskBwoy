"""UTC time helpers.

All timestamps are UTC ISO-8601 with a ``Z`` suffix, per the architecture
conventions.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utcnow() -> datetime:
    """Current UTC time as an aware ``datetime``."""
    return datetime.now(UTC)


def iso_of(dt: datetime) -> str:
    """Format an aware ``datetime`` as ISO-8601 with millisecond precision and ``Z``.

    Matches :func:`utcnow_iso` exactly, so stored timestamps stay lexicographically
    ordered (lexicographic compare == chronological compare)."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def utcnow_iso() -> str:
    """Current UTC time as ISO-8601 with millisecond precision and a ``Z`` suffix."""
    return iso_of(utcnow())


def parse_iso(value: str) -> datetime:
    """Parse a UTC ISO-8601 timestamp to an aware ``datetime`` (UTC).

    Accepts a trailing ``Z`` or an explicit offset; a naive value is read as UTC.
    Raises :class:`ValueError` on malformed input (the caller maps that to a typed
    domain error, e.g. the webhook's timestamp rejection)."""
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)  # raises ValueError if malformed
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
