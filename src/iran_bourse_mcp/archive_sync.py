"""Single writer for the existing Tehran Stocks database, independent of GitHub after seed."""

import asyncio
import datetime as dt
import json
import logging
import os
import sqlite3
from contextlib import closing

from . import shape, snapshot
from .api import TseApi
from .client import Http, UpstreamError
from .dates import TEHRAN_UTC_OFFSET, previous_trading_day, tehran_now

log = logging.getLogger(__name__)
PRICE = "open high low close last yesterday volume value trade_count".split()
FLOW = [
    f"{s}_{k}_{m}"
    for m in ("volume", "count", "value")
    for s in ("buy", "sell")
    for k in ("i", "n")
]


def _write(db, table, columns, code, rows):
    if not rows:
        return 0
    names = ",".join(columns)
    db.execute("""CREATE TABLE IF NOT EXISTS archive_revisions(
        ins_code TEXT, date TEXT, dataset TEXT, observed_utc TEXT DEFAULT CURRENT_TIMESTAMP,
        prior TEXT, revised TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS revision_dates ON archive_revisions(ins_code,date)")
    previous = db.execute(
        f"SELECT date,{names} FROM {table} WHERE ins_code=? AND date BETWEEN ? AND ?",
        (code, min(rows), max(rows)),
    ).fetchall()
    for day, *old in previous:
        if day in rows and old != rows[day]:
            db.execute(
                "INSERT INTO archive_revisions(ins_code,date,dataset,prior,revised) VALUES(?,?,?,?,?)",
                (
                    code,
                    day,
                    table,
                    json.dumps(dict(zip(columns, old, strict=True))),
                    json.dumps(dict(zip(columns, rows[day], strict=True))),
                ),
            )
    values = ",".join("?" for _ in columns)
    updated = ",".join("excluded." + k for k in columns)
    before = db.total_changes
    db.executemany(
        f"""INSERT INTO {table}(ins_code,date,{names}) VALUES(?,?,{values})
        ON CONFLICT(ins_code,date) DO UPDATE SET ({names})=({updated})
        WHERE ({names}) IS NOT ({updated})""",
        ((code, day, *v) for day, v in rows.items()),
    )
    return db.total_changes - before


def merge(db, code, start, end, bars, clients, size=None):
    rejected = set()
    prices = shape.archive_rows(code, bars, start, end, rejected=rejected)
    flows = shape.archive_rows(code, clients, start, end, flows=True, rejected=rejected)
    if rejected:
        log.warning("archive rejected code=%s dates=%s", code, sorted(rejected)[:10])
        for day in rejected:
            prices.pop(day, None)
    if not prices and not rejected:
        raise ValueError("empty price history")
    valid = {d: row for d, v in flows.items() if (row := shape.contract_flow(prices.get(d), v, size))}
    gaps = rejected | {d for d, v in prices.items() if v[8] and d not in valid} | (
        flows.keys() - prices.keys()
    )
    with db:
        # A partial correction must never invalidate a previously reconciled pair.
        for day, v in list(prices.items()):
            if not v[8]:
                old = db.execute(
                    "SELECT trade_count FROM daily_prices WHERE ins_code=? AND date=?", (code, day)
                ).fetchone()
                if old:
                    prices.pop(day)
                    if old[0]:
                        gaps.add(day)
        for day in gaps:
            if db.execute(
                "SELECT 1 FROM client_types WHERE ins_code=? AND date=?", (code, day)
            ).fetchone():
                prices.pop(day, None)
        p = _write(db, "daily_prices", PRICE, code, prices)
        c = _write(db, "client_types", FLOW, code, valid)
    return p, c, sorted(gaps)


def schedule(db, target, watch, active):
    """Persist progress across restarts. Rotate through suspended and less active instruments."""
    known = dict(db.execute("SELECT ins_code,symbol FROM instruments"))
    codes = {str(r["insCode"]) for r in active if r.get("buy_I_Volume") or r.get("buy_N_Volume")}
    turnover = {}
    if not codes or not watch:
        raise ValueError("missing market feed")
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS symbol_observations(
            ins_code TEXT, symbol TEXT, observed_utc TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(ins_code,symbol))""")
        db.execute("""CREATE TABLE IF NOT EXISTS market_observations(
            day TEXT, ins_code TEXT, symbol TEXT, mode TEXT, sector TEXT, board TEXT,
            observed_utc TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(day,ins_code))""")
        observed = tehran_now().date().isoformat()
        for row in watch:
            code = str(row["insCode"])
            if not code.isascii() or not code.isdigit():
                continue
            if row.get("ztt"):
                codes.add(code)
                turnover[code] = row.get("qtc") or 0
            if row.get("lva"):
                db.execute("""INSERT OR REPLACE INTO market_observations(day,ins_code,symbol,mode,sector,board)
                    VALUES(?,?,?,?,?,?)""", (observed, code, row["lva"], row.get("yMarNSC"),
                                              str(row.get("csv") or "").strip(), row.get("cGrValCot")))
            if code not in known and row.get("lva") and row.get("lvc"):
                db.execute(
                    "INSERT OR IGNORE INTO instruments(ins_code,symbol,name,flow) VALUES(?,?,?,?)",
                    (code, row["lva"], row["lvc"], row.get("flow")),
                )
                known[code] = row["lva"]
            if code in known and row.get("lva") and known[code] != row["lva"]:
                db.execute(
                    "INSERT OR IGNORE INTO symbol_observations(ins_code,symbol) VALUES(?,?)",
                    (code, row["lva"]),
                )
        codes &= known.keys()
        if not codes:
            raise ValueError("no matching market instruments")
        extra = db.execute(
            """SELECT ins_code FROM instruments LEFT JOIN sync_queue USING(ins_code)
                              WHERE target IS NULL OR target<? ORDER BY target,ins_code LIMIT 125""",
            (target,),
        )
        work = [(c, target, -turnover.get(c, 0)) for c in codes] + [
            (c, target, 1) for (c,) in extra if c not in codes
        ]
        db.executemany(
            """INSERT INTO sync_queue(ins_code,target,priority) VALUES(?,?,?)
           ON CONFLICT(ins_code) DO UPDATE SET target=excluded.target,priority=excluded.priority,attempts=0,retry=0""",
            work,
        )
    log.info("archive scheduled target=%s active=%d queued=%d", target, len(codes), len(work))


async def contract_size(db, api, code, bars, clients):
    saved = db.execute("SELECT size FROM archive_contracts WHERE ins_code=?", (code,)).fetchone()
    if saved:
        return saved[0]
    totals = {str(b["dEven"]): b.get("qTotCap") for b in bars}
    for row in clients:
        total = totals.get(str(row["recDate"]))
        buy = (row.get("buy_I_Value") or 0) + (row.get("buy_N_Value") or 0)
        if total and buy and total > buy and total % buy == 0:
            await asyncio.sleep(2)
            info = await api.instrument_info(code)
            size = info.get("contractSize")
            iid = info.get("instrumentID") or ""
            if (str(info.get("insCode")) == code and type(size) is int and size > 1
                    and iid.startswith(("IRO9", "IROF", "IROA", "IROB", "IRO4"))):
                with db:
                    db.execute("INSERT OR REPLACE INTO archive_contracts VALUES(?,?,?)", (code, iid, size))
                return size
            break
    return None


async def batch(db, api, target):
    db.execute("""CREATE TABLE IF NOT EXISTS archive_checks(
        ins_code TEXT PRIMARY KEY, target TEXT, checked_utc TEXT DEFAULT CURRENT_TIMESTAMP,
        status TEXT, gaps TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS sync_queue(
        ins_code TEXT PRIMARY KEY, target TEXT, priority INTEGER, attempts INTEGER DEFAULT 0,
        since TEXT DEFAULT '2026-11-25', retry INTEGER DEFAULT 0)""")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_contracts'").fetchone():
        sizes = []
        if db.execute("SELECT 1 FROM archive_checks WHERE status='incomplete'").fetchone():
            try:
                for option in await api.option_market_watch():
                    size = option.get("contractSize")
                    for side in ("C", "P"):
                        code = str(option.get("insCode_" + side) or "")
                        if code.isdecimal() and type(size) is int and size > 1:
                            sizes.append((code, size))
            except UpstreamError as exc:
                if exc.status in (403, 429) or exc.retry_after:
                    raise
        with db:
            db.execute("BEGIN")
            db.execute("CREATE TABLE archive_contracts(ins_code TEXT PRIMARY KEY, instrument_id TEXT, size INTEGER)")
            db.executemany("INSERT OR IGNORE INTO archive_contracts(ins_code,size) VALUES(?,?)", sizes)
            db.execute("""UPDATE sync_queue SET attempts=0, retry=0 WHERE ins_code IN (
                SELECT ins_code FROM archive_checks WHERE status IN ('failed','incomplete'))""")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS archive_repairs(name TEXT PRIMARY KEY)")
        if db.execute("INSERT OR IGNORE INTO archive_repairs VALUES('isolate_bad_sessions')").rowcount:
            db.execute("""UPDATE sync_queue SET attempts=0,retry=0 WHERE ins_code IN (
                SELECT ins_code FROM archive_checks WHERE status='failed')""")
        if "reason" not in {r[1] for r in db.execute("PRAGMA table_info(archive_checks)")}:
            db.execute("ALTER TABLE archive_checks ADD COLUMN reason TEXT")
    end = target.isoformat()
    if not db.execute("SELECT 1 FROM sync_queue WHERE target=?", (end,)).fetchone():
        watch = await api.market_watch_all()
        await asyncio.sleep(2)
        schedule(db, end, watch, await api.client_type_all())
    queue = db.execute(
        """SELECT ins_code,since,priority,gaps FROM sync_queue LEFT JOIN archive_checks USING(ins_code)
        WHERE retry<=? AND (attempts<3 OR (retry>0 AND status IN ('failed','incomplete')))
        ORDER BY attempts,priority,sync_queue.target,ins_code LIMIT 40""",
        (int(tehran_now().replace(tzinfo=dt.timezone(TEHRAN_UTC_OFFSET)).timestamp()),),
    ).fetchall()
    prices = flows = failures = request_failures = 0
    for code, since, priority, previous in queue:
        old_gaps = json.loads(previous or "[]")
        # Anchor the correction window to the cursor, never to the oldest unresolved gap.
        start = dt.date.fromisoformat(since) - dt.timedelta(days=7)
        # Audit both directions within six months of known traded sessions.
        floor = (target - dt.timedelta(days=180)).isoformat()
        holes = db.execute("""
            SELECT p.date FROM daily_prices p WHERE p.ins_code=? AND p.date BETWEEN ? AND ?
              AND p.trade_count>0 AND NOT EXISTS (SELECT 1 FROM client_types c
                WHERE c.ins_code=p.ins_code AND c.date=p.date)
            UNION
            SELECT c.date FROM client_types c WHERE c.ins_code=? AND c.date BETWEEN ? AND ?
              AND NOT EXISTS (SELECT 1 FROM daily_prices p
                WHERE p.ins_code=c.ins_code AND p.date=c.date)
        """, (code, floor, end, code, floor, end))
        old_gaps = sorted(set(old_gaps).union(row[0] for row in holes))
        if old_gaps:
            start = min(start, dt.date.fromisoformat(min(old_gaps)))
        days = (target - start).days
        status = "checked"
        reason = None
        try:
            await asyncio.sleep(2)
            bars = await api.daily_prices(code, 0 if days > 180 else max(days + 5, 10))
            await asyncio.sleep(2)
            clients = await api.client_type_history_all(code)
            size = await contract_size(db, api, code, bars, clients)
            p, c, gaps = merge(db, code, start.isoformat(), end, bars, clients, size)
            prices += p
            flows += c
            # A shortened upstream response cannot certify a previously missing day.
            dates = {str(b["dEven"]) for b in bars}
            omitted = [d for d in old_gaps if d.replace("-", "") not in dates]
            if priority <= 0 and target.strftime("%Y%m%d") not in dates:
                gaps.append(end)
            gaps = sorted(set(gaps + omitted))
            if gaps:
                reason = ("missing_price" if omitted or (end in gaps and target.strftime("%Y%m%d") not in dates)
                          else "empty_client_history" if not clients else "unreconciled_session")
                status = "incomplete"
                log.warning("archive incomplete code=%s first=%s gaps=%d reason=%s", code, gaps[0], len(gaps), reason)
        except (UpstreamError, KeyError, TypeError, ValueError, OverflowError) as exc:
            log.warning(
                "archive failed code=%s reason=%s status=%s",
                code,
                type(exc).__name__,
                getattr(exc, "status", None),
            )
            if getattr(exc, "status", None) in (403, 429) or getattr(exc, "retry_after", 0):
                raise
            request_failures += isinstance(exc, UpstreamError)
            reason = getattr(exc, "status", None) or type(exc).__name__
            gaps = old_gaps or [since]
            status = "failed"
        failures += bool(gaps)
        now = int(tehran_now().replace(tzinfo=dt.timezone(TEHRAN_UTC_OFFSET)).timestamp())
        with db:
            db.execute(
                "INSERT OR REPLACE INTO archive_checks(ins_code,target,status,gaps,reason) VALUES(?,?,?,?,?)",
                (code, end, status, json.dumps(gaps if status != "failed" else old_gaps), reason),
            )
            db.execute(
                """UPDATE sync_queue SET since=?,attempts=CASE WHEN ? THEN min(attempts+1,3) ELSE 3 END,
                          retry=CASE WHEN ?=0 THEN 0 WHEN attempts>=2 THEN ?+86400 ELSE ?+1800 END WHERE ins_code=?""",
                (
                    max(since, min(gaps)) if gaps else end,
                    bool(gaps),
                    bool(gaps),
                    now,
                    now,
                    code,
                ),
            )
        if request_failures >= 5 and not prices and not flows:
            return 900
    if queue:
        log.info(
            "archive target=%s batch=%d prices=%d flows=%d incomplete=%d",
            end,
            len(queue),
            prices,
            flows,
            failures,
        )
    return 15 if queue else 600


async def _run(path):
    while True:
        delay = 900
        http = Http(timeout=15, concurrency=1, max_cache_entries=2)
        try:
            now = tehran_now()
            target = previous_trading_day(now.date() + dt.timedelta(days=int(now.hour >= 19)))
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                delay = await batch(db, TseApi(http), target)
        except UpstreamError as exc:
            delay = max(delay, exc.retry_after or 0)
            log.warning("archive paused status=%s retry_s=%s", exc.status, delay)
        except Exception:
            log.exception("archive paused for 15 minutes")
        finally:
            await http.aclose()
        await asyncio.sleep(delay)


def maintain(path):
    if os.getenv("IRAN_BOURSE_SEED_SNAPSHOT") == "1":
        snapshot.seed(path)
    if os.getenv("IRAN_BOURSE_SYNC") == "1" and path.is_file():
        asyncio.run(_run(path))
