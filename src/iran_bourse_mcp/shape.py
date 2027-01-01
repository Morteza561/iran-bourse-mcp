"""Pure functions that turn raw TSETMC payloads into clean, unit-explicit, LLM-friendly data.

Conventions
-----------
* Prices and values are in **Rial** unless a key says otherwise.
* ``date`` is Gregorian ISO, ``jdate`` is Jalali.
* Names/symbols are normalised to Persian letters (ی ک).
* Anything *derived* (not provided by the exchange) lives under an ``estimate``/``derived`` key
  or has ``estimated`` in its name, so an agent can tell facts from inferences.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from .dates import fmt_date, fmt_time, jdate, seconds_of_day
from .text import ascii_digits, clean

# --------------------------------------------------------------------------- helpers


def archive_rows(code, rows, start, end, *, flows=False, rejected=None):
    """Map dated TSETMC histories to Tehran Stocks column order. Never infer missing trades."""
    fields = ("priceFirst priceMax priceMin pClosing pDrCotVal priceYesterday qTotTran5J qTotCap zTotTran").split()
    if flows:
        fields = [f"{side}_{kind}_{metric}" for metric in ("Volume", "Count", "Value")
                  for side in ("buy", "sell") for kind in ("I", "N")]
    result = {}
    for row in rows:
        raw = str(row["recDate" if flows else "dEven"])
        if not (len(raw) == 8 and raw.isascii() and raw.isdigit()) or str(row["insCode"]) != code:
            raise ValueError("invalid history identity")
        day = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        if not start <= day <= end:
            continue
        dt.date.fromisoformat(day)
        if rejected is not None and day in rejected:
            continue
        values = [row.get(k) for k in fields]
        if any(type(n) not in (int, float) or not 0 <= n < 2**63 or int(n) != n for n in values):
            if rejected is not None:
                rejected.add(day)
                result.pop(day, None)
                continue
            raise ValueError("invalid history number")
        v = list(map(int, values))
        if not flows:
            if not any(v[6:]) and not any(v[:3]):
                v[:3] = [v[3]] * 3  # Tehran Stocks convention for a zero-trade day
            if not v[3] or (v[8] and not (0 < v[2] <= v[0] <= v[1] and v[2] <= v[4] <= v[1] and v[6] and v[7])):
                if rejected is not None:
                    rejected.add(day)
                    result.pop(day, None)
                    continue
                raise ValueError("invalid price range")
        if day in result and result[day] != v:
            if rejected is not None:
                rejected.add(day)
                result.pop(day, None)
                continue
            raise ValueError("conflicting duplicate")
        result[day] = v
    return result


def contract_flow(price, flow, size):
    """Scale per-unit derivative values only when the exchange totals agree exactly."""
    if consistent_flow(price, flow):
        return flow
    if type(size) is int and size > 1:
        scaled = flow[:8] + [n * size for n in flow[8:]]
        if consistent_flow(price, scaled):
            return scaled
    return None


def consistent_flow(price, flow):
    return bool(price and flow and price[7]
                and sum(flow[:2]) == sum(flow[2:4]) == price[6]
                and sum(flow[8:10]) == sum(flow[10:]) == price[7]
                and all(not flow[i+8] or flow[i+4] for i in range(4)))


def _f(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _i(value: Any) -> int | None:
    number = _f(value)
    return None if number is None else int(round(number))


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def pct_change(new: float | None, base: float | None) -> float | None:
    if new is None or not base:
        return None
    return round((new - base) / base * 100, 2)


def _safe_div(a: float | None, b: float | None) -> float | None:
    if a is None or not b:
        return None
    return a / b


# --------------------------------------------------------------------------- quote


def shape_status(closing: dict) -> dict:
    state = closing.get("instrumentState") or {}
    return {
        "code": (state.get("cEtaval") or "").strip() or None,
        "title": clean(state.get("cEtavalTitle")),
        "under_supervision": state.get("underSupervision"),
    }


def shape_quote(closing: dict, info: dict) -> dict:
    """Live/last quote. Fixes the unreliable ``priceChange`` field by recomputing from prices."""
    last = _f(closing.get("pDrCotVal"))
    close = _f(closing.get("pClosing"))
    yesterday = _f(closing.get("priceYesterday"))
    volume = _f(closing.get("qTotTran5J"))
    value = _f(closing.get("qTotCap"))
    thr = info.get("staticThreshold") or {}
    upper, lower = _f(thr.get("psGelStaMax")), _f(thr.get("psGelStaMin"))
    shares = _f(info.get("zTitad"))
    eps_block = info.get("eps") or {}
    eps = _f(eps_block.get("estimatedEPS")) or _f(eps_block.get("epsValue"))
    avg_volume = _f(info.get("qTotTran5JAvg"))
    vwap = _safe_div(value, volume)

    return {
        "date": fmt_date(closing.get("dEven")),
        "jdate": jdate(closing.get("dEven")),
        "last_update": fmt_time(closing.get("hEven")),
        "status": shape_status(closing),
        "last": {"price": last, "change": _r(None if last is None or yesterday is None else last - yesterday), "change_pct": pct_change(last, yesterday)},
        "close": {"price": close, "change": _r(None if close is None or yesterday is None else close - yesterday), "change_pct": pct_change(close, yesterday)},
        "yesterday_close": yesterday,
        "open": _f(closing.get("priceFirst")),
        "high": _f(closing.get("priceMax")),
        "low": _f(closing.get("priceMin")),
        "volume": _i(volume),
        "value": _i(value),
        "trades": _i(closing.get("zTotTran")),
        "vwap": _r(vwap),
        "price_limits": {"upper": upper, "lower": lower},
        "at_upper_limit": bool(upper and last is not None and last >= upper),
        "at_lower_limit": bool(lower and last is not None and last <= lower),
        "ranges": {
            "week": {"low": _f(info.get("minWeek")), "high": _f(info.get("maxWeek"))},
            "year": {"low": _f(info.get("minYear")), "high": _f(info.get("maxYear"))},
        },
        "avg_volume": _i(avg_volume),
        "volume_vs_avg": _r(_safe_div(volume, avg_volume)),
        "fundamentals": {
            "eps": eps,
            "pe": _r(_safe_div(close or last, eps)) if eps and eps > 0 else None,
            "sector_pe": _f(eps_block.get("sectorPE")),
            "psr": _f(eps_block.get("psr")),
            "shares_outstanding": _i(shares),
            "market_cap": _i(last * shares) if last and shares else None,
            "note": "eps is the exchange's estimated EPS; pe = last price / eps",
        },
        "units": "rial",
    }


def shape_identity(info: dict, identity: dict | None = None) -> dict:
    identity = identity or {}
    sector = identity.get("sector") or info.get("sector") or {}
    sub = identity.get("subSector") or {}
    return {
        "symbol": clean(info.get("lVal18AFC") or identity.get("lVal18AFC")),
        "name": clean(info.get("lVal30") or identity.get("lVal30")),
        "name_en": clean(info.get("lVal18") or identity.get("lVal18")),
        "ins_code": str(info.get("insCode") or ""),
        "isin": info.get("cIsin") or identity.get("cIsin"),
        "instrument_id": info.get("instrumentID") or identity.get("instrumentID"),
        "market": clean(info.get("flowTitle")),
        "board": clean(info.get("cgrValCotTitle") or identity.get("cgrValCotTitle")),
        "sector": clean(sector.get("lSecVal")),
        "sector_code": (sector.get("cSecVal") or "").strip() or None,
        "sub_sector": clean(sub.get("lSoSecVal")),
        "instrument_kind": classify_instrument(info.get("cIsin") or identity.get("cIsin"), info.get("cgrValCot")),
    }


def classify_instrument(isin: str | None, board_code: str | None) -> str:
    """Rough instrument kind from the ISIN prefix (documented in docs/FIELDS.md)."""
    if not isin:
        return "unknown"
    prefix = isin[:4]
    if prefix in ("IRO1", "IRO3", "IRO5", "IRO7"):
        return "stock"
    if prefix == "IRT1":
        return "fund_unit"
    if prefix == "IRO9":
        return "option_or_derivative"
    if isin.startswith("IRB"):
        return "bond_or_sukuk"
    if prefix.startswith("IR"):
        return "other"
    return "unknown"


# --------------------------------------------------------------------------- order book


def _levels(rows: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    bids: list[dict] = []
    asks: list[dict] = []
    for row in sorted(rows, key=lambda r: r.get("number") or 0):
        bid_volume = _i(row.get("qTitMeDem")) or 0
        ask_volume = _i(row.get("qTitMeOf")) or 0
        if bid_volume > 0:
            bids.append(
                {"level": row.get("number"), "price": _f(row.get("pMeDem")), "volume": bid_volume, "orders": _i(row.get("zOrdMeDem"))}
            )
        if ask_volume > 0:
            asks.append(
                {"level": row.get("number"), "price": _f(row.get("pMeOf")), "volume": ask_volume, "orders": _i(row.get("zOrdMeOf"))}
            )
    return bids, asks


def queue_state(bids: list[dict], asks: list[dict], upper: float | None, lower: float | None) -> dict:
    """Detect a buy queue (صف خرید) or sell queue (صف فروش) from the top of the book.

    Orders priced beyond today's limits (asks above the ceiling, bids below the floor) cannot trade today: the exchange
    accepts them for the next session. They do not break a queue.
    """
    asks_live = [a for a in asks if not (upper and a["price"] is not None and a["price"] > upper)]
    bids_live = [b for b in bids if not (lower and b["price"] is not None and b["price"] < lower)]
    if bids and not asks_live and upper and bids[0]["price"] is not None and bids[0]["price"] >= upper:
        top = bids[0]
        return {
            "state": "buy_queue",
            "queue_volume": top["volume"],
            "queue_orders": top["orders"],
            "queue_value": _i(top["volume"] * top["price"]),
        }
    if asks and not bids_live and lower and asks[0]["price"] is not None and asks[0]["price"] <= lower:
        top = asks[0]
        return {
            "state": "sell_queue",
            "queue_volume": top["volume"],
            "queue_orders": top["orders"],
            "queue_value": _i(top["volume"] * top["price"]),
        }
    return {"state": None, "queue_volume": 0, "queue_orders": 0, "queue_value": 0}


def book_metrics(bids: list[dict], asks: list[dict]) -> dict:
    bid_volume = sum(b["volume"] for b in bids)
    ask_volume = sum(a["volume"] for a in asks)
    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None
    total = bid_volume + ask_volume
    return {
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": _r(best_ask - best_bid) if best_bid and best_ask else None,
        "spread_pct": pct_change(best_ask, best_bid) if best_bid and best_ask else None,
        "total_bid_volume": bid_volume,
        "total_ask_volume": ask_volume,
        "total_bid_orders": sum(b["orders"] or 0 for b in bids),
        "total_ask_orders": sum(a["orders"] or 0 for a in asks),
        "imbalance": _r((bid_volume - ask_volume) / total, 4) if total else None,
    }


def shape_order_book(rows: list[dict], upper: float | None, lower: float | None) -> dict:
    bids, asks = _levels(rows)
    outside = 0
    for level in (*bids, *asks):  # after the close the book can already hold next-session orders beyond today's limits
        price = level["price"]
        if price is not None and ((upper and price > upper) or (lower and price < lower)):
            level["outside_price_limits"] = True
            outside += 1
    out = {
        "bids": bids,
        "asks": asks,
        **book_metrics(bids, asks),
        "queue": queue_state(bids, asks, upper, lower),
        "price_limits": {"upper": upper, "lower": lower},
        "units": "price in rial, volume in shares",
    }
    if outside:
        out["note"] = f"{outside} level(s) are priced outside today's limits (orders for the next session): flagged outside_price_limits."
    return out


def reconstruct_book(rows: list[dict]) -> list[dict]:
    """Rebuild full 5-level snapshots from TSETMC's delta feed (carry-forward by ``refID``).

    ``BestLimits/{ins}/{date}`` lists only the levels that changed at each event; the rest
    keep their previous value.
    """
    groups: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        groups[int(row["refID"])].append(row)
    state: dict[int, dict] = {}
    snapshots: list[dict] = []
    for ref in sorted(groups):
        group = groups[ref]
        for row in group:
            state[int(row["number"])] = row
        snapshots.append({"ref": ref, "time": int(group[0]["hEven"]), "rows": [state[k] for k in sorted(state)]})
    return snapshots


def book_timeline(
    snapshots: list[dict],
    upper: float | None,
    lower: float | None,
    *,
    start: int | None = None,
    end: int | None = None,
    step_seconds: int = 300,
    max_points: int = 120,
) -> dict:
    """Sample the reconstructed book and extract queue episodes."""
    selected = [s for s in snapshots if (start is None or s["time"] >= start) and (end is None or s["time"] <= end)]
    samples: list[dict] = []
    last_bucket: int | None = None
    episodes: list[dict] = []
    current: dict | None = None
    peak_depth = {"max_bid_volume": 0, "max_ask_volume": 0}

    for snap in selected:
        bids, asks = _levels(snap["rows"])
        metrics = book_metrics(bids, asks)
        queue = queue_state(bids, asks, upper, lower)
        peak_depth["max_bid_volume"] = max(peak_depth["max_bid_volume"], metrics["total_bid_volume"])
        peak_depth["max_ask_volume"] = max(peak_depth["max_ask_volume"], metrics["total_ask_volume"])

        bucket = seconds_of_day(snap["time"]) // max(step_seconds, 1)
        if bucket != last_bucket:
            last_bucket = bucket
            samples.append(
                {
                    "time": fmt_time(snap["time"]),
                    "best_bid": metrics["best_bid"],
                    "best_ask": metrics["best_ask"],
                    "bid_volume": metrics["total_bid_volume"],
                    "ask_volume": metrics["total_ask_volume"],
                    "imbalance": metrics["imbalance"],
                    "queue": queue["state"],
                    "queue_volume": queue["queue_volume"],
                }
            )

        state = queue["state"]
        if state and (current is None or current["type"] != state):
            if current:
                episodes.append(current)
            current = {
                "type": state,
                "start": fmt_time(snap["time"]),
                "end": fmt_time(snap["time"]),
                "start_volume": queue["queue_volume"],
                "end_volume": queue["queue_volume"],
                "peak_volume": queue["queue_volume"],
            }
        elif state and current:
            current["end"] = fmt_time(snap["time"])
            current["end_volume"] = queue["queue_volume"]
            current["peak_volume"] = max(current["peak_volume"], queue["queue_volume"])
        elif not state and current:
            episodes.append(current)
            current = None
    if current:
        episodes.append(current)

    if len(samples) > max_points:
        stride = len(samples) / max_points
        samples = [samples[int(i * stride)] for i in range(max_points)]

    return {"snapshots_in_range": len(selected), "samples": samples, "queue_episodes": episodes, **peak_depth}


# --------------------------------------------------------------------------- queues on a past day


def limit_close_candidates(rows: list[dict], side: str) -> list[dict]:
    """Rows of a day's end-of-day table (``GetInstrmentsHistoryInDay``) whose last trade was the day's extreme in the
    queue's direction: for a buy queue the last trade is the day's high and above yesterday, for a sell queue the low
    and below yesterday. A symbol that closed in a queue meets this; the official limit is checked afterwards.

    Sorted by traded value, largest first.
    """
    out = []
    for row in rows:
        last, high, low, yesterday = _f(row.get("pDrCotVal")), _f(row.get("priceMax")), _f(row.get("priceMin")), _f(row.get("priceYesterday"))
        if not (_f(row.get("zTotTran")) and last and yesterday and yesterday > 1):
            continue
        if (side == "buy" and last == high and last > yesterday) or (side == "sell" and last == low and last < yesterday):
            out.append(row)
    out.sort(key=lambda r: _f(r.get("qTotCap")) or 0, reverse=True)
    return out


def thresholds_on(rows: list[dict], deven: int) -> tuple[float | None, float | None]:
    """(upper, lower) daily price limits in force on ``deven`` from ``GetStaticThreshold`` (latest record of that day)."""
    same_day = [r for r in rows if int(r.get("dEven") or 0) == deven]
    if not same_day:
        return None, None
    row = max(same_day, key=lambda r: r.get("hEven") or 0)
    return _f(row.get("psGelStaMax")), _f(row.get("psGelStaMin"))


def queue_holds(rows: list[dict], state: str, upper: float | None, lower: float | None) -> bool:
    """``queue_state(...)["state"] == state`` for one snapshot's rows (sorted by level), without building the levels.

    Walking back through a day's 10,000+ snapshots is the hot loop of the past-day queue search.
    """
    buy = state == "buy_queue"
    limit = upper if buy else lower
    if not limit:
        return False
    vol_key, price_key, other_vol, other_price = ("qTitMeDem", "pMeDem", "qTitMeOf", "pMeOf") if buy else ("qTitMeOf", "pMeOf", "qTitMeDem", "pMeDem")
    first: Any = _MISSING
    for row in sorted(rows, key=lambda r: r.get("number") or 0):
        if (_i(row.get(other_vol)) or 0) > 0:
            price = _f(row.get(other_price))
            beyond = price is not None and (price > limit if buy else price < limit)
            if not beyond:  # a tradable order on the other side breaks the queue
                return False
        if first is _MISSING and (_i(row.get(vol_key)) or 0) > 0:
            first = _f(row.get(price_key))
    if first is _MISSING or first is None:
        return False
    return first >= limit if buy else first <= limit


_MISSING = object()


def queue_at_close(
    snapshots: list[dict],
    upper: float | None,
    lower: float | None,
    *,
    close: int = 123000,
    start: int = 83000,
    held_from: int = 120000,
) -> dict:
    """The queue in the rebuilt book at the end of the session, and since when it held without a break.

    The book at the close is the last snapshot at or before ``close`` (later events are next-session orders).
    ``queue_since`` walks back from there to the first snapshot of the final unbroken queue, looking no earlier than
    ``start`` (pre-open); ``held_last_30_minutes`` is true when that is at or before ``held_from``.
    """
    selected = [s for s in snapshots if s["time"] <= close]
    if not selected:
        return {"state": None, "queue_volume": 0, "queue_orders": 0, "queue_value": 0, "book_time": None, "queue_since": None, "held_last_30_minutes": False}
    final = selected[-1]
    queue = queue_state(*_levels(final["rows"]), upper, lower)
    since = None
    if queue["state"]:
        since = final["time"]
        for snap in reversed(selected):
            if snap["time"] < start or not queue_holds(snap["rows"], queue["state"], upper, lower):
                break
            since = snap["time"]
    return {
        **queue,
        "book_time": fmt_time(final["time"]),
        "queue_since": fmt_time(since) if since is not None else None,
        "held_last_30_minutes": since is not None and since <= held_from,
    }


# --------------------------------------------------------------------------- ticks


def _clean_ticks(raw: list[dict]) -> tuple[list[dict], int]:
    ticks: list[dict] = []
    cancelled = 0
    for row in raw:
        if row.get("canceled"):
            cancelled += 1
            continue
        price, volume = _f(row.get("pTran")), _f(row.get("qTitTran"))
        if price is None or volume is None:
            continue
        ticks.append({"n": _i(row.get("nTran")) or 0, "t": _i(row.get("hEven")) or 0, "p": price, "v": volume})
    ticks.sort(key=lambda t: (t["n"], t["t"]))
    return ticks, cancelled


def shape_ticks(raw: list[dict]) -> list[dict]:
    ticks, _ = _clean_ticks(raw)
    return [
        {"n": t["n"], "time": fmt_time(t["t"]), "price": t["p"], "volume": int(t["v"]), "value": int(t["p"] * t["v"])}
        for t in ticks
    ]


def aggregate_ticks(
    raw: list[dict],
    *,
    interval_minutes: int = 5,
    top_trades: int = 10,
    top_price_levels: int = 10,
    official_volume: float | None = None,
    official_count: float | None = None,
) -> dict:
    ticks, cancelled = _clean_ticks(raw)
    if not ticks:
        return {"ticks": 0, "note": "No trades found for this symbol/date."}

    total_volume = sum(t["v"] for t in ticks)
    total_value = sum(t["p"] * t["v"] for t in ticks)

    # --- bars
    width = max(interval_minutes, 1) * 60
    buckets: dict[int, list[dict]] = defaultdict(list)
    for t in ticks:
        buckets[seconds_of_day(t["t"]) // width * width].append(t)
    bars = []
    for start in sorted(buckets):
        group = buckets[start]
        volume = sum(t["v"] for t in group)
        value = sum(t["p"] * t["v"] for t in group)
        bars.append(
            {
                "from": f"{start // 3600:02d}:{(start // 60) % 60:02d}",
                "open": group[0]["p"],
                "high": max(t["p"] for t in group),
                "low": min(t["p"] for t in group),
                "close": group[-1]["p"],
                "volume": int(volume),
                "value": int(value),
                "trades": len(group),
                "vwap": _r(value / volume) if volume else None,
            }
        )

    # --- tick-rule pressure (estimate): trade above previous price => buyer-initiated
    up = down = neutral = 0.0
    direction = 0
    previous: float | None = None
    for t in ticks:
        if previous is not None:
            if t["p"] > previous:
                direction = 1
            elif t["p"] < previous:
                direction = -1
        previous = t["p"]
        if direction > 0:
            up += t["v"]
        elif direction < 0:
            down += t["v"]
        else:
            neutral += t["v"]

    # --- biggest trades and price levels
    biggest = sorted(ticks, key=lambda t: t["p"] * t["v"], reverse=True)[:top_trades]
    levels: dict[float, float] = defaultdict(float)
    for t in ticks:
        levels[t["p"]] += t["v"]
    ranked = sorted(levels.items(), key=lambda kv: kv[1], reverse=True)

    summary = {
        "ticks": len(ticks),
        "cancelled_ticks": cancelled,
        "first_trade": fmt_time(ticks[0]["t"]),
        "last_trade": fmt_time(ticks[-1]["t"]),
        "volume": int(total_volume),
        "value": int(total_value),
        "vwap": _r(total_value / total_volume) if total_volume else None,
        "open": ticks[0]["p"],
        "high": max(t["p"] for t in ticks),
        "low": min(t["p"] for t in ticks),
        "close": ticks[-1]["p"],
        "avg_trade_volume": int(total_volume / len(ticks)),
        "median_trade_volume": int(sorted(t["v"] for t in ticks)[len(ticks) // 2]),
    }
    completeness: dict[str, Any] = {"ticks_volume": int(total_volume), "ticks_count": len(ticks)}
    if official_volume:
        completeness["official_volume"] = int(official_volume)
        completeness["volume_coverage_pct"] = _r(total_volume / official_volume * 100)
    if official_count:
        completeness["official_trade_count"] = int(official_count)
        completeness["count_coverage_pct"] = _r(len(ticks) / official_count * 100)
    completeness["note"] = "Coverage compares tick data with the exchange's own daily totals; ~100% means nothing is missing."

    return {
        "summary": summary,
        "completeness": completeness,
        "bars": bars,
        "pressure_estimate": {
            "method": "classic tick rule: a trade above the previous price counts as up, below as down, and a trade at an unchanged price keeps the previous direction",
            "uptick_volume_pct": _r(up / total_volume * 100),
            "downtick_volume_pct": _r(down / total_volume * 100),
            "neutral_volume_pct": _r(neutral / total_volume * 100),
            "caveat": "TSETMC does not publish who initiated a trade; this is a heuristic, not exchange data.",
        },
        "biggest_trades": [
            {"time": fmt_time(t["t"]), "price": t["p"], "volume": int(t["v"]), "value": int(t["p"] * t["v"])} for t in biggest
        ],
        "price_levels": [
            {"price": p, "volume": int(v), "share_pct": _r(v / total_volume * 100)} for p, v in ranked[:top_price_levels]
        ],
        "point_of_control": ranked[0][0] if ranked else None,
        "units": "price/value in rial, volume in shares",
    }


# --------------------------------------------------------------------------- real / legal


def _first(ct: dict, *keys: str) -> Any:
    """First present key; TSETMC names the same field differently across endpoints."""
    for key in keys:
        if ct.get(key) is not None:
            return ct[key]
    return None


def _side(volume: Any, count: Any, value: Any = None, price_hint: float | None = None) -> dict:
    vol, cnt = _f(volume) or 0.0, _f(count) or 0.0
    val = _f(value)
    estimated = False
    if val is None and price_hint:
        val = vol * price_hint
        estimated = True
    basis = val if val is not None else vol
    return {
        "volume": int(vol),
        "count": int(cnt),
        "value": None if val is None else int(val),
        "value_estimated": estimated,
        "avg_per_participant": _r(basis / cnt) if cnt else None,
        "avg_volume_per_participant": _r(vol / cnt) if cnt else None,
    }


def shape_client_type(ct: dict, *, vwap: float | None = None) -> dict:
    """Real (حقیقی) vs legal (حقوقی) buy/sell breakdown with derived money-flow metrics."""
    out: dict[str, Any] = {}
    for key, label in (("I", "real"), ("N", "legal")):
        buy = _side(
            ct.get(f"buy_{key}_Volume"), _first(ct, f"buy_Count{key}", f"buy_{key}_Count"), ct.get(f"buy_{key}_Value"), vwap
        )
        sell = _side(
            ct.get(f"sell_{key}_Volume"), _first(ct, f"sell_Count{key}", f"sell_{key}_Count"), ct.get(f"sell_{key}_Value"), vwap
        )
        net_value = None if buy["value"] is None or sell["value"] is None else buy["value"] - sell["value"]
        out[label] = {"buy": buy, "sell": sell, "net_volume": buy["volume"] - sell["volume"], "net_value": net_value}

    rb, rs = out["real"]["buy"], out["real"]["sell"]
    power = _safe_div(rb["avg_per_participant"], rs["avg_per_participant"])
    total_buy = out["real"]["buy"]["volume"] + out["legal"]["buy"]["volume"]
    total_sell = out["real"]["sell"]["volume"] + out["legal"]["sell"]["volume"]
    out["real_buyer_power"] = _r(power)  # قدرت خریدار حقیقی (per-capita buy / per-capita sell)
    out["real_share_of_buy_volume_pct"] = _r(rb["volume"] / total_buy * 100) if total_buy else None
    out["real_share_of_sell_volume_pct"] = _r(rs["volume"] / total_sell * 100) if total_sell else None
    out["reading"] = (
        "real_buyer_power > 1: the average real-person buyer is larger than the average real-person seller "
        "(smart-money accumulation proxy). net_* > 0 on 'real' means money flowed INTO the stock from real persons."
    )
    return out


def shape_client_type_history(rows: list[dict]) -> list[dict]:
    """Daily rows (each already a client-type dict with ``recDate``) -> compact time series."""
    series = []
    for row in sorted(rows, key=lambda r: r.get("recDate") or 0):
        shaped = shape_client_type(row)
        series.append(
            {
                "date": fmt_date(row.get("recDate")),
                "jdate": jdate(row.get("recDate")),
                "real_net_volume": shaped["real"]["net_volume"],
                "real_net_value": shaped["real"]["net_value"],
                "real_buy_value": shaped["real"]["buy"]["value"],
                "real_sell_value": shaped["real"]["sell"]["value"],
                "real_buy_count": shaped["real"]["buy"]["count"],
                "real_sell_count": shaped["real"]["sell"]["count"],
                "real_buyer_power": shaped["real_buyer_power"],
                "legal_net_value": shaped["legal"]["net_value"],
            }
        )
    return series


# --------------------------------------------------------------------------- prices


def shape_daily_prices(rows: list[dict], *, adjusted: bool = False) -> tuple[list[dict], list[dict]]:
    """Ascending daily OHLCV. With ``adjusted`` the series is back-adjusted for corporate actions.

    Adjustment events are inferred from the data itself: on an ex-date TSETMC's
    ``priceYesterday`` no longer equals the previous row's ``pClosing``. This captures capital
    increases as well as dividends (the exchange's own adjustment list omits many of them).
    Differences below 0.1% are treated as tick rounding and ignored.
    """
    ordered = sorted((r for r in rows if r.get("dEven")), key=lambda r: r["dEven"])
    factors = [1.0] * len(ordered)
    events: list[dict] = []
    if adjusted:
        running = 1.0
        for i in range(len(ordered) - 1, 0, -1):
            factors[i] = running
            prev_close = _f(ordered[i - 1].get("pClosing"))
            base = _f(ordered[i].get("priceYesterday"))
            if prev_close and base and abs(base / prev_close - 1) > 1e-3:
                ratio = base / prev_close
                running *= ratio
                events.append({"date": fmt_date(ordered[i]["dEven"]), "jdate": jdate(ordered[i]["dEven"]), "factor": round(ratio, 6)})
        factors[0] = running
        events.reverse()

    out = []
    for row, factor in zip(ordered, factors, strict=True):
        def adj(key: str, row: dict = row, factor: float = factor) -> float | None:
            value = _f(row.get(key))
            return None if value is None else round(value * factor, 2)

        close = adj("pClosing")
        base = adj("priceYesterday")
        out.append(
            {
                "date": fmt_date(row["dEven"]),
                "jdate": jdate(row["dEven"]),
                "open": adj("priceFirst"),
                "high": adj("priceMax"),
                "low": adj("priceMin"),
                "close": close,
                "last": adj("pDrCotVal"),
                "volume": _i(row.get("qTotTran5J")),
                "value": _i(row.get("qTotCap")),
                "trades": _i(row.get("zTotTran")),
                "change_pct": pct_change(close, base),
            }
        )
    return out, events


GRANULARITIES = ("daily", "weekly", "monthly", "yearly")


def aggregate_prices(series: list[dict], granularity: str) -> list[dict]:
    """Collapse ascending daily OHLCV rows into weekly (Saturday-start), monthly or yearly (Jalali) bars.

    Days without trades (no close) are skipped for open/high/low/close but counted in ``days``.
    """
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity must be one of {', '.join(GRANULARITIES)}")
    if granularity == "daily":
        return series
    buckets: dict[str, list[dict]] = {}
    for row in series:
        if granularity == "yearly":
            key = row["jdate"][:4]
        elif granularity == "monthly":
            key = row["jdate"][:7]
        else:  # weeks start on Saturday, the first trading day
            day = dt.date.fromisoformat(row["date"])
            key = (day - dt.timedelta(days=(day.weekday() + 2) % 7)).isoformat()
        buckets.setdefault(key, []).append(row)
    out: list[dict] = []
    previous_close: float | None = None
    for key, rows in buckets.items():
        traded = [r for r in rows if r["close"] is not None and (r["volume"] or 0) > 0]
        if not traded:
            continue
        close = traded[-1]["close"]
        out.append(
            {
                "period": f"week of {key}" if granularity == "weekly" else key,
                "from": rows[0]["date"],
                "to": rows[-1]["date"],
                "days": len(rows),
                "traded_days": len(traded),
                "open": traded[0]["open"],
                "high": max(r["high"] for r in traded if r["high"] is not None),
                "low": min(r["low"] for r in traded if r["low"] is not None),
                "close": close,
                "volume": sum(r["volume"] or 0 for r in traded),
                "value": sum(r["value"] or 0 for r in traded),
                "trades": sum(r["trades"] or 0 for r in traded),
                "change_pct": pct_change(close, previous_close),
            }
        )
        previous_close = close
    return out


# --------------------------------------------------------------------------- holders


def shape_holders(rows: list[dict]) -> list[dict]:
    holders = [
        {
            "name": clean(r.get("shareHolderName")),
            "shares": _i(r.get("numberOfShares")),
            "percent": _f(r.get("perOfShares")),
            "change_amount": _f(r.get("changeAmount")),
            "holder_id": r.get("shareHolderShareID"),
        }
        for r in rows
    ]
    holders.sort(key=lambda h: h["percent"] or 0, reverse=True)
    return holders


def shape_holder_snapshots(rows: list[dict]) -> list[dict]:
    """Group the dated holder rows into snapshots and compute differences between them."""
    by_date: dict[int, dict[str, dict]] = defaultdict(dict)
    for r in rows:
        name = clean(r.get("shareHolderName")) or "?"
        by_date[int(r.get("dEven") or 0)][name] = r
    snapshots = []
    previous: dict[str, dict] | None = None
    for deven in sorted(by_date):
        current = by_date[deven]
        entries = []
        for name, r in sorted(current.items(), key=lambda kv: -(_f(kv[1].get("perOfShares")) or 0)):
            shares = _f(r.get("numberOfShares")) or 0
            old = _f(previous[name].get("numberOfShares")) if previous and name in previous else None
            entries.append(
                {
                    "name": name,
                    "shares": int(shares),
                    "percent": _f(r.get("perOfShares")),
                    "shares_change": None if old is None else int(shares - old),
                    "new_in_list": previous is not None and name not in previous,
                }
            )
        dropped = [n for n in (previous or {}) if n not in current]
        snapshots.append({"date": fmt_date(deven), "holders": entries, "dropped_from_list": dropped})
        previous = current
    return snapshots


# --------------------------------------------------------------------------- market watch


def _v(value: Any) -> Any:
    return value.get("value") if isinstance(value, dict) else value


def shape_watch_row(row: dict) -> dict:
    last = _f(_v(row.get("lastPrice")))
    upper, lower = _f(row.get("maxValue")), _f(row.get("minValue"))
    sell_qty = _f(_v(row.get("sellQuantity")))
    buy_qty = _f(_v(row.get("buyQuantity")))
    volume = _f(_v(row.get("tradeVolume")))
    value = _f(_v(row.get("tradeValue")))
    at_upper = bool(upper and last is not None and last >= upper)
    at_lower = bool(lower and last is not None and last <= lower)
    effect = _f(row.get("effectonIndex"))
    return {
        "symbol": clean(row.get("instrumentName")),
        "name": clean(row.get("companyNamePersian")),
        "instrument_id": row.get("instrumentId"),
        "last": last,
        "last_pct": _f(_v(row.get("lastPriceChangePercent"))),
        "close": _f(_v(row.get("closingPrice"))),
        "close_pct": _f(_v(row.get("closingPriceChangePercent"))),
        "yesterday": _f(_v(row.get("yesterdayPrice"))),
        "open": _f(_v(row.get("firstPrice"))),
        "high": _f(_v(row.get("highValue"))),
        "low": _f(_v(row.get("lowValue"))),
        "volume": _i(volume),
        "value": _i(value),
        "trades": _i(_v(row.get("tradeCount"))),
        "vwap": _r(_safe_div(value, volume)),
        "price_limits": {"upper": upper, "lower": lower},
        "at_upper_limit": at_upper,
        "at_lower_limit": at_lower,
        "buy_queue_probable": bool(at_upper and not (sell_qty and (_f(_v(row.get("sellPrice"))) or 0) <= upper)),
        "sell_queue_probable": bool(at_lower and not (buy_qty and (_f(_v(row.get("buyPrice"))) or 0) >= lower)),
        "best_bid": {"price": _f(_v(row.get("buyPrice"))), "volume": _i(buy_qty), "orders": _i(_v(row.get("buyCount")))},
        "best_ask": {"price": _f(_v(row.get("sellPrice"))), "volume": _i(sell_qty), "orders": _i(_v(row.get("sellCount")))},
        "pe": next((p for p in (_f(_v(row.get("pe"))),) if p is not None and p > 0), None),
        "eps": _f(_v(row.get("eps"))),
        "market_cap": _i(_v(row.get("marketValue"))),
        "effect_on_index": effect,
        "market": clean(row.get("marketname")),
        "board": clean(row.get("boardName")),
        "industry": clean(row.get("industryname")),
        "sub_industry": clean(row.get("industrysubname")),
        "security_type": clean(row.get("securitiesname")),
        "status": clean(row.get("statename")),
        "market_type": clean(row.get("markettypename")),
    }


WATCH_SORT_KEYS = {
    "last_pct": "last_pct",
    "close_pct": "close_pct",
    "value": "value",
    "volume": "volume",
    "trades": "trades",
    "market_cap": "market_cap",
    "pe": "pe",
    "effect_on_index": "effect_on_index",
}


_LEADING_CODE = re.compile(r"^(\d{1,3})\s*[-–]?\s*(.+)$")
_TRAILING_CODE = re.compile(r"^(.+?)\s*[-–]?\s*(\d{2,3})$")


def shape_index_row(row: dict) -> dict:
    """Index row. Industry indices carry a numeric code that TSETMC writes as ``01-name``, ``26name`` or ``name11``."""
    name = clean(row.get("lVal30")) or ""
    headline = name.startswith("شاخص")
    code: str | None = None
    title = name
    if not headline:
        match = _LEADING_CODE.match(name)
        if match:
            code, title = match.group(1), match.group(2)
        else:
            match = _TRAILING_CODE.match(name)
            if match:
                title, code = match.group(1), match.group(2)
    return {
        "name": title.strip(),
        "code": code,
        "headline": headline,
        "ins_code": str(row.get("insCode")),
        "value": _f(row.get("xDrNivJIdx004")),
        "change": _f(row.get("indexChange")),
        "change_pct": _f(row.get("xVarIdxJRfV")),
        "high": _f(row.get("xPhNivJIdx004")),
        "low": _f(row.get("xPbNivJIdx004")),
        "time": fmt_time(row.get("hEven")),
    }


def shape_overview(overview: dict) -> dict:
    return {
        "market_state": clean(overview.get("marketStateTitle")),
        "market_state_code": overview.get("marketState"),
        "as_of": {"date": fmt_date(overview.get("marketActivityDEven")), "time": fmt_time(overview.get("marketActivityHEven"))},
        "index": {
            "value": _f(overview.get("indexLastValue")),
            "change": _f(overview.get("indexChange")),
            "change_pct": pct_change(_f(overview.get("indexLastValue")), (_f(overview.get("indexLastValue")) or 0) - (_f(overview.get("indexChange")) or 0)),
        },
        "equal_weight_index": {
            "value": _f(overview.get("indexEqualWeightedLastValue")),
            "change": _f(overview.get("indexEqualWeightedChange")),
        },
        "trades": _i(overview.get("marketActivityZTotTran")),
        "volume": _i(overview.get("marketActivityQTotTran")),
        "value": _i(overview.get("marketActivityQTotCap")),
        "market_cap": _i(overview.get("marketValue")),
        "units": "rial",
    }


# --------------------------------------------------------------------------- messages / codal


def shape_message(row: dict, *, full_text: bool = False, limit: int = 500) -> dict:
    text = clean(row.get("tseDesc")) or ""
    return {
        "date": fmt_date(row.get("dEven")),
        "jdate": jdate(row.get("dEven")),
        "time": fmt_time(row.get("hEven")),
        "title": clean(row.get("tseTitle")),
        "text": text if full_text or len(text) <= limit else text[:limit] + "…",
        "truncated": not full_text and len(text) > limit,
    }


def _absolute(base: str, path: str | None) -> str | None:
    from urllib.parse import urljoin

    if not path:
        return None
    return urljoin(base, path)


def shape_codal_letter(row: dict, site: str = "https://codal.ir") -> dict:
    url = row.get("Url")
    page = _absolute(site, url)
    return {
        "tracing_no": row.get("TracingNo"),
        "symbol": clean(row.get("Symbol")),
        "company": clean(row.get("CompanyName")),
        "title": clean(row.get("Title")),
        "letter_code": clean(row.get("LetterCode")),
        "published": ascii_digits(row.get("PublishDateTime") or ""),
        "sent": ascii_digits(row.get("SentDateTime") or ""),
        "under_supervision": bool(row.get("UnderSupervision")),
        "is_estimate": bool(row.get("IsEstimate")),
        "has": {
            "html": bool(row.get("HasHtml")),
            "pdf": bool(row.get("HasPdf")),
            "excel": bool(row.get("HasExcel")),
            "xbrl": bool(row.get("HasXbrl")),
            "attachment": bool(row.get("HasAttachment")),
        },
        "links": {
            "page": page,
            "pdf": _absolute(site + "/", row.get("PdfUrl")) if row.get("HasPdf") else None,
            "excel": row.get("ExcelUrl") or None,
            "attachments": _absolute(site, row.get("AttachmentUrl")) if row.get("HasAttachment") else None,
        },
    }


def shape_statistics(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        raw = r.get("dataValue")
        number = _f(raw)
        out.append(
            {
                "metric": clean(r.get("dataTypeDesc")),
                "value": number if number is not None else clean(raw),
                "code": r.get("dataType"),
            }
        )
    return out


def _html_workbook(data: bytes) -> dict:
    """Codal .xls exports are Office HTML. Keep physical table coordinates, respecting merges."""
    from html.parser import HTMLParser

    text = data.decode("utf-8-sig").strip()
    if (
        "urn:schemas-microsoft-com:office:excel" not in text[:1024]
        or not text.lower().endswith("</html>")
        or "captcha" in text.lower()
        or "کد امنیتی" in text
        or "Thread was being aborted" in text
    ):
        raise ValueError("Invalid Excel HTML")

    class Reader(HTMLParser):
        table = row = col = size = 0
        inside = False
        parts = None

        def handle_starttag(self, tag, attrs):
            if tag == "table":
                if self.inside:
                    raise ValueError("nested table")
                if "rayanDynamicStatement" not in (dict(attrs).get("class") or "").split():
                    return
                self.inside = True
                self.table += 1
                self.row = 0
                self.spans = {}
            elif self.inside and tag == "tr":
                self.row += 1
                self.col = 0
            elif self.inside and tag in ("td", "th"):
                if self.parts is not None or not self.row:
                    raise ValueError("invalid cell")
                self.parts = []
                opts = dict(attrs)
                height, width = (int(opts.get(k, "1")) for k in ("rowspan", "colspan"))
                while self.spans.get(self.col, 0) >= self.row:
                    self.col += 1
                if not 1 <= height <= 30000 or not 1 <= width <= 512 or self.col + width > 512:
                    raise ValueError("invalid span")
                n = self.col + 1
                label = ""
                while n:
                    n, rem = divmod(n - 1, 26)
                    label = chr(65 + rem) + label
                self.address = f"table{self.table}!{label}{self.row}"
                for i in range(self.col, self.col + width):
                    if self.spans.get(i, 0) >= self.row:
                        raise ValueError("overlapping cells")
                    self.spans[i] = self.row + height - 1
                self.col += width

        def handle_data(self, value):
            if self.parts is not None:
                self.parts.append(value)

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.parts is not None:
                value = clean("".join(self.parts))
                self.parts = None
                if value:
                    self.size += len(value)
                    if self.size > 800000 or len(cells) >= 30000:
                        raise ValueError("cell budget")
                    cells[self.address] = value
            elif tag == "table":
                self.inside = False

    cells = {}
    reader = Reader()
    reader.feed(
        re.sub(r"<(script|style|app-debug-info)\b[^>]*>.*?</\1>", "", text, flags=re.I | re.S)
    )
    reader.close()
    if not cells and "<table" not in text.lower() and "<h3>" in text.lower():
        raise ValueError("empty_excel_export")
    if reader.inside or reader.parts is not None or not cells:
        raise ValueError("incomplete Excel HTML")
    return {
        "cells": cells,
        "text_method": "excel_html",
        "is_ocr": False,
        "note": "Dynamic statement tables only, in document order. Formatted values.",
    }


def workbook_cells(data: bytes) -> dict:
    """Bounded XLSX reader. Read cached values only, never macros, formulas or relationships."""
    import io
    import zipfile
    from xml.etree import ElementTree

    if not data.startswith(b"PK"):
        return _html_workbook(data)
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        names = book.namelist()
        if (
            len(names) > 400
            or len(set(names)) != len(names)
            or sum(i.file_size for i in book.infolist()) > 16 * 1024**2
        ):
            raise ValueError("workbook size")

        def xml(name):
            raw = book.read(name).decode("utf-8-sig")
            if "<!" in raw or "\x00" in raw or len(raw) > 4_000_000:
                raise ValueError("unsupported XML")
            return ElementTree.fromstring(raw)

        def string(node):
            return "".join(t.text or "" for t in node.iterfind(".//{*}t"))

        strings = (
            [string(i) for i in xml("xl/sharedStrings.xml").findall("{*}si")]
            if "xl/sharedStrings.xml" in names
            else []
        )
        cells = {}
        size = 0
        missing = 0
        for path in names:
            if not re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", path):
                continue
            for cell in xml(path).iterfind(".//{*}c"):
                value = cell.findtext("{*}v")
                if cell.get("t") == "e" or (not value and cell.find("{*}f") is not None):
                    missing += 1
                    continue
                if cell.get("t") == "inlineStr":
                    value = string(cell)
                elif cell.get("t") == "s":
                    if not value or not value.isdigit():
                        raise ValueError("invalid string")
                    value = strings[int(value)]
                if not value:
                    continue
                addr = cell.attrib["r"]
                if not re.fullmatch("[A-Z]{1,3}[1-9][0-9]{0,6}", addr):
                    raise ValueError("bad cell")
                size += len(value)
                if size > 800000 or len(cells) >= 30000:
                    raise ValueError("cell budget")
                cells[path.split("/")[-1][:-4] + "!" + addr] = value
    if not cells:
        raise ValueError("no cells")
    return {
        "cells": cells,
        "text_method": "xlsx_cached",
        **({"unavailable_cells": missing} if missing else {}),
        "is_ocr": False,
        "note": "Physical worksheet IDs. Cached values, no formula recalculation or formatting.",
    }


def compare_parts(old, new):
    """Compare content at the same document position. Never infer issuer or period from numbers."""
    from .text import match_key

    changes = []
    for part in sorted(old.keys() | new.keys()):
        a, b = old.get(part), new.get(part)
        if not a or not b:
            changes.append({"part": part, "status": "missing_or_unread"})
            continue
        if part.startswith("pdf:") and ("cells" in a) != ("cells" in b):
            changes.append({"part": part, "status": "attachment_format_changed"})
        elif part.startswith("pdf:") and "cells" not in a:
            if a.get("image_sha256") != b.get("image_sha256"):
                changes.append(
                    {"part": part, "status": "rendered_page_changed", "verify_image": True}
                )
        elif part == "files":
            if a["files"] != b["files"]:
                changes.append({"part": part, "status": "manifest_changed"})
        elif part == "excel" or ("cells" in a and "cells" in b):
            left, right = a["cells"], b["cells"]
            cells = sorted(k for k in left.keys() | right.keys() if left.get(k) != right.get(k))
            if cells:
                changes.append({"part": part, "changed_cells": len(cells), "examples": cells[:10]})
        else:
            if a.get("text") != b.get("text"):
                changes.append({"part": part, "status": "text_changed"})
            if a.get("tables") == b.get("tables"):
                continue

            def values(doc):
                mapped = {}
                report = doc.get("report", {})
                for t in doc.get("tables", []):
                    for row in t["rows"]:
                        key = (
                            report.get("period_end"),
                            report.get("period_months"),
                            report.get("consolidated"),
                            t.get("code"),
                            match_key(t.get("title")),
                            match_key(row["label"]),
                            t.get("unit_note") or doc.get("unit_note"),
                            str(t["columns"]),
                        )
                        if not key[5] or key in mapped:
                            return {}
                        mapped[key] = row["values"]
                return mapped

            left, right = values(a), values(b)
            if not left or left.keys() != right.keys():
                changes.append({"part": part, "status": "table_structure_or_scope_changed"})
            else:
                changed = [k for k in left if left[k] != right[k]]
                changes.append(
                    {
                        "part": part,
                        "changed_rows": len(changed),
                        "examples": [
                            {
                                "label": k[5],
                                "unit": k[6],
                                "before": left[k][:8],
                                "after": right[k][:8],
                            }
                            for k in changed[:5]
                        ],
                    }
                )
    return changes


def check_excel(report, excel):
    """A number recurring in Excel is corroborating evidence only. Keep the original cell addresses."""
    addresses = defaultdict(list)
    for cell, value in excel["cells"].items():
        addresses[ascii_digits(value).replace(",", "").removesuffix(".0")].append(cell)
    values = {k: v.get("current") for k, v in report.get("key_items", {}).get("items", {}).items()}
    values.update(
        {
            k: v
            for k, v in report.get("monthly_summary", {}).items()
            if k in ("month_sales", "ytd_sales")
        }
    )
    return [
        {"item": k, "reported": n, "xlsx_cells": addresses.get(str(n).removesuffix(".0"), [])[:5]}
        for k, n in values.items()
        if isinstance(n, (int, float)) and n != 0
    ]


def monthly_metrics(report):
    """Ratios within one reporting period. Never pool quantities across products."""

    def pct(a, b):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0:
            return round(100 * a / b, 2)
        return None

    bank = report.get("bank")
    if bank:
        return {
            "template": "bank",
            "net_share_of_loan_interest_pct": pct(
                bank.get("net_interest_month"), bank.get("loan_interest_month")
            ),
            "repayment_to_grants_pct": pct(
                abs(bank["loans_repaid_month"])
                if bank.get("loans_repaid_month") is not None
                else None,
                bank.get("loans_granted_month"),
            ),
        }
    totals = report.get("totals") or {}
    amounts = {k.replace(" ", "").replace("‌", ""): v.get("month_amount") for k, v in totals.items()}
    if "حقبیمهصادره" in amounts and "خسارتپرداختی" in amounts:
        return {
            "template": "insurance",
            "paid_to_written_pct": pct(amounts["خسارتپرداختی"], amounts["حقبیمهصادره"]),
        }
    sales = report.get("month_sales")
    subs = report.get("subtotals") or {}
    if subs:
        vals = [r.get("month_amount") for r in subs.values()]
        exported = subs.get("جمع فروش صادراتی", {}).get("month_amount")
        products = [
            r["month_amount"]
            for r in report.get("products", [])
            if r.get("month_amount") is not None
        ]
        return {
            "template": "production",
            "export_pct": pct(exported, sales),
            "largest_product_line_pct": pct(max(products, default=None), sales),
            "sales_less_subtotals": sales - sum(vals)
            if sales is not None and None not in vals
            else None,
        }
    lines = [
        x["month_amount"] for x in report.get("products", []) if x.get("month_amount") is not None
    ]
    return {"template": "other", "largest_line_pct": pct(max(lines, default=None), sales)}


def daily_screen(rows, clients, filings, min_value, sector, *, multifactor=False,
                 min_flow=None, max_pe=None, min_growth=None, normal_only=False, exclude_limits=False):
    from statistics import median

    from .text import match_key

    by_code = {}
    for c in clients:
        code = str(c["insCode"])
        by_code[code] = None if code in by_code else c
    stocks = [r for r in rows if r.get("security_type") in ("سهام", "بازار پایه فرابورس")]
    peers = defaultdict(list)
    for r in stocks:
        if r.get("sector_code") and (r.get("pe") or 0) > 0 and r.get("volume"):
            peers[r["sector_code"]].append(r["pe"])
    results = []
    skipped = defaultdict(int)
    for r in stocks:
        group = r.get("sector_code")
        if sector and group != sector:
            continue
        volume = r.get("volume")
        if not volume or not r.get("value"):
            skipped["no_trade_or_below_minimum"] += 1
            continue
        flow = by_code.get(str(r["ins_code"]))
        if not flow or any(
            any(
                not isinstance(flow.get(f"{side}_{kind}_Volume"), (int, float))
                or flow[f"{side}_{kind}_Volume"] < 0
                for kind in ("I", "N")
            )
            or flow[f"{side}_I_Volume"] + flow[f"{side}_N_Volume"] != volume
            for side in ("buy", "sell")
        ):
            skipped["missing_or_inconsistent_flow"] += 1
            continue
        net = flow["buy_I_Volume"] - flow["sell_I_Volume"]
        filings_for_symbol = filings.get(match_key(r["symbol"]), {})
        results.append(
            {
                "symbol": r["symbol"],
                "ins_code": r["ins_code"],
                "industry": r.get("industry"),
                "sector_code": group,
                "value_rial": r["value"],
                "net_individual_shares": int(net),
                "estimated_net_individual_rial": round(net * r["value"] / volume),
                "pe": r.get("pe"),
                "eps_rial": r.get("eps"),
                "sector_positive_pe_median": median(peers[group])
                if len(peers[group]) >= 4
                else None,
                "sector_sample": len(peers[group]),
                **{k: r.get(k) for k in ("at_upper_limit", "at_lower_limit", "best_bid", "best_ask",
                                         "buy_queue_probable", "sell_queue_probable", "trading_mode", "board_code")},
                "at_limit": bool(r.get("at_upper_limit") or r.get("at_lower_limit")),
                **filings_for_symbol,
            }
        )
    growth = defaultdict(list)
    for row in results:
        monthly = row.get("monthly", {})
        key = (
            row["sector_code"],
            monthly.get("period"),
            monthly.get("fiscal_year_end"),
            monthly.get("derived", {}).get("template"),
        )
        if all(key) and monthly.get("ytd_growth_pct") is not None:
            growth[key].append(row)
    for cohort in growth.values():
        if len(cohort) >= 4:
            baseline = median(x["monthly"]["ytd_growth_pct"] for x in cohort)
            for x in cohort:
                x["sector_ytd_growth_sample"] = len(cohort)
                x["estimated_ytd_growth_vs_median_pp"] = round(
                    x["monthly"]["ytd_growth_pct"] - baseline, 2
                )
    selected = []
    for row in results:
        flow_rial = row["estimated_net_individual_rial"]
        pe, baseline = row["pe"], row["sector_positive_pe_median"]
        relative = row.get("estimated_ytd_growth_vs_median_pp")
        ytd = row.get("monthly", {}).get("ytd_growth_pct")
        if row["value_rial"] < min_value:
            skipped["no_trade_or_below_minimum"] += 1
        elif normal_only and (row["trading_mode"] != "NO" or row["board_code"] in (None, "NS")):
            skipped["non_normal_or_unknown_mode"] += 1
        elif exclude_limits and row["at_limit"]:
            skipped["price_limit"] += 1
        elif min_flow is not None and flow_rial < min_flow:
            skipped["flow"] += 1
        elif max_pe is not None and not 0 < (pe or 0) <= max_pe:
            skipped["pe_missing_or_outside_range"] += 1
        elif min_growth is not None and (ytd is None or ytd < min_growth):
            skipped["growth_missing_or_below_minimum"] += 1
        elif multifactor and (not baseline or (pe or 0) <= 0 or relative is None):
            skipped["incomplete_factors"] += 1
        else:
            if multifactor:
                row["estimated_factors"] = {"positive_flow": flow_rial > 0, "below_sector_pe": pe < baseline,
                                            "above_peer_growth": relative > 0}
                row["estimated_score"] = sum(row["estimated_factors"].values())
            selected.append(row)
    results = sorted(selected, key=lambda r: (-r.get("estimated_score", 0), -r["estimated_net_individual_rial"], r["ins_code"]))
    return {
        "stock_universe": len(stocks),
        "market_breadth_before_filters": breadth([r.get("close_pct") for r in stocks]),
        "matched": len(results),
        "excluded": dict(skipped),
        "rows": results,
        "with_filings": sum("filings" in r for r in results),
        "with_monthly": sum("monthly" in r for r in results),
        "note": "Undated bulk feeds. Net rial estimated at VWAP. Sector median includes issuer. Indexed filings may lag or include amendments. Verify before use.",
    }


def breadth(changes):
    valid = [v for v in changes if v is not None]
    up = sum(v > 0 for v in valid)
    down = sum(v < 0 for v in valid)
    return {"advancing": up, "declining": down, "flat": len(valid)-up-down,
            "missing": len(changes)-len(valid),
            "estimated_net_advances_pct": round(100*(up-down)/len(valid), 2) if valid else None}


def flow_window(records, dates):
    """Only rank continuous, fully reconciled observations. Dates run newest first."""
    import math

    histories = defaultdict(list)
    coverage = {d: {"traded": 0, "verified": 0} for d in dates}
    stock_codes = set()
    from .market import type_from_instrument_id

    for code, symbol, sector, day, iid, *data in records:
        if type_from_instrument_id(iid) in ("سهام", "بازار پایه فرابورس"):
            stock_codes.add(code)
        price, flow = data[:9], data[9:]
        coverage[day]["traded"] += 1
        series = histories[code]
        if all(x is not None and x >= 0 for x in flow) and consistent_flow(price, flow):
            coverage[day]["verified"] += 1
            series.append((day, symbol, sector, price, flow))
    rows = []
    sectors = defaultdict(list)
    half = len(dates)//2
    for code, series in histories.items():
        if [x[0] for x in reversed(series)] != dates:
            continue
        _, symbol, sector, _, _ = series[-1]
        totals = [sum(v) for v in zip(*(x[4] for x in series), strict=True)]
        net = [x[4][8] - x[4][10] for x in series]
        turnover = sum(x[3][7] for x in series)
        power = totals[8]*totals[6]/(totals[10]*totals[4]) if totals[10] and totals[4] else None
        changes = [x[3][3]/x[3][5] for x in series if (x[3][5] or 0)>0 and (x[3][3] or 0)>0]
        change = round((math.prod(changes)-1)*100, 3) if len(changes)==len(dates) else None
        if code in stock_codes and sector:
            sectors[sector].append((change, net, [x[3][7] for x in series]))
        rows.append({"ins_code": code, "symbol": symbol, "lookup_sector": sector, "value_rial": turnover,
                     "net_individual_rial": sum(net), "inflow_days": sum(x>0 for x in net),
                     "estimated_power": _r(power, 3), "estimated_flow_pct": round(sum(net)*100/turnover, 3),
                     "estimated_change_pct": change, "estimated_divergence": None if change is None else change*sum(net)<0})
    rows.sort(key=lambda r: (-r["net_individual_rial"], r["ins_code"]))
    rotation = []
    for sector, group in sectors.items():
        def intensity(window, members=group):
            return 100 * sum(sum(x[1][window]) for x in members) / sum(sum(x[2][window]) for x in members)

        early, late = intensity(slice(half)), intensity(slice(-half, None))
        rotation.append({"lookup_sector": sector, "stocks": len(group),
                         "estimated_early_net_flow_pct": round(early, 3),
                         "estimated_late_net_flow_pct": round(late, 3),
                         "estimated_shift_pp": round(late-early, 3),
                         "breadth": breadth([x[0] for x in group])})
    rotation.sort(key=lambda x: (-x["estimated_shift_pp"], x["lookup_sector"]))
    return {"stock_sector_rotation": rotation, "sessions_per_half": half,
            "rotation_basis": "Stock ID prefixes only, current sectors, complete histories. Individual net / turnover. Equal first and last windows omit odd middle day.",
            "dates": dates, "coverage": coverage, "excluded_incomplete": len(histories)-len(rows),
            "matched": len(rows), "rows": rows, "status": "ok" if rows else "no_complete_histories",
            "note": "All asset classes. Observed trading dates only. Labels and sectors are current lookups. Power compares total individual value per summed daily participant count. Change compounds close/yesterday. Divergence means opposing price and flow signs."}


def compare_statements(base, peer, symbol):
    if not peer:
        return {"symbol": symbol, "status": "unavailable"}
    result = {"symbol": symbol, "report": peer["report"], "tracing_no": peer["letter"]["tracing_no"]}
    keys = ("period_end", "period_months", "fiscal_year_end")
    if any(not base["report"].get(k) or base["report"][k] != peer["report"].get(k) for k in keys):
        return {**result, "status": "period_mismatch"}
    if base["report"].get("consolidated") != peer["report"].get("consolidated"):
        return {**result, "status": "scope_mismatch"}
    def template(statement):
        items = statement["balance"].get("items", {})
        if "customer_deposits" in items:
            return "bank"
        if "technical_reserves" in items:
            return "insurance"
        return "general" if "revenue" in statement["income"].get("items", {}) else None

    if not template(base) or template(base) != template(peer):
        return {**result, "status": "template_mismatch"}
    keys = ("gross_margin_pct", "net_margin_pct", "operating_margin_pct", "net_profit_growth_pct",
            "revenue_growth_pct", "loans_to_deposits_pct", "loss_ratio_pct", "debt_ratio_pct")
    values = {k: peer["ratios"][k] for k in keys if k in base["ratios"] and k in peer["ratios"]}
    return {**result, "status": "matched" if values else "no_common_metrics", "peer_pct": values,
            "estimated_issuer_minus_peer_pp": {k: round(base["ratios"][k]-v, 2) for k, v in values.items()}}


def portfolio_risk(weights, returns):
    from statistics import correlation, stdev

    positions = dict(weights)
    peak = 1.0
    drawdown = 0.0
    daily = []
    for changes in zip(*(returns[k] for k in weights), strict=True):
        before = sum(positions.values())
        for key, change in zip(weights, changes, strict=True):
            positions[key] *= 1 + change
        value = sum(positions.values())
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1)
        daily.append(value / before - 1)
    pairs = []
    for i, a in enumerate(weights):
        for b in list(weights)[:i]:
            x, y = returns[a], returns[b]
            corr = correlation(x, y) if min(x) != max(x) and min(y) != max(y) else None
            pairs.append({"symbols": [a, b], "estimated_correlation": _r(corr, 4)})
    return {"estimated_return_pct": _r((sum(positions.values())-1)*100, 4),
            "estimated_daily_volatility_pct": _r(stdev(daily)*100, 4),
            "estimated_max_drawdown_pct": _r(drawdown*100, 4),
            "estimated_contributions_pp": {k: _r((positions[k]-weights[k])*100, 4) for k in weights},
            "pairs": pairs, "note": "Buy and hold from initial weights. Compounded closing / yesterday reference prices. No fees or slippage. Daily sample volatility. No annualization."}


def event_window(series, dates, buy_bps, sell_bps, minimum):
    import math

    if any(d not in series for d in dates):
        return {"status": "missing_session"}
    prices = [series[d] for d in dates]
    if any((v or 0) <= 0 or (c or 0) <= 0 for _, c, _, v in prices):
        return {"status": "inactive"}
    if min(prices[0][3], prices[-1][3]) < minimum:
        return {"status": "below_turnover"}
    if (prices[0][0] or 0) <= 0 or any((p[2] or 0) <= 0 for p in prices[1:]):
        return {"status": "missing_reference"}
    gross = prices[0][1] / prices[0][0] * math.prod(p[1] / p[2] for p in prices[1:])
    net = gross * (10000-sell_bps) / (10000+buy_bps)
    return {"status": "indicative", "estimated_gross_pct": round(100*(gross-1), 5),
            "estimated_net_pct": round(100*(net-1), 5)}
