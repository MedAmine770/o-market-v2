"""The credit ledger (docs/DESIGN.md §6). post() is the only code that moves credits."""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

import psycopg
from psycopg import AsyncConnection

MINT = UUID("00000000-0000-0000-0000-000000000001")
ESCROW = UUID("00000000-0000-0000-0000-000000000002")


class InsufficientCredits(Exception):
    pass


async def post(conn: AsyncConnection, kind: str, key: str,
               entries: list[tuple[UUID, int]], job_id: UUID | None = None) -> bool:
    """Moves credits atomically. Returns False, changing nothing, if `key` was
    already posted. Entries must sum to zero (the database also enforces this).
    Call inside the transaction that does the related work."""
    merged: dict[UUID, int] = defaultdict(int)
    for account_id, amount in entries:
        merged[account_id] += amount
    if sum(merged.values()) != 0:
        raise ValueError(f"ledger transaction {key} does not sum to zero")

    async with conn.transaction():
        cursor = await conn.execute(
            "INSERT INTO ledger_txns (kind, job_id, idempotency_key) VALUES (%s, %s, %s) "
            "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
            (kind, job_id, key),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        # In a fixed order, so two transactions can't deadlock over the same accounts.
        for account_id, amount in sorted(merged.items()):
            if amount == 0:
                continue  # renting your own machine, for example
            try:
                await conn.execute("UPDATE accounts SET balance = balance + %s WHERE id = %s",
                                   (amount, account_id))
            except psycopg.errors.CheckViolation as e:
                raise InsufficientCredits(str(account_id)) from e
            await conn.execute(
                "INSERT INTO ledger_entries (txn_id, account_id, amount) VALUES (%s, %s, %s)",
                (row["id"], account_id, amount),
            )
    return True


async def audit(conn: AsyncConnection) -> list[str]:
    """Checks the ledger's invariants. Returns what is wrong; empty means healthy."""
    problems = []
    row = await (await conn.execute("SELECT coalesce(sum(balance), 0) AS t FROM accounts")).fetchone()
    if row["t"] != 0:
        problems.append(f"balances sum to {row['t']}, not 0")

    rows = await (await conn.execute(
        "SELECT a.id, a.balance, coalesce(sum(e.amount), 0) AS history FROM accounts a "
        "LEFT JOIN ledger_entries e ON e.account_id = a.id GROUP BY a.id "
        "HAVING a.balance <> coalesce(sum(e.amount), 0)")).fetchall()
    for r in rows:
        problems.append(f"account {r['id']}: balance {r['balance']}, history says {r['history']}")

    rows = await (await conn.execute(
        "SELECT txn_id, sum(amount) AS s FROM ledger_entries GROUP BY txn_id "
        "HAVING sum(amount) <> 0")).fetchall()
    for r in rows:
        problems.append(f"transaction {r['txn_id']} sums to {r['s']}")

    row = await (await conn.execute(
        "SELECT (SELECT balance FROM accounts WHERE id = %s) AS escrow, "
        "(SELECT coalesce(sum(hold), 0) FROM jobs WHERE settled_at IS NULL) AS holds",
        (ESCROW,))).fetchone()
    if row["escrow"] != row["holds"]:
        problems.append(f"escrow holds {row['escrow']}, open jobs hold {row['holds']}")
    return problems
