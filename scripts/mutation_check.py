#!/usr/bin/env python3
"""Breaks the critical logic on purpose, one change at a time, and checks that the
backend's tests notice. Covers the ledger, and job ownership and permissions.

  TEST_DATABASE_URL=... scripts/mutation_check.py [JOBS]

Each change is made in a copy, never in the working tree, and JOBS of them (default 4)
are tested at once. A surviving mutation means a real gap in the tests.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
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
    ("a job ended by the run deadline is charged", "omarket/reconciler.py",
     'reason == RUN_DEADLINE', 'reason == ""'),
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
    # ---- one failing job, and credits that can't be settled
    ("one failing job stops the pass", "omarket/reconciler.py",
     "                await _record_failure(pool, job, e)", "                raise"),
    ("a failure gives the credits back at once", "omarket/reconciler.py",
     "                await _record_failure(pool, job, e)",
     "                await _give_up(pool, coordinator, job)"),
    ("failures don't back off", "omarket/reconciler.py",
     "delay = min(MAX_RETRY_DELAY_S, 2 ** min(failures - 1, 10))", "delay = 0"),
    ("a job can fail forever", "omarket/reconciler.py",
     "> settings.settle_failing_limit_s)", "> 10 * settings.settle_failing_limit_s)"),
    ("an outage can hold credits forever", "omarket/reconciler.py",
     "> settings.escrow_limit_s:", "> 10 * settings.escrow_limit_s:"),
    ("a refund uses its own key", "omarket/reconciler.py",
     """f"job:{job['id']}:settle\"""", """f"job:{job['id']}:refund\""""),
    ("a refund ignores a settlement that came first", "omarket/reconciler.py",
     "WHERE id = %s AND settled_at IS NULL FOR UPDATE", "WHERE id = %s FOR UPDATE"),
    ("giving up leaves the job running", "omarket/reconciler.py",
     """await coordinator.cancel(job["orch_job_id"])""", "pass"),
    ("an outage counts against the job", "omarket/reconciler.py",
     "return isinstance(error, httpx.TransportError)", "return False"),
    ("text from hosts is stored as it came", "omarket/reconciler.py",
     '"".join(c if c.isprintable() else " " for c in text[:MAX_REASON_CHARS])', "text"),
    ("results are accepted after settlement", "omarket/agent_api.py",
     "WHERE id = %s AND settled_at IS NULL FOR UPDATE", "WHERE id = %s FOR UPDATE"),
    ("output can replace results after settlement", "omarket/agent_api.py",
     "            await _lock_open_job(conn, job_id)\n            os.replace", "            os.replace"),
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


def tests_notice(name: str, relative: str, old: str, new: str) -> tuple[bool, str]:
    original = (BACKEND / relative).read_text()
    if original.count(old) != 1:
        return False, f"BROKEN   {name}: expected one match in {relative}, found {original.count(old)}"
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "backend"
        for part in ("omarket", "tests", "pyproject.toml"):
            source = BACKEND / part
            if source.is_dir():
                shutil.copytree(source, copy / part, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                copy.mkdir(exist_ok=True)
                shutil.copy(source, copy / part)
        (copy / relative).write_text(original.replace(old, new))
        # `python -m` puts the copy first on the path. Checked, because testing the
        # unchanged package by mistake would look like a surviving mutation.
        python = str(BACKEND / ".venv/bin/python")
        where = subprocess.run([python, "-c", "import omarket; print(omarket.__file__)"],
                               cwd=copy, capture_output=True, text=True).stdout.strip()
        if not Path(where).resolve().is_relative_to(copy.resolve()):
            return False, f"BROKEN   {name}: would have tested {where}"
        result = subprocess.run(
            [python, "-m", "pytest", "-q", "-x", "-W", "ignore", "--no-header", "--timeout=60",
             "-p", "no:cacheprovider"], cwd=copy, capture_output=True, text=True)
    if result.returncode != 1:  # 1: tests ran and some failed. Anything else isn't proof
        return False, f"SURVIVED {name} (pytest exit {result.returncode})"
    failed = next((line for line in result.stdout.splitlines() if line.startswith("FAILED")), "")
    return True, f"caught   {name}\n           {failed[:110]}"


def main() -> int:
    jobs = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    caught = 0
    with ThreadPoolExecutor(jobs) as pool:
        for ok, line in pool.map(lambda m: tests_notice(*m), MUTATIONS):
            print(line, flush=True)
            caught += ok
    print(f"\n{caught} of {len(MUTATIONS)} caught")
    return 0 if caught == len(MUTATIONS) else 1


if __name__ == "__main__":
    sys.exit(main())
