"""Bounded application-pool availability and fresh database authentication."""

import asyncio
from contextlib import suppress

import psycopg

from .. import config, db


async def database_ready() -> bool:
    if config.DATABASE_ERROR:
        return False
    try:
        # db.pool() has no networked checkout or reset callback: one blocks
        # this event loop. A full or reconnecting pool must fail promptly.
        with db.pool().connection(timeout=0.01):
            # A pooled socket hides a changed password.
            async with asyncio.timeout(2):
                connection = await psycopg.AsyncConnection.connect(
                    config.DATABASE_URL, autocommit=True, connect_timeout=2
                )
                query = asyncio.create_task(connection.execute("SELECT 1"))
                try:
                    cursor = await asyncio.shield(query)
                    return await cursor.fetchone() == (1,)
                finally:
                    # Close before cancel: psycopg's cancel opens a second
                    # socket and waits for the query, past the deadline.
                    await connection.close()
                    query.cancel()
                    with suppress(asyncio.CancelledError, psycopg.Error):
                        await query
    except (psycopg.Error, TimeoutError, OSError, ValueError):
        return False
