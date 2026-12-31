"""Bounded SQLite cache for validated Codal documents and individual listing rows."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import zlib
from contextlib import closing

_log = logging.getLogger(__name__)
MAX_BYTES = 512 * 1024**2
MAX_ENTRY = 16 * 1024**2
DAY = 86400


def _access(path, key, items, ttl):
    try:
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS codal_v1(
                 key TEXT PRIMARY KEY, expires INTEGER NOT NULL, digest BLOB NOT NULL, body BLOB NOT NULL)""")
            now = db.execute("SELECT CAST(strftime('%s','now') AS INTEGER)").fetchone()[0]
            if key is not None:
                row = db.execute("SELECT expires,digest,body FROM codal_v1 WHERE key=? AND expires>?", (key, now)).fetchone()
                if not row:
                    return None
                expires, digest, body = row
                if hashlib.sha256(key.encode() + body).digest() != digest:
                    db.execute("DELETE FROM codal_v1 WHERE key=?", (key,))
                    _log.warning("codal disk cache rejected corrupt record")
                    return None
                stream = zlib.decompressobj()
                raw = stream.decompress(body, MAX_ENTRY + 1)
                if not stream.eof or len(raw) > MAX_ENTRY:
                    return None
                value = json.loads(raw) if key.startswith("row:") else raw
                return value, expires - now
            db.execute("DELETE FROM codal_v1 WHERE expires<=?", (now,))
            for name, value in items:
                raw = json.dumps(value, ensure_ascii=False).encode() if isinstance(value, dict) else value
                if len(raw) > MAX_ENTRY:
                    continue
                body = zlib.compress(raw, 1)
                digest = hashlib.sha256(name.encode() + body).digest()
                db.execute("INSERT OR REPLACE INTO codal_v1 VALUES (?,?,?,?)", (name, now + ttl, digest, body))
            size = db.execute("SELECT coalesce(sum(length(body)),0) FROM codal_v1").fetchone()[0]
            while size > MAX_BYTES:
                oldest, length = db.execute("SELECT rowid,length(body) FROM codal_v1 ORDER BY rowid LIMIT 1").fetchone()
                db.execute("DELETE FROM codal_v1 WHERE rowid=?", (oldest,))
                size -= length
    except (sqlite3.Error, OSError, ValueError, TypeError, zlib.error) as exc:
        _log.warning("codal disk cache unavailable: %s", type(exc).__name__)
    return None


async def get(key: str):
    path = os.getenv("IRAN_BOURSE_CODAL_DB")
    if path:
        return await asyncio.to_thread(_access, path, key, None, 0)
    return None


async def save(items, ttl: int):
    path = os.getenv("IRAN_BOURSE_CODAL_DB")
    if path and items:
        await asyncio.to_thread(_access, path, None, items, ttl)
