import sqlite3
from contextlib import closing

import pytest

from iran_bourse_mcp import flow_archive, snapshot
from iran_bourse_mcp.client import UpstreamError
from iran_bourse_mcp.service import Bourse


async def test_offline_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "source.sqlite"
    monkeypatch.setenv("IRAN_BOURSE_SNAPSHOT", str(path))
    with pytest.raises(UpstreamError):
        snapshot.prices("فولاد")
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE instruments(ins_code, symbol, name, flow);
        INSERT INTO instruments VALUES('11','نيان','Test',2), ('22','ب','A',1), ('33','ب','B',2);
        CREATE TABLE daily_prices(ins_code,date,open,high,low,close,last,yesterday,volume,value,trade_count);
        INSERT INTO daily_prices VALUES('11','2026-11-24',9,11,8,10,9,10,10,100,2),
                                       ('11','2026-11-25',9,11,8,10,9,10,10,100,2);
        CREATE TABLE client_types(ins_code,date,buy_i_value,buy_n_value,sell_i_value,sell_n_value,
             buy_i_count,sell_i_count,buy_i_volume,buy_n_volume,sell_i_volume,sell_n_volume);
        INSERT INTO client_types VALUES ('11','2026-11-24',80,20,50,50,2,1,8,2,5,5),
                                       ('11','2026-11-25',80,21,51,50,2,1,8,2,5,5);
        """)
    with pytest.raises(UpstreamError, match="ambiguous"):
        snapshot.prices("ب")
    out = await Bourse().price_history("نیان", to_date="2026-11-28", archive=True)
    assert out["archive_last"] == "2026-11-25" and out["outside_coverage"]
    assert out["rows"][0]["close"] == 10 and out["instrument"]["market"] == "fara-bourse"
    dates = ["2026-11-26", "2026-11-25", "2026-11-24"]
    item = (await flow_archive.batch(None, ["11"], dates, archive=True))["results"][0]
    assert item["missing"] == dates[:2] and item["rejected"] == dates[1:2]
    assert item["rows"][0]["net_flow_rial"] == 30 and not item["summary"]
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE symbol_observations(ins_code,symbol);
        INSERT INTO symbol_observations VALUES ('11','جدید');
        CREATE TABLE archive_checks(ins_code,target,checked_utc,status,gaps);
        INSERT INTO archive_checks VALUES ('11','2026-11-25','2026-11-25 16:00','incomplete','["2026-11-25"]');
        """)
    bulk = await flow_archive.batch(None, ["جدید","22","ب"], dates, archive=True, compact=True)
    sample = bulk["results"][0]
    assert sample["latest"] is None and sample["observations"] == 1 and "rows" not in sample
    assert sample["archive_check"]["behind_request"] and bulk["coverage"]["errors"] == 1
    assert bulk["coverage"]["rejected"] == 1 and bulk["coverage"]["complete"] == 0
    with pytest.raises(ValueError):
        snapshot._verify(path, "bad")

def test_verified_window():
    from iran_bourse_mcp import shape

    price = [10, 11, 8, 9, 9, 10, 10, 100, 2]
    flow = [8, 2, 5, 5, 2, 1, 1, 1, 80, 20, 50, 50]
    rows = [[code, "X", "27", day, "IRO1TEST", *price, *flow] for code, day in [(1, "a"), (1, "b"), (2, "a")]]
    out = shape.flow_window(rows, ["b", "a"])
    assert out["excluded_incomplete"] == 1
    row = out["rows"][0]
    assert row["estimated_power"] == 0.8 and row["net_individual_rial"] == 60
    assert row["estimated_change_pct"] == -19 and row["estimated_divergence"]
    sector = out["stock_sector_rotation"][0]
    assert sector["estimated_shift_pp"] == 0 and sector["breadth"]["declining"] == 1
    assert shape.breadth([1, 0, None, -1])["estimated_net_advances_pct"] == 0
    rows[0][-1] += 1
    assert not shape.flow_window(rows, ["b", "a"])["rows"]


def test_statement_comparability():
    from iran_bourse_mcp import shape

    report = dict(period_end="1405/06/31", period_months=6, fiscal_year_end="1405/12/29", consolidated=False)
    base = dict(report=report, letter={"tracing_no": 1}, ratios={"net_margin_pct": 12},
                balance={}, income={"items": {"revenue": {}}})
    other = dict(base, ratios={"net_margin_pct": 15})
    assert shape.compare_statements(base, other, "X")["estimated_issuer_minus_peer_pp"]["net_margin_pct"] == -3
    other["report"] = dict(report, period_months=3)
    assert shape.compare_statements(base, other, "X")["status"] == "period_mismatch"


def test_buy_hold_drawdown_includes_initial_loss():
    from iran_bourse_mcp import shape

    result = shape.portfolio_risk({"a": 0.5, "b": 0.5}, {"a": [-0.2, 0.25], "b": [0, 0]})
    assert result["estimated_max_drawdown_pct"] == -10
    assert result["estimated_return_pct"] == 0
    assert result["pairs"][0]["estimated_correlation"] is None


def test_forward_window_costs_and_gaps():
    from iran_bourse_mcp import shape

    series = {"a": (100, 110, 90, 200), "b": (50, 55, 55, 300)}
    result = shape.event_window(series, ["a", "b"], 100, 100, 0)
    assert result["estimated_gross_pct"] == 10
    assert result["estimated_net_pct"] == pytest.approx((1.1*99/101-1)*100)
    assert shape.event_window(series, ["a", "b"], 0, 0, 201)["status"] == "below_turnover"
    assert shape.event_window(series, ["a", "c"], 0, 0, 0)["status"] == "missing_session"
