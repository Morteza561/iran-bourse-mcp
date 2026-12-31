import subprocess

import pytest

from iran_bourse_mcp.service import _pdf_page


@pytest.mark.parametrize("mode", ["native", "scan", "missing", "disabled"])
def test_page_text(monkeypatch, mode):
    image = b"\xff\xd8data\xff\xd9"
    original = "این گزارش مربوط به صورت های مالی شرکت است"
    calls = []

    def run(args, *, input, stdout, **kwargs):
        name = next(arg for arg in args if arg in {"pdfinfo", "pdftoppm", "pdftotext", "iran_bourse_mcp.ocr"})
        calls.append(name)
        if name == "iran_bourse_mcp.ocr":
            assert input == image
            if mode == "missing":
                raise FileNotFoundError
            stdout.write(original.encode())
        else:
            assert input == b"pdf"
            layer = original.encode() if mode == "native" else b"xy f d l$eri/pt+.rot+ abcd " * 200
            stdout.write({"pdfinfo": b"Pages: 2", "pdftoppm": image, "pdftotext": layer}[name])

    monkeypatch.setattr(subprocess, "run", run)
    pages, jpeg, result = _pdf_page(b"pdf", 2, mode != "disabled")
    assert pages == 2 and jpeg == image
    if mode == "disabled":
        assert not result and calls == ["pdfinfo", "pdftoppm"]
        return
    assert ("iran_bourse_mcp.ocr" in calls) == (mode != "native")
    assert result["is_ocr"] == (mode == "scan")
    if mode == "scan":
        assert result["ocr_engine"] == "Ketab v10" and "Re-read" in result["warning"]
    assert result["text_method"] == {"native": "pdf_text", "scan": "ocr", "missing": "unavailable"}[mode]
    assert result["text"] == (None if mode == "missing" else original)
    assert result["warning"]


def test_archive_keeps_dense_page_text(monkeypatch):
    text = "گزارش " * 3000

    def run(args, *, stdout, **kwargs):
        stdout.write(b"Pages: 1" if "pdfinfo" in args else
                     b"\xff\xd8ok\xff\xd9" if "pdftoppm" in args else text.encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert _pdf_page(b"pdf", 1)[2]["truncated"]
    assert _pdf_page(b"pdf", 1, text_limit=250000)[2]["text"] == text.strip()
