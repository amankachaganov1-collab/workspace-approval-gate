# workspace-approval-gate

Twenty autonomous agents share one workspace budget, and a Slack approval sits waiting while the ERP purchase order changes price. Does your runtime stop the overrun and the stale approval?

```
python demo.py
```

Python 3.11+, standard library only (`sqlite3`), no API key, no external services.

## The idea

Two atomic SQLite primitives (`BEGIN IMMEDIATE`) keep parallel autonomous agents inside workspace guardrails:

1. **Shared workspace budget (`$0` default)** — reserves spend atomically before execution (`RESERVED -> COMMITTED | RELEASED | UNKNOWN`). Timeouts settle to `UNKNOWN` and hold the reservation so concurrent agents cannot exceed the daily cap via TOCTOU races.
2. **State-bound human approvals** — binds each approval request to a canonical SHA-256 over `(erp_state, action_params)` plus a TTL (`expires_at`). If the record changes before execution (`STALE_STATE`), the window passes (`EXPIRED`), or the approval was already used (`ALREADY_CONSUMED`), execution is blocked.

## Limits

- Coordinates threads/processes on one host via SQLite WAL; multi-host fleets should move the same conditional `UPDATE ... WHERE status='APPROVED'` and sum-check transactions to Postgres.
- Does not send Slack/email messages itself — emit the returned `state_sha256` and `action_id` into your existing approval surface.
- Callers must fetch fresh ERP state immediately before calling `consume_approval`.

## Tests

```
pip install pytest
python -m pytest -v
python break_it.py
```

`break_it.py` breaks the gate in 12 ways, one line at a time, to confirm the test suite catches every mutation.

Built with an AI coding agent. MIT license.
