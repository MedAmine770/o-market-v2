"""Checks the ledger's invariants: python -m omarket.audit. Exits 1 if any fail."""

from __future__ import annotations

import asyncio
import sys

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from .config import load_settings
from .ledger import audit


async def main() -> int:
    conninfo = load_settings().database_conninfo
    async with await AsyncConnection.connect(conninfo, row_factory=dict_row) as conn:
        problems = await audit(conn)
    for problem in problems:
        print(problem)
    print("ledger: ok" if not problems else f"ledger: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
