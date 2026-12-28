"""
Deep Adapter & In-Memory Chapter/Image Streaming Router (`redirect.py`)
----------------------------------------------------------------------
Non-destructive seam bridging the native C++ peeker, EPUB Parser v2, and
in-memory hybrid pipeline with FastAPI and the reader frontend.

Exposes:
1. Native Streaming Endpoints:
   - GET /api/books/{doc_id}/meta
   - GET /api/books/{doc_id}/chapter/{index}
   - GET /api/books/{doc_id}/buffer
   - GET /api/books/{doc_id}/image/{image_id}
   - GET /api/books/{doc_id}/search?q=...
   - GET /api/books/{doc_id}/footnote?file=...&anchor=...
2. Backward-Compatible Interceptors:
   - GET /api/library/content/{doc_id}
   - GET /api/library/image/{doc_id}/{image_id}
   - GET /api/library/search/{doc_id}?q=...
3. Reading Progress & Shelf Catalog:
   - POST /api/library/progress/{doc_id}
   - POST /api/library/progress/flush
   - POST /api/library/camera/{doc_id}
   - POST /api/books/{doc_id}/shelf-status
   - GET  /api/library
   - POST /api/library
   - DELETE /api/library/{doc_id}
"""
from __future__ import annotations

import json
import mimetypes
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..config import content_dir
from ..logic.memories import (
    ZipStreamNotFoundError,
    call_peeker_manifest,
    call_peeker_single,
    call_peeker_stream_html,
    delete_library_book,
    get_peek_source_path,
    intercept_chapter,
    intercept_manifest,
    is_pdf_sidecar_book,
    is_peek_book,
    list_pdf_catalog,
    list_peek_catalog,
    load_any_progress,
    load_book_info,
    memory_manager,
    meta_maps_need_rebuild,
    save_book_camera,
    save_book_progress,
    set_book_shelf_status,
    source_epub_is_present,
    source_epub_was_replaced,
    synthesize_full_content,
    touch_book_accessed,
    upsert_pdf_sidecar,
)
from ..models import LibraryItem
from ..parser.search import group_search_matches, search_pages_text
from ..routers.library import CameraUpdatePayload, ProgressUpdatePayload, TouchAccessedPayload

MISSING_BOOK_DETAIL = "Book missing from path"

router = APIRouter(tags=["redirect"])
_delete_lock = threading.Lock()


def _safe_child_path(parent: Path, *parts: str) -> Optional[Path]:
    """Resolve child under parent, returning None on traversal attempts."""
    try:
        base = parent.resolve()
        candidate = parent.joinpath(*parts).resolve()
        if not candidate.is_relative_to(base):
            return None
        return candidate
    except (OSError, ValueError):
        return None


def _require_safe_doc_id(doc_id: str) -> str:
    clean = str(doc_id or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or _safe_child_path(content_dir, clean) is None
    ):
        raise HTTPException(status_code=400, detail="Invalid document ID")
    return clean


def guess_image_mime(filename_or_path: str) -> str:
    """Determine MIME type for images, defaulting to image/jpeg."""
    clean = str(filename_or_path or "").split("?")[0].split("#")[0].lower()
    if clean.endswith(".png"):
        return "image/png"
    if clean.endswith(".webp"):
        return "image/webp"
    if clean.endswith(".gif"):
        return "image/gif"
    if clean.endswith(".svg"):
        return "image/svg+xml"
    if clean.endswith(".avif"):
        return "image/avif"
    mime, _ = mimetypes.guess_type(clean)
    return mime or "image/jpeg"


def require_source_epub(
    meta: Optional[Dict[str, Any]] = None,
    epub_path: Optional[str] = None,
) -> str:
    """Raise 404 when the peek EPUB was moved, renamed, or deleted."""
    path = epub_path or ((meta.get("source_path") or meta.get("path")) if meta else None)
    if not source_epub_is_present(path):
        raise HTTPException(status_code=404, detail=MISSING_BOOK_DETAIL)
    return str(path)


def get_book_source_path(doc_id: str) -> Optional[str]:
    """External EPUB path for peek books, or None for legacy unzip/PDF."""
    meta = memory_manager.get_session_meta(doc_id) or {}
    return meta.get("source_path") or meta.get("path") or get_peek_source_path(doc_id)


def get_or_create_meta(doc_id: str) -> Optional[Dict[str, Any]]:
    """Session meta from RAM; else load `info.json`, or build from EPUB on first open.

    Serialized per `doc_id` so concurrent first-open requests never double-parse
    or overwrite each other's RAM session.
    """
    session_meta = memory_manager.get_session_meta(doc_id)
    if session_meta and not source_epub_was_replaced(session_meta):
        return session_meta

    build_lock = memory_manager.get_doc_build_lock(doc_id)
    with build_lock:
        # Double-check after acquiring the per-book lock.
        session_meta = memory_manager.get_session_meta(doc_id)
        if session_meta and not source_epub_was_replaced(session_meta):
            return session_meta

        book_path = get_book_source_path(doc_id)
        meta = load_book_info(doc_id)

        if meta:
            meta_path = meta.get("source_path") or meta.get("path") or book_path
            if not meta_path:
                return None
            if meta_maps_need_rebuild(meta) or source_epub_was_replaced(meta):
                src = Path(meta_path)
                if src.exists() and src.is_file():
                    cpp_manifest = call_peeker_manifest(src)
                    meta = intercept_manifest(cpp_manifest, src, doc_id=doc_id)
            memory_manager.attach_meta(doc_id, meta)
            return meta

        if book_path:
            try:
                src = Path(book_path)
                if src.exists() and src.is_file():
                    cpp_manifest = call_peeker_manifest(src)
                    return intercept_manifest(cpp_manifest, src, doc_id=doc_id)
            except Exception as e:
                print(f"[Redirect] Auto-manifest generation failed for {doc_id}: {e}")

    return None


def stream_html_caller(epub_path: Path | str, **kwargs) -> Dict[str, bytes]:
    """Helper bridging `call_peeker_stream_html` with kwargs flexibility."""
    return call_peeker_stream_html(epub_path)


# ---------------------------------------------------------------------------
# 1. Native Streaming Endpoints (/api/books/...)
# ---------------------------------------------------------------------------

@router.get("/api/books/{doc_id}/meta")
def get_book_metadata(doc_id: str):
    """Return lightweight book metadata (`info.json` minus server-only fields)."""
    doc_id = _require_safe_doc_id(doc_id)
    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")
    return memory_manager.get_public_meta(meta)


@router.get("/api/books/{doc_id}/chapter/{index}")
def get_book_chapter(doc_id: str, index: int):
    """Tier 1 Instant Chapter Peek (< 1 ms): returns normalized HTML + chapter image IDs."""
    doc_id = _require_safe_doc_id(doc_id)
    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")

    spine_len, chapter_href, cached_html = memory_manager.get_chapter_state(doc_id, meta, index)
    if index < 0 or index >= spine_len or chapter_href is None:
        raise HTTPException(
            status_code=400,
            detail=f"Chapter index {index} out of bounds (0..{spine_len - 1})",
        )

    if cached_html is None:
        epub_path = meta.get("source_path") or meta.get("path")
        try:
            raw_bytes = memory_manager.get_raw_chapter_bytes(doc_id, meta, index)
            if raw_bytes is None:
                epub_path = require_source_epub(meta, epub_path)
                raw_bytes = call_peeker_single(epub_path, chapter_href)
        except HTTPException:
            raise
        except (FileNotFoundError, ZipStreamNotFoundError):
            raise HTTPException(status_code=404, detail=MISSING_BOOK_DETAIL)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to decompress chapter {chapter_href}: {e}",
            )

        html_content = intercept_chapter(
            raw_bytes,
            chapter_href,
            meta,
            index,
            doc_id=doc_id,
        )
    else:
        html_content = cached_html

    memory_manager.start_background_text_buffer(doc_id, meta, stream_html_caller)
    images = memory_manager.get_chapter_images(meta, index)

    return {
        "chapter_index": index,
        "total_chapters": spine_len,
        "chapter_href": chapter_href,
        "html": html_content,
        "images": images,
    }


@router.get("/api/books/{doc_id}/buffer")
def get_book_buffer_status(doc_id: str):
    """Tier 2 RAM buffer status. Frontend waits for `ready` before EPUB page math."""
    doc_id = _require_safe_doc_id(doc_id)
    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")
    payload = memory_manager.get_buffer_status(doc_id)
    if payload.get("total") == 0:
        payload["total"] = len(meta.get("spine") or [])
    return payload


@router.get("/api/books/{doc_id}/image/{image_id}")
def get_book_image(doc_id: str, image_id: str):
    """Tier 3 On-Demand Image Peek directly from `.epub` container with exact-key RAM cache."""
    doc_id = _require_safe_doc_id(doc_id)
    clean_id = urllib.parse.unquote(image_id).strip()

    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")

    matched = memory_manager.resolve_book_image(meta, clean_id)
    if not matched:
        raise HTTPException(status_code=404, detail=f"Image {image_id} not found in book manifest")
    matched_id, inner_path = matched
    mime_type = guess_image_mime(inner_path)

    # Exact RAM cache lookup by resolved `matched_id` (eliminates misses & basename collisions).
    cached_bytes = memory_manager.get_cached_image_exact(doc_id, matched_id)
    if cached_bytes is not None:
        return Response(
            content=cached_bytes,
            media_type=mime_type,
            headers={
                "Cache-Control": "public, max-age=86400, immutable",
                "Content-Length": str(len(cached_bytes)),
                "X-Cache": "RAM",
            },
        )

    epub_path = require_source_epub(meta)
    try:
        raw_bytes = call_peeker_single(epub_path, inner_path)
        memory_manager.cache_image(doc_id, matched_id, raw_bytes)
    except ZipStreamNotFoundError:
        raise HTTPException(status_code=404, detail=f"Image {image_id} missing inside EPUB archive")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to extract image bytes: {e}")

    return Response(
        content=raw_bytes,
        media_type=mime_type,
        headers={
            "Cache-Control": "public, max-age=86400, immutable",
            "Content-Length": str(len(raw_bytes)),
            "X-Cache": "MISS",
        },
    )


@router.get("/api/books/{doc_id}/search")
def search_in_book(
    doc_id: str,
    q: str = Query(..., min_length=1),
    match_case: bool = False,
    whole_word: bool = False,
):
    """In-memory search across the Tier 2 RAM buffer (ensures buffer is populated)."""
    doc_id = _require_safe_doc_id(doc_id)
    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")

    if not memory_manager.is_buffer_complete(doc_id, meta):
        try:
            synthesize_full_content(doc_id, meta, stream_html_caller)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=MISSING_BOOK_DETAIL)

    matches = memory_manager.search_in_memory(
        doc_id, q, match_case=match_case, whole_word=whole_word
    )
    return {
        "results": matches,
        "total_matches": len(matches),
        "query": q,
    }


@router.get("/api/books/{doc_id}/footnote")
def resolve_footnote(doc_id: str, file: str = Query(...), anchor: str = Query(...)):
    """Resolve cross-chapter footnote definitions on demand from Tier 2 RAM buffer."""
    doc_id = _require_safe_doc_id(doc_id)
    meta = get_or_create_meta(doc_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Book metadata not found")

    footnote_html, page_index = memory_manager.resolve_footnote_with_page(doc_id, file, anchor)
    if not footnote_html:
        raise HTTPException(status_code=404, detail="Footnote definition not found")

    return {"html": footnote_html, "file": file, "anchor": anchor, "page_index": page_index}


# ---------------------------------------------------------------------------
# 2. Transparent Deep Adapter for Legacy Frontend (/api/library/...)
# ---------------------------------------------------------------------------

@router.get("/api/library/content/{doc_id}")
def get_library_content(doc_id: str):
    """Transparent adapter: peek books synthesize in RAM; legacy books read disk JSON."""
    doc_id = _require_safe_doc_id(doc_id)
    book_path = get_book_source_path(doc_id)
    if book_path:
        require_source_epub(epub_path=book_path)
        meta = get_or_create_meta(doc_id)
        if meta and (meta.get("source_path") or meta.get("path")):
            try:
                return synthesize_full_content(doc_id, meta, stream_html_caller)
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail=MISSING_BOOK_DETAIL)

    book_dir = _safe_child_path(content_dir, doc_id)
    legacy_json = _safe_child_path(book_dir, f"{doc_id}.json") if book_dir else None
    if not legacy_json or not legacy_json.exists():
        legacy_json = _safe_child_path(content_dir, f"{doc_id}.json")

    if legacy_json and legacy_json.exists():
        try:
            with open(legacy_json, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed reading legacy content: {e}")

    raise HTTPException(status_code=404, detail="Book content not found")


@router.get("/api/library/image/{doc_id}/{image_id}")
def get_library_image(doc_id: str, image_id: str):
    """Transparent adapter: peek books stream from `.epub`; legacy books read `userdata/content/`."""
    doc_id = _require_safe_doc_id(doc_id)
    book_path = get_book_source_path(doc_id)
    if book_path:
        meta = get_or_create_meta(doc_id)
        if meta and (meta.get("source_path") or meta.get("path")):
            return get_book_image(doc_id, image_id)

    clean_id = urllib.parse.unquote(image_id).strip()
    book_dir = _safe_child_path(content_dir, doc_id)
    if book_dir and book_dir.exists() and book_dir.is_dir():
        legacy_json = _safe_child_path(book_dir, f"{doc_id}.json")
        mapped_name = clean_id
        if legacy_json and legacy_json.exists():
            try:
                with open(legacy_json, "r", encoding="utf-8") as f:
                    data = json.load(f)
                mapped_name = str(data.get("image_map", {}).get(clean_id, clean_id))
            except Exception:
                pass

        image_path = _safe_child_path(book_dir, mapped_name)
        if image_path and image_path.exists() and image_path.is_file():
            return FileResponse(image_path)

    raise HTTPException(status_code=404, detail="Image not found")


@router.get("/api/library/search/{doc_id}")
def search_library_book(
    doc_id: str,
    q: str = Query(..., min_length=1),
    match_case: bool = False,
    whole_word: bool = False,
):
    """Search endpoint for `search.js` (RAM buffer for peek EPUBs, disk JSON for legacy/PDF)."""
    doc_id = _require_safe_doc_id(doc_id)
    book_path = get_book_source_path(doc_id)
    if book_path:
        require_source_epub(epub_path=book_path)
        meta = get_or_create_meta(doc_id)
        if meta and (meta.get("source_path") or meta.get("path")):
            if not memory_manager.is_buffer_complete(doc_id, meta):
                try:
                    synthesize_full_content(doc_id, meta, stream_html_caller)
                except FileNotFoundError:
                    raise HTTPException(status_code=404, detail=MISSING_BOOK_DETAIL)
            raw_matches = memory_manager.search_in_memory(
                doc_id, q, match_case=match_case, whole_word=whole_word
            )
            return group_search_matches(raw_matches, q)

    book_dir = _safe_child_path(content_dir, doc_id)
    legacy_json = _safe_child_path(book_dir, f"{doc_id}.json") if book_dir else None
    if not legacy_json or not legacy_json.exists():
        legacy_json = _safe_child_path(content_dir, f"{doc_id}.json")

    if legacy_json and legacy_json.exists():
        try:
            with open(legacy_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            pages = data.get("pages", [])
            raw_matches = search_pages_text(
                enumerate(pages), q, match_case=match_case, whole_word=whole_word
            )
            return group_search_matches(raw_matches, q)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Legacy search failed: {e}")

    raise HTTPException(status_code=404, detail="Book not found for search")


# ---------------------------------------------------------------------------
# 3. Reading Progress & Camera (progress.db) & Shelf Catalog
# ---------------------------------------------------------------------------

def content_backend(doc_id: str) -> Optional[str]:
    """Sidecar kind for this ID. Peek wins when both records exist."""
    if is_peek_book(doc_id):
        return "peek"
    if is_pdf_sidecar_book(doc_id):
        return "pdf"
    return None


def flush_progress_to_library(target_doc_id: Optional[str] = None) -> bool:
    """Ensure sidecar progress exists in SQLite (commits are immediate; kept for API compatibility)."""
    if not target_doc_id:
        return True
    kind = content_backend(target_doc_id)
    if kind is None:
        return False
    try:
        load_any_progress(target_doc_id)
        return True
    except Exception as e:
        print(f"[Progress] Flush to progress.db failed: {e}")
        return False


@router.post("/api/library/progress/flush")
def flush_progress_endpoint(doc_id: Optional[str] = None):
    if doc_id is not None:
        doc_id = _require_safe_doc_id(doc_id)
    success = flush_progress_to_library(target_doc_id=doc_id)
    return {"status": "success" if success else "error", "flushed_doc": doc_id}


@router.post("/api/library/progress/{doc_id}")
def update_book_progress_intercept(
    doc_id: str,
    payload: ProgressUpdatePayload,
    flush: bool = False,
):
    doc_id = _require_safe_doc_id(doc_id)
    entry = {
        "currentPage": payload.currentPage,
        "lastSentenceId": payload.lastSentenceId,
        "lastSentenceIndex": payload.lastSentenceIndex,
        "lastAccessed": payload.lastAccessed,
        "current_page": payload.current_page,
        "total_pages": payload.total_pages,
        "progress_percent": payload.progress_percent,
    }

    kind = content_backend(doc_id)
    if kind is None:
        raise HTTPException(status_code=404, detail="Book not found")
    if payload.disable_br is not None:
        entry["disable_br"] = bool(payload.disable_br)
    try:
        save_book_progress(
            doc_id,
            entry,
            kind=kind,
            require_parent=True,
        )
    except Exception as e:
        print(f"[Progress] Sidecar progress write failed for {doc_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to save progress")
    return {
        "status": "success",
        "message": f"Checkpoint {'flushed' if flush else 'saved'} to progress.db for {doc_id}",
    }


@router.post("/api/library/touch/{doc_id}")
def touch_book_last_accessed_endpoint(
    doc_id: str,
    payload: Optional[TouchAccessedPayload] = None,
):
    doc_id = _require_safe_doc_id(doc_id)
    kind = content_backend(doc_id)
    if kind is None:
        raise HTTPException(status_code=404, detail="Book not found")
    ts = int(payload.lastAccessed) if (payload and payload.lastAccessed) else None
    try:
        touched = touch_book_accessed(doc_id, ts_ms=ts, kind=kind, require_parent=True)
    except Exception as e:
        print(f"[Progress] Sidecar touch failed for {doc_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to touch book timestamp")
    return {"status": "success", "lastAccessed": touched}


@router.post("/api/library/camera/{doc_id}")
def update_book_camera(doc_id: str, payload: CameraUpdatePayload):
    doc_id = _require_safe_doc_id(doc_id)
    kind = content_backend(doc_id)
    if kind is None:
        raise HTTPException(status_code=404, detail="Book not found")
    try:
        save_book_camera(
            doc_id,
            payload.model_dump(exclude_none=True),
            kind=kind,
            require_parent=True,
        )
    except Exception as e:
        print(f"[Camera] Sidecar camera write failed for {doc_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to save camera state")
    return {"status": "success", "focused": bool(payload.focused)}


class ShelfStatusPayload(BaseModel):
    status: str


@router.post("/api/books/{doc_id}/shelf-status")
def set_book_shelf_status_endpoint(doc_id: str, payload: ShelfStatusPayload):
    """Peek-only KOReader shelf: `reading` clears the key; `hold`/`finished` are stored."""
    doc_id = _require_safe_doc_id(doc_id)
    raw = str(payload.status or "").strip().lower().replace("_", " ")
    if raw in ("on hold",):
        raw = "hold"
    if raw not in ("reading", "hold", "finished"):
        raise HTTPException(status_code=400, detail="status must be reading, hold, or finished")
    if not is_peek_book(doc_id):
        raise HTTPException(status_code=404, detail="Peek book not found")
    try:
        item = set_book_shelf_status(doc_id, raw)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Peek book not found")
    except Exception as e:
        print(f"[Shelf] Failed to set status for {doc_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to save shelf status")
    return {
        "status": "ok",
        "book": item,
        "shelf_status": item.get("shelf_status") or "reading",
    }


@router.get("/api/library")
def get_library_intercept():
    """Library tab: peek from `userdata/library/<id>/`, PDF/legacy from `userdata/metadata/<id>/`."""
    return list_peek_catalog() + list_pdf_catalog()


@router.post("/api/library")
def save_library_item_intercept(item: LibraryItem):
    """PDF/legacy catalog writes `userdata/metadata/<id>/info.json + progress.db`. Peek is a no-op."""
    doc_id = _require_safe_doc_id(item.id)
    if is_peek_book(doc_id):
        return {"status": "ok"}
    payload = item.model_dump()
    payload["id"] = doc_id
    try:
        upsert_pdf_sidecar(payload)
    except Exception as e:
        print(f"[Library] PDF sidecar save failed for {doc_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to save library item")
    return {"status": "ok"}


@router.delete("/api/library/{doc_id}")
def delete_library_item_intercept(doc_id: str):
    doc_id = _require_safe_doc_id(doc_id)
    with _delete_lock:
        if not delete_library_book(doc_id):
            raise HTTPException(status_code=404, detail="Document not found")
        return {"status": "deleted"}
