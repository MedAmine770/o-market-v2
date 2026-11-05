"""The ledger's rules, against real Postgres. Credits must never appear, vanish,
or go negative, whatever the code above it does."""

from __future__ import annotations

import asyncio
import random
from uuid import UUID, uuid4

import psycopg
import pytest

from omarket import ledger
from omarket.ledger import ESCROW, MINT, InsufficientCredits


def account_of(h, user) -> UUID:
    uid = user.get("/api/me").json()["id"]
    return h.sql("SELECT id FROM accounts WHERE user_id = %s", (uid,))[0]["id"]


def post(h, key, entries, **kwargs):
    async def run():
        async with h.app.state.pool.connection() as conn, conn.transaction():
            return await ledger.post(conn, "test", key, entries, **kwargs)
    return h.run(run)


def balance_of(h, account: UUID) -> int:
    return h.sql("SELECT balance FROM accounts WHERE id = %s", (account,))[0]["balance"]


def test_signup_grant_comes_from_mint(harness):
    user = harness.user()
    assert harness.balance(user) == harness.settings.signup_grant
    assert balance_of(harness, MINT) == -harness.settings.signup_grant
    assert harness.audit() == []


def test_a_movement_is_atomic_and_recorded(harness):
    a, b = harness.user(), harness.user()
    acc_a, acc_b = account_of(harness, a), account_of(harness, b)
    assert post(harness, "k1", [(acc_a, -30), (acc_b, 30)]) is True
    assert harness.balance(a) == harness.settings.signup_grant - 30
    assert harness.balance(b) == harness.settings.signup_grant + 30
    rows = harness.sql("SELECT amount FROM ledger_entries WHERE txn_id = "
                       "(SELECT id FROM ledger_txns WHERE idempotency_key = 'k1') ORDER BY amount")
    assert [r["amount"] for r in rows] == [-30, 30]
    assert harness.audit() == []


def test_repeating_a_key_moves_nothing(harness):
    a, b = harness.user(), harness.user()
    acc_a, acc_b = account_of(harness, a), account_of(harness, b)
    assert post(harness, "same", [(acc_a, -10), (acc_b, 10)]) is True
    assert post(harness, "same", [(acc_a, -10), (acc_b, 10)]) is False
    assert harness.balance(a) == harness.settings.signup_grant - 10
    assert harness.audit() == []


def test_unbalanced_entries_are_refused_by_the_code(harness):
    user = harness.user()
    with pytest.raises(ValueError):
        post(harness, "bad", [(account_of(harness, user), 5)])
    assert harness.balance(user) == harness.settings.signup_grant


def test_unbalanced_entries_are_refused_by_the_database(harness):
    """If code ever bypassed post(), the database still refuses at commit."""
    user = harness.user()
    with psycopg.connect(harness.settings.database_conninfo) as conn, pytest.raises(
            psycopg.errors.CheckViolation, match="does not sum to zero"):
        txn = conn.execute("INSERT INTO ledger_txns (kind, idempotency_key) "
                           "VALUES ('x', 'y') RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO ledger_entries (txn_id, account_id, amount) VALUES (%s, %s, 5)",
                     (txn, account_of(harness, user)))
        conn.commit()
    assert harness.sql("SELECT 1 FROM ledger_txns WHERE idempotency_key = 'y'") == []


def test_balance_cannot_go_negative(small_grant):
    h = small_grant
    a, b = h.user(), h.user()
    acc_a, acc_b = account_of(h, a), account_of(h, b)
    with pytest.raises(InsufficientCredits):
        post(h, "over", [(acc_a, -101), (acc_b, 101)])
    assert (h.balance(a), h.balance(b)) == (100, 100)  # nothing moved, including b's side
    assert h.sql("SELECT 1 FROM ledger_txns WHERE idempotency_key = 'over'") == []
    assert h.audit() == []


def test_database_refuses_a_negative_balance_directly(small_grant):
    h = small_grant
    with pytest.raises(psycopg.errors.CheckViolation):
        h.sql("UPDATE accounts SET balance = -1 WHERE id = %s", (account_of(h, h.user()),))


def test_escrow_cannot_go_negative(harness):
    user = harness.user()
    with pytest.raises(InsufficientCredits):
        post(harness, "drain", [(ESCROW, -1), (account_of(harness, user), 1)])


@pytest.mark.parametrize("statement", [
    "UPDATE ledger_entries SET amount = 1",
    "DELETE FROM ledger_entries",
    "TRUNCATE ledger_entries CASCADE",
    "UPDATE ledger_txns SET kind = 'x'",
    "DELETE FROM ledger_txns",
    "TRUNCATE ledger_txns CASCADE",
])
def test_history_cannot_be_edited(harness, statement):
    harness.user()
    with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
        harness.sql(statement)


def test_audit_notices_a_balance_changed_behind_its_back(small_grant):
    h = small_grant
    account = account_of(h, h.user())
    h.sql("UPDATE accounts SET balance = balance + 1 WHERE id = %s", (account,))
    problems = h.audit()
    assert any("balances sum to 1" in p for p in problems)
    assert any("history says 100" in p for p in problems)


def test_concurrent_spends_cannot_overdraw(small_grant):
    """50 concurrent attempts to spend 30 from 100: exactly 3 can succeed."""
    h = small_grant
    a = h.user()
    acc_a, acc_b = account_of(h, a), account_of(h, h.user())

    async def spend(i: int) -> bool:
        try:
            async with h.app.state.pool.connection() as conn, conn.transaction():
                return await ledger.post(conn, "test", f"spend:{i}", [(acc_a, -30), (acc_b, 30)])
        except InsufficientCredits:
            return False

    async def run():
        return await asyncio.gather(*(spend(i) for i in range(50)))

    assert sum(h.run(run)) == 3
    assert h.balance(a) == 10
    assert h.audit() == []


def test_opposite_transfers_do_not_deadlock(harness):
    """Accounts lock in a fixed order, so A→B and B→A in parallel both finish."""
    a, b = account_of(harness, harness.user()), account_of(harness, harness.user())

    async def transfer(i: int):
        src, dst = (a, b) if i % 2 else (b, a)
        async with harness.app.state.pool.connection() as conn, conn.transaction():
            await ledger.post(conn, "test", f"t:{uuid4()}", [(src, -1), (dst, 1), (ESCROW, 0)])

    async def run():
        await asyncio.gather(*(transfer(i) for i in range(40)))

    harness.run(run)
    assert harness.audit() == []


def test_random_movements_keep_every_invariant(harness):
    """Whatever mix succeeds or is refused, the books still balance."""
    rng = random.Random(7217)
    accounts = [account_of(harness, harness.user()) for _ in range(4)]
    for i in range(150):
        src, dst = rng.sample(accounts, 2)
        amount = rng.randint(1, harness.settings.signup_grant)
        try:
            post(harness, f"r{i}", [(src, -amount), (dst, amount)])
        except InsufficientCredits:
            pass
    assert harness.audit() == []
    rows = harness.sql("SELECT balance FROM accounts WHERE kind = 'user'")
    assert all(r["balance"] >= 0 for r in rows)
