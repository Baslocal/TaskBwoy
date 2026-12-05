"""Canonical target normalization — the one integrity boundary for destinations.

Operator-provided and system-configured targets both normalize through
``normalize_url`` so a target's stored ``(origin, path_prefix)`` is genuinely
canonical. Kept deliberately small: this is not a URL-policy framework.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .errors import InvalidRequest

_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_url(url: str) -> tuple[str, str]:
    """Return canonical ``(origin, path_prefix)`` for a target URL.

    Rules: scheme must be http/https (lower-cased); host lower-cased and, when
    non-ASCII, IDNA-encoded; default ports dropped and non-default ports kept;
    IPv6 bracketed; userinfo rejected; path_prefix always begins with ``/``.
    Any malformed input raises :class:`InvalidRequest` (never a bare ValueError).
    """
    raw = url.strip()
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise InvalidRequest(f"malformed target URL {url!r}: {exc}") from exc

    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise InvalidRequest(f"target must be http(s): {url!r}")

    if parts.username is not None or parts.password is not None:
        raise InvalidRequest(f"target URL must not contain userinfo: {url!r}")

    host = parts.hostname
    if host is None or host.strip() == "":
        raise InvalidRequest(f"target has no host: {url!r}")

    is_ipv6 = ":" in host
    if is_ipv6:
        host_label = f"[{host.lower()}]"
    elif host.isascii():
        host_label = host.lower()
    else:
        try:
            host_label = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise InvalidRequest(f"invalid host in target {url!r}: {exc}") from exc

    try:
        port = parts.port
    except ValueError as exc:
        raise InvalidRequest(f"invalid port in target {url!r}: {exc}") from exc

    origin = f"{scheme}://{host_label}"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        origin = f"{origin}:{port}"

    path_prefix = parts.path or "/"
    if not path_prefix.startswith("/"):
        path_prefix = "/" + path_prefix
    return origin, path_prefix
