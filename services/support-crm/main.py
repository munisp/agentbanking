"""
Support CRM - FastAPI microservice
Customer and agent support ticket management with SLA tracking, escalation, and resolution workflows
"""
import os
import sys
import logging
from datetime import datetime, date
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException, Query, Path
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# --- Production: Graceful Shutdown ---
import signal
import sys
import atexit
import logging

# ── Round-11 persistence fix (wave-6: asyncpg) ────────────────────────────
# Process-memory containers replaced by Postgres-backed stores so business
# data survives restarts. Wave-6 upgrade: all DB I/O now runs on asyncpg via
# a dedicated background event loop, so async FastAPI handlers no longer
# block the main loop on sync SQLAlchemy calls. Same dict/list-compatible
# public API; {ENV}_DATABASE_URL convention unchanged.
import os as _r11_os
import json as _r11_json
import asyncio as _r11_asyncio
import threading as _r11_threading
import asyncpg as _r11_apg

_r11_loop = _r11_asyncio.new_event_loop()


def _r11_loop_main(loop):
    _r11_asyncio.set_event_loop(loop)
    loop.run_forever()


_r11_threading.Thread(
    target=_r11_loop_main, args=(_r11_loop,), daemon=True, name="r11-pg-io"
).start()


def _r11_sync(coro):
    """Run an asyncpg coroutine on the dedicated loop and wait for it."""
    return _r11_asyncio.run_coroutine_threadsafe(coro, _r11_loop).result()


class _PgDictStore:
    """Dict-compatible store persisted to Postgres (replaces in-memory dict)."""

    def __init__(self, table, env, model_name=None):
        if not table.replace("_", "").isalnum():
            raise ValueError("unsafe table name: %r" % table)
        self._model_name = model_name
        self._table = table
        url = _r11_os.getenv(
            env, "postgresql://postgres:postgres@localhost:5432/platform"
        )
        self._pool = _r11_sync(_r11_apg.create_pool(url, min_size=1, max_size=10))
        _r11_sync(self._ensure())

    async def _ensure(self):
        async with self._pool.acquire() as c:
            await c.execute(
                'CREATE TABLE IF NOT EXISTS "%s" ('
                "key VARCHAR(128) PRIMARY KEY, "
                "data TEXT NOT NULL, "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"
                ")" % self._table
            )

    @staticmethod
    def _ser(v):
        def _cv(x):
            if hasattr(x, "model_dump"):
                return x.model_dump()
            if hasattr(x, "dict") and callable(x.dict):
                return x.dict()
            return x
        if isinstance(v, list):
            v = [_cv(x) for x in v]
        else:
            v = _cv(v)
        return _r11_json.dumps(v, default=str)

    def _deser(self, raw):
        d = _r11_json.loads(raw)
        if self._model_name:
            cls = globals().get(self._model_name)
            if cls is not None:
                if isinstance(d, list):
                    return [cls(**x) if isinstance(x, dict) else x for x in d]
                return cls(**d)
        return d

    async def _aset(self, k, payload):
        async with self._pool.acquire() as c:
            await c.execute(
                'INSERT INTO "%s" (key, data) VALUES ($1, $2) '
                "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, "
                "updated_at = now()" % self._table,
                str(k), payload,
            )

    def __setitem__(self, k, v):
        _r11_sync(self._aset(k, self._ser(v)))

    async def _aget(self, k):
        async with self._pool.acquire() as c:
            return await c.fetchval(
                'SELECT data FROM "%s" WHERE key = $1' % self._table, str(k)
            )

    def __getitem__(self, k):
        raw = _r11_sync(self._aget(k))
        if raw is None:
            raise KeyError(k)
        return self._deser(raw)

    def get(self, k, default=None):
        try:
            return self[k]
        except KeyError:
            return default

    async def _adel(self, k):
        async with self._pool.acquire() as c:
            return await c.execute(
                'DELETE FROM "%s" WHERE key = $1' % self._table, str(k)
            )

    def __delitem__(self, k):
        res = _r11_sync(self._adel(k))
        if res == "DELETE 0":
            raise KeyError(k)

    def __contains__(self, k):
        return _r11_sync(self._aget(k)) is not None

    def setdefault(self, k, default=None):
        try:
            return self[k]
        except KeyError:
            self[k] = default
            return default

    async def _aall(self):
        async with self._pool.acquire() as c:
            return await c.fetch('SELECT key, data FROM "%s"' % self._table)

    def _all(self):
        return _r11_sync(self._aall())

    def values(self):
        return [self._deser(r["data"]) for r in self._all()]

    def keys(self):
        return [r["key"] for r in self._all()]

    def items(self):
        return [(r["key"], self._deser(r["data"])) for r in self._all()]

    def __len__(self):
        async def _n():
            async with self._pool.acquire() as c:
                return await c.fetchval('SELECT COUNT(*) FROM "%s"' % self._table)
        return _r11_sync(_n())

    def pop(self, k, default=None):
        try:
            v = self[k]
            del self[k]
            return v
        except KeyError:
            return default

    def clear(self):
        async def _c():
            async with self._pool.acquire() as c:
                await c.execute('DELETE FROM "%s"' % self._table)
        _r11_sync(_c())


class _PgListStore:
    """List-compatible store persisted to Postgres (replaces in-memory list)."""

    def __init__(self, table, env):
        if not table.replace("_", "").isalnum():
            raise ValueError("unsafe table name: %r" % table)
        self._table = table
        url = _r11_os.getenv(
            env, "postgresql://postgres:postgres@localhost:5432/platform"
        )
        self._pool = _r11_sync(_r11_apg.create_pool(url, min_size=1, max_size=10))
        _r11_sync(self._ensure())

    async def _ensure(self):
        async with self._pool.acquire() as c:
            await c.execute(
                'CREATE TABLE IF NOT EXISTS "%s" ('
                "id SERIAL PRIMARY KEY, "
                "data TEXT NOT NULL, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now()"
                ")" % self._table
            )

    @staticmethod
    def _ser(v):
        def _cv(x):
            if hasattr(x, "model_dump"):
                return x.model_dump()
            if hasattr(x, "dict") and callable(x.dict):
                return x.dict()
            return x
        return _r11_json.dumps(_cv(v), default=str)

    @staticmethod
    def _deser(raw):
        return _r11_json.loads(raw)

    def append(self, v):
        async def _a():
            async with self._pool.acquire() as c:
                await c.execute(
                    'INSERT INTO "%s" (data) VALUES ($1)' % self._table,
                    self._ser(v),
                )
        _r11_sync(_a())

    async def _arows(self):
        async with self._pool.acquire() as c:
            return await c.fetch(
                'SELECT id, data FROM "%s" ORDER BY id' % self._table
            )

    def _rows(self):
        return _r11_sync(self._arows())

    def __iter__(self):
        return iter([self._deser(r["data"]) for r in self._rows()])

    def __len__(self):
        async def _n():
            async with self._pool.acquire() as c:
                return await c.fetchval('SELECT COUNT(*) FROM "%s"' % self._table)
        return _r11_sync(_n())

    def __getitem__(self, idx):
        vals = [self._deser(r["data"]) for r in self._rows()]
        return vals[idx]

    def __delitem__(self, idx):
        rows = self._rows()
        targets = rows[idx] if isinstance(idx, slice) else [rows[idx]]
        ids = [r["id"] for r in targets]
        if not ids:
            return
        async def _d():
            async with self._pool.acquire() as c:
                await c.execute(
                    'DELETE FROM "%s" WHERE id = ANY($1::int[])' % self._table, ids
                )
        _r11_sync(_d())

    def clear(self):
        async def _c():
            async with self._pool.acquire() as c:
                await c.execute('DELETE FROM "%s"' % self._table)
        _r11_sync(_c())


_shutdown_handlers = []  # function registry — must stay in-process (wave-8 revert of wave-7 overreach)  # round-11 wave-7 persistence

def register_shutdown(handler):
    _shutdown_handlers.append(handler)

def _graceful_shutdown(signum, frame):
    sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
    logging.info(f"[shutdown] Received {sig_name}, shutting down gracefully...")
    for handler in reversed(_shutdown_handlers):
        try:
            handler()
        except Exception as e:
            logging.warning(f"[shutdown] Handler error: {e}")
    logging.info("[shutdown] Cleanup complete, exiting")
    sys.exit(0)

signal.signal(signal.SIGTERM, _graceful_shutdown)
signal.signal(signal.SIGINT, _graceful_shutdown)
atexit.register(lambda: logging.info("[shutdown] atexit handler called"))


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Support CRM",
    description="Customer and agent support ticket management with SLA tracking, escalation, and resolution workflows",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
async def health_check():
    """Service health check endpoint."""
    return {"status": "healthy", "service": "support-crm", "version": "2.0.0", "timestamp": datetime.utcnow().isoformat()}


# ── Round-12 wave-9: real Postgres-backed ticket implementation ─────────────
# Replaces the stub endpoints, which fabricated ticket ids and returned
# hardcoded empty lists. All state now lives in the support_tickets table;
# workflow transitions are atomic and recorded in status_history.

import os as _os
import json as _json
import uuid as _uuid
import asyncpg as _apg

_sc_pool = None

async def _get_pool():
    global _sc_pool
    if _sc_pool is None:
        url = _os.getenv("SUPPORT_CRM_DATABASE_URL",
                         _os.getenv("DATABASE_URL",
                                    "postgresql://postgres:postgres@localhost:5432/platform"))
        _sc_pool = await _apg.create_pool(url, min_size=1, max_size=10)
        async with _sc_pool.acquire() as c:
            await c.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    subject VARCHAR(300) NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    priority VARCHAR(16) NOT NULL DEFAULT 'medium',
                    category VARCHAR(64) NOT NULL DEFAULT 'general',
                    status VARCHAR(24) NOT NULL DEFAULT 'open',
                    assignee_id VARCHAR(128),
                    escalation_level INTEGER NOT NULL DEFAULT 0,
                    resolution TEXT,
                    root_cause TEXT,
                    status_history JSONB NOT NULL DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )""")
    return _sc_pool


def _row(r) -> dict:
    return {
        "ticket_id": str(r["id"]),
        "subject": r["subject"],
        "description": r["description"],
        "priority": r["priority"],
        "category": r["category"],
        "status": r["status"],
        "assignee_id": r["assignee_id"],
        "escalation_level": r["escalation_level"],
        "resolution": r["resolution"],
        "root_cause": r["root_cause"],
        "status_history": _json.loads(r["status_history"]) if isinstance(r["status_history"], str) else r["status_history"],
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
    }


_VALID_PRIORITIES = ["low", "medium", "high", "critical"]
_TRANSITIONS = {
    "open":       {"assign", "escalate", "resolve"},
    "assigned":   {"escalate", "resolve"},
    "escalated":  {"assign", "resolve"},
    "resolved":   set(),
}


class _TicketIn(BaseModel):
    subject: str
    description: str = ""
    priority: str = "medium"
    category: str = "general"


async def _apply(ticket_id, action, actor_fields: dict, history_note: dict):
    pool = await _get_pool()
    async with pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("SELECT * FROM support_tickets WHERE id = $1 FOR UPDATE", ticket_id)
            if not row:
                raise HTTPException(status_code=404, detail="Ticket not found")
            current = row["status"]
            if action not in _TRANSITIONS.get(current, set()):
                raise HTTPException(status_code=409, detail=f"Cannot {action} a ticket in status '{current}'")
            new_status = {"assign": "assigned", "escalate": "escalated", "resolve": "resolved"}[action]
            sets = ["status = $2", "status_history = status_history || $3::jsonb", "updated_at = now()"]
            vals = [ticket_id, new_status, _json.dumps([{**history_note, "status": new_status, "at": datetime.utcnow().isoformat()}])]
            n = 4
            for col, v in actor_fields.items():
                sets.append(f"{col} = ${n}"); vals.append(v); n += 1
            await c.execute(f"UPDATE support_tickets SET {', '.join(sets)} WHERE id = $1", *vals)
    return {"ticket_id": str(ticket_id), "status": new_status}


@app.post("/api/v1/tickets", status_code=201)
async def create_ticket(body: _TicketIn):
    """Create a new support ticket (persisted)."""
    if body.priority not in _VALID_PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority. Must be one of: {_VALID_PRIORITIES}")
    pool = await _get_pool()
    async with pool.acquire() as c:
        row = await c.fetchrow("""
            INSERT INTO support_tickets (subject, description, priority, category, status_history)
            VALUES ($1, $2, $3, $4, jsonb_build_array(jsonb_build_object('status', 'open', 'at', now()::text)))
            RETURNING *""", body.subject, body.description, body.priority, body.category)
    return _row(row)


@app.get("/api/v1/tickets")
async def list_tickets(status: str = None, priority: str = None, limit: int = 20, offset: int = 0):
    """List tickets with filtering and pagination (persisted)."""
    pool = await _get_pool()
    clauses, vals = [], []
    if status:
        vals.append(status); clauses.append(f"status = ${len(vals)}")
    if priority:
        vals.append(priority); clauses.append(f"priority = ${len(vals)}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    async with pool.acquire() as c:
        total = await c.fetchval(f"SELECT count(*) FROM support_tickets {where}", *vals)
        rows = await c.fetch(
            f"SELECT * FROM support_tickets {where} ORDER BY created_at DESC LIMIT ${len(vals)+1} OFFSET ${len(vals)+2}",
            *vals, limit, offset)
    return {"tickets": [_row(r) for r in rows], "total": total, "limit": limit, "offset": offset}


@app.get("/api/v1/tickets/{ticket_id}")
async def get_ticket(ticket_id: _uuid.UUID):
    pool = await _get_pool()
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT * FROM support_tickets WHERE id = $1", ticket_id)
    if not row:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return _row(row)


@app.put("/api/v1/tickets/{ticket_id}/assign")
async def assign_ticket(ticket_id: _uuid.UUID, assignee_id: str):
    return await _apply(ticket_id, "assign", {"assignee_id": assignee_id}, {"action": "assign", "assignee_id": assignee_id})


@app.put("/api/v1/tickets/{ticket_id}/escalate")
async def escalate_ticket(ticket_id: _uuid.UUID, escalation_level: int, reason: str = ""):
    return await _apply(ticket_id, "escalate",
                        {"escalation_level": escalation_level},
                        {"action": "escalate", "level": escalation_level, "reason": reason})


@app.put("/api/v1/tickets/{ticket_id}/resolve")
async def resolve_ticket(ticket_id: _uuid.UUID, resolution: str = "", root_cause: str = ""):
    return await _apply(ticket_id, "resolve",
                        {"resolution": resolution, "root_cause": root_cause},
                        {"action": "resolve", "resolution": resolution, "root_cause": root_cause})


if __name__ == "__main__":
    import uvicorn
    port = int(_os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
