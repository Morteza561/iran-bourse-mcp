"""Read the optional Tehran Stocks snapshot offline. Never infer a live value from it."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

import httpx

from .client import UpstreamError
from .resolver import Instrument
from .text import match_key

SOURCE = "Tehran Stocks SQLite snapshot (TSETMC, offline)"


URL = "https://github.com/ghodsizadeh/tehran-stocks/releases/download/data-latest/tse.sqlite.zst"
PACKED = "b3dd903c31670ac2d74ab3e4899a7aa67da56868c77115987fbd823a80ba80fd"
UNPACKED = "5baf6e5341248bfde6a0e1b6d92fc1c6dd8e54d40602121886096003566d9e16"


def _verify(path: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("unapproved snapshot checksum")


def seed(path: Path) -> None:
    """Optional one-time import. A changed upstream release requires an explicit new audit."""
    if path.exists():
        return
    log = logging.getLogger(__name__)
    try:
        if shutil.disk_usage(path.parent).free < 2 * 1024**3:
            raise OSError("insufficient free space")
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            packed, ready = Path(tmp) / "snapshot.zst", Path(tmp) / "snapshot.db"
            with httpx.stream("GET", URL, follow_redirects=True, timeout=60) as response, packed.open("wb") as target:
                response.raise_for_status()
                for chunk in response.iter_bytes(1024 * 1024):
                    if target.tell() + len(chunk) > 212178585:
                        raise ValueError("oversized snapshot")
                    target.write(chunk)
            _verify(packed, PACKED)
            subprocess.run(["zstd", "-qd", str(packed), "-o", str(ready)], check=True, timeout=180)
            _verify(ready, UNPACKED)
            if not path.exists():
                ready.replace(path)
        log.info("market snapshot ready")
    except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("market snapshot import failed: %s. Live services unaffected.", type(exc).__name__)


def _resolve(db, symbol):
    key = match_key(symbol)
    if not key:
        raise UpstreamError("Provide a symbol or insCode")
    query = "SELECT ins_code, symbol, name, flow FROM instruments"
    if key.isdecimal():
        rows = db.execute(query + " WHERE ins_code=?", (key,)).fetchall()
    else:
        aliases = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='symbol_observations'").fetchone():
            aliases = {c for c, s in db.execute("SELECT ins_code,symbol FROM symbol_observations")
                       if match_key(s) == key}
        rows = [r for r in db.execute(query) if r[0] in aliases or match_key(r[1]) == key]
    if len(rows) != 1:
        raise UpstreamError("Missing or ambiguous snapshot symbol. Use an exact insCode.")
    return Instrument(*rows[0])


@contextmanager
def _reader(symbol: str):
    path = os.environ.get("IRAN_BOURSE_SNAPSHOT")
    if not path:
        raise UpstreamError("No market snapshot configured. Omit archive for live data.")
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db, _resolve(db, symbol)
    except (sqlite3.Error, OSError) as exc:
        raise UpstreamError("Market snapshot unavailable or incompatible. Omit archive for live data.") from exc


def prices(symbol: str):
    keys = "dEven priceFirst priceMax priceMin pClosing pDrCotVal priceYesterday qTotTran5J qTotCap zTotTran".split()
    with _reader(symbol) as (db, inst):
        rows = db.execute(
            """SELECT CAST(replace(date,'-','') AS INTEGER), open, high, low, close, last,
                      yesterday, volume, value, trade_count
               FROM daily_prices WHERE ins_code=? ORDER BY date""", (inst.ins_code,)
        )
        raw = [dict(zip(keys, row, strict=True)) for row in rows]
    if not raw:
        raise UpstreamError("No archived price rows for this symbol.")
    return inst, raw


def flow_rows(symbol: str, dates: list[str]):
    with _reader(symbol) as (db, inst):
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT c.ins_code AS insCode, replace(c.date,'-','') AS recDate,
                      c.buy_i_value, c.buy_n_value, c.sell_i_value, c.sell_n_value, c.buy_i_count, c.sell_i_count,
                      c.buy_i_volume+c.buy_n_volume AS buys, c.sell_i_volume+c.sell_n_volume AS sells,
                      p.volume, p.value
               FROM client_types c LEFT JOIN daily_prices p USING(ins_code,date)
               WHERE c.ins_code=? AND c.date BETWEEN ? AND ?""", (inst.ins_code, dates[-1], dates[0])
        )
        records = rows.fetchall()
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check = {"status": "untracked"}
        if "archive_checks" in tables:
            row = db.execute("SELECT target,checked_utc,status,gaps FROM archive_checks WHERE ins_code=?",
                             (inst.ins_code,)).fetchone()
            if row:
                check = dict(row)
                check["gaps"] = [d for d in json.loads(check["gaps"]) if d in dates]
                check["behind_request"] = check["target"] < dates[0]
        if "archive_revisions" in tables:
            check["revised_dates"] = [r[0] for r in db.execute(
                "SELECT DISTINCT date FROM archive_revisions WHERE ins_code=? AND date BETWEEN ? AND ? ORDER BY date DESC",
                (inst.ins_code, dates[-1], dates[0])) if r[0] in dates]
        return inst, records, check

def universe(day):
    """Union of records observed for this date. Never infer delisting from an absence."""
    from . import shape
    from .archive_sync import FLOW, PRICE

    path = os.getenv("IRAN_BOURSE_SNAPSHOT")
    if not path or not Path(path).is_file():
        raise UpstreamError("No market archive configured.")
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        prices = {
            r["ins_code"]: r for r in db.execute("SELECT * FROM daily_prices WHERE date=?", (day,))
        }
        clients = {
            r["ins_code"]: r for r in db.execute("SELECT * FROM client_types WHERE date=?", (day,))
        }
        labels = dict(db.execute("SELECT ins_code,symbol FROM instruments"))
        watch = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='market_observations'").fetchone():
            watch = {
                r["ins_code"]: dict(r)
                for r in db.execute("SELECT * FROM market_observations WHERE day=?", (day,))
            }
    rows = []
    for code in sorted(prices.keys() | clients.keys() | watch.keys()):
        p, c = prices.get(code), clients.get(code)
        good = bool(
            p and c and all(c[k] is not None and c[k] >= 0 for k in FLOW)
        ) and shape.consistent_flow(
            [p[k] for k in PRICE] if p else None, [c[k] for k in FLOW] if c else None
        )
        obs = watch.get(code, {})
        rows.append(
            {
                "ins_code": code,
                "symbol": obs.get("symbol") or labels.get(code),
                "observed_utc": obs.get("observed_utc"),
                "mode": obs.get("mode"),
                "sector": obs.get("sector"),
                "trades": p["trade_count"] if p else None,
                "value": p["value"] if p else None,
                "flow_status": "verified"
                if good
                else "missing"
                if not c
                else "unpaired"
                if not p
                else "rejected",
                "net_individual_rial": c["buy_i_value"] - c["sell_i_value"] if good else None,
            }
        )
    return rows


def observed_days(db, end, count):
    return [r[0] for r in db.execute(
        "SELECT DISTINCT date FROM daily_prices WHERE date<=? AND value>0 AND volume>0 ORDER BY date DESC LIMIT ?",
        (end, count))]


def flow_window(day, count):
    from . import shape
    from .archive_sync import FLOW, PRICE

    uri = Path(os.environ["IRAN_BOURSE_SNAPSHOT"]).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        dates = observed_days(db, day, count)
        if len(dates) < count or dates[0] != day:
            return {"status": "insufficient_sessions", "dates": dates, "rows": []}
        fields = ",".join(["p."+k for k in PRICE] + ["c."+k for k in FLOW])
        rows = db.execute(f"""
            SELECT p.ins_code,i.symbol,i.sector_code,p.date,coalesce(nullif(i.instrument_id,''),i.isin),{fields}
            FROM daily_prices p LEFT JOIN client_types c USING(ins_code,date)
            LEFT JOIN instruments i USING(ins_code)
            WHERE p.date BETWEEN ? AND ? AND p.value>0 AND p.volume>0
            ORDER BY p.date""", (dates[-1], day))
        return shape.flow_window(rows, dates)


def portfolio(weights, end, sessions):
    from . import shape

    with _reader(next(iter(weights))) as (db, _):
        dates = observed_days(db, end, sessions)
        if len(dates) < sessions or dates[0] != end:
            return {"status": "insufficient_sessions", "dates": dates}
        returns, missing, codes = {}, {}, set()
        for symbol in weights:
            code = _resolve(db, symbol).ins_code
            if code in codes:
                raise UpstreamError("Duplicate portfolio instrument.")
            codes.add(code)
            series = {d: close / base - 1 for d, close, base in db.execute(
                """SELECT date,close,yesterday FROM daily_prices WHERE ins_code=? AND date BETWEEN ? AND ?
                   AND value>0 AND volume>0 AND close>0 AND yesterday>0""", (code, dates[-1], end))}
            if len(series) != sessions:
                missing[symbol] = sorted(set(dates)-series.keys())
            else:
                returns[symbol] = [series[d] for d in reversed(dates)]
    if missing:
        return {"status": "incomplete", "missing_dates": missing}
    return {"status": "ok", "dates": dates[::-1], **shape.portfolio_risk(weights, returns)}


def event_study(signals, benchmark, sessions, buy_bps, sell_bps, minimum):
    from statistics import fmean

    from . import shape

    periods, excess = [], []
    with _reader(benchmark) as (db, ref):
        first = db.execute("SELECT min(date) FROM daily_prices WHERE value>0 AND volume>0").fetchone()[0]
        codes = {symbol: _resolve(db, symbol).ins_code for group in signals.values() for symbol in group}
        for day, symbols in sorted(signals.items()):
            if len({codes[s] for s in symbols}) != len(symbols):
                raise UpstreamError("Duplicate event instrument.")
            dates = [r[0] for r in db.execute(
                "SELECT DISTINCT date FROM daily_prices WHERE date>? AND value>0 AND volume>0 ORDER BY date LIMIT ?",
                (day, sessions))]
            period = {"signal_date": day, "requested": len(symbols)}
            periods.append(period)
            if not first or day < first or len(dates) < sessions:
                period["status"] = "outside_coverage"
                continue
            observations = []
            for code in [ref.ins_code, *(codes[s] for s in symbols)]:
                series = {d: row for d, *row in db.execute(
                    "SELECT date,open,close,yesterday,value FROM daily_prices WHERE ins_code=? AND date BETWEEN ? AND ?",
                    (code, dates[0], dates[-1]))}
                observations.append(shape.event_window(series, dates, buy_bps, sell_bps, minimum))
            baseline, *rows = observations
            period.update(entry=dates[0], exit=dates[-1], benchmark=baseline,
                          rows=[dict(row, symbol=s) for s, row in zip(symbols, rows, strict=True)])
            if any(x["status"] != "indicative" for x in observations):
                period["status"] = "incomplete"
                continue
            avg = fmean(r["estimated_net_pct"] for r in rows)
            excess.append(avg - baseline["estimated_net_pct"])
            period.update(status="indicative", estimated_net_mean_pct=round(avg, 5),
                          estimated_excess_pp=round(excess[-1], 5))
    return {"periods": periods, "paired_periods": len(excess), "benchmark_symbol": benchmark,
            "estimated_mean_excess_pp": round(fmean(excess), 5) if excess else None,
            "note": "User-supplied signal dates and universe. Next observed open to final close with reference adjustments and specified fees. No fill or queue verification. Complete equal-weight cohorts only. Windows may overlap. No compounding across periods."}
