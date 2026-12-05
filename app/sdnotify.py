"""Minimal sd_notify client (no dependency).

Implements just the subset of the systemd notification protocol M1 uses:
``READY=1``, ``STOPPING=1``, and ``WATCHDOG=1``. A no-op when ``NOTIFY_SOCKET``
is unset, so the Coordinator runs the same way outside systemd (and in tests).
"""

from __future__ import annotations

import os
import socket


def _send(message: str) -> bool:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    # An address starting with '@' denotes an abstract namespace socket.
    path = "\0" + addr[1:] if addr.startswith("@") else addr
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(path)
            sock.sendall(message.encode("utf-8"))
    except OSError:
        return False
    return True


def notify_ready() -> bool:
    return _send("READY=1")


def notify_stopping() -> bool:
    return _send("STOPPING=1")


def notify_watchdog() -> bool:
    return _send("WATCHDOG=1")
