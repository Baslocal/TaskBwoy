"""Deterministic E2E fixture: seed one genuine pending approval.

Creates a controlled database (schema v10) with the single operator and one task
in ``awaiting_approval`` holding a real ``kind='target'`` (``request_target``)
pending approval. The approval is created through the PRODUCTION Gate path
(``app.dispatch.gate_and_commit`` — the exact mechanism the M6 tests use), not a
fabricated raw row, so it carries correct task/action context, the Gate decision,
and the ``approval_requested`` audit event. A ``request_target`` approval needs
NO model call (the next_action is supplied) and NO runner on approve (approving
it materializes the discovered authorization and settles the control action).

The approval is stamped with the current time and a long timeout so the expiry
sweep can never fire during the browser test, and the runner session is seeded
CLOSED so Coordinator startup reconciliation does not abort the task.

Usage:  python tests/e2e_seed_approval.py <db_path>
Prints the seeded approval id / task id (no secret). This file is not a pytest
module (no ``test_`` prefix) and is not collected.
"""

from __future__ import annotations

import sys
from pathlib import Path

from app import auth, dispatch
from app.clock import utcnow_iso
from app.db import Database
from app.migrations import run_migrations
from app.next_action import parse_next_action

# Local throwaway fixture operator token (NOT a real credential); the Playwright
# approve spec reads the same value from E2E_OPERATOR_TOKEN.
OPERATOR_TOKEN = "e2e-approval-fixture-operator-token"


def seed(db_path: str) -> str:
    db = Database(db_path, busy_timeout_ms=5000)
    db.open()
    try:
        run_migrations(db, Path(__file__).resolve().parent.parent / "migrations")
        auth.init_operator(db, display_name="operator", token=OPERATOR_TOKEN)
        now = utcnow_iso()
        with db.transaction() as c:
            c.execute(
                "INSERT INTO tasks(id,state,state_version,title,instructions,source_channel,"
                "submission_key,created_at,updated_at,started_at,operator_id) "
                "VALUES('t1','running',0,'Release notes summary','summarize the release notes',"
                "'api','e2e-approval',?,?,?,1)", (now, now, now))
            c.execute(
                "INSERT INTO task_budgets(task_id,max_wall_sec,max_model_calls,max_cost_micro_usd,"
                "max_actions,used_actions) VALUES('t1',600,40,1000000,60,0)")
            # CLOSED session: startup reconciliation only touches OPEN sessions, so
            # it will not abort t1 (which would cancel the pending approval).
            c.execute(
                "INSERT INTO runner_sessions(id,task_id,pod_name,started_at,ended_at,exit_reason) "
                "VALUES('rs1','t1','pod1',?,?,'shutdown')", (now, now))
            c.execute(
                "INSERT INTO model_calls(id,task_id,purpose,route,provider,model,outcome,"
                "reserved_cost_micro_usd,prompt_sha256,created_at) "
                "VALUES('mc1','t1','planner','default','anthropic','m','ok',1,'h',?)", (now,))
            c.execute(
                "INSERT INTO target_authorizations(id,task_id,kind,origin,path_prefix,label,"
                "ordinal,granted_at) VALUES('tgtA','t1','operator_provided','https://example.com',"
                "'/','operator target',0,?)", (now,))
            c.execute(
                "INSERT INTO observations(id,task_id,runner_session_id,url,title,"
                "covering_target_ref,sanitized_json,created_at,obs_seq) "
                "VALUES('obs1','t1','rs1','https://example.com/','Example','tgtA',"
                "'{\"url\":\"https://example.com/\",\"elements\":[]}',?,1)", (now,))
        commit = dispatch.gate_and_commit(
            db, task_id="t1",
            action=parse_next_action({
                "type": "request_target",
                "url": "https://example.org/reports/",
                "reason": "Discovered a reports page that must be authorized to finish the task.",
            }),
            planner_call_id="mc1", now_iso=now, approval_timeout_sec=86400)
        row = db.query_one("SELECT id, kind, state FROM approvals WHERE task_id='t1'")
        assert row is not None and row["state"] == "pending" and row["kind"] == "target", row
        assert commit.kind == "awaiting_approval", commit.kind
        return str(row["id"])
    finally:
        db.close()


if __name__ == "__main__":
    approval_id = seed(sys.argv[1])
    print(f"seeded pending approval_id={approval_id} kind=target task=t1 state=awaiting_approval")
