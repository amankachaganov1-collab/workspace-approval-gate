"""Run: python demo.py"""
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from workspace_gate import WorkspaceApprovalGate


def main() -> None:
    ws = "acme-ops"
    day = "2026-12-28"
    with tempfile.TemporaryDirectory() as tmp:
        gate = WorkspaceApprovalGate(Path(tmp) / "ws.db")
        gate.set_daily_budget(ws, day, cap_cents=50_000)

        # 20 parallel agents each try to reserve $100 (10,000 cents) from a $500 shared budget.
        def try_agent(i: int):
            return gate.reserve_budget(ws, day, f"agent-{i}", f"po-{i}", 10_000)

        with ThreadPoolExecutor(10) as pool:
            results = list(pool.map(try_agent, range(20)))
        allowed = sum(1 for r in results if r.allowed)
        denied = sum(1 for r in results if r.status == "DENIED_BUDGET")
        print(f"20 parallel agents ($100 each) vs $500 cap -> ALLOWED={allowed}, DENIED={denied}, REMAINING=${gate.remaining_cents(ws, day)/100:.2f}")

        # Agent #0 hits timeout -> mark UNKNOWN so budget stays locked.
        gate.settle_budget(ws, "po-0", "UNKNOWN", "504 from supplier API")
        print(f"After po-0 timeout marked UNKNOWN -> REMAINING=${gate.remaining_cents(ws, day)/100:.2f}")

        # State-bound approval demo: ERP PO price changes before execution.
        erp_po = {"po_id": "PO-901", "vendor": "North Supply", "total_cents": 420_000, "iban_last4": "4421"}
        action = {"op": "release_wire", "amount_cents": 420_000}
        gate.request_approval(ws, "apr-901", erp_po, action, ttl_seconds=600, now_epoch=1_700_000_000)
        gate.approve(ws, "apr-901", "cfo@acme.test", now_epoch=1_700_000_030)

        tampered_po = {**erp_po, "total_cents": 480_000}
        r_stale = gate.consume_approval(ws, "apr-901", tampered_po, action, now_epoch=1_700_000_060)
        r_ok = gate.consume_approval(ws, "apr-901", erp_po, action, now_epoch=1_700_000_061)
        r_replay = gate.consume_approval(ws, "apr-901", erp_po, action, now_epoch=1_700_000_062)

        print(f"Consume with changed ERP price  -> {r_stale.status} ({r_stale.detail})")
        print(f"Consume with exact ERP snapshot -> {r_ok.status} ({r_ok.detail})")
        print(f"Replay same approval again      -> {r_replay.status} ({r_replay.detail})")


if __name__ == "__main__":
    main()
