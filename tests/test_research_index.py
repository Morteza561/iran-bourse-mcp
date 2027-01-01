import io
import json
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from iran_bourse_mcp import codal_reports as cr
from iran_bourse_mcp import evidence as e
from iran_bourse_mcp import research, shape
from iran_bourse_mcp.client import UpstreamError

DAY = "1405/10/09"
ROW = dict(
    TracingNo=1,
    Symbol="كيان",
    Title="سود",
    PublishDateTime=DAY + " 10:00:00",
    HasHtml=True,
    Url="/Reports/Decision.aspx?LetterSerial=abc",
)
FIX = Path(__file__).parent / "fixtures" / "codal"


async def test_resume(monkeypatch, tmp_path):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    b = AsyncMock()
    with closing(e.connect()) as db:
        b.api.codal_search.return_value = dict(Letters=[ROW], Page=2, Total=2)
        await e.discover(db, b, DAY, 1)
        await e.discover(db, b, DAY, 1)
        b.api.codal_search.side_effect = UpstreamError("stop", status=429)
        with pytest.raises(UpstreamError):
            await e.discover(db, b, DAY, 2)
    assert e.health()["days"][0]["page"] == 2
    with closing(e.connect()) as db:
        e.ingest(db, DAY, 2, dict(Letters=[ROW], Page=2, Total=2), 10)
        assert e.health()["days"][0]["error"] == "count_mismatch"
        with pytest.raises(ValueError):
            e.ingest(
                db,
                DAY,
                2,
                dict(Letters=[dict(ROW, TracingNo=2), dict(ROW, Title="")], Page=2, Total=2),
                10,
            )
        assert e.health()["days"][0]["discovered"] == 1
        e.ingest(db, DAY, 2, dict(Letters=[dict(ROW, TracingNo=2)], Page=2, Total=2), 10)
        b.codal_letter.return_value = {"text": "درآمد ۱۲۳", "tracing_no": 1}
        await e.process(db, b, (1, "report", json.dumps(ROW)))
        b.codal_letter.side_effect = ValueError("broken")
        await e.process(db, b, (2, "report", json.dumps(ROW)))
        assert e.inspect_filing(2, "report", 0, 1)["versions"][0]["incomplete"]
        assert e.search("درآمد123", "کیان", DAY, 0)["matches"][0]["trace"] == 1
        assert e.health()["documents"][0]["issues"] == 1
        assert e.health()["days"][0]["discovered"] == 2


def test_workbook():
    def book(xml):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("xl/worksheets/sheet1.xml", xml)
        return stream.getvalue()

    doc = shape.workbook_cells(book('<worksheet><c r="A2"><f>6*7</f><v>42</v></c></worksheet>'))
    assert shape.check_excel({"monthly_summary": {"month_sales": 42}}, doc)[0]["xlsx_cells"] == [
        "sheet1!A2"
    ]
    with pytest.raises(ValueError):
        shape.workbook_cells(book("<!DOCTYPE broken><x/>"))
    assert (
        shape.compare_parts({"excel": doc}, {"excel": {"cells": {"sheet1!A2": "43"}}})[0][
            "changed_cells"
        ]
        == 1
    )


def test_statements():
    def load(name):
        return cr.datasource((FIX / (name + ".html")).read_text(encoding="utf8"))

    inc = cr.statement(cr.grids(load("statement_income"))[0], "income")
    assert inc["checks"]["current"]["balanced"]
    assert shape.monthly_metrics(cr.monthly(load("monthly")))["sales_less_subtotals"] == 0
    assert (
        shape.monthly_metrics(cr.monthly(load("bank_monthly")))["repayment_to_grants_pct"] == 42.54
    )


def test_market():
    row = dict(
        symbol="فولاد", ins_code="1", security_type="سهام", volume=10, value=1000, sector_code="27"
    )
    flow = dict(insCode="1", buy_I_Volume=8, buy_N_Volume=2, sell_I_Volume=2, sell_N_Volume=8)
    assert (
        shape.daily_screen([row], [flow], {}, 0, "")["rows"][0]["estimated_net_individual_rial"]
        == 600
    )
    assert shape.daily_screen([dict(row, volume=9)], [flow], {}, 0, "")["matched"] == 0


def test_walk_forward():
    rows = [
        dict(id="a", date=d, review_only=True, price_liquidity_pass=True)
        for d in ("2026-01-03", "2026-01-04")
    ]
    flags = {
        s + "_" + k: v
        for s in ("entry", "exit")
        for k, v in (
            ("halted", "0"),
            ("limit_blocked", "0"),
            ("value_rial", "200"),
            ("tradable", "1"),
        )
    }
    prices = [
        dict(
            id="a",
            signal_date=r["date"],
            entry_date="2026-01-05",
            exit_date="2026-01-06",
            adjusted_open="100",
            adjusted_close="110",
            **flags,
        )
        for r in rows
    ]
    prices[1]["exit_limit_blocked"] = "1"
    result = research.walk_forward(rows, prices, 10, 20, 100)
    assert result["paired_periods"] == 1 and rows[1]["forward_status"] == "blocked_exit"
    assert 9 < rows[0]["estimated_net_return_pct"] < 10
    prices[0]["published_date"] = "2026-01-07"
    with pytest.raises(ValueError):
        research.walk_forward(rows, prices)


async def test_worker_pause_is_durable(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    b = AsyncMock()
    today = e.jdate(e.from_date(e.tehran_now().date()))
    row = dict(ROW, PublishDateTime=today + " 11:00:00")
    b.api.codal_search.return_value = dict(Letters=[row], Page=1, Total=1)
    b.codal_letter.side_effect = UpstreamError("stop", status=429)
    with closing(e.connect()) as db:
        await e.tick(db, b, 0)
        await e.tick(db, b, 1)
    with closing(e.connect()) as db:
        await e.tick(db, b, 2)
    assert b.codal_letter.await_count == 1
    assert e.health()["examples"][0]["attempts"] == 0
    assert e.health()["documents_paused_until"] > 0


def test_peer_periods():
    rows = [
        dict(
            symbol=str(i),
            ins_code=str(i),
            security_type="سهام",
            volume=10,
            value=1000,
            sector_code="27",
        )
        for i in range(5)
    ]
    clients = [
        dict(insCode=str(i), buy_I_Volume=8, buy_N_Volume=2, sell_I_Volume=2, sell_N_Volume=8)
        for i in range(5)
    ]
    filings = {
        str(i): {
            "monthly": {
                "fiscal_year_end": "1405/12/29",
                "period": "1405/09/30" if i < 4 else "1405/08/30",
                "derived": {"template": "production"},
                "ytd_growth_pct": i * 10,
            }
        }
        for i in range(5)
    }
    results = shape.daily_screen(rows, clients, filings, 0, "")["rows"]
    assert results[0]["estimated_ytd_growth_vs_median_pp"] == -15
    assert "sector_ytd_growth_sample" not in results[4]
    for i, row in enumerate(rows):
        row.update(pe=8-i, value=1000+i, trading_mode="NO", board_code="A")
    screen = shape.daily_screen(rows, clients, filings, 1003, "", multifactor=True, normal_only=True)
    assert screen["matched"] == 1 and screen["rows"][0]["estimated_score"] == 3
    assert screen["excluded"]["incomplete_factors"] == 1
    assert not shape.daily_screen(rows, clients, filings, 0, "", min_growth=31, max_pe=3)["rows"]


async def test_auditor_cover_index():
    from iran_bourse_mcp.service import Bourse

    b = Bourse()
    b.api.codal_page = AsyncMock(
        return_value=(FIX / "auditor_sheet.html").read_text("utf8")
        + "<p>"
        + ("متن " * 4000)
        + "</p>"
    )
    try:
        doc, children = await e.extract(b, ROW, "report")
        assert "sheet:0" in {name for name, _ in children}
        assert doc["sheet"] == 19 and len(doc["text"]) > 12000
        assert (await b.codal_letter(1))["truncated"]
    finally:
        await b.aclose()


async def test_search_cooldown_does_not_block_known_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    b = AsyncMock()
    b.api.codal_search.side_effect = UpstreamError("stop", status=429)
    b.codal_letter.return_value = {"text": "گزارش"}
    with closing(e.connect()) as db:
        with db:
            e.register(db, ROW, ROW["PublishDateTime"])
        await e.tick(db, b, 0)
        await e.tick(db, b, 3)
    assert b.api.codal_search.await_count == 1 and b.codal_letter.await_count == 1
    assert e.health()["documents"][0]["indexed"] == 1


async def test_busy_queue_shares_turns_and_skips_blocked_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "queue.db"))
    b = AsyncMock()
    b.api.codal_search.return_value = dict(Letters=[], Page=1, Total=0)
    with closing(e.connect()) as db:
        with db:
            for trace in range(1, 21):
                e.register(db, dict(ROW, TracingNo=trace), ROW["PublishDateTime"])
            for part in ("files", "sheet:0", "excel", "pdf:0:1", "pdf:12:1"):
                e.enqueue(db, 1, part, 3)
        assert await e.tick(db, b, 0) == (5, 0)  # Discovery keeps the next document turn.
        selected = []
        for turn in range(10):
            trace, part, _ = e.next_document(db, 20, turn)
            selected.append(part)
            db.execute("UPDATE evidence SET payload='{}' WHERE trace=? AND part=?", (trace, part))
        assert selected.count("report") == 5
        assert set(selected) == {"report", "files", "sheet:0", "excel", "pdf:0:1", "pdf:12:1"}
        e.enqueue(db, 2, "sheet:1", 3)
        e.enqueue(db, 3, "sheet:2", 3)
        db.execute("UPDATE evidence SET retry=30 WHERE part='sheet:1'")
        db.execute("UPDATE evidence SET attempts=3 WHERE part='sheet:2'")
        assert e.next_document(db, 20, 1)["part"] == "report"
        assert e.next_document(db, 30, 1)["part"] == "sheet:1"
        db.execute("INSERT INTO collection_state VALUES(1,40)")
        assert e.next_document(db, 30, 1) is None


def test_health_counts_files_only_after_all_clean_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    with closing(e.connect()) as db, db:
        db.executemany(
            """INSERT INTO evidence(trace,part,payload,error,updated)
            VALUES(?,?,?,?,CAST(strftime('%s','now') AS INTEGER))""",
            [
                (1, "pdf:0:1", '{"pages":2}', None),
                (2, "pdf:0:1", '{"pages":1}', "index_limit"),
                (3, "pdf:0:1", None, "404"),
                (4, "pdf:0:1", '{"pages":1}', None),
                (1, "pdf:12:1", '{"pages":2}', None),
                (1, "pdf:12:2", '{"pages":2}', None),
                (1, "pdf:2:1", '{"pages":2}', None),
                (1, "pdf:2:2", '{"pages":3}', None),
            ],
        )
    health = e.health()
    assert health["pdf_files"] == [
        dict(kind="attachment", known=2, started=2, complete=1),
        dict(kind="report_pdf", known=4, started=3, complete=1),
    ]
    assert {d["kind"]: d["clean_last_hour"] for d in health["documents"]} == {
        "attachment": 4,
        "report_pdf": 2,
    }



def test_reader_does_not_block_collector(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    with closing(e.connect()) as reader, closing(e.connect()) as writer:
        reader.execute("BEGIN")
        assert not reader.execute("SELECT * FROM evidence").fetchall()
        with writer:
            e.enqueue(writer, 1, "report", 1)
        assert not reader.execute("SELECT * FROM evidence").fetchall()
        reader.rollback()
        assert reader.execute("SELECT trace FROM evidence").fetchone()[0] == 1


async def test_busy_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    monkeypatch.setattr(e, "_collector_status", {})
    busy = e.sqlite3.OperationalError()
    busy.sqlite_errorcode = e.sqlite3.SQLITE_BUSY
    busy.sqlite_errorname = "SQLITE_BUSY"
    monkeypatch.setattr(e, "tick", AsyncMock(side_effect=[busy, (5, 1)]))
    states = []

    async def pause(delay):
        states.append((delay, e.health()["collector"]))
        if len(states) == 2:
            raise e.asyncio.CancelledError

    b = AsyncMock()
    b.http.codal.factor = 1
    monkeypatch.setattr(e.asyncio, "sleep", pause)
    with pytest.raises(e.asyncio.CancelledError):
        await e.collect(b)
    assert states[0][0] == 5 and states[0][1]["reason"] == "SQLITE_BUSY"
    assert states[1][1]["failures"] == 0 and states[1][1]["ticks"] == 1


async def test_backfill_and_shared_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    monkeypatch.setenv("IRAN_BOURSE_COLLECT", "1")
    monkeypatch.setattr(e, "RECOVERY_SECONDS", 0.05)
    e._prepare()
    e._prepare()
    months = e.health()["monthly_coverage"]
    assert 1825 <= sum(m["days"] for m in months) <= 1829
    with closing(e.connect()) as db, db:
        e.register(db, ROW, ROW["PublishDateTime"])
        e.register(db, dict(ROW, TracingNo=2), ROW["PublishDateTime"])
    gate = e.asyncio.Event()

    async def delayed(*args, **kwargs):
        await gate.wait()
        return {"text": "گزارش"}

    b = AsyncMock()
    b.codal_letter.side_effect = delayed
    a, c = await e.asyncio.gather(*(e.recover_filing(b, 2, "report", 0, 1) for _ in range(2)))
    assert [r["status"] for r in a["recovery"]] == ["in_progress"] * 2
    assert a == c and b.codal_letter.await_count == 2
    gate.set()
    await e.asyncio.gather(*e._recoveries.values())
    result = await e.recover_filing(b, 2, "report", 0, 1)
    assert "گزارش" in result["content"] and "recovery" not in result
    assert not e.health()["queue"]


async def test_recovery_obeys_pause(tmp_path, monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "docs.db"))
    with closing(e.connect()) as db, db:
        e.register(db, ROW, ROW["PublishDateTime"])
        db.execute("INSERT INTO collection_state VALUES(1,?)", (e._now() + 100,))
    b = AsyncMock()
    assert await e._recover(b, 1, "report") == "deferred"
    b.codal_letter.assert_not_called()


def test_formula_without_cached_value():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as book:
        book.writestr("xl/worksheets/sheet1.xml",
                      '<sheet><c r="A1"><v>0</v></c><c r="B1"><f>A1</f></c></sheet>')
    result = shape.workbook_cells(data.getvalue())
    assert result["cells"] == {"sheet1!A1": "0"} and result["unavailable_cells"] == 1


async def test_cached_render_during_slow_download(monkeypatch):
    from iran_bourse_mcp.service import Bourse

    b = Bourse()
    gate = e.asyncio.Event()
    started = e.asyncio.Event()

    async def download(url, trace):
        if trace == 1:
            started.set()
            await gate.wait()
        return b"data"

    monkeypatch.setattr(b, "_codal_row", AsyncMock(return_value={
        "HasAttachment": True, "Url": "/Reports/Attachment.aspx?LetterSerial=abc"}))
    monkeypatch.setattr(b.api, "codal_page", AsyncMock(return_value="html"))
    monkeypatch.setattr(cr, "attachment_list", lambda html: [{"url": "test"}])
    monkeypatch.setattr(b.api, "codal_pdf", download)
    monkeypatch.setattr(b, "_render_attachment", AsyncMock(return_value=({}, None)))
    slow = e.asyncio.create_task(b.codal_attachment(1, 1, 1))
    try:
        await e.asyncio.wait_for(started.wait(), 1)
        await e.asyncio.wait_for(b.codal_attachment(2, 1, 1), 1)
    finally:
        gate.set()
        await slow
        await b.aclose()


@pytest.mark.parametrize("status,expected", [(503, 3), (403, 2), (429, 2)])
async def test_statement_recovery(monkeypatch, status, expected):
    from iran_bourse_mcp import server

    b = AsyncMock()
    b.financial_statements.side_effect = [
        {"latest": {"report": {}}}, UpstreamError("stop", status=status), {"available": False}]
    monkeypatch.setattr(server, "svc", lambda: b)
    result = await server.financial_statements("فولاد", peers=["فملی"])
    assert b.financial_statements.await_count == expected
    assert result["peer_comparison"][0]["status"] == "unavailable"
