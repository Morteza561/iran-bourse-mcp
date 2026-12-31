"""Point-in-time screening of saved smart-money snapshots. Price and flow inputs in rial."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median

from .flow_archive import session, summarize


def bounds(components, weights):
    if not weights or sum(weights.values()) != 100 or any(v < 0 for v in weights.values()):
        raise ValueError("Weights must be nonnegative and sum to 100")
    known = {k: v for k, v in components.items() if v is not None and k in weights}
    if any(not 0 <= v <= 100 for v in known.values()):
        raise ValueError("Invalid component")
    low = sum(weights[k] * v for k, v in known.items()) / 100
    coverage = sum(weights[k] for k in known)
    return round(low, 4), round(low + 100 - coverage, 4), coverage


def replay(snapshot, archive, weights=None):
    data = snapshot["scoring_input"]
    old = snapshot["score_output"]
    cfg = old["config"]
    dates = data["sessions"][:21]
    if (
        dates != sorted(set(dates), reverse=True)
        or dates[0] != snapshot["as_of"]
        or dates[0] != data["as_of"]
    ):
        raise ValueError("Invalid session sequence")
    rows = {x["id"]: x for x in data["rows"]}
    universe = {x["id"]: x for x in data["universe"]}
    if (
        len(universe) != len(data["universe"])
        or set(universe) != {x["id"] for x in old["rows"]}
        or len(rows) != len(data["rows"])
    ):
        raise ValueError("Universe mismatch")
    for x in old["rows"]:
        j = x["id"]
        y = rows.get(j, {})
        result = dict(
            date=dates[0],
            id=j,
            status=x["status"],
            industry=x["industry"],
            board=universe[j].get("board_code"),
            conflict=bool(universe[j].get("suspended_feed_conflict")),
        )
        if x["status"] not in ("full_score", "partial_score"):
            yield result
            continue
        if y["date"] != dates[0]:
            raise ValueError("Date mismatch")
        c = x["components"]
        lo, hi, cov = bounds(c, weights or old["weights"])
        if (
            weights is None
            and max(abs(lo - x["smi_range"][0]), abs(hi - x["smi_range"][1])) > 0.00011
        ):
            raise ValueError("Inconsistent SMI")
        result.update(
            original_min=lo,
            original_max=hi,
            coverage=cov,
            **{"score_" + k: v for k, v in c.items()},
        )
        result.update(
            relative_volume=x["metrics"]["relative_volume"], buyer_power=x["metrics"]["buyer_power"]
        )
        ret = y["ret5_pct"]
        ret20 = y["ret20_pct"]
        peers = [
            rows[k]["ret5_pct"]
            for k, v in universe.items()
            if k != j
            and v["industry"] == x["industry"]
            and v["market"] == x["market"]
            and v["eligibility"] == "ordinary"
            and k in rows
            and rows[k]["ret5_pct"] is not None
        ]
        bench = y.get("industry_ret5_pct")
        basis = "supplied_index_unverified" if bench is not None else "missing"
        if bench is None and len(peers) >= 3 and x["industry"]:
            bench = median(peers)
            basis = "estimated_peer_median"
        result.update(
            benchmark=basis,
            peer_count=len(peers),
            relative_5d_pp=ret - bench if None not in (ret, bench) else None,
        )
        locked = y["high_rial"] == y["low_rial"]
        result.update(
            absorption_basis="single_price_flow_proxy" if locked else "intraday_range",
            queue_review=y.get("buy_queue"),
        )
        z = archive.get(j)
        if z is None:
            z = {v["date"]: v for v in [y, *y["history"]] if v.get("flow_basis") == "actual"}
        valid = []
        for day in dates:
            if day not in z:
                break
            valid.append(z[day])
        if valid and valid[0]["value_rial"] != y["value_rial"]:
            raise ValueError("Turnover mismatch")
        flow = summarize(valid)
        result.update(flow, consecutive_sessions=len(valid))
        if valid:
            result["published_net_rial"] = valid[0]["net_flow_rial"]
            if locked:
                result["single_price_net_pct"] = (
                    100 * valid[0]["net_flow_rial"] / valid[0]["value_rial"]
                )
        if len(valid) >= 5:
            result["prior4_net_rial"] = sum(v["net_flow_rial"] for v in valid[1:5])
        eligible = (
            not result["conflict"]
            and y.get("adjusted_returns_verified")
            and None not in (ret, ret20)
            and cfg["min_early_ret5_pct"] <= ret <= cfg["max_early_ret5_pct"]
            and cfg["min_early_ret20_pct"] <= ret20 <= cfg["max_early_ret20_pct"]
            and (y["avg_value20_rial"] or 0) >= cfg["min_avg_value20_rial"]
            and y["value_rial"] >= cfg["min_today_value_rial"]
            and min(y["real_buy_count"], y["real_sell_count"]) >= cfg["min_real_count"]
            and y["traded_days20"] >= cfg["min_traded_days20"]
        )
        result["price_liquidity_pass"] = bool(eligible)
        result["flow_pass"] = (
            None
            if "flow5_pct" not in flow
            else valid[0]["net_flow_rial"] > 0
            and flow["flow5_pct"] >= cfg["min_flow5_ratio_pct"]
            and flow["pos5"] >= cfg["min_positive_days5"]
        )
        # Research variant uses published flows only. Keep the original bounds for comparison.
        variant = dict(c)
        if locked and valid:
            # One-price trading cannot demonstrate absorption. Keep this separate proxy capped.
            variant["price_absorption_proxy"] = max(0, min(50, result["single_price_net_pct"]))
            result["estimated_locked_score"] = variant["price_absorption_proxy"]
        if "flow5_pct" in flow:
            variant["persistence"] = 20 * flow["pos5"]
        if "percap_ratio" in flow:
            variant["percapita_change"] = min(100, 50 * flow["percap_ratio"])
        if valid:
            variant["net_flow"] = max(
                0, min(100, 50 + 100 * valid[0]["net_flow_rial"] / valid[0]["value_rial"])
            )
            power = valid[0].get("buyer_power")
            if power is not None:
                variant["buyer_power"] = 100 * power / (1 + power)
        if result["relative_5d_pp"] is not None:
            variant["industry_relative"] = max(0, min(100, 50 + 5 * result["relative_5d_pp"]))
        result.update({"estimated_score_" + k: v for k, v in variant.items()})
        low, high, coverage = bounds(variant, weights or old["weights"])
        result.update(
            estimated_research_min=low,
            estimated_research_max=high,
            research_coverage=coverage,
            review_only=bool(
                eligible and result["flow_pass"] and coverage == 100 and low >= cfg["min_smi"]
            ),
        )
        yield result


def evaluate(rows, prices, buy_bps=0.0, sell_bps=0.0):
    """Compare review flags with the price/liquidity-eligible cohort at equal weights."""
    import datetime as dt
    from statistics import fmean

    if not all(0 <= b < 10000 for b in (buy_bps, sell_bps)):
        raise ValueError("Invalid costs in basis points")
    by_id = {v["id"]: v for v in prices}
    periods = {(v["entry_date"], v["exit_date"]) for v in prices}
    if len(by_id) != len(prices) or len(periods) != 1 or by_id.keys() - {x["id"] for x in rows}:
        raise ValueError("Invalid cohort")
    entry, exit_day = next(iter(periods))
    for x in rows:
        if (
            not dt.date.fromisoformat(x["date"])
            < dt.date.fromisoformat(entry)
            <= dt.date.fromisoformat(exit_day)
        ):
            raise ValueError("Lookahead")
        x.update(forward_return_pct=None, estimated_net_return_pct=None, forward_status="missing")
        v = by_id.get(x["id"])
        if not v:
            continue
        flags = [v.get(k, "unknown") for k in ("entry_tradable", "exit_tradable")]
        if any(f not in ("0", "1", "unknown") for f in flags):
            raise ValueError("Use 0 or 1 for tradability")
        if "0" in flags:
            x["forward_status"] = "blocked_entry" if flags[0] == "0" else "blocked_exit"
            continue
        if not v.get("adjusted_open") or not v.get("adjusted_close"):
            continue
        start, end = float(v["adjusted_open"]), float(v["adjusted_close"])
        if not (0 < start < float("inf") and 0 <= end < float("inf")):
            raise ValueError("Bad price")
        x["forward_return_pct"] = 100 * (end / start - 1)
        if "unknown" in flags:
            x["forward_status"] = "unverified_execution"
            continue
        x["forward_status"] = "observed"
        x["estimated_net_return_pct"] = 100 * (
            end * (1 - sell_bps / 10000) / (start * (1 + buy_bps / 10000)) - 1
        )

    def cohort(flag):
        group = [r for r in rows if r.get(flag)]
        observed = [
            r["estimated_net_return_pct"] for r in group if r["forward_status"] == "observed"
        ]
        return {
            "eligible": len(group),
            "observed": len(observed),
            "excluded": len(group) - len(observed),
            "estimated_observed_mean_pct": fmean(observed) if observed else None,
        }

    return {
        "entry": entry,
        "exit": exit_day,
        "buy_bps": buy_bps,
        "sell_bps": sell_bps,
        "review": cohort("review_only"),
        "liquid_baseline": cohort("price_liquidity_pass"),
    }


def walk_forward(rows, prices, buy_bps=0.0, sell_bps=0.0, minimum_turnover=0):
    """Compare dated cohorts independently. Do not compound partially observed portfolios."""
    import datetime as dt
    import math
    from collections import Counter, defaultdict
    from statistics import fmean

    if not math.isfinite(minimum_turnover) or minimum_turnover < 0:
        raise ValueError("Invalid turnover")
    cohorts, observations = defaultdict(list), defaultdict(list)
    for row in rows:
        cohorts[row["date"]].append(row)
    for raw in prices:
        v = dict(raw)
        date = v["signal_date"]
        if date not in cohorts:
            raise ValueError("Missing signal snapshot")
        if v.get("published_date") and dt.date.fromisoformat(
            v["published_date"]
        ) > dt.date.fromisoformat(date):
            raise ValueError("Publication after signal")
        for side in ("entry", "exit"):
            key = side + "_tradable"
            for flag in ("halted", "limit_blocked"):
                value = v.get(f"{side}_{flag}", "unknown")
                if value not in ("0", "1", "unknown"):
                    raise ValueError("Invalid execution flag")
                if value == "1":
                    v[key] = "0"
                elif value == "unknown" and v.get(key) != "0":
                    v[key] = "unknown"
            if v.get(side + "_value_rial") in (None, ""):
                if v.get(key) != "0":
                    v[key] = "unknown"
                continue
            value = float(v[side + "_value_rial"])
            if not math.isfinite(value) or value < 0:
                raise ValueError("Invalid turnover")
            if not value or value < minimum_turnover:
                v[key] = "0"
        observations[date].append(v)
    periods = []
    for date, group in sorted(cohorts.items()):
        if len({r["id"] for r in group}) != len(group):
            raise ValueError("Duplicate signal")
        if date not in observations:
            raise ValueError("Missing forward interval")
        report = evaluate(group, observations[date], buy_bps, sell_bps)
        a, b = (report[k]["estimated_observed_mean_pct"] for k in ("review", "liquid_baseline"))
        periods.append(
            {
                "signal_date": date,
                **report,
                "execution": dict(Counter(x["forward_status"] for x in group)),
                "estimated_excess_pp": a - b if None not in (a, b) else None,
            }
        )
    paired = [p["estimated_excess_pp"] for p in periods if p["estimated_excess_pp"] is not None]
    return {
        "periods": periods,
        "paired_periods": len(paired),
        "estimated_mean_excess_pp": fmean(paired) if paired else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--weights", type=Path)
    parser.add_argument("--buy-bps", type=float, default=0)
    parser.add_argument("--sell-bps", type=float, default=0)
    parser.add_argument("--walk-forward", action="store_true")
    parser.add_argument("--additional-snapshot", type=Path, action="append", default=[])
    parser.add_argument("--minimum-turnover", type=int, default=0)
    parser.add_argument(
        "--forward",
        type=Path,
        help="CSV with id,entry_date,exit_date,adjusted_open,adjusted_close for a common holding period",
    )
    args = parser.parse_args()
    if args.walk_forward and not args.forward:
        parser.error("--walk-forward requires --forward")
    if (args.additional_snapshot or args.minimum_turnover) and not args.walk_forward:
        parser.error("Dated snapshots and turnover require --walk-forward")
    archive = {}
    if args.archive:
        for line in args.archive.read_text(encoding="utf-8-sig").splitlines():
            j, code, raw = json.loads(line)
            values = [session(v, code) for v in raw]
            if j in archive or len({v["date"] for v in values}) != len(values):
                raise ValueError("Duplicate observation")
            archive[j] = {v["date"]: v for v in values}
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
    weights = json.loads(args.weights.read_text()) if args.weights else None
    if weights is not None and weights.keys() != snapshot["score_output"]["weights"].keys():
        raise ValueError("Unexpected weights")
    rows = list(replay(snapshot, archive, weights))
    for path in args.additional_snapshot:
        rows.extend(replay(json.loads(path.read_text(encoding="utf-8-sig")), archive, weights))
    if args.forward:
        with args.forward.open(encoding="utf-8-sig") as src:
            prices = list(csv.DictReader(src))
        if args.walk_forward:
            print(
                json.dumps(
                    walk_forward(rows, prices, args.buy_bps, args.sell_bps, args.minimum_turnover)
                )
            )
        else:
            print(json.dumps(evaluate(rows, prices, args.buy_bps, args.sell_bps)))
    elif args.buy_bps or args.sell_bps:
        parser.error("Costs require --forward")
    with args.output.open("x", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(dict.fromkeys(k for x in rows for k in x)))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
