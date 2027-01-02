"""Accounts and server-side sessions (docs/DESIGN.md D4)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import AsyncConnection
from pydantic import BaseModel

from . import ledger

COOKIE = "omarket_session"
SESSION_LIFETIME = timedelta(days=7)
MIN_PASSWORD_LENGTH = 8

router = APIRouter(prefix="/api")
_hasher = PasswordHasher()
# Each hash takes 64 MiB. Without a limit, a burst of logins could use up the
# service's memory (compose.yaml). The rest of the burst waits its turn.
MAX_HASHES_AT_ONCE = 4
_hash_threads = ThreadPoolExecutor(MAX_HASHES_AT_ONCE, thread_name_prefix="hash")
# Verified against when the email is unknown or has no password, so timing doesn't reveal
# which emails exist. Its password is random, so verifying against it always fails.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


class Credentials(BaseModel):
    email: str
    password: str


def token_hash(token: str) -> bytes:
    """Plain SHA-256 is right here: tokens are long and random, not guessable passwords."""
    return hashlib.sha256(token.encode()).digest()


async def _in_hash_thread(hash_or_verify, *args):
    return await asyncio.get_running_loop().run_in_executor(_hash_threads, hash_or_verify, *args)


async def _start_session(conn: AsyncConnection, user_id: UUID, request: Request,
                         response: Response) -> None:
    token = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
        (token_hash(token), user_id, datetime.now(UTC) + SESSION_LIFETIME),
    )
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", path="/",
                        secure=request.app.state.settings.cookie_secure,
                        max_age=int(SESSION_LIFETIME.total_seconds()))


async def account_id(conn: AsyncConnection, user_id: UUID) -> UUID:
    row = await (await conn.execute("SELECT id FROM accounts WHERE user_id = %s",
                                    (user_id,))).fetchone()
    return row["id"]


async def require_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    if token:
        async with request.app.state.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT u.id, u.email FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = %s AND s.expires_at > now()",
                (token_hash(token),))).fetchone()
        if row:
            return row
    raise HTTPException(401, "Please log in.")


@router.post("/auth/signup", status_code=201)
async def signup(body: Credentials, request: Request, response: Response) -> dict:
    email = body.email.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise HTTPException(422, "Enter a valid email address.")
    if len(body.password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(422, f"Use at least {MIN_PASSWORD_LENGTH} characters for your password.")
    password_hash = await _in_hash_thread(_hasher.hash, body.password)
    grant = request.app.state.settings.signup_grant
    async with request.app.state.pool.connection() as conn, conn.transaction():
        try:
            row = await (await conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id, email",
                (email, password_hash))).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "That email already has an account.") from None
        account = await (await conn.execute(
            "INSERT INTO accounts (kind, user_id) VALUES ('user', %s) RETURNING id",
            (row["id"],))).fetchone()
        await ledger.post(conn, "signup_grant", f"signup:{row['id']}",
                          [(ledger.MINT, -grant), (account["id"], grant)])
        await _start_session(conn, row["id"], request, response)
    return {"id": row["id"], "email": row["email"], "balance": grant}


@router.post("/auth/login")
async def login(body: Credentials, request: Request, response: Response) -> dict:
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            "SELECT id, password_hash FROM users WHERE lower(email) = lower(%s)",
            (body.email.strip(),))).fetchone()
    stored = row["password_hash"] if row and row["password_hash"] else _DUMMY_HASH
    try:
        await _in_hash_thread(_hasher.verify, stored, body.password)
    except VerificationError:
        raise HTTPException(401, "Wrong email or password.") from None
    async with request.app.state.pool.connection() as conn, conn.transaction():
        await _start_session(conn, row["id"], request, response)
    return {"ok": True}


@router.post("/auth/logout")
async def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(COOKIE)
    if token:
        async with request.app.state.pool.connection() as conn:
            await conn.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash(token),))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def me(request: Request, user: dict = Depends(require_user)) -> dict:
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("SELECT balance FROM accounts WHERE user_id = %s",
                                        (user["id"],))).fetchone()
    return {"id": user["id"], "email": user["email"], "balance": row["balance"]}


@router.get("/ledger")
async def my_ledger(request: Request, user: dict = Depends(require_user)) -> dict:
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            # own_job: a job's id is only shown to the person who submitted it.
            "SELECT t.created_at, t.kind, e.amount, coalesce(j.user_id = a.user_id, false) "
            "AS own_job, CASE WHEN j.user_id = a.user_id THEN j.id END AS job_id "
            "FROM ledger_entries e JOIN ledger_txns t ON t.id = e.txn_id "
            "JOIN accounts a ON a.id = e.account_id LEFT JOIN jobs j ON j.id = t.job_id "
            "WHERE a.user_id = %s ORDER BY e.id DESC LIMIT 100", (user["id"],))).fetchall()
    return {"entries": rows}
