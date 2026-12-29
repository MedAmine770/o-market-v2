#!/usr/bin/env python3
"""Breaks the critical logic on purpose, one change at a time, and checks that the
backend's tests notice. Covers the ledger, and job ownership and permissions.

  TEST_DATABASE_URL=... scripts/mutation_check.py

Each change is undone afterwards. A surviving mutation means a real gap in the tests.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
SQL = "omarket/migrations/001_init.sql"

OWNER_JOB = "WHERE j.id = %s AND j.user_id = %s"

MUTATIONS = [
    # ---- the ledger
    ("database lets transactions not sum to zero", SQL,
     "WHERE txn_id = NEW.txn_id) <> 0", "WHERE txn_id = NEW.txn_id) = 987654321"),
    ("database lets balances go negative", SQL,
     "CHECK (kind = 'mint' OR balance >= 0)", "CHECK (balance >= -999999999)"),
    ("database lets ledger entries be changed or deleted", SQL,
     "BEFORE UPDATE OR DELETE ON ledger_entries", "BEFORE UPDATE OF kind ON ledger_txns"),
    ("database lets ledger entries be truncated", SQL,
     "ledger_entries_no_truncate BEFORE TRUNCATE ON ledger_entries",
     "ledger_entries_no_truncate BEFORE TRUNCATE ON sessions"),
    ("code doesn't check that entries sum to zero", "omarket/ledger.py",
     "if sum(merged.values()) != 0:", "if False:"),
    ("repeating a key moves credits again", "omarket/ledger.py",
     'if row is None:\n            return False',
     'if row is None:\n            row = {"id": (await (await conn.execute("SELECT id FROM '
     'ledger_txns WHERE idempotency_key = %s", (key,))).fetchone())["id"]}'),
    ("balance isn't updated by a movement", "omarket/ledger.py",
     "balance = balance + %s WHERE id", "balance = balance + 0 * %s WHERE id"),
    ("accounts lock in any order", "omarket/ledger.py",
     "in sorted(merged.items())", "in merged.items()"),
    ("audit ignores balances that disagree with history", "omarket/ledger.py",
     'HAVING a.balance <> coalesce(sum(e.amount), 0)', 'HAVING false'),
    ("audit ignores the total", "omarket/ledger.py",
     'if row["t"] != 0:', "if False:"),
    # ---- who pays
    ("settlement can repeat", "omarket/reconciler.py",
     'f"job:{job_id}:settle"', 'f"job:{job_id}:settle:{ended_at}"'),
    ("the charge can exceed the hold", "omarket/reconciler.py",
     "metered = min(hold, max(1, math.ceil(elapsed_s)) * credits_per_second)",
     "metered = max(1, math.ceil(elapsed_s)) * credits_per_second"),
    ("a host is paid without delivering results", "omarket/reconciler.py",
     "        if sealed:\n", "        if True:\n"),
    ("a stale attempt's seal counts", "omarket/reconciler.py",
     'WHERE job_id = %s AND attempt = %s",\n            (job_id, attempt)',
     'WHERE job_id = %s AND attempt > %s",\n            (job_id, 0)'),
    ("a retry bills the earlier attempt's time", "omarket/reconciler.py",
     'started_at = job["started_at"] if same_attempt else datetime.now(UTC)',
     'started_at = job["started_at"] or datetime.now(UTC)'),
    ("a job that never started is charged", "omarket/reconciler.py",
     'return Decision(state, reason, metered if started else 0)',
     'return Decision(state, reason, metered)'),
    ("the renter isn't refunded", "omarket/reconciler.py",
     '(renter, job["hold"] - cost)]', '(renter, 0)]'),
    ("the host is paid even if unknown", "omarket/reconciler.py",
     "cost = decision.cost if host is not None else 0", "cost = decision.cost"),
    ("a job over budget still gets held", "omarket/jobs.py",
     "hold = settings.credits_per_second * body.max_runtime_s", "hold = 1"),
    # ---- job ownership and permissions
    ("anyone can read any job", "omarket/jobs.py",
     OWNER_JOB, "WHERE j.id = %s AND %s::uuid IS NOT NULL"),
    ("job lists show everyone's jobs", "omarket/jobs.py",
     'WHERE j.user_id = %s "', 'WHERE %s::uuid IS NOT NULL "'),
    ("ledgers show everyone's entries", "omarket/auth.py",
     'WHERE a.user_id = %s ORDER BY', 'WHERE %s::uuid IS NOT NULL ORDER BY'),
    ("host lists show everyone's machines", "omarket/hosts.py",
     'WHERE h.user_id = %s GROUP BY', 'WHERE %s::uuid IS NOT NULL GROUP BY'),
    ("host jobs show everyone's", "omarket/hosts.py",
     'WHERE h.user_id = %s "\n            "ORDER BY j.created_at',
     'WHERE %s::uuid IS NOT NULL "\n            "ORDER BY j.created_at'),
    ("expired sessions still work", "omarket/auth.py",
     " AND s.expires_at > now()", ""),
    ("logging out doesn't end the session", "omarket/auth.py",
     'await conn.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash(token),))',
     "pass"),
    ("any password logs in", "omarket/auth.py",
     "await asyncio.to_thread(_hasher.verify, stored, body.password)", "pass"),
    ("any host token is accepted", "omarket/agent_api.py",
     '"SELECT id, node_id FROM hosts WHERE token_hash = %s",\n'
     '                (token_hash(header[len("Bearer "):]),)',
     '"SELECT id, node_id FROM hosts WHERE token_hash <> %s LIMIT 1",\n'
     '                (b"x",)'),
    ("a host can write to another host's job", "omarket/agent_api.py",
     'remote["attempt"] != attempt or remote["node"] != host["node_id"]',
     'remote["attempt"] != attempt'),
    ("a stale attempt can write", "omarket/agent_api.py",
     'remote["attempt"] != attempt or remote["node"] != host["node_id"]',
     'remote["node"] != host["node_id"]'),
    ("output over the cap is kept", "omarket/agent_api.py",
     "if size > MAX_OUTPUT_BYTES:", "if False:"),
]


def main() -> int:
    survivors = []
    for name, relative, old, new in MUTATIONS:
        path = BACKEND / relative
        original = path.read_text()
        if original.count(old) != 1:
            print(f"BROKEN   {name}: expected one match in {relative}, found {original.count(old)}")
            survivors.append(name)
            continue
        path.write_text(original.replace(old, new))
        try:
            result = subprocess.run(
                [str(BACKEND / ".venv/bin/pytest"), "-q", "-x", "-W", "ignore", "--no-header",
                 "--timeout=60", "-p", "no:cacheprovider"],
                cwd=BACKEND, capture_output=True, text=True)
        finally:
            path.write_text(original)
        caught = result.returncode == 1
        failed = next((line for line in result.stdout.splitlines() if line.startswith("FAILED")), "")
        print(f"{'caught  ' if caught else 'SURVIVED'} {name}"
              + (f"\n           {failed[:110]}" if caught else ""), flush=True)
        if not caught:
            survivors.append(name)
    print(f"\n{len(MUTATIONS) - len(survivors)} of {len(MUTATIONS)} caught")
    for name in survivors:
        print(f"  not caught: {name}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
