"""TaskBwoy Credential Broker (M8).

A separate, unprivileged process (`taskbwoy-broker`) that alone holds browser
credential VALUES at rest, in a libsodium-secretbox encrypted file (D5). It issues
short-lived one-use grants and redeems them (once) to the per-runner Injector. It
never controls a browser, inspects pages, selects actions, or authorizes a target.

The Coordinator stores/deletes credentials and requests/revokes grants over the
control socket but can never read a value back; the Injector redeems grants over a
separate redemption socket. Values exist only in this store, transiently in the
Injector, and in the page they are filled into.
"""

from __future__ import annotations

__version__ = "0.1.0"
