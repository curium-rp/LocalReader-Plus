from __future__ import annotations

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from pathlib import Path
from pydantic import BaseModel
from typing import Optional
import shutil
import traceback

from ..config import content_dir
from ..parser.pdf_phraser import PdfParseError, parse_pdf_document
from ..utils import safe_save_json

router = APIRouter()

_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


class ProgressUpdatePayload(BaseModel):
    currentPage: int
    lastSentenceId: Optional[str] = None
    lastSentenceIndex: int
    lastAccessed: float
    current_page: Optional[int] = None
    total_pages: Optional[int] = None
    progress_percent: Optional[int] = None
    disable_br: Optional[bool] = None


class CameraUpdatePayload(BaseModel):
    focused: bool
    pageIndex: Optional[int] = None
    href: Optional[str] = None
    blockId: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    sentenceId: Optional[str] = None
    unitIndex: Optional[int] = None
    scrollRatio: Optional[float] = None
    lastAccessed: Optional[float] = None


class TouchAccessedPayload(BaseModel):
    lastAccessed: Optional[float] = None


def _require_safe_book_dir(doc_id: str) -> tuple[str, Path]:
    """Validate `doc_id` and resolve its storage directory strictly inside `content_dir`."""
    clean = str(doc_id or "").strip()
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean:
        raise HTTPException(status_code=400, detail="Invalid document ID")
    base = content_dir.resolve()
    book_dir = (content_dir / clean).resolve()
    if not book_dir.is_relative_to(base) or book_dir == base:
        raise HTTPException(status_code=400, detail="Invalid document ID")
    return clean, book_dir


@router.post("/api/convert/pdf")
async def convert_pdf(id: str, file: UploadFile = File(...)):
    """Upload a PDF, parse it via `app.parser.pdf_phraser`, and return reader pages."""
    doc_id, book_dir = _require_safe_book_dir(id)

    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Not a PDF file")

    book_dir.mkdir(parents=True, exist_ok=True)
    temp_pdf = book_dir / "temp.pdf"

    try:
        with open(temp_pdf, "wb") as handle:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                handle.write(chunk)

        return await run_in_threadpool(parse_pdf_document, temp_pdf, doc_id, book_dir)
    except PdfParseError as exc:
        shutil.rmtree(book_dir, ignore_errors=True)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except HTTPException:
        shutil.rmtree(book_dir, ignore_errors=True)
        raise
    except Exception as exc:
        print("\n" + "=" * 60)
        print("🚨 FATAL PDF EXTRACTION CRASH 🚨")
        traceback.print_exc()
        print("=" * 60 + "\n")
        shutil.rmtree(book_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        temp_pdf.unlink(missing_ok=True)


# Catalog/content/image/search/progress endpoints live in redirect.py
# (registered ahead of library.router in server.py). Keep POST /api/library/content
# here for PDF/legacy content JSON persistence.
@router.post("/api/library/content")
async def save_content(request: Request):
    data = await request.json()
    doc_id, book_dir = _require_safe_book_dir(data.get("id", ""))
    book_dir.mkdir(parents=True, exist_ok=True)
    safe_save_json(book_dir / f"{doc_id}.json", data)
    return {"status": "ok"}
