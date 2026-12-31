from pathlib import Path

import httpx
import pytest

from iran_bourse_mcp.client import Http, UpstreamError
from iran_bourse_mcp.metrics import measure
from iran_bourse_mcp.service import Bourse, InputError

URL = (
    "https://codal.ir/Reports/Decision.aspx?LetterSerial=abcd01234567%3d%3d&rt=0&let=58&ct=0&ft=-1"
)


async def test_saved_page(monkeypatch, tmp_path):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_DB", str(tmp_path / "cache.db"))
    html = (
        (Path(__file__).parent / "fixtures/codal/statement_income.html")
        .read_text("utf8")
        .replace("1612323", "456")
    )
    replies = iter(
        [
            httpx.Response(302, headers={"location": "https://example.org/"}),
            httpx.Response(200, text="plain text without identity"),
            httpx.Response(200, text='var datasource = {"tracingNo": 123}'),
            httpx.Response(200, text='var datasource = {"tracingNo": 456, "sheets": [{}]}'),
            httpx.Response(
                302, headers={"location": "/Reports/MonthlyActivity.aspx?LetterSerial=unexpected"}
            ),
            httpx.Response(
                302,
                headers={
                    "location": "/Reports/InterimStatement.aspx?LetterSerial=abcd01234567%3d%3d"
                },
            ),
            httpx.Response(200, text=html),
        ]
    )

    def serve(req):
        assert req.url.host == "www.codal.ir"
        return next(replies)

    b = Bourse(Http(transport=httpx.MockTransport(serve)))
    b.api._codal_gap = 0
    for bad in (
        URL + "&other=1",
        URL.replace("codal.ir", "codal.ir.example.org"),
        URL.replace("abcd", "%26a"),
    ):
        with pytest.raises(InputError):
            await b.codal_letter(456, page_url=bad)
    for _ in range(5):
        with pytest.raises(UpstreamError):
            await b.codal_letter(456, page_url=URL)
        assert not b.http._cache
    with measure("read") as counts:
        result = await b.codal_letter(456, page_url=URL)
        assert result["report"]["tracing_no"] == 456 and not b._codal_rows
        assert await b.codal_letter(456, page_url=URL) == result
    assert counts == {"miss": 1, "memory": 1, "http": 2, "codal": 2}
    await b.aclose()


async def test_incremental_listing_and_pdf_search():
    from unittest.mock import AsyncMock

    b = Bourse()
    b.api.codal_search = AsyncMock(
        return_value={
            "Letters": [{"TracingNo": n} for n in (32, 18, 30, 20)],
            "Total": 8,
            "Page": 2,
        }
    )
    result = await b.codal_filings(since_tracing_no=30)
    assert [r["tracing_no"] for r in result["filings"]] == [32, 18]
    assert result["checkpoint"]["complete"] and result["checkpoint"]["next_page"] is None
    assert (await b.codal_filings(since_tracing_no=999))["checkpoint"]["next_page"] == 2
    with pytest.raises(InputError):
        await b.codal_filings(since_tracing_no=30, limit=1)

    async def render(trace, index, num):
        return {
            "file": {},
            "pages": 6,
            "page": num,
            "text_method": "ocr",
            "is_ocr": True,
            "truncated": False,
            "text": "سود\nخالص ۵" if num == 5 else "متن",
        }, b"jpeg"

    b.codal_attachment = render
    missing, image = await b.search_attachment(12, 1, 1, "سود خالص 5")
    assert image is None and missing["search"]["next_page"] == 4
    match, image = await b.search_attachment(12, 1, 4, "سود خالص 5")
    assert match["search"]["matched_page"] == 5 and match["is_ocr"] and image == b"jpeg"
