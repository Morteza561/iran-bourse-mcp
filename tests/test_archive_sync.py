import datetime as dt
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from iran_bourse_mcp import archive_sync as sync
from iran_bourse_mcp.client import UpstreamError


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE instruments(ins_code TEXT PRIMARY KEY, symbol, name, flow)")
        for table, fields in [("daily_prices", sync.PRICE), ("client_types", sync.FLOW)]:
            conn.execute(
                f"CREATE TABLE {table}(ins_code,date,{','.join(fields)},PRIMARY KEY(ins_code,date))"
            )
        yield conn


BAR = dict(
    insCode="1",
    dEven=20261230,
    priceFirst=10,
    priceMax=12,
    priceMin=9,
    pClosing=11,
    pDrCotVal=11,
    priceYesterday=9,
    qTotTran5J=10,
    qTotCap=110,
    zTotTran=3,
)
CLIENT = dict(
    insCode="1",
    recDate=20261230,
    buy_I_Volume=2,
    buy_N_Volume=8,
    sell_I_Volume=3,
    sell_N_Volume=7,
    buy_I_Value=22,
    buy_N_Value=88,
    sell_I_Value=33,
    sell_N_Value=77,
    buy_I_Count=1,
    buy_N_Count=1,
    sell_I_Count=2,
    sell_N_Count=1,
)


def test_merge(db):
    def write(price, flow):
        return sync.merge(
            db, "1", "2026-12-01", "2026-12-30", [price, dict(BAR, dEven=20261231)], [flow]
        )

    assert write(BAR, CLIENT) == (1, 1, [])
    assert write(BAR, CLIENT) == (0, 0, [])
    assert write(dict(BAR, qTotCap=111), CLIENT) == (0, 0, ["2026-12-30"])
    assert write(dict(BAR, qTotCap=111), dict(CLIENT, buy_I_Value=23, sell_N_Value=78)) == (
        1,
        1,
        [],
    )
    with pytest.raises(ValueError):
        write(BAR, dict(CLIENT, insCode="2"))
    db.execute(
        "CREATE TRIGGER fail BEFORE UPDATE ON client_types BEGIN SELECT RAISE(ABORT,'fail'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        write(BAR, CLIENT)
    assert db.execute("SELECT value FROM daily_prices").fetchall() == [(111,)]
    assert db.execute("SELECT dataset FROM archive_revisions ORDER BY dataset").fetchall() == [
        ("client_types",), ("daily_prices",)
    ]


async def test_resume_and_cooldown(db, monkeypatch):
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    api = AsyncMock()
    api.market_watch_all.return_value = [
        dict(insCode="1", lva="الف", lvc="شرکت", flow=1, ztt=3, qtc=110)
    ]
    api.client_type_all.return_value = [CLIENT]
    api.daily_prices.return_value = [BAR]
    api.client_type_history_all.side_effect = [UpstreamError("stop", status=429), [], [CLIENT]]
    day = dt.date(2026, 12, 30)
    with pytest.raises(UpstreamError):
        await sync.batch(db, api, day)
    await sync.batch(db, api, day)
    assert db.execute("SELECT attempts FROM sync_queue").fetchone() == (1,)
    assert db.execute("SELECT status FROM archive_checks").fetchone() == ("incomplete",)
    db.execute("UPDATE sync_queue SET retry=0")
    await sync.batch(db, api, day)
    await sync.batch(db, api, day)
    assert db.execute("SELECT buy_i_value FROM client_types").fetchall() == [(22,)]
    assert api.daily_prices.await_count == 3 and api.market_watch_all.await_count == 1
    assert db.execute("SELECT status FROM archive_checks").fetchone() == ("checked",)


async def test_contract_unit_repair(db, monkeypatch):
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    api = AsyncMock()
    api.market_watch_all.return_value = [dict(insCode="1", lva="x", lvc="x", flow=3, ztt=3)]
    api.client_type_all.return_value = [CLIENT]
    api.daily_prices.return_value = [dict(BAR, qTotCap=110000)]
    api.client_type_history_all.return_value = [CLIENT]
    api.instrument_info.return_value = dict(insCode="1", instrumentID="IRO9TEST", contractSize=1000)
    await sync.batch(db, api, dt.date(2026, 12, 30))
    assert db.execute("SELECT buy_i_volume,buy_i_value FROM client_types").fetchone() == (2, 22000)
    assert db.execute("SELECT status FROM archive_checks").fetchone() == ("checked",)
    assert sync.merge(db, "1", "2026-12-01", "2026-12-30", [dict(BAR, qTotCap=110001)],
                      [CLIENT], 1000)[2] == ["2026-12-30"]
    assert db.execute("SELECT buy_i_value FROM client_types").fetchone() == (22000,)


async def test_existing_gap_requeued_once_from_contract_feed(db, monkeypatch):
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    db.executescript("""
        CREATE TABLE archive_checks(ins_code TEXT PRIMARY KEY,target,checked_utc,status,gaps);
        INSERT INTO archive_checks VALUES('1','2026-12-30',NULL,'incomplete','[]');
        CREATE TABLE sync_queue(ins_code TEXT PRIMARY KEY,target,priority,attempts,since,retry);
        INSERT INTO sync_queue VALUES('1','2026-12-30',0,3,'2026-11-25',9999999999);
    """)
    api = AsyncMock()
    api.option_market_watch.return_value = [dict(insCode_C="1", contractSize=1000)]
    api.daily_prices.return_value = [dict(BAR, qTotCap=110000)]
    api.client_type_history_all.return_value = [CLIENT]
    for _ in range(2):
        await sync.batch(db, api, dt.date(2026, 12, 30))
    api.instrument_info.assert_not_called()
    api.daily_prices.assert_awaited_once()
    assert db.execute("SELECT status FROM archive_checks").fetchone() == ("checked",)


def test_bad_dates_do_not_discard_valid_history(db):
    bad = dict(BAR, dEven=20261229, priceFirst=10000)
    flows = [CLIENT, dict(CLIENT, recDate=20261229)]
    result = sync.merge(db, "1", "2026-12-01", "2026-12-30", [bad, BAR], flows)
    assert result == (1, 1, ["2026-12-29"])
    assert db.execute("SELECT date FROM daily_prices").fetchall() == [("2026-12-30",)]
    duplicate = dict(CLIENT, buy_I_Value=5)
    assert sync.merge(db, "1", "2026-12-01", "2026-12-30", [BAR], [CLIENT, duplicate])[2] == ["2026-12-30"]
    assert db.execute("SELECT buy_i_value FROM client_types").fetchone() == (22,)



async def test_delayed_history_recheck(db, monkeypatch):
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    api = AsyncMock()
    api.market_watch_all.return_value = [dict(insCode="1", lva="الف", lvc="شرکت", flow=1, ztt=3, qtc=110)]
    api.client_type_all.return_value = [CLIENT]
    api.daily_prices.return_value = [BAR]
    api.client_type_history_all.return_value = []
    day = dt.date(2026, 12, 30)
    for _ in range(3):
        await sync.batch(db, api, day)
        if _ < 2:
            db.execute("UPDATE sync_queue SET retry=0")
    assert db.execute("SELECT reason FROM archive_checks").fetchone() == ("empty_client_history",)
    assert db.execute("SELECT retry FROM sync_queue").fetchone()[0] > dt.datetime.now().timestamp() + 86000
    await sync.batch(db, api, day)
    assert api.daily_prices.await_count == 3
    db.execute("UPDATE archive_checks SET gaps='[\"2026-12-20\"]'")
    db.execute("UPDATE sync_queue SET retry=1")
    api.client_type_history_all.return_value = [CLIENT]
    await sync.batch(db, api, day)
    api.daily_prices.assert_awaited_with("1", 15)
    assert db.execute("SELECT reason FROM archive_checks").fetchone() == ("missing_price",)
    db.execute("UPDATE sync_queue SET retry=1")
    api.daily_prices.return_value = [BAR, dict(BAR, dEven=20261220)]
    api.client_type_history_all.return_value = [CLIENT, dict(CLIENT, recDate=20261220)]
    await sync.batch(db, api, day)
    api.daily_prices.assert_awaited_with("1", 15)
    assert db.execute("SELECT status,reason FROM archive_checks").fetchone() == ("checked", None)
    assert db.execute("SELECT buy_i_value FROM client_types").fetchone() == (22,)

    # A traded session missing from the saved gap list must still be repaired.
    db.execute("DELETE FROM client_types WHERE date='2026-12-20'")
    db.execute("UPDATE sync_queue SET retry=1, attempts=0, since='2026-12-30'")
    await sync.batch(db, api, day)
    assert db.execute("SELECT count(*) FROM client_types").fetchone()[0] == 2
