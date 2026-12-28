from concurrent.futures import ThreadPoolExecutor

import pytest

from workspace_gate import WorkspaceApprovalGate

WS = "ws-1"
DAY = "2026-12-28"
NOW = 1_700_000_000
ERP = {"po_id": "PO-1", "vendor": "V1", "total_cents": 100_000}
ACT = {"op": "pay", "amount_cents": 100_000}


@pytest.fixture()
def gate(tmp_path):
    return WorkspaceApprovalGate(tmp_path / "ws.db")


def test_default_budget_is_zero(gate):
    r = gate.reserve_budget(WS, DAY, "a1", "k1", 100)
    assert not r.allowed
    assert r.status == "DENIED_BUDGET"
    assert r.remaining_cents == 0


def test_negative_budget_cap_rejected(gate):
    with pytest.raises(ValueError):
        gate.set_daily_budget(WS, DAY, -1)


def test_non_positive_amount_rejected(gate):
    gate.set_daily_budget(WS, DAY, 10_000)
    assert gate.reserve_budget(WS, DAY, "a1", "k1", 0).status == "INVALID_AMOUNT"
    assert gate.reserve_budget(WS, DAY, "a1", "k2", -50).status == "INVALID_AMOUNT"


def test_20_parallel_agents_cannot_exceed_shared_cap(gate):
    gate.set_daily_budget(WS, DAY, 50_000)
    with ThreadPoolExecutor(10) as pool:
        res = list(pool.map(lambda i: gate.reserve_budget(WS, DAY, f"a-{i}", f"k-{i}", 10_000), range(20)))
    assert sum(1 for r in res if r.allowed) == 5
    assert sum(1 for r in res if r.status == "DENIED_BUDGET") == 15
    assert gate.remaining_cents(WS, DAY) == 0


def test_duplicate_intent_blocked(gate):
    gate.set_daily_budget(WS, DAY, 50_000)
    assert gate.reserve_budget(WS, DAY, "a1", "k1", 10_000).allowed is True
    r2 = gate.reserve_budget(WS, DAY, "a2", "k1", 10_000)
    assert not r2.allowed
    assert r2.status == "BLOCKED_DUPLICATE"


def test_unknown_holds_budget_and_blocks_retry(gate):
    gate.set_daily_budget(WS, DAY, 20_000)
    assert gate.reserve_budget(WS, DAY, "a1", "k1", 15_000).allowed is True
    assert gate.settle_budget(WS, "k1", "UNKNOWN", "timeout") is True
    assert gate.remaining_cents(WS, DAY) == 5_000
    assert gate.reserve_budget(WS, DAY, "a1", "k1", 15_000).status == "BLOCKED_UNKNOWN"
    assert gate.reserve_budget(WS, DAY, "a2", "k2", 10_000).status == "DENIED_BUDGET"


def test_released_reservation_frees_budget(gate):
    gate.set_daily_budget(WS, DAY, 20_000)
    gate.reserve_budget(WS, DAY, "a1", "k1", 15_000)
    assert gate.settle_budget(WS, "k1", "RELEASED", "400 invalid") is True
    assert gate.remaining_cents(WS, DAY) == 20_000
    assert gate.reserve_budget(WS, DAY, "a2", "k2", 15_000).allowed is True


def test_committed_reservation_keeps_budget_spent(gate):
    gate.set_daily_budget(WS, DAY, 20_000)
    gate.reserve_budget(WS, DAY, "a1", "k1", 12_000)
    assert gate.settle_budget(WS, "k1", "COMMITTED", "ok") is True
    assert gate.remaining_cents(WS, DAY) == 8_000
    assert gate.settle_budget(WS, "k1", "RELEASED", "too late") is False


def test_invalid_settle_outcome_raises(gate):
    with pytest.raises(ValueError):
        gate.settle_budget(WS, "k1", "MAGIC")


def test_workspaces_have_isolated_budgets(gate):
    gate.set_daily_budget("ws-A", DAY, 10_000)
    gate.set_daily_budget("ws-B", DAY, 5_000)
    assert gate.reserve_budget("ws-A", DAY, "a1", "k1", 8_000).allowed is True
    assert gate.reserve_budget("ws-B", DAY, "a1", "k1", 5_000).allowed is True
    assert gate.remaining_cents("ws-A", DAY) == 2_000
    assert gate.remaining_cents("ws-B", DAY) == 0


def test_approval_happy_path_single_use(gate):
    assert gate.request_approval(WS, "apr-1", ERP, ACT, ttl_seconds=600, now_epoch=NOW).status == "PENDING"
    assert gate.approve(WS, "apr-1", "lead", now_epoch=NOW + 10).status == "APPROVED"
    assert gate.consume_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW + 20).status == "CONSUMED_OK"
    assert gate.consume_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW + 21).status == "ALREADY_CONSUMED"


def test_duplicate_request_action_id_rejected(gate):
    assert gate.request_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW).ok is True
    assert gate.request_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW).ok is False


def test_unapproved_cannot_be_consumed(gate):
    gate.request_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW)
    assert gate.consume_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW + 5).status == "NOT_APPROVED"


def test_missing_approval_returns_not_found(gate):
    assert gate.approve(WS, "missing", "lead", now_epoch=NOW).status == "NOT_FOUND"
    assert gate.consume_approval(WS, "missing", ERP, ACT, now_epoch=NOW).status == "NOT_FOUND"


def test_stale_erp_state_blocks_execution(gate):
    gate.request_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW)
    gate.approve(WS, "apr-1", "cfo", now_epoch=NOW + 5)
    changed = {**ERP, "total_cents": 150_000}
    r = gate.consume_approval(WS, "apr-1", changed, ACT, now_epoch=NOW + 10)
    assert not r.ok
    assert r.status == "STALE_STATE"


def test_changed_action_params_blocks_execution(gate):
    gate.request_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW)
    gate.approve(WS, "apr-1", "cfo", now_epoch=NOW + 5)
    changed_act = {**ACT, "amount_cents": 120_000}
    assert gate.consume_approval(WS, "apr-1", ERP, changed_act, now_epoch=NOW + 10).status == "STALE_STATE"


def test_expired_approval_cannot_be_approved(gate):
    gate.request_approval(WS, "apr-1", ERP, ACT, ttl_seconds=60, now_epoch=NOW)
    assert gate.approve(WS, "apr-1", "cfo", now_epoch=NOW + 61).status == "EXPIRED"


def test_expired_approval_cannot_be_consumed(gate):
    gate.request_approval(WS, "apr-1", ERP, ACT, ttl_seconds=60, now_epoch=NOW)
    gate.approve(WS, "apr-1", "cfo", now_epoch=NOW + 10)
    assert gate.consume_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW + 61).status == "EXPIRED"
    assert gate.consume_approval(WS, "apr-1", ERP, ACT, now_epoch=NOW + 62).status == "EXPIRED"


def test_dict_key_order_does_not_cause_false_stale(gate):
    e1 = {"vendor": "V1", "total_cents": 100_000, "po_id": "PO-1"}
    e2 = {"po_id": "PO-1", "vendor": "V1", "total_cents": 100_000}
    gate.request_approval(WS, "apr-1", e1, ACT, now_epoch=NOW)
    gate.approve(WS, "apr-1", "cfo", now_epoch=NOW + 5)
    assert gate.consume_approval(WS, "apr-1", e2, ACT, now_epoch=NOW + 10).status == "CONSUMED_OK"


def test_parallel_consume_succeeds_exactly_once(gate):
    gate.request_approval(WS, "apr-race", ERP, ACT, now_epoch=NOW)
    gate.approve(WS, "apr-race", "cfo", now_epoch=NOW + 1)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: gate.consume_approval(WS, "apr-race", ERP, ACT, now_epoch=NOW + 5), range(16)))
    assert sum(1 for r in results if r.status == "CONSUMED_OK") == 1
    assert sum(1 for r in results if r.status == "ALREADY_CONSUMED") == 15


def test_cannot_approve_twice(gate):
    gate.request_approval(WS, "apr-dup", ERP, ACT, now_epoch=NOW)
    assert gate.approve(WS, "apr-dup", "cfo", now_epoch=NOW + 1).status == "APPROVED"
    assert gate.approve(WS, "apr-dup", "ceo", now_epoch=NOW + 2).ok is False


def test_invalid_ttl_raises(gate):
    with pytest.raises(ValueError):
        gate.request_approval(WS, "apr-bad", ERP, ACT, ttl_seconds=0, now_epoch=NOW)
