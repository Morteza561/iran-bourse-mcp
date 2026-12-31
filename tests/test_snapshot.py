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
    with pytest.raises(ValueError):
        snapshot._verify(path, "bad")

