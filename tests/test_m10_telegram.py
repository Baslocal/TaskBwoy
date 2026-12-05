"""M10 Telegram integration (deterministic, via the fake transport).

Covers the frozen test contract (docs/06 § M10): a wrong Telegram user is ignored
without a response or mutation; a redelivered update produces one task; approval
callbacks for wrong-user / replay / expired / already-decided; the lockdown confirm
requirement; URL preview disabled where required; correct task/result notifications;
and host-local operator enrollment.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from conftest import REAL_MIGRATIONS
from fake_telegram import FakeTelegramTransport

import app.telegram as tg
from app import audit, dispatch, lockdown
from app.clock import utcnow_iso
from app.config import BudgetConfig, TelegramConfig
from app.db import Database
from app.errors import InvalidRequest
from app.health import AppState, Phase
from app.next_action import parse_next_action
from app.tasks import TaskService
from app.telegram import (
    InboundCallback,
    InboundMessage,
    TelegramGateway,
    TelegramWorker,
    enroll_operator_telegram,
)

OPERATOR_TG = 4242
OTHER_TG = 9999
# A group/supergroup chat id is negative and distinct from any user id (Telegram
# semantics); a private chat's id equals the user id. Used to exercise private-chat
# isolation: an operator command/callback inside a group must be ignored.
GROUP_CHAT = -1001234567890
CALLBACK_KEY = b"test-telegram-callback-key-0123456789"


def _enroll(state: AppState, telegram_id: int = OPERATOR_TG) -> None:
    state.db.execute("UPDATE operators SET telegram_user_id = ? WHERE id = 1", (telegram_id,))


def _gateway(
    state: AppState, *, web_base_url: str | None = "https://taskbwoy.lan",
) -> TelegramGateway:
    service = TaskService(state.db, BudgetConfig(), [])
    return TelegramGateway(
        db=state.db, state=state, service=service,
        config=TelegramConfig(web_base_url=web_base_url), callback_key=CALLBACK_KEY)


def _seed_target_approval(db: Database, *, task_id: str = "tg-t1", timeout: int = 86400) -> str:
    """Seed one genuine pending kind='target' approval through the production Gate path
    (as tests/e2e_seed_approval does), with the task in awaiting_approval."""
    now = utcnow_iso()
    with db.transaction() as c:
        c.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,started_at,operator_id) "
            "VALUES(?,'running',0,'Release notes summary','summarize','telegram',?,?,?,?,1)",
            (task_id, f"sk-{task_id}", now, now, now))
        c.execute(
            "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
            "max_actions,used_actions) VALUES(?,600,40,1000000,60,0)", (task_id,))
        c.execute(
            "INSERT INTO runner_sessions(id,task_id,pod_name,started_at,ended_at,exit_reason) "
            "VALUES(?,?,?,?,?,'shutdown')", (f"rs-{task_id}", task_id, f"pod-{task_id}", now, now))
        c.execute(
            "INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
            "reserved_cost_micro_usd,prompt_sha256,created_at) "
            "VALUES(?,?,'planner','default','anthropic','m','ok',1,'h',?)",
            (f"mc-{task_id}", task_id, now))
        c.execute(
            "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
            "ordinal,granted_at) VALUES(?,?,'operator_provided','https://example.com','/','t',0,?)",
            (f"tgt-{task_id}", task_id, now))
        c.execute(
            "INSERT INTO observations(id,task_id,runner_session_id,url,title,covering_target_ref,"
            "sanitized_json,created_at,obs_seq) VALUES(?,?,?,'https://example.com/','Example',?,"
            "'{\"url\":\"https://example.com/\",\"elements\":[]}',?,1)",
            (f"obs-{task_id}", task_id, f"rs-{task_id}", f"tgt-{task_id}", now))
    dispatch.gate_and_commit(
        db, task_id=task_id,
        action=parse_next_action({
            "type": "request_target", "url": "https://example.org/reports/",
            "reason": "Discovered a reports page that must be authorized."}),
        planner_call_id=f"mc-{task_id}", now_iso=now, approval_timeout_sec=timeout)
    row = db.query_one("SELECT id FROM approvals WHERE task_id = ? AND state='pending'", (task_id,))
    assert row is not None
    return str(row["id"])


# -- identity -------------------------------------------------------------------


async def test_unenrolled_message_ignored_no_reply(bootstrapped_state: AppState) -> None:
    # No operator enrolled yet (telegram_user_id NULL): the message is ignored (logged
    # on the host, never a reply) and nothing is submitted.
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OTHER_TG, chat_id=OTHER_TG,
                                             text="/task do something"))
    assert fake.sent == []
    assert bootstrapped_state.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0


async def test_wrong_user_ignored_no_reply_no_mutation(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OTHER_TG, chat_id=OTHER_TG,
                                             text="/task https://example.com/ do it"))
    assert fake.sent == []
    assert bootstrapped_state.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0


# -- private-chat isolation -----------------------------------------------------


async def test_private_chat_command_accepted(bootstrapped_state: AppState) -> None:
    # The enrolled operator in their OWN private chat (chat_id == from_id) is served.
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG,
                                             chat_id=OPERATOR_TG, text="/status"))
    assert len(fake.sent) == 1 and "TaskBwoy:" in fake.last.text


async def test_group_chat_command_ignored_no_reply(bootstrapped_state: AppState) -> None:
    # The SAME enrolled operator issuing a command inside a group must get NO reply into
    # the group and must not submit a task — private information never leaks to a shared
    # chat (docs/05 § Telegram).
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(
        update_id=1, from_id=OPERATOR_TG, chat_id=GROUP_CHAT,
        text="/task Summarize https://example.com/"))
    assert fake.sent == []
    assert bootstrapped_state.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0
    # /status in a group is likewise silent (no health/approval counts leaked).
    await gw.on_message(fake, InboundMessage(
        update_id=2, from_id=OPERATOR_TG, chat_id=GROUP_CHAT, text="/status"))
    assert fake.sent == []


async def test_group_chat_callback_ignored(bootstrapped_state: AppState) -> None:
    # An approval callback pressed in a group (even by the enrolled operator, with a
    # valid nonce) decides nothing and answers nothing — the approval stays pending.
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=GROUP_CHAT, message_id=9,
        data=f"ap:{approval_id}:{nonce}"))
    assert fake.answered == [] and fake.edited == []
    assert bootstrapped_state.db.query_one(
        "SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == "pending"
    assert bootstrapped_state.db.query_one(
        "SELECT COUNT(*) AS n FROM target_authorizations "
        "WHERE task_id='tg-t1' AND kind='operator_approved_discovered'")["n"] == 0


# -- /task ----------------------------------------------------------------------


async def test_task_submits_with_link_and_preview_off(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state, web_base_url="https://taskbwoy.lan")
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(
        update_id=50, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
        text="/task Summarize https://example.com/ for me"))
    assert len(fake.sent) == 1
    reply = fake.last
    assert "https://taskbwoy.lan/tasks/" in reply.text
    assert reply.disable_preview is True  # the reply carries a URL
    row = bootstrapped_state.db.query_one(
        "SELECT id, source_channel, submission_key FROM tasks WHERE source_channel='telegram'")
    assert row is not None and row["submission_key"] == "50"
    targets = bootstrapped_state.db.query_all(
        "SELECT origin FROM target_authorizations WHERE task_id = ?", (row["id"],))
    assert [t["origin"] for t in targets] == ["https://example.com"]


async def test_duplicate_update_makes_one_task(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    msg = InboundMessage(update_id=77, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                         text="/task Visit https://example.com/")
    await gw.on_message(fake, msg)
    await gw.on_message(fake, msg)  # redelivered update_id
    assert len(fake.sent) == 2
    assert "Already submitted" in fake.sent[1].text
    assert bootstrapped_state.db.query_one(
        "SELECT COUNT(*) AS n FROM tasks WHERE submission_key='77'")["n"] == 1


async def test_task_without_text_shows_usage(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/task   "))
    assert "Usage:" in fake.last.text
    assert bootstrapped_state.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 0


# -- /status --------------------------------------------------------------------


async def test_status_reports_counts_and_no_url_preview(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    bootstrapped_state.phase = Phase.RUNNING
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/status"))
    text = fake.last.text
    assert "Lockdown: off" in text and "Pending approvals: 0" in text
    assert fake.last.disable_preview is False  # no URL in a status reply


# -- /abort ---------------------------------------------------------------------


async def test_abort_queued_task(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    service = TaskService(bootstrapped_state.db, BudgetConfig(), [])
    from app.tasks import TaskSubmission
    task, _ = service.create(TaskSubmission(
        title="t", instructions="i", source_channel="telegram", submission_key="abort-k",
        targets=["https://example.com/"]))
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text=f"/abort {task.id}"))
    assert f"Task {task.id} is now aborted." == fake.last.text
    assert bootstrapped_state.db.query_one(
        "SELECT state FROM tasks WHERE id=?", (task.id,))["state"] == "aborted"


async def test_abort_unknown_task(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/abort does-not-exist"))
    assert "Could not abort" in fake.last.text


# -- /lockdown ------------------------------------------------------------------


async def test_lockdown_requires_confirm(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/lockdown"))
    # A confirm message with a Confirm + Cancel keyboard — lockdown is NOT engaged yet.
    assert fake.last.buttons and len(fake.last.buttons[0]) == 2
    assert not lockdown.is_locked(bootstrapped_state.db)
    # Pressing Confirm (valid nonce) engages it.
    nonce = gw._sign("lockdown")
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb1", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=1,
        data=f"lk:{nonce}"))
    assert lockdown.is_locked(bootstrapped_state.db)
    assert fake.answered[-1][1].startswith("Lockdown engaged")
    assert fake.edited  # buttons removed after the decision


async def test_lockdown_cancel(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=1, data="lkx"))
    assert not lockdown.is_locked(bootstrapped_state.db)
    assert fake.answered[-1][1] == "Lockdown cancelled."


async def test_lockdown_bad_nonce_ignored(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=1, data="lk:bad"))
    assert not lockdown.is_locked(bootstrapped_state.db)
    assert fake.answered[-1][1] == "Invalid button."


async def test_lockdown_wrong_user_callback_ignored(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign("lockdown")
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OTHER_TG, chat_id=OTHER_TG, message_id=1, data=f"lk:{nonce}"))
    assert not lockdown.is_locked(bootstrapped_state.db)
    assert fake.answered == []  # ignored without a response


# -- /approvals + approval callbacks --------------------------------------------


async def test_approvals_list_has_context_and_buttons(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/approvals"))
    assert len(fake.sent) == 1
    msg = fake.last
    assert "https://example.org/reports/" in msg.text  # exact scope shown
    assert msg.disable_preview is True
    labels = [b.text for row in msg.buttons for b in row]
    assert any("Approve" in x for x in labels) and any("Deny" in x for x in labels)


async def test_approvals_none(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_message(fake, InboundMessage(update_id=1, from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                                             text="/approvals"))
    assert fake.last.text == "No pending approvals."


async def test_approve_callback_grants(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=9,
        data=f"ap:{approval_id}:{nonce}"))
    assert fake.answered[-1] == ("cb", "Approved.")
    assert fake.edited  # buttons removed
    db = bootstrapped_state.db
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == (
        "approved")
    assert db.query_one("SELECT state FROM tasks WHERE id='tg-t1'")["state"] == "running"
    # Exactly one discovered authorization materialized at the exact requested scope.
    disc = db.query_all(
        "SELECT origin, path_prefix FROM target_authorizations "
        "WHERE task_id='tg-t1' AND kind='operator_approved_discovered'")
    assert [(d["origin"], d["path_prefix"]) for d in disc] == [("https://example.org", "/reports/")]


async def test_deny_callback(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=9,
        data=f"dn:{approval_id}:{nonce}"))
    assert fake.answered[-1] == ("cb", "Denied.")
    db = bootstrapped_state.db
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == (
        "denied")
    assert db.query_one("SELECT state FROM tasks WHERE id='tg-t1'")["state"] == "running"


async def test_approve_callback_replay_is_rejected_once_decided(
    bootstrapped_state: AppState,
) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    cb = InboundCallback(callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG,
                         message_id=9, data=f"ap:{approval_id}:{nonce}")
    await gw.on_callback(fake, cb)                 # first: approved
    await gw.on_callback(fake, cb)                 # replay (same valid nonce): rejected
    assert fake.answered[0] == ("cb", "Approved.")
    assert "pending" in fake.answered[1][1].lower()  # "...is not pending..."
    # No double dispatch: still exactly one discovered authorization.
    disc = bootstrapped_state.db.query_all(
        "SELECT 1 FROM target_authorizations "
        "WHERE task_id='tg-t1' AND kind='operator_approved_discovered'")
    assert len(disc) == 1


async def test_approve_callback_wrong_user_ignored(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OTHER_TG, chat_id=OTHER_TG, message_id=9,
        data=f"ap:{approval_id}:{nonce}"))
    assert fake.answered == []  # ignored
    assert bootstrapped_state.db.query_one(
        "SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == "pending"


async def test_approve_callback_bad_nonce_rejected(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=9,
        data=f"ap:{approval_id}:deadbeefdeadbeef"))
    assert fake.answered[-1] == ("cb", "Invalid or expired button.")
    assert bootstrapped_state.db.query_one(
        "SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == "pending"


async def test_approve_callback_expired(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    # Force the approval past its deadline.
    bootstrapped_state.db.execute(
        "UPDATE approvals SET expires_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (approval_id,))
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    nonce = gw._sign(approval_id)
    await gw.on_callback(fake, InboundCallback(
        callback_id="cb", from_id=OPERATOR_TG, chat_id=OPERATOR_TG, message_id=9,
        data=f"ap:{approval_id}:{nonce}"))
    assert "expired" in fake.answered[-1][1].lower()
    db = bootstrapped_state.db
    assert db.query_one("SELECT state FROM approvals WHERE id=?", (approval_id,))["state"] == (
        "expired")
    row = db.query_one("SELECT state, state_reason FROM tasks WHERE id='tg-t1'")
    assert row["state"] == "failed" and row["state_reason"] == "approval_expired"
    # No discovered authorization was granted.
    assert bootstrapped_state.db.query_one(
        "SELECT COUNT(*) AS n FROM target_authorizations "
        "WHERE task_id='tg-t1' AND kind='operator_approved_discovered'")["n"] == 0


# -- notifications --------------------------------------------------------------


async def test_notify_completed_with_summary(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    db = bootstrapped_state.db
    now = utcnow_iso()
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at,result_json,operator_id) "
        "VALUES('done1','completed',0,'My task','i','telegram','k',?,?,?,1)",
        (now, now, '{"summary": "all done"}'))
    gw = _gateway(bootstrapped_state, web_base_url="https://taskbwoy.lan")
    fake = FakeTelegramTransport()
    await gw.notify(fake, event_type="task_state_changed", task_id="done1",
                    payload={"from": "running", "to": "completed", "reason": "done"})
    assert len(fake.sent) == 1
    text = fake.last.text
    assert "Completed" in text and "My task" in text and "all done" in text
    assert "https://taskbwoy.lan/tasks/done1" in text
    assert fake.last.disable_preview is True


async def test_notify_failed(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    db = bootstrapped_state.db
    now = utcnow_iso()
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at,operator_id) "
        "VALUES('fail1','failed',0,'Broken','i','telegram','k2',?,?,1)", (now, now))
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.notify(fake, event_type="task_state_changed", task_id="fail1",
                    payload={"from": "running", "to": "failed", "reason": "budget_cost_exceeded"})
    assert "Failed" in fake.last.text and "budget_cost_exceeded" in fake.last.text


async def test_notify_approval_requested_sends_buttons(bootstrapped_state: AppState) -> None:
    _enroll(bootstrapped_state)
    approval_id = _seed_target_approval(bootstrapped_state.db)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.notify(fake, event_type="approval_requested", task_id="tg-t1",
                    payload={"approval_id": approval_id})
    assert len(fake.sent) == 1
    labels = [b.text for row in fake.last.buttons for b in row]
    assert any("Approve" in x for x in labels) and any("Deny" in x for x in labels)


async def test_notify_non_terminal_is_silent(bootstrapped_state: AppState) -> None:
    # Only completed/failed transitions and approval_requested notify; a non-terminal
    # transition (e.g. running) produces no Telegram message.
    _enroll(bootstrapped_state)
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    for to in ("starting", "running", "awaiting_approval"):
        await gw.notify(fake, event_type="task_state_changed", task_id="whatever",
                        payload={"from": "queued", "to": to, "reason": "x"})
    assert fake.sent == []


async def test_notify_no_operator_is_silent(bootstrapped_state: AppState) -> None:
    # telegram_user_id NULL → no one to notify.
    db = bootstrapped_state.db
    now = utcnow_iso()
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at,operator_id) "
        "VALUES('x','completed',0,'t','i','telegram','k3',?,?,1)", (now, now))
    gw = _gateway(bootstrapped_state)
    fake = FakeTelegramTransport()
    await gw.notify(fake, event_type="task_state_changed", task_id="x",
                    payload={"to": "completed"})
    assert fake.sent == []


# -- enrollment -----------------------------------------------------------------


def test_enroll_sets_id_and_audits(bootstrapped_state: AppState) -> None:
    db = bootstrapped_state.db
    enroll_operator_telegram(db, 555)
    row = db.query_one("SELECT telegram_user_id FROM operators WHERE id=1")
    assert row["telegram_user_id"] == 555
    ev = db.query_one(
        "SELECT actor, payload_json FROM audit_events WHERE event_type='telegram_enrolled'")
    assert ev is not None and ev["actor"] == "operator"
    assert db.readonly(audit.verify_chain).ok  # chain still verifies


def test_enroll_requires_operator(tmp_path: Path) -> None:
    from app.migrations import run_migrations
    db = Database(str(tmp_path / "noop.db"), busy_timeout_ms=5000)
    db.open()
    try:
        run_migrations(db, REAL_MIGRATIONS)  # no operator seeded
        with pytest.raises(InvalidRequest, match="operator is not initialized"):
            enroll_operator_telegram(db, 1)
    finally:
        db.close()


# -- worker: notification dedup across restart ----------------------------------


async def test_worker_notifies_only_events_after_start(
    bootstrapped_state: AppState, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tg, "_NOTIFY_POLL_SEC", 0.02)
    _enroll(bootstrapped_state)
    db = bootstrapped_state.db
    now = utcnow_iso()
    # A task that completed BEFORE the worker starts, with its completion audit event.
    db.execute(
        "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
        "submission_key,created_at,updated_at,operator_id) "
        "VALUES('old','completed',0,'Old','i','telegram','old-k',?,?,1)", (now, now))
    with db.transaction() as c:
        audit.append(c, event_type="task_state_changed", actor="system", task_id="old",
                     payload={"from": "running", "to": "completed", "reason": "done"})

    fake = FakeTelegramTransport()
    service = TaskService(db, BudgetConfig(), [])
    worker = TelegramWorker(db=db, state=bootstrapped_state, service=service,
                            config=TelegramConfig(web_base_url="https://taskbwoy.lan"),
                            bot_token="123456:fake-bot-token", transport_factory=lambda: fake)
    await worker.start()
    try:
        await asyncio.sleep(0.15)
        # The pre-existing completion is NOT re-sent (cursor started at the head).
        assert not any("Completed" in t for t in fake.texts())
        # A NEW completion after start IS notified.
        db.execute(
            "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
            "submission_key,created_at,updated_at,operator_id) "
            "VALUES('new','completed',0,'Fresh','i','telegram','new-k',?,?,1)",
            (utcnow_iso(), utcnow_iso()))
        with db.transaction() as c:
            audit.append(c, event_type="task_state_changed", actor="system", task_id="new",
                         payload={"from": "running", "to": "completed", "reason": "done"})
        await asyncio.sleep(0.15)
        assert any("Fresh" in t for t in fake.texts())
    finally:
        await worker.stop()
    assert fake.closed
