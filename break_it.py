"""Break the gate on purpose, one line at a time, and see whether the tests notice: python break_it.py"""
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).parent
MUTANTS = {
    "default budget not zero": ("cap_cents = int(cap_row[\"cap_cents\"]) if cap_row else 0", "cap_cents = int(cap_row[\"cap_cents\"]) if cap_row else 999999"),
    "unknown frees budget": ("WHERE workspace_id=? AND day=? AND status IN ('RESERVED', 'COMMITTED', 'UNKNOWN')", "WHERE workspace_id=? AND day=? AND status IN ('RESERVED', 'COMMITTED')"),
    "duplicate intent allowed": ("if existing is not None:\n                    st = str(existing[\"status\"])", "if False:\n                    st = ''"),
    "unknown not blocked": ('if st == "UNKNOWN":', "if False:"),
    "budget cap ignored": ("if used_cents + amount_cents > cap_cents:", "if False:"),
    "settle ignores status": ("WHERE workspace_id=? AND intent_key=? AND status='RESERVED'", "WHERE workspace_id=? AND intent_key=?"),
    "approve expiry ignored": (
        "                if now > int(row[\"expires_at\"]):\n                    conn.execute(\"UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?\", (workspace_id, action_id))\n                    conn.execute(\"COMMIT\")\n                    return ApprovalResult(False, \"EXPIRED\", str(row[\"state_sha256\"]), \"approval window expired\")",
        "                if False:\n                    conn.execute(\"UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?\", (workspace_id, action_id))\n                    conn.execute(\"COMMIT\")\n                    return ApprovalResult(False, \"EXPIRED\", str(row[\"state_sha256\"]), \"approval window expired\")",
    ),
    "consume replay allowed": ('if st == "CONSUMED":', "if False:"),
    "consume unapproved allowed": ('if st != "APPROVED":', "if False:"),
    "stale state ignored": ("if live_digest != stored_digest:", "if False:"),
    "consume expiry ignored": (
        "                if now > int(row[\"expires_at\"]):\n                    conn.execute(\"UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?\", (workspace_id, action_id))\n                    conn.execute(\"COMMIT\")\n                    return ApprovalResult(False, \"EXPIRED\", live_digest, \"approval expired before execution\")",
        "                if False:\n                    conn.execute(\"UPDATE approvals SET status='EXPIRED' WHERE workspace_id=? AND action_id=?\", (workspace_id, action_id))\n                    conn.execute(\"COMMIT\")\n                    return ApprovalResult(False, \"EXPIRED\", live_digest, \"approval expired before execution\")",
    ),
    "invalid amount allowed": ("if amount_cents <= 0:", "if False:"),
}


def run(item):
    name, (old, new) = item
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for file in SRC.glob("*.py"):
            shutil.copy(file, tmp)
        target = Path(tmp) / "workspace_gate.py"
        text = target.read_text(encoding="utf-8")
        if name != "ORIGINAL":
            assert text.count(old) == 1, f"{name}: {text.count(old)} matches"
            target.write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "test_workspace_gate.py"],
            cwd=tmp, capture_output=True, text=True, timeout=60,
        )
        lines = done.stdout.strip().splitlines()
        return name, done.returncode, lines[-1] if lines else done.stderr.strip()[-80:]


if __name__ == "__main__":
    missed = []
    with ThreadPoolExecutor(5) as pool:
        for name, code, last in pool.map(run, [("ORIGINAL", ("", "")), *MUTANTS.items()]):
            fine = (code == 0) == (name == "ORIGINAL")
            missed += [] if fine else [name]
            print(f"{'ok    ' if fine else 'MISSED'} {name}: {last}")
    sys.exit(1 if missed else 0)
