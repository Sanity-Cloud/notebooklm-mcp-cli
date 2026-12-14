"""Adversarial comic PDF publication tests, no network or user assets."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfReader, PdfWriter

from notebooklm_tools.services import downloads as service
from notebooklm_tools.services.errors import ServiceError

pytestmark = pytest.mark.asyncio


def make_pdf(path: Path, dims=((1500, 2700), (750, 1350))) -> None:
    pdf = PdfWriter()
    for w, h in dims:
        pdf.add_blank_page(width=w, height=h)
    with path.open("wb") as stream:
        pdf.write(stream)


def fake_client(dims=((1500, 2700), (750, 1350))):
    async def download_comic(nb, out, artifact_id, progress_callback=None):
        make_pdf(Path(out), dims)
        return str(out)

    return SimpleNamespace(download_comic=AsyncMock(side_effect=download_comic))


async def test_uniform_success_uses_staged_pdf_and_publishes_once(tmp_path):
    target = tmp_path / "comic.pdf"
    target.write_bytes(b"older")
    result = await service.download_async(
        fake_client(), "nb", "comic", str(target), uniform_pages=True
    )
    assert result["artifact_type"] == "comic"
    assert result["path"] == str(target)
    assert result["uniform_pages_applied"] is True
    assert result["scaled_page_count"] == 1
    reader = PdfReader(target)
    assert all(abs(float(p.mediabox.width) - 1500) < 1 for p in reader.pages)
    assert not list(tmp_path.glob(".nlm-comic-*"))


async def test_normalizer_failure_preserves_existing_pdf(tmp_path, monkeypatch):
    target = tmp_path / "comic.pdf"
    target.write_bytes(b"original-never-replace")
    monkeypatch.setattr(
        service,
        "normalize_pdf_page_sizes",
        lambda *args, **kwargs: (_ for _ in ()).throw(ServiceError("injected normalization error")),
    )
    with pytest.raises(ServiceError, match="injected normalization error"):
        await service.download_async(fake_client(), "nb", "comic", str(target), uniform_pages=True)
    assert target.read_bytes() == b"original-never-replace"
    assert not list(tmp_path.glob(".nlm-comic-*"))


async def test_writer_failure_preserves_existing_pdf(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture.pdf"
    make_pdf(fixture)
    valid_pdf = fixture.read_bytes()
    fixture.unlink()
    target = tmp_path / "comic.pdf"
    target.write_bytes(b"original-before-write")

    async def write_existing_bytes(nb, out, aid, progress_callback=None):
        Path(out).write_bytes(valid_pdf)
        return str(out)

    client = SimpleNamespace(download_comic=AsyncMock(side_effect=write_existing_bytes))
    monkeypatch.setattr(
        PdfWriter, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("writer failed"))
    )
    with pytest.raises(ServiceError, match="normalize"):
        await service.download_async(client, "nb", "comic", str(target), uniform_pages=True)
    assert target.read_bytes() == b"original-before-write"
    assert not list(tmp_path.glob(".nlm-comic-*"))


async def test_final_promotion_error_preserves_existing_pdf(tmp_path, monkeypatch):
    target = tmp_path / "comic.pdf"
    target.write_bytes(b"prior-content")
    real_replace = os.replace

    def refuse_final(src, dst, *args, **kwargs):
        if Path(dst) == target:
            raise PermissionError("locked final destination")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(service.os, "replace", refuse_final)
    with pytest.raises(ServiceError, match="locked final destination"):
        await service.download_async(fake_client(), "nb", "comic", str(target), uniform_pages=True)
    assert target.read_bytes() == b"prior-content"
    assert not list(tmp_path.glob(".nlm-comic-*"))


async def test_mixed_aspect_ratio_refused_before_publication(tmp_path):
    target = tmp_path / "comic.pdf"
    target.write_bytes(b"prior-content")
    with pytest.raises(ServiceError, match="normalize"):
        await service.download_async(
            fake_client(((1500, 2700), (1700, 900))), "nb", "comic", str(target), uniform_pages=True
        )
    assert target.read_bytes() == b"prior-content"


async def test_oversized_untrusted_pdf_refused_without_parsing(tmp_path):
    pdf = tmp_path / "oversized.pdf"
    with pdf.open("wb") as file:
        file.write(b"%PDF")
        file.truncate(service.MAX_COMIC_PDF_BYTES + 1)
    with pytest.raises(ServiceError, match="normalize"):
        service.normalize_pdf_page_sizes(pdf, uniform_pages=True)
    assert (
        service.normalize_pdf_page_sizes(pdf, uniform_pages=False)["page_size_inspection"]
        == "failed"
    )


async def test_pdf_cancellation_preserves_previous_file(tmp_path, monkeypatch):
    import threading

    target = tmp_path / "comic.pdf"
    target.write_bytes(b"original-bytes")
    entered = threading.Event()
    leave = threading.Event()

    def block_normalization(*args, **kwargs):
        entered.set()
        assert leave.wait(timeout=5)
        return {"uniform_pages_applied": False, "page_count": 2, "mixed_page_sizes": False}

    monkeypatch.setattr(service, "normalize_pdf_page_sizes", block_normalization)
    task = asyncio.create_task(
        service.download_async(fake_client(), "nb", "comic", str(target), uniform_pages=True)
    )
    for _ in range(80):
        if entered.is_set():
            break
        await asyncio.sleep(0.03)
    assert entered.is_set()
    task.cancel()
    leave.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert target.read_bytes() == b"original-bytes"
    assert not list(tmp_path.glob(".nlm-comic-*"))
