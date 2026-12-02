"""Durable research checkpoints: one SQLite file, one thread per job."""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from collections.abc import AsyncIterator
from pathlib import Path

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

DEFAULT_PATH = Path.home() / ".cache" / "nova-cabin" / "research.sqlite"
PRUNE_DAYS = 7
FINISHED_KEY = "result"
ACTIVE: set[str] = set()          # threads running in this process; never treated as orphans


@contextlib.asynccontextmanager
async def open_checkpointer(path: str | Path | None = None) -> AsyncIterator[AsyncSqliteSaver]:
    """Open the checkpoint database. One connection per run: runs are minutes long, so the open cost is
    negligible and no connection is shared across event loops or concurrent jobs."""
    target = Path(path) if path else DEFAULT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(target))
    try:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=30000")
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        yield saver
    finally:
        await asyncio.shield(conn.close())


async def _threads(saver: AsyncSqliteSaver) -> list[str]:
    async with saver.conn.execute("SELECT DISTINCT thread_id FROM checkpoints") as cur:
        return [r[0] for r in await cur.fetchall()]


async def _latest(saver: AsyncSqliteSaver, thread_id: str):
    return await saver.aget_tuple({"configurable": {"thread_id": thread_id}})


async def prune(saver: AsyncSqliteSaver, days: int = PRUNE_DAYS) -> list[str]:
    """Delete threads whose latest checkpoint is older than ``days``; returns their ids."""
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    gone = []
    for tid in await _threads(saver):
        if tid in ACTIVE:
            continue
        tup = await _latest(saver, tid)
        ts = tup.checkpoint.get("ts") if tup else None
        if tup is None or ts is None or dt.datetime.fromisoformat(ts) < cutoff:
            await saver.adelete_thread(tid)
            gone.append(tid)
    await _clean_status(saver)
    return gone


async def _clean_status(saver: AsyncSqliteSaver) -> None:
    await saver.conn.execute(
        "CREATE TABLE IF NOT EXISTS research_status (thread_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    await saver.conn.execute(
        "DELETE FROM research_status WHERE thread_id NOT IN (SELECT thread_id FROM checkpoints)")
    await saver.conn.commit()


async def housekeeping(path: str | Path | None = None) -> list[str]:
    """Startup cleanup: fail and delete unfinished threads, then prune old ones. Returns the orphan ids."""
    async with open_checkpointer(path) as saver:
        orphans = await mark_orphans_failed(saver)
        await prune(saver)
        return orphans


async def mark_orphans_failed(saver: AsyncSqliteSaver) -> list[str]:
    """Mark unfinished threads (no written result, not running here) as failed and delete them, so a
    restart never resumes them from stale state. Returns the newly marked ids."""
    await saver.conn.execute(
        "CREATE TABLE IF NOT EXISTS research_status (thread_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
    async with saver.conn.execute("SELECT thread_id FROM research_status") as cur:
        known = {r[0] for r in await cur.fetchall()}
    marked = []
    for tid in await _threads(saver):
        if tid in ACTIVE or tid in known:
            continue
        tup = await _latest(saver, tid)
        if tup is not None and (tup.checkpoint.get("channel_values") or {}).get(FINISHED_KEY):
            continue
        await saver.conn.execute("INSERT OR REPLACE INTO research_status VALUES (?, 'failed')", (tid,))
        marked.append(tid)
    await saver.conn.commit()
    for tid in marked:
        await saver.adelete_thread(tid)
    return marked
