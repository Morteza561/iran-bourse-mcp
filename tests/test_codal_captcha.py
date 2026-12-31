import base64
import json

import httpx
import pytest

from iran_bourse_mcp.api import TseApi
from iran_bourse_mcp.client import Http, UpstreamError
from iran_bourse_mcp.codal_limit import solve as codal_captcha

CAPTCHA_PAGE = "کد امنیتی please type captcha"
GOOD_PAGE = '<html><script>var datasource = {"tracingNo": 13};</script></html>'


@pytest.fixture
def monkeyclear(monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_CLEARANCE", "1")


async def test_clearance_retries_document_after_verify(monkeyclear, monkeypatch):
    calls = []

    def transport(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if req.url.path.endswith("/Reports/Decision.aspx"):
            return httpx.Response(200, text=CAPTCHA_PAGE if calls.count(req.url.path) < 2 else GOOD_PAGE)
        if req.url.path.endswith("/GetCaptchaImage"):
            blob = b"\x89PNG\r\n\x1a\n" + b"x" * 40
            return httpx.Response(200, json={"d": base64.b64encode(blob).decode()})
        if req.url.path.endswith("/VerifyCaptcha"):
            body = json.loads(req.content.decode())
            return httpx.Response(200, json={"d": body.get("code") == "ok"})
        return httpx.Response(404)

    monkeypatch.setattr(
        codal_captcha,
        "read_code_local",
        lambda _img: "ok",
    )
    http = Http(transport=httpx.MockTransport(transport))
    api = TseApi(http)
    page = await api.codal_page("/Reports/Decision.aspx", tracing_no=13)
    assert "datasource" in page
    assert any(p.endswith("VerifyCaptcha") for p in calls)
    await http.aclose()


async def test_clearance_disabled_keeps_captcha_error(monkeypatch):
    monkeypatch.setenv("IRAN_BOURSE_CODAL_CLEARANCE", "0")
    http = Http(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=CAPTCHA_PAGE)))
    api = TseApi(http)
    with pytest.raises(UpstreamError):
        await api.codal_page("/Reports/Decision.aspx", tracing_no=13)
    assert api._codal_blocked_until > 0
    await http.aclose()


async def test_search_resumes_after_captcha(monkeyclear, monkeypatch):
    calls = []

    def transport(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if req.url.path.endswith("/api/search/v2/q"):
            if calls.count(req.url.path) < 2:
                return httpx.Response(200, text="کد امنیتی")
            return httpx.Response(200, json={"Letters": [], "Total": 0, "Page": 1})
        if req.url.path.endswith("/GetCaptchaImage"):
            blob = b"\x89PNG\r\n\x1a\n" + b"x" * 40
            return httpx.Response(200, json={"d": base64.b64encode(blob).decode()})
        if req.url.path.endswith("/VerifyCaptcha"):
            return httpx.Response(200, json={"d": True})
        return httpx.Response(404)

    monkeypatch.setattr(codal_captcha, "read_code_local", lambda _img: "ok")
    http = Http(transport=httpx.MockTransport(transport))
    api = TseApi(http)
    data = await api.codal_search(Symbol="فولاد")
    assert data["Total"] == 0
    assert any(p.endswith("VerifyCaptcha") for p in calls)
    await http.aclose()