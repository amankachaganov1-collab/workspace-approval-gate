"""Atomic shared budgets and state-bound human approvals for parallel workspace agents.

Pure Python 3.11+ standard library (sqlite3). No network calls, no LLM, no API keys.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class BudgetResult:
    allowed: bool
    status: str  # RESERVED | DENIED_BUDGET | BLOCKED_DUPLICATE | BLOCKED_UNKNOWN | INVALID_AMOUNT
    remaining_cents: int
    detail: str


@dataclass(frozen=True)
class ApprovalResult:
    ok: bool
    status: str  # PENDING | APPROVED | REJECTED | CONSUMED_OK | NOT_FOUND | NOT_APPROVED | ALREADY_CONSUMED | EXPIRED | STALE_STATE
    state_sha256: str
    detail: str


def canonical_state_sha256(erp_state: dict[str, Any], action_params: dict[str, Any]) -> str:
    """Canonical SHA-256 binding an approval to both the target ERP record and exact action."""
    payload = {"erp_state": erp_state, "action_params": action_params}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class WorkspaceApprovalGate:
    """Thread-safe SQLite coordinator preventing TOCTOU budget overruns and stale approvals."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workspace_budgets (
                        workspace_id TEXT NOT NULL,
                        day TEXT NOT NULL,
                        cap_cents INTEGER NOT NULL,
                        PRIMARY KEY (workspace_id, day)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS budget_reservations (
                        workspace_id TEXT NOT NULL,
                        intent_key TEXT NOT NULL,
                        day TEXT NOT NULL,
                        agent_id TEXT NOT NULL,
                        amount_cents INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        detail TEXT,
                        PRIMARY KEY (workspace_id, intent_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS approvals (
                        workspace_id TEXT NOT NULL,
                        action_id TEXT NOT NULL,
                        state_sha256 TEXT NOT NULL,
                        status TEXT NOT NULL,
                        expires_at INTEGER NOT NULL,
                        approver TEXT,
                        PRIMARY KEY (workspace_id, action_id)
                    )
                    """
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def set_daily_budget(self, workspace_id: str, day: str, cap_cents: int) -> None:
        if cap_cents < 0:
            raise ValueError("cap_cents must be >= 0")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO workspace_budgets (workspace_id, day, cap_cents)
                    VALUES (?, ?, ?)
                    ON CONFLICT(workspace_id, day) DO UPDATE SET cap_cents=excluded.cap_cents
                    """,
                    (workspace_id, day, cap_cents),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def _budget_totals(self, conn: sqlite3.Connection, workspace_id: str, day: str) -> tuple[int, int]:
        cap_row = conn.execute(
            "SELECT cap_cents FROM workspace_budgets WHERE workspace_id=? AND day=?",
            (workspace_id, day),
        ).fetchone()
        # Default budget is strictly $0 until explicitly granted.
        cap_cents = int(cap_row["cap_cents"]) if cap_row else 0
        used_row = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0) AS used
            FROM budget_reservations
            WHERE workspace_id=? AND day=? AND status IN ('RESERVED', 'COMMITTED', 'UNKNOWN')
            """,
            (workspace_id, day),
        ).fetchone()
        return cap_cents, int(used_row["used"])

    def reserve_budget(
        self,
        workspace_id: str,
        day: str,
        agent_id: str,
        intent_key: str,
        amount_cents: int,
    ) -> BudgetResult:
        if amount_cents <= 0:
            return BudgetResult(False, "INVALID_AMOUNT", 0, "amount_cents must be > 0")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cap_cents, used_cents = self._budget_totals(conn, workspace_id, day)
                remaining = max(0, cap_cents - used_cents)

                existing = conn.execute(
                    "SELECT status FROM budget_reservations WHERE workspace_id=? AND intent_key=?",
                    (workspace_id, intent_key),
                ).fetchone()
                if existing is not None:
                    st = str(existing["status"])
                    conn.execute("COMMIT")
                    if st == "UNKNOWN":
                        return BudgetResult(False, "BLOCKED_UNKNOWN", remaining, "prior attempt outcome is UNKNOWN")
                    return BudgetResult(False, "BLOCKED_DUPLICATE", remaining, f"intent already {st}")

                if used_cents + amount_cents > cap_cents:
                    conn.execute("COMMIT")
                    return BudgetResult(
                        False,
                        "DENIED_BUDGET",
                        remaining,
                        f"requested {amount_cents} exceeds remaining {remaining} (cap {cap_cents})",
                    )

                conn.execute(
                    """
                    INSERT INTO budget_reservations (workspace_id, intent_key, day, agent_id, amount_cents, status, detail)
                    VALUES (?, ?, ?, ?, ?, 'RESERVED', 'reserved before execution')
                    """,
                    (workspace_id, intent_key, day, agent_id, amount_cents),
                )
                conn.execute("COMMIT")
                return BudgetResult(
                    True,
                    "RESERVED",
                    cap_cents - used_cents - amount_cents,
                    f"reserved {amount_cents} for {agent_id}",
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def settle_budget(self, workspace_id: str, intent_key: str, outcome: str, detail: str = "") -> bool:
        if outcome not in {"COMMITTED", "RELEASED", "UNKNOWN"}:
            raise ValueError("outcome must be COMMITTED, RELEASED, or UNKNOWN")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE budget_reservations SET status=?, detail=? WHERE workspace_id=? AND intent_key=? AND status='RESERVED'",
                    (outcome, detail or outcome, workspace_id, intent_key),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            finally:
                conn.close()

    def remaining_cents(self, workspace_id: str, day: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cap_cents, used_cents = self._budget_totals(conn, workspace_id, day)
                return max(0, cap_cents - used_cents)
            finally:
                conn.close()

    def request_approval(
        self,
        workspace_id: str,
        action_id: str,
        erp_state: dict[str, Any],
        action_params: dict[str, Any],
        *,
        ttl_seconds: int = 900,
        now_epoch: int | None = None,
    ) -> ApprovalResult:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1")
        now = int(time.time()) if now_epoch is None else now_epoch
        digest = canonical_state_sha256(erp_state, action_params)
        expires_at = now + ttl_seconds

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT state_sha256 FROM approvals WHERE workspace_id=? AND action_id=?",
                    (workspace_id, action_id),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "ALREADY_CONSUMED", str(existing["state_sha256"]), "action_id already exists")

                conn.execute(
                    """
                    INSERT INTO approvals (workspace_id, action_id, state_sha256, status, expires_at, approver)
                    VALUES (?, ?, ?, 'PENDING', ?, NULL)
                    """,
                    (workspace_id, action_id, digest, expires_at),
                )
                conn.execute("COMMIT")
                return ApprovalResult(True, "PENDING", digest, f"awaiting approval until {expires_at}")
            finally:
                conn.close()

    def approve(
        self,
        workspace_id: str,
        action_id: str,
        approver: str,
        *,
        now_epoch: int | None = None,
    ) -> ApprovalResult:
        now = int(time.time()) if now_epoch is None else now_epoch
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT state_sha256, status, expires_at FROM approvals WHERE workspace_id=? AND action_id=?",
                    (workspace_id, action_id),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "NOT_FOUND", "", "approval request not found")
                if str(row["status"]) != "PENDING":
                    conn.execute("COMMIT")
                    return ApprovalResult(False, str(row["status"]), str(row["state_sha256"]), f"cannot approve from status {row['status']}")
                if now > int(row["expires_at"]):
                    conn.execute("UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?", (workspace_id, action_id))
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "EXPIRED", str(row["state_sha256"]), "approval window expired")
                conn.execute(
                    "UPDATE approvals SET status='APPROVED', approver=? WHERE workspace_id=? AND action_id=? AND status='PENDING'",
                    (approver.strip(), workspace_id, action_id),
                )
                conn.execute("COMMIT")
                return ApprovalResult(True, "APPROVED", str(row["state_sha256"]), f"approved by {approver.strip()}")
            finally:
                conn.close()

    def consume_approval(
        self,
        workspace_id: str,
        action_id: str,
        current_erp_state: dict[str, Any],
        current_action_params: dict[str, Any],
        *,
        now_epoch: int | None = None,
    ) -> ApprovalResult:
        """Atomically verify freshness, exact ERP+action SHA-256, and single-use consumption."""
        now = int(time.time()) if now_epoch is None else now_epoch
        live_digest = canonical_state_sha256(current_erp_state, current_action_params)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT state_sha256, status, expires_at FROM approvals WHERE workspace_id=? AND action_id=?",
                    (workspace_id, action_id),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "NOT_FOUND", live_digest, "approval request not found")

                st = str(row["status"])
                stored_digest = str(row["state_sha256"])

                if st == "CONSUMED":
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "ALREADY_CONSUMED", live_digest, "approval already consumed once")
                if st == "EXPIRED":
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "EXPIRED", live_digest, "approval expired")
                if st != "APPROVED":
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "NOT_APPROVED", live_digest, f"approval status is {st}")
                if now > int(row["expires_at"]):
                    conn.execute("UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?", (workspace_id, action_id))
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "EXPIRED", live_digest, "approval expired before execution")
                if live_digest != stored_digest:
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "STALE_STATE", live_digest, "ERP state or action params changed after approval")

                cur = conn.execute(
                    "UPDATE approvals SET status='CONSUMED' WHERE workspace_id=? AND action_id=? AND status='APPROVED'",
                    (workspace_id, action_id),
                )
                if cur.rowcount != 1:
                    conn.execute("COMMIT")
                    return ApprovalResult(False, "ALREADY_CONSUMED", live_digest, "lost concurrent consume race")
                conn.execute("COMMIT")
                return ApprovalResult(True, "CONSUMED_OK", live_digest, "state matched and approval consumed once")
            finally:
                conn.close()
