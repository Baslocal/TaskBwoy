"""Minimal M2 operator CLI (`taskbwoy`).

A thin HTTP client to the loopback Coordinator API. It reads the server
bind host/port from the same configuration the Coordinator uses. M2 scope:
task submit/list/show/abort, target revoke, audit verify. No operator init,
auth, lockdown, or later-milestone admin commands.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import load_config


def _base_url() -> str:
    cfg = load_config()
    return f"http://{cfg.server.bind_host}:{cfg.server.bind_port}"


def _default_token_file() -> Path:
    """Default operator-token file: ``<config-dir>/operator_token``.

    The frozen product-surface contract (docs/05 § CLI) runs the ``taskbwoy``
    command as the ``taskbwoy`` user, reading the operator token from a ``0600``
    file. That file lives next to the config the Coordinator uses, so it is owned
    by and readable to the service identity without an explicit environment var.
    """
    from .config import resolve_config_path

    return Path(resolve_config_path()).parent / "operator_token"


def _api_token() -> str | None:
    """The operator API token for authenticated requests (M9).

    Resolution order (the token value is never taken on the command line):
    ``TASKBWOY_API_TOKEN`` env → the file named by ``TASKBWOY_API_TOKEN_FILE`` →
    the default ``<config-dir>/operator_token`` file (docs/05 § CLI).
    """
    tok = os.environ.get("TASKBWOY_API_TOKEN")
    if tok:
        return tok.strip()
    env_path = os.environ.get("TASKBWOY_API_TOKEN_FILE")
    candidate = Path(env_path) if env_path else _default_token_file()
    try:
        return candidate.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _request(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if data:
        headers["content-type"] = "application/json"
    token = _api_token()  # M9: the loopback API is authenticated from M9 onward
    if token:
        headers["authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        _base_url() + path, data=data, method=method, headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(payload)
        except json.JSONDecodeError:
            return exc.code, {"error": {"code": "http_error", "message": payload}}


def _emit(status: int, payload: Any) -> int:
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if 200 <= status < 300 else 1


def _podman_path_lenient() -> str:
    """Read only [runner].podman_path from the config file, tolerating unrelated
    invalid config. Falls back to the supported default so ExecStopPost cleanup
    is never silently skipped because some other config section is invalid."""
    import os
    import tomllib

    from .config import DEFAULT_CONFIG_PATH

    default = "/usr/bin/podman"
    path = os.environ.get("TASKBWOY_CONFIG_PATH", DEFAULT_CONFIG_PATH)
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        candidate = data.get("runner", {}).get("podman_path")
        if isinstance(candidate, str) and candidate.startswith("/"):
            return candidate
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        pass
    return default


def _orphan_cleanup() -> int:
    """Remove TaskBwoy-labelled pods via Podman only (no HTTP, no DB).

    Intended for systemd ``ExecStopPost`` after the Coordinator has stopped; the
    next startup reconciles the database against what Podman then reports. Robust
    to invalid unrelated Coordinator config (reads only the podman path).
    """
    import asyncio

    from .podman import PodmanAdapter, PodmanError
    from .runners import orphan_cleanup_external

    adapter = PodmanAdapter(_podman_path_lenient())
    try:
        removed = asyncio.run(orphan_cleanup_external(adapter))
    except PodmanError as exc:
        print(json.dumps({"podman_unavailable": str(exc)}))
        return 0
    print(json.dumps({"removed": removed}))
    return 0


def _operator_init(display_name: str, *, token_stdin: bool, token_file: str | None = None) -> int:
    """Create the single operator (id=1) directly in the database (bootstrap).

    Generates a strong random API token and prints it ONCE (store it now), or,
    with ``--token-stdin``, reads an operator-supplied token and prints nothing
    secret. Only the argon2id hash is stored; existing tasks are backfilled to
    operator 1. Refuses if the operator already exists (never overwrites a token).

    The token is also written to a ``0600`` file (default ``<config-dir>/
    operator_token``, or ``--token-file``; ``-`` skips writing) so the host CLI —
    which runs as the ``taskbwoy`` user — can authenticate from it (docs/05 § CLI).
    When ``init`` runs as ``taskbwoy``, that file is owned by and readable to the
    service identity.
    """
    from . import auth
    from .db import Database
    from .errors import OperatorAlreadyInitialized
    from .migrations import run_migrations

    cfg = load_config()
    if token_stdin:
        token = sys.stdin.readline().strip()
        if not token:
            print(json.dumps({"error": {"code": "invalid_request", "message": "empty token"}}))
            return 1
    else:
        token = auth.generate_token()

    db = Database(cfg.database.path, cfg.database.busy_timeout_ms)
    db.open()
    try:
        run_migrations(db)  # ensure schema v9 before bootstrap
        auth.init_operator(db, display_name=display_name, token=token)
    except OperatorAlreadyInitialized:
        print(json.dumps({"error": {"code": "operator_already_initialized",
                                    "message": "operator is already initialized"}}))
        return 1
    finally:
        db.close()

    out: dict[str, Any] = {"operator_initialized": True, "display_name": display_name}
    # Write the token to a 0600 file so the taskbwoy-user CLI can read it, unless
    # explicitly skipped with --token-file -.
    if token_file != "-":
        dest = Path(token_file) if token_file else _default_token_file()
        try:
            fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, token.encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(dest, 0o600)  # enforce 0600 even if the file pre-existed
            out["token_file"] = str(dest)  # the PATH only; never the token
        except OSError as exc:
            out["token_file_error"] = str(exc)
    if not token_stdin:
        # The one time the token is shown — to the operator, on their own host.
        out["api_token"] = token
        out["note"] = "store this token now; it is not recoverable and is shown only once"
    del token
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _telegram_enroll(telegram_user_id: int) -> int:
    """Bind the operator's Telegram user id directly in the database (M10 host-local
    admin, like ``operator init``): an inbound Telegram sender can never claim operator
    identity because enrollment happens only here, on the host. Requires the operator
    to exist. The numeric id is not a secret (it is shown back and audited)."""
    from .db import Database
    from .errors import DomainError
    from .migrations import run_migrations
    from .telegram import enroll_operator_telegram

    cfg = load_config()
    db = Database(cfg.database.path, cfg.database.busy_timeout_ms)
    db.open()
    try:
        run_migrations(db)  # ensure schema v10 before enrolling
        enroll_operator_telegram(db, telegram_user_id)
    except DomainError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message}}))
        return 1
    finally:
        db.close()
    print(json.dumps(
        {"telegram_enrolled": True, "telegram_user_id": telegram_user_id},
        indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taskbwoy")
    sub = parser.add_subparsers(dest="group", required=True)

    task = sub.add_parser("task").add_subparsers(dest="cmd", required=True)
    submit = task.add_parser("submit")
    submit.add_argument("--title", required=True)
    submit.add_argument("--instructions", required=True)
    submit.add_argument("--source-channel", default="api")
    submit.add_argument("--submission-key", required=True)
    submit.add_argument("--target", action="append", default=[])
    submit.add_argument("--skill")
    ls = task.add_parser("list")
    ls.add_argument("--state")
    ls.add_argument("--limit", type=int, default=100)
    show = task.add_parser("show")
    show.add_argument("id")
    abort = task.add_parser("abort")
    abort.add_argument("id")
    abort.add_argument("--reason")

    target = sub.add_parser("target").add_subparsers(dest="cmd", required=True)
    revoke = target.add_parser("revoke")
    revoke.add_argument("task_id")
    revoke.add_argument("target_ref")

    approval = sub.add_parser("approval").add_subparsers(dest="cmd", required=True)
    ap_list = approval.add_parser("list")
    ap_list.add_argument("--state", default="pending")
    ap_approve = approval.add_parser("approve")
    ap_approve.add_argument("approval_id")
    ap_approve.add_argument("--note")
    ap_deny = approval.add_parser("deny")
    ap_deny.add_argument("approval_id")
    ap_deny.add_argument("--note")

    cred = sub.add_parser("credential").add_subparsers(dest="cmd", required=True)
    cred_add = cred.add_parser("add")
    cred_add.add_argument("--name", required=True)
    cred_add.add_argument("--kind", required=True,
                          choices=["username", "password", "totp", "secret_text"])
    cred_add.add_argument("--origin", action="append", default=[], required=True,
                          help="bound origin (repeatable); fill is permitted only here")
    cred.add_parser("list")
    cred_del = cred.add_parser("delete")
    cred_del.add_argument("name")

    skill = sub.add_parser("skill").add_subparsers(dest="cmd", required=True)
    sk_stage = skill.add_parser("stage")
    sk_stage.add_argument("--manifest", required=True, help="path to a YAML skill manifest")
    sk_confirm = skill.add_parser("confirm")
    sk_confirm.add_argument("token")
    sk_confirm.add_argument("--activate", action="store_true")
    sk_activate = skill.add_parser("activate")
    sk_activate.add_argument("name")
    sk_activate.add_argument("--version", required=True)
    skill.add_parser("list")

    aud = sub.add_parser("audit").add_subparsers(dest="cmd", required=True)
    aud.add_parser("verify")

    # M9: host-local operator bootstrap (direct DB; no HTTP, no token needed).
    operator = sub.add_parser("operator").add_subparsers(dest="cmd", required=True)
    op_init = operator.add_parser("init")
    op_init.add_argument("--display-name", default="operator")
    op_init.add_argument("--token-stdin", action="store_true",
                         help="read the API token from stdin instead of generating one")
    op_init.add_argument("--token-file",
                         help="write the token to this 0600 file (default: "
                              "<config-dir>/operator_token) so the host CLI can authenticate; "
                              "use '-' to skip writing it")

    # M10: host-local Telegram operator enrollment (direct DB; no HTTP, no token).
    telegram = sub.add_parser("telegram").add_subparsers(dest="cmd", required=True)
    tg_enroll = telegram.add_parser("enroll")
    tg_enroll.add_argument("telegram_user_id", type=int,
                           help="the operator's numeric Telegram user id to enroll")

    # M9: operational lockdown (HTTP). Unlock requires token re-entry.
    lk = sub.add_parser("lockdown")
    lk.add_argument("--reason")
    unlk = sub.add_parser("unlock")
    unlk.add_argument("--token-stdin", action="store_true",
                      help="read the re-entry token from stdin instead of a no-echo prompt")

    # Local Podman-only cleanup for ExecStopPost (no HTTP, no DB writes).
    sub.add_parser("orphan-cleanup")

    args = parser.parse_args(argv)

    if args.group == "orphan-cleanup":
        return _orphan_cleanup()

    if args.group == "operator" and args.cmd == "init":
        return _operator_init(args.display_name, token_stdin=args.token_stdin,
                              token_file=args.token_file)

    if args.group == "telegram" and args.cmd == "enroll":
        return _telegram_enroll(args.telegram_user_id)

    if args.group == "lockdown":
        status, payload = _request("POST", "/v1/system/lockdown",
                                   {"reason": args.reason} if args.reason else {})
        return _emit(status, payload)

    if args.group == "unlock":
        if args.token_stdin:
            token = sys.stdin.readline().strip()
        else:
            import getpass
            token = getpass.getpass("operator API token (re-entry, no echo): ")
        if not token:
            print(json.dumps({"error": {"code": "invalid_request", "message": "empty token"}}))
            return 1
        status, payload = _request("POST", "/v1/system/unlock", {"token": token})
        del token
        return _emit(status, payload)

    if args.group == "task" and args.cmd == "submit":
        body = {
            "title": args.title, "instructions": args.instructions,
            "source_channel": args.source_channel, "submission_key": args.submission_key,
            "targets": args.target,
        }
        if args.skill:
            body["skill"] = args.skill
        status, payload = _request("POST", "/v1/tasks", body)
    elif args.group == "task" and args.cmd == "list":
        q = f"?limit={args.limit}" + (f"&state_filter={args.state}" if args.state else "")
        status, payload = _request("GET", "/v1/tasks" + q)
    elif args.group == "task" and args.cmd == "show":
        status, payload = _request("GET", f"/v1/tasks/{args.id}")
    elif args.group == "task" and args.cmd == "abort":
        status, payload = _request("POST", f"/v1/tasks/{args.id}/abort",
                                   {"reason": args.reason} if args.reason else {})
    elif args.group == "target" and args.cmd == "revoke":
        path = f"/v1/tasks/{args.task_id}/targets/{args.target_ref}/revoke"
        status, payload = _request("POST", path)
    elif args.group == "approval" and args.cmd == "list":
        status, payload = _request("GET", f"/v1/approvals?state={args.state}")
    elif args.group == "approval" and args.cmd == "approve":
        status, payload = _request("POST", f"/v1/approvals/{args.approval_id}/approve",
                                   {"note": args.note} if args.note else {})
    elif args.group == "approval" and args.cmd == "deny":
        status, payload = _request("POST", f"/v1/approvals/{args.approval_id}/deny",
                                   {"note": args.note} if args.note else {})
    elif args.group == "skill" and args.cmd == "stage":
        try:
            with open(args.manifest, encoding="utf-8") as fh:
                manifest_yaml = fh.read()
        except OSError as exc:
            print(json.dumps({"error": {"code": "manifest_unreadable", "message": str(exc)}}))
            return 1
        status, payload = _request("POST", "/v1/skills", {"manifest_yaml": manifest_yaml})
    elif args.group == "skill" and args.cmd == "confirm":
        status, payload = _request("POST", f"/v1/skills/staged/{args.token}/confirm",
                                   {"activate": bool(args.activate)})
    elif args.group == "skill" and args.cmd == "activate":
        status, payload = _request("POST", f"/v1/skills/{args.name}/activate",
                                   {"version": args.version})
    elif args.group == "skill" and args.cmd == "list":
        status, payload = _request("GET", "/v1/skills")
    elif args.group == "credential" and args.cmd == "add":
        import getpass
        value = getpass.getpass("credential value (no echo): ")  # never a CLI arg
        if not value:
            print(json.dumps({"error": {"code": "invalid_request", "message": "empty value"}}))
            return 1
        status, payload = _request("POST", "/v1/credentials", {
            "name": args.name, "kind": args.kind, "bound_origins": args.origin, "value": value})
        del value  # drop the plaintext from this process promptly
    elif args.group == "credential" and args.cmd == "list":
        status, payload = _request("GET", "/v1/credentials")
    elif args.group == "credential" and args.cmd == "delete":
        status, payload = _request("DELETE", f"/v1/credentials/{args.name}")
    elif args.group == "audit" and args.cmd == "verify":
        status, payload = _request("POST", "/v1/audit/verify")
    else:  # pragma: no cover - argparse enforces subcommands
        parser.error("unknown command")

    return _emit(status, payload)


if __name__ == "__main__":
    sys.exit(main())
