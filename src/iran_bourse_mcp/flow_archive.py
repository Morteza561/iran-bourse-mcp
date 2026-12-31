"""Bounded historical reads. Only validated published sessions enter the local archive."""

import asyncio
import datetime as dt
import json
import os
import sqlite3
from contextlib import closing
from statistics import median

from . import snapshot
from .client import UpstreamError
from .dates import tehran_now

_lock = asyncio.Lock()


def session(row, code):
    if str(row["insCode"]) != code:
        raise ValueError("instrument mismatch")
    day = dt.datetime.strptime(str(row["recDate"]), "%Y%m%d").date().isoformat()

    def number(key):
        n = row[key]
        if type(n) not in (int, float) or n < 0 or int(n) != n:
            raise ValueError(key)
        return int(n)

    b, s, nb, ns = [
        number(k) for k in ("buy_I_Value", "sell_I_Value", "buy_I_Count", "sell_I_Count")
    ]
    total = b + number("buy_N_Value")
    if total != s + number("sell_N_Value") or not total or (b and not nb) or (s and not ns):
        raise ValueError("inconsistent totals")
    return dict(
        date=day,
        value_rial=total,
        net_flow_rial=b - s,
        buy_percap_rial=b / nb if nb else None,
        buyer_power=b * ns / (s * nb) if s and nb else None,
    )


def summarize(rows):
    out = {}
    for n in (3, 5, 10, 20):
        if len(rows) >= n and all((v["value_rial"] or 0) > 0 for v in rows[:n]):
            a = rows[:n]
            out[f"flow{n}_pct"] = (
                100 * sum(v["net_flow_rial"] for v in a) / sum(v["value_rial"] for v in a)
            )
            out[f"pos{n}"] = sum(v["net_flow_rial"] > 0 for v in a)
    if len(rows) >= 21:
        base = [v["buy_percap_rial"] for v in rows[1:21]]
        if None not in base and median(base) and rows[0]["buy_percap_rial"] is not None:
            out["percap_ratio"] = rows[0]["buy_percap_rial"] / median(base)
    return out


async def history(api, code, dates):
    path = os.getenv("IRAN_BOURSE_FLOW_DB", ":memory:")
    async with _lock:
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS flows(code TEXT, day TEXT, seen INTEGER, body TEXT, PRIMARY KEY(code,day))"
            )
            now = int(tehran_now().timestamp())
            data = {
                day: json.loads(body)
                for day, body in db.execute(
                    "SELECT day,body FROM flows WHERE code=? AND day BETWEEN ? AND ? AND (seen>? OR (day<? AND seen>?))",
                    (
                        code,
                        dates[-1],
                        dates[0],
                        now - 3600,
                        (tehran_now().date() - dt.timedelta(days=3)).isoformat(),
                        now - 604800,
                    ),
                )
            }
            if not all(day in data for day in dates):
                await asyncio.sleep(1)
                raw = await api.client_type_history_all(code)
                fresh = {}
                bad = set()
                for v in raw:
                    try:
                        item = session(v, code)
                    except (ValueError, TypeError, KeyError, OverflowError):
                        continue
                    day = item["date"]
                    if day in fresh:
                        bad.add(day)
                    fresh[day] = item
                data = {k: v for k, v in fresh.items() if k not in bad}
                with db:
                    db.executemany(
                        "INSERT OR REPLACE INTO flows VALUES (?,?,?,?)",
                        [
                            (code, k, now, json.dumps(v))
                            for k, v in data.items()
                            if dates[-1] <= k <= dates[0]
                        ],
                    )
            return _result(code, dates, data)


def _result(code, dates, data):
    rows = [data[k] for k in dates if k in data]
    missing = [k for k in dates if k not in data]
    return dict(
        ins_code=code,
        missing=missing,
        rows=rows,
        summary=summarize(rows[: dates.index(missing[0])] if missing else rows),
    )


def _offline(symbol, dates):
    inst, rows, check = snapshot.flow_rows(symbol, dates)
    data = {}
    rejected = []
    for row in rows:
        try:
            item = session(row, inst.ins_code)
            if not row["volume"] or row["buys"] != row["sells"] or row["buys"] != row["volume"] or item["value_rial"] != row["value"]:
                raise ValueError("unreconciled archive totals")
        except (ValueError, TypeError, KeyError, OverflowError):
            rejected.append(row["recDate"])
            continue
        data[item["date"]] = item
    result = _result(inst.ins_code, dates, data)
    result["archive_check"] = check
    result["rejected"] = [day for day in dates if day.replace("-", "") in rejected]
    return result


async def batch(service, symbols, dates, archive=False, compact=False):
    result = []
    for symbol in dict.fromkeys(symbols):
        try:
            if archive:
                item = await asyncio.to_thread(_offline, symbol, dates)
                if compact:
                    daily = item.pop("rows")
                    item["observations"] = len(daily)
                    item["latest"] = daily[0] if daily and daily[0]["date"] == dates[0] else None
            else:
                inst = await service._inst(symbol)
                item = await history(service.api, inst.ins_code, dates)
        except (UpstreamError, ValueError, LookupError, TimeoutError) as exc:
            item = {"error": str(exc) if archive else type(exc).__name__}
        result.append({"requested": symbol, **item})
    return {
        "source": snapshot.SOURCE if archive else "TSETMC ClientType history",
        "basis": "published rial, requested dates newest first",
        "results": result,
        **({"coverage": {
            "symbols": len(result),
            "complete": sum(not r.get("error") and not r.get("missing") for r in result),
            "errors": sum("error" in r for r in result),
            "missing_including_rejected": sum(len(r.get("missing", [])) for r in result),
            "rejected": sum(len(r.get("rejected", [])) for r in result),
        }} if archive else {}),
    }
