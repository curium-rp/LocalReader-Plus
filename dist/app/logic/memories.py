"""
In-Memory EPUB Data Interception Manager (`memories.py`)
--------------------------------------------------------
Bridges the native C++ `zipstream` library, the 3-Tier Hybrid Memory Model,
the DOM-first EPUB Parser v2 (`app/parser/`), and lightweight per-book sidecars
(`userdata/library/<doc_id>/info.json` + `progress.db`).

Key guarantees:
- ZERO images or HTML chapters written to disk for peek EPUBs.
- All EPUB DOM parsing / CSS analysis / scene breaks / TOC / footnotes live in `app/parser/`.
- Public lock-encapsulated methods on `HybridMemoryManager` (no private `_lock` reach-ins).
- Unified `finalize_book_session()` shared by Tier 2 worker and `synthesize_full_content()`.
"""
from __future__ import annotations

import copy
import ctypes
import json
import os
import platform
import posixpath
import re
import shutil
import struct
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Shared application paths and utilities
try:
    from ..config import content_dir, library_dir, library_file, metadata_dir
    from ..utils import safe_save_json
except (ImportError, ValueError):
    userdata_dir = Path(__file__).resolve().parent.parent.parent / "userdata"
    metadata_dir = userdata_dir / "metadata"
    library_dir = userdata_dir / "library"
    content_dir = userdata_dir / "content"
    library_file = userdata_dir / "library.json"

    def safe_save_json(path, data, indent=2):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=indent, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

# EPUB Parser v2 package (`dist/app/parser/`)
try:
    from ..parser import (
        BookStyleSheet,
        ChapterContext,
        EMPTY_STYLESHEET,
        REFN_VERSION,
        analyze_book,
        apply_book_passes,
        compact_empty_reader_pages_in_memory,
        decode_xhtml,
        document_name,
        ensure_toc_normalizer_inputs,
        extract_footnote_html,
        filter_reader_spine,
        lookup_note,
        norm_epub_path,
        note_index,
        parse_epub_toc,
        pre_parse_clean,
        remap_page_index,
        run_chapter_pipeline,
        search_pages_text,
        stamp_peek_toc_targets,
    )
except (ImportError, ValueError):
    from parser import (  # type: ignore[no-redef]
        BookStyleSheet,
        ChapterContext,
        EMPTY_STYLESHEET,
        REFN_VERSION,
        analyze_book,
        apply_book_passes,
        compact_empty_reader_pages_in_memory,
        decode_xhtml,
        document_name,
        ensure_toc_normalizer_inputs,
        extract_footnote_html,
        filter_reader_spine,
        lookup_note,
        norm_epub_path,
        note_index,
        parse_epub_toc,
        pre_parse_clean,
        remap_page_index,
        run_chapter_pipeline,
        search_pages_text,
        stamp_peek_toc_targets,
    )


# Per-book SQLite progress & camera layer (`dist/app/logic/progress_db.py`)
try:
    from . import progress_db
except (ImportError, ValueError):
    import progress_db  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Native Engine Bridge (in-process C++ zipstream shared library)
# ---------------------------------------------------------------------------

class ZipStreamNotFoundError(RuntimeError):
    """Raised when `zipstream_single` reports entry not found (`rc == 3`)."""


_peeker_lib = None
_peeker_lock = threading.Lock()


def get_engine_binary() -> Path:
    """Resolve the compiled native zipstream library for the host OS and architecture."""
    engine_dir = Path(__file__).resolve().parent.parent / "engine"
    system = platform.system().lower()
    machine = platform.machine().lower()

    if system == "windows":
        binary = engine_dir / "zipstream-win-x64.dll"
        if not binary.exists():
            binary = engine_dir / "zipstream.dll"
    elif system == "linux":
        binary = engine_dir / "zipstream-linux-x64.so"
        if not binary.exists():
            binary = engine_dir / "zipstream-linux-x64"
    elif system == "darwin":
        if "arm" in machine or "aarch64" in machine:
            binary = engine_dir / "zipstream-darwin-arm64.dylib"
            if not binary.exists():
                binary = engine_dir / "zipstream-darwin-arm64"
        else:
            binary = engine_dir / "zipstream-darwin-x64.dylib"
            if not binary.exists():
                binary = engine_dir / "zipstream-darwin-x64"
    else:
        raise OSError(f"Unsupported OS platform: {system} ({machine})")

    if not binary.exists():
        raise FileNotFoundError(f"Native zipstream library not found: {binary}")
    return binary


def _load_peeker_lib():
    global _peeker_lib
    if _peeker_lib is not None:
        return _peeker_lib
    lib = ctypes.CDLL(os.fspath(get_engine_binary()))
    lib.zipstream_manifest.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.zipstream_manifest.restype = ctypes.c_int
    lib.zipstream_single.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.zipstream_single.restype = ctypes.c_int
    lib.zipstream_stream_html.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.zipstream_stream_html.restype = ctypes.c_int
    lib.zipstream_free.argtypes = [ctypes.c_void_p]
    lib.zipstream_free.restype = None
    _peeker_lib = lib
    return lib


def _path_utf8(epub_path: Path | str) -> bytes:
    if os.name == "nt":
        return os.fspath(epub_path).encode("utf-8")
    return os.fsencode(epub_path)


def source_epub_is_present(epub_path: Path | str | None) -> bool:
    """True when the bound `.epub` still exists as a file at the stored path."""
    if not epub_path:
        return False
    try:
        return Path(epub_path).is_file()
    except OSError:
        return False


def source_epub_mtime(epub_path: Path | str | None) -> int:
    """Integer Unix mtime of the bound `.epub`, or 0 if missing."""
    if not source_epub_is_present(epub_path):
        return 0
    try:
        return int(Path(epub_path).stat().st_mtime)
    except OSError:
        return 0


def source_epub_was_replaced(meta: Optional[Dict[str, Any]]) -> bool:
    """True when the `.epub` mtime no longer matches `info.json` `created_at`."""
    if not meta:
        return False
    mtime = source_epub_mtime(meta.get("source_path") or meta.get("path"))
    if not mtime:
        return False
    return mtime != int(meta.get("created_at") or 0)


def _peeker_call(fn, *args) -> bytes:
    lib = _load_peeker_lib()
    out = ctypes.c_void_p()
    n = ctypes.c_int(0)
    with _peeker_lock:
        rc = fn(*args, ctypes.byref(out), ctypes.byref(n))
        if rc != 0:
            if out.value:
                lib.zipstream_free(out)
            if rc == 3:
                raise ZipStreamNotFoundError("zipstream entry not found (rc=3)")
            raise RuntimeError(f"zipstream returned {rc}")
        try:
            return ctypes.string_at(out, n.value) if n.value else b""
        finally:
            if out.value:
                lib.zipstream_free(out)


def _raw_for_href(raw_htmls: Optional[Dict[str, bytes]], href: str) -> Optional[bytes]:
    """Resolve spine href against streamed HTML map: exact -> CI norm path -> unique basename."""
    if not raw_htmls or not href:
        return None
    if href in raw_htmls:
        return raw_htmls[href]

    target_norm = norm_epub_path(href)
    if target_norm:
        for key, value in raw_htmls.items():
            if norm_epub_path(key) == target_norm:
                return value

    base = posixpath.basename(target_norm or href).lower()
    if base:
        base_hits = [
            value for key, value in raw_htmls.items()
            if posixpath.basename(norm_epub_path(key) or key).lower() == base
        ]
        if len(base_hits) == 1:
            return base_hits[0]
    return None


def call_peeker_manifest(epub_path: Path | str) -> Dict[str, Any]:
    """Call `zipstream_manifest` and return the parsed JSON file inventory."""
    raw = _peeker_call(_load_peeker_lib().zipstream_manifest, _path_utf8(epub_path))
    return json.loads(raw.decode("utf-8"))


def call_peeker_single(epub_path: Path | str, inner_path: str) -> bytes:
    """Call `zipstream_single` and return raw uncompressed bytes."""
    return _peeker_call(
        _load_peeker_lib().zipstream_single,
        _path_utf8(epub_path),
        inner_path.encode("utf-8"),
    )


def call_peeker_stream_html(epub_path: Path | str) -> Dict[str, bytes]:
    """Call `zipstream_stream_html` and unpack `[u32 name_len][name][u32 data_len][data]` frames."""
    raw = _peeker_call(_load_peeker_lib().zipstream_stream_html, _path_utf8(epub_path))
    chapters: Dict[str, bytes] = {}
    offset = 0
    raw_len = len(raw)

    while offset + 8 <= raw_len:
        name_len = struct.unpack_from("<I", raw, offset)[0]
        offset += 4
        if offset + name_len > raw_len:
            break
        name = raw[offset : offset + name_len].decode("utf-8", errors="replace")
        offset += name_len
        if offset + 4 > raw_len:
            break
        data_len = struct.unpack_from("<I", raw, offset)[0]
        offset += 4
        if offset + data_len > raw_len:
            break
        data = raw[offset : offset + data_len]
        offset += data_len
        chapters[name] = data

    return chapters


# ---------------------------------------------------------------------------
# Image Map & Path Resolution Helpers
# ---------------------------------------------------------------------------

def sanitize_image_id(filename: str) -> str:
    """Create a clean URL-safe image ID without extension collisions."""
    clean = posixpath.basename(filename).split("?")[0].split("#")[0]
    safe = re.sub(r'[\\/*?:"<>|]', "", clean.replace("/", "_").replace("\\", "_"))
    return safe or f"img_{uuid.uuid4().hex[:8]}.jpg"


def unique_image_map_id(image_map: Dict[str, str], zip_path: str) -> str:
    safe_name = sanitize_image_id(zip_path)
    existing = image_map.get(safe_name)
    if existing in (None, zip_path):
        return safe_name
    stem, ext = posixpath.splitext(safe_name)
    n = 2
    candidate = f"{stem}_{n}{ext}"
    while candidate in image_map and image_map[candidate] != zip_path:
        n += 1
        candidate = f"{stem}_{n}{ext}"
    return candidate


def resolve_image_map_entry(
    image_map: Dict[str, str],
    needle: str,
) -> Optional[Tuple[str, str]]:
    """Exact image id or zip path first; basename only if exactly one map entry matches."""
    clean = urllib.parse.unquote(str(needle or "")).strip().replace("\\", "/")
    if not clean or not image_map:
        return None
    items = list(image_map.items())
    snapshot = dict(items)
    if clean in snapshot:
        return clean, snapshot[clean]

    lower = clean.lower().lstrip("/")
    lower_base = posixpath.basename(lower)

    id_hits: List[str] = []
    path_hits: List[str] = []
    for img_id, zip_path in items:
        z_norm = str(zip_path or "").replace("\\", "/").lower().lstrip("/")
        if img_id.lower() == lower:
            id_hits.append(img_id)
        if z_norm == lower:
            path_hits.append(img_id)

    if len(id_hits) == 1:
        k = id_hits[0]
        return k, snapshot[k]
    if len(path_hits) == 1:
        k = path_hits[0]
        return k, snapshot[k]

    base_ids: List[str] = []
    for img_id, zip_path in items:
        z_base = posixpath.basename(str(zip_path or "").replace("\\", "/")).lower()
        k_base = posixpath.basename(img_id).lower()
        if z_base == lower_base or k_base == lower_base:
            base_ids.append(img_id)
    unique_ids = list(dict.fromkeys(base_ids))
    if len(unique_ids) == 1:
        k = unique_ids[0]
        return k, snapshot[k]
    return None


def resolve_map_key(keys, needle: str) -> Optional[str]:
    """Exact key, then case-insensitive, then unique basename among mapping keys."""
    clean = urllib.parse.unquote(str(needle or "")).strip()
    if not clean:
        return None
    key_list = list(keys)
    if clean in key_list:
        return clean
    lower = clean.lower()
    ci = [k for k in key_list if k.lower() == lower]
    if len(ci) == 1:
        return ci[0]
    base = posixpath.basename(lower)
    base_hits = [k for k in key_list if posixpath.basename(k).lower() == base]
    unique = list(dict.fromkeys(base_hits))
    if len(unique) == 1:
        return unique[0]
    return None


def _spine_next_has_header(
    spine: List[str],
    idx: int,
    raw_htmls: Optional[Dict[str, bytes]],
) -> bool:
    if not raw_htmls:
        return False
    for lookahead in range(1, 4):
        nxt = idx + lookahead
        if nxt >= len(spine):
            break
        raw = _raw_for_href(raw_htmls, spine[nxt])
        if not raw:
            continue
        low = raw.lower()
        if b"<h1" in low or b"<h2" in low:
            return True
    return False


def _spine_page_index(spine: Optional[List[str]], href_or_file: str) -> int:
    """Resolve href/file to spine index: exact normalized path first, then basename fallback."""
    if not href_or_file or not spine:
        return -1
    target_norm = norm_epub_path(href_or_file)
    if target_norm:
        for idx, item in enumerate(spine):
            if norm_epub_path(item) == target_norm:
                return idx
    base = posixpath.basename(target_norm or str(href_or_file)).lower()
    if not base:
        return -1
    for idx, item in enumerate(spine):
        if posixpath.basename(norm_epub_path(item) or item).lower() == base:
            return idx
    return -1


def load_master_css(epub_path: Optional[str], css_names: Optional[List[str]]) -> str:
    if not epub_path or not css_names:
        return ""
    parts: List[str] = []
    for name in css_names:
        try:
            raw = call_peeker_single(epub_path, name)
            parts.append(decode_xhtml(raw))
        except Exception:
            continue
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 3-Tier Hybrid Memory Model Implementation
# ---------------------------------------------------------------------------

class HybridMemoryManager:
    """
    Manages in-memory book state across three performance tiers:
    - Tier 1: Instant peek of the requested chapter (< 1 ms).
    - Tier 2: Background RAM text buffer for all chapters.
    - Tier 3: On-demand image stream straight from the EPUB container.

    All locking is encapsulated here so routers (`redirect.py`) never reach into `_lock`.
    """

    MAX_ACTIVE_SESSIONS = 4

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active_sessions: Dict[str, Dict[str, Any]] = {}
        self._doc_build_locks: Dict[str, threading.Lock] = {}

    def get_doc_build_lock(self, doc_id: str) -> threading.Lock:
        """Per-book lock serializing concurrent first-open `intercept_manifest` calls."""
        with self._lock:
            lock = self._doc_build_locks.get(doc_id)
            if lock is None:
                lock = threading.Lock()
                self._doc_build_locks[doc_id] = lock
            return lock

    def _evict_inactive_sessions_locked(self, keep_doc_id: str) -> None:
        if len(self._active_sessions) <= self.MAX_ACTIVE_SESSIONS:
            return
        candidates = [
            (s.get("timestamp", 0.0), did)
            for did, s in self._active_sessions.items()
            if did != keep_doc_id and s.get("status") != "buffering"
        ]
        candidates.sort()
        while len(self._active_sessions) > self.MAX_ACTIVE_SESSIONS and candidates:
            _, victim = candidates.pop(0)
            self._active_sessions.pop(victim, None)

    def has_session(self, doc_id: str) -> bool:
        with self._lock:
            return doc_id in self._active_sessions

    def get_session(self, doc_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if session is not None:
                session["timestamp"] = time.time()
            return session

    def get_session_meta(self, doc_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if not session:
                return None
            session["timestamp"] = time.time()
            return session.get("meta")

    def get_public_meta(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return public_book_meta(meta)

    def get_chapter_state(
        self,
        doc_id: str,
        meta: Dict[str, Any],
        index: int,
    ) -> Tuple[int, Optional[str], Optional[str]]:
        """Return `(spine_len, chapter_href, cached_html)` atomically."""
        with self._lock:
            spine = list(meta.get("spine", []) or [])
            session = self._active_sessions.get(doc_id)
            cached_html = session["chapters"].get(index) if session else None
        href = spine[index] if 0 <= index < len(spine) else None
        return len(spine), href, cached_html

    def get_chapter_images(self, meta: Dict[str, Any], index: int) -> List[str]:
        with self._lock:
            return list((meta.get("chapter_images") or {}).get(str(index), []))

    def resolve_book_image(
        self,
        meta: Dict[str, Any],
        image_id: str,
    ) -> Optional[Tuple[str, str]]:
        with self._lock:
            image_map = dict(meta.get("image_map") or {})
        return resolve_image_map_entry(image_map, image_id)

    def is_buffer_complete(self, doc_id: str, meta: Dict[str, Any]) -> bool:
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if not session:
                return False
            spine_len = len(meta.get("spine") or [])
            buffered = len(session.get("chapters") or {})
            status = session.get("status")
        return status == "complete" and (not spine_len or buffered >= spine_len)

    def register_session(self, doc_id: str, meta: dict) -> Dict[str, Any]:
        with self._lock:
            session = {
                "doc_id": doc_id,
                "meta": meta,
                "chapters": {},        # { chapter_index: cleaned_html }
                "images": {},          # { matched_image_id: raw_bytes }
                "raw_htmls": {},       # streamed decompressed chapter bytes
                "status": "ready",     # "ready" -> "buffering" -> "complete"
                "filled_event": threading.Event(),
                "passes_lock": threading.Lock(),
                "timestamp": time.time(),
                "saved_info": book_info_fingerprint(meta) if meta else "",
                "stylesheet": None,
                "inline_css_chunks": [],
                "inline_css_seen": set(),
                "note_index_key": None,
                "note_index": None,
            }
            self._active_sessions[doc_id] = session
            self._evict_inactive_sessions_locked(doc_id)
            return session

    def attach_meta(self, doc_id: str, meta: dict) -> Dict[str, Any]:
        """Populate meta onto an existing empty-meta session, or replace a stale session."""
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if session is None:
                return self.register_session(doc_id, meta)
            existing_meta = session.get("meta")
            if not existing_meta:
                session["meta"] = meta
                session["saved_info"] = book_info_fingerprint(meta) if meta else ""
            elif (
                meta
                and (
                    existing_meta.get("created_at") != meta.get("created_at")
                    or source_epub_was_replaced(existing_meta)
                )
            ):
                return self.register_session(doc_id, meta)
            session["timestamp"] = time.time()
            return session

    def record_chapter_css(self, session: Optional[Dict[str, Any]], inline_css: str) -> None:
        """Record per-chapter inline `<style>` text so whole-book CSS ornament passes see it."""
        if session is None or not inline_css or not inline_css.strip():
            return
        with self._lock:
            seen = session.setdefault("inline_css_seen", set())
            if inline_css not in seen:
                seen.add(inline_css)
                session.setdefault("inline_css_chunks", []).append(inline_css)

    def get_passes_lock(self, session: Dict[str, Any]) -> threading.Lock:
        with self._lock:
            lock = session.get("passes_lock")
            if lock is None:
                lock = threading.Lock()
                session["passes_lock"] = lock
            return lock

    def get_or_build_stylesheet(
        self,
        meta: dict,
        session: Optional[Dict[str, Any]] = None,
    ) -> BookStyleSheet:
        """Load & parse EPUB CSS into `BookStyleSheet` once per book session."""
        if session is None:
            doc_id = str(meta.get("id") or "")
            if doc_id:
                session = self.get_session(doc_id)

        if session is not None:
            with self._lock:
                cached = session.get("stylesheet")
                if cached is not None:
                    return cached

        with self._lock:
            epub_path = meta.get("source_path") or meta.get("path")
            css_names = list(meta.get("css") or [])

        master_css = load_master_css(epub_path, css_names)
        sheet = BookStyleSheet.parse(master_css) if master_css else EMPTY_STYLESHEET
        if session is not None:
            with self._lock:
                if session.get("stylesheet") is None:
                    session["stylesheet"] = sheet
                return session["stylesheet"]
        return sheet

    def get_or_build_note_index(
        self,
        doc_id: str,
        footnotes: Optional[Dict[str, Any]],
        spine: List[str],
    ) -> Dict[str, int]:
        """Cache `note_index(footnotes, spine)` per session instead of rebuilding on every click."""
        notes_count = len((footnotes or {}).get("notes") or [])
        key = (len(spine), notes_count, spine[0] if spine else "", spine[-1] if spine else "")
        session = self.get_session(doc_id)
        if session is not None:
            with self._lock:
                if session.get("note_index_key") == key and session.get("note_index") is not None:
                    return session["note_index"]
        built = note_index(footnotes, spine)
        if session is not None:
            with self._lock:
                session["note_index_key"] = key
                session["note_index"] = built
        return built

    def drop_session(self, doc_id: str) -> None:
        with self._lock:
            self._active_sessions.pop(doc_id, None)
            self._doc_build_locks.pop(doc_id, None)

    def get_cached_image_exact(self, doc_id: str, matched_id: str) -> Optional[bytes]:
        """Exact RAM cache lookup by resolved `matched_id` (no cross-basename collisions)."""
        clean = urllib.parse.unquote(str(matched_id or "")).strip()
        if not clean:
            return None
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if not session or "images" not in session:
                return None
            return session["images"].get(clean)

    def get_cached_image(self, doc_id: str, image_id: str) -> Optional[bytes]:
        """Retrieve cached image bytes (exact match first, then unique-key fallback)."""
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if not session or "images" not in session:
                return None
            clean = urllib.parse.unquote(image_id).strip()
            data = session["images"].get(clean)
            if data is not None:
                return data
            matched_key = resolve_map_key(session["images"].keys(), clean)
            if matched_key is not None:
                return session["images"].get(matched_key)
        return None

    def cache_image(self, doc_id: str, image_id: str, data: bytes) -> None:
        """Cache decompressed image bytes in RAM (bounded LRU/FIFO at 100 entries)."""
        with self._lock:
            session = self._active_sessions.get(doc_id)
            if not session:
                session = self.register_session(doc_id, {})
            if "images" not in session:
                session["images"] = {}
            if len(session["images"]) >= 100:
                first_k = next(iter(session["images"]))
                session["images"].pop(first_k, None)
            clean = urllib.parse.unquote(image_id).strip()
            session["images"][clean] = data

    def _register_chapter_image(self, meta: dict, resolved_path: str) -> Tuple[str, str]:
        with self._lock:
            image_map = meta.setdefault("image_map", {})
            matched = resolve_image_map_entry(image_map, resolved_path)
            if not matched:
                matched = resolve_image_map_entry(image_map, posixpath.basename(resolved_path))
            if matched:
                return matched
            matched_id = unique_image_map_id(image_map, resolved_path)
            image_map[matched_id] = resolved_path
            return matched_id, resolved_path

    # --- Tier 1: Instant Active Chapter Peek ---
    def get_or_intercept_chapter(
        self,
        doc_id: str,
        chapter_idx: int,
        raw_bytes: bytes,
        meta: dict,
    ) -> str:
        """Return chapter HTML from RAM immediately, or normalize on-the-fly and cache."""
        session = self.attach_meta(doc_id, meta)

        with self._lock:
            cached_html = session["chapters"].get(chapter_idx)
            if cached_html is not None:
                return cached_html
            spine = list(meta.get("spine", []) or [])
            raw_htmls = dict(session.get("raw_htmls") or {})

        chapter_href = (
            spine[chapter_idx] if 0 <= chapter_idx < len(spine) else f"chapter_{chapter_idx}.xhtml"
        )
        cleaned_html, chapter_images = self._run_chapter_pipeline(
            raw_bytes,
            chapter_href,
            meta,
            next_has_header=_spine_next_has_header(spine, chapter_idx, raw_htmls),
            session=session,
        )

        with self._lock:
            is_current = self._active_sessions.get(doc_id) is session
            cur_spine = list(meta.get("spine", []) or [])
            if is_current:
                if session.get("book_passes"):
                    # Whole-book finalization already completed; never overwrite finalized HTML
                    # with pre-pass chapter HTML. Return the finalized chapter at its current index.
                    target_idx = (
                        chapter_idx
                        if 0 <= chapter_idx < len(cur_spine) and cur_spine[chapter_idx] == chapter_href
                        else next((i for i, h in enumerate(cur_spine) if h == chapter_href), -1)
                    )
                    if target_idx >= 0 and target_idx in session["chapters"]:
                        return session["chapters"][target_idx]
                else:
                    target_idx = (
                        chapter_idx
                        if 0 <= chapter_idx < len(cur_spine) and cur_spine[chapter_idx] == chapter_href
                        else next((i for i, h in enumerate(cur_spine) if h == chapter_href), -1)
                    )
                    if target_idx >= 0:
                        session["chapters"][target_idx] = cleaned_html
                        meta.setdefault("chapter_images", {})[str(target_idx)] = [
                            img_id for img_id, _ in chapter_images
                        ]
            epub_path = meta.get("source_path") or meta.get("path")

        if epub_path and chapter_images:
            for img_id, zip_path in chapter_images:
                if self.get_cached_image_exact(doc_id, img_id) is None:
                    try:
                        img_bytes = call_peeker_single(epub_path, zip_path)
                        self.cache_image(doc_id, img_id, img_bytes)
                    except Exception as e:
                        print(f"[RAM Image Cache] Failed preloading {img_id}: {e}")

        return cleaned_html

    def get_raw_chapter_bytes(
        self,
        doc_id: str,
        meta: dict,
        chapter_idx: int,
    ) -> Optional[bytes]:
        """Return streamed raw chapter bytes if Tier 2 / manifest already decompressed them."""
        session = self.get_session(doc_id)
        if not session:
            return None
        with self._lock:
            spine = list(
                (meta.get("spine") if meta else (session.get("meta") or {}).get("spine")) or []
            )
            raw_htmls = dict(session.get("raw_htmls") or {})
        if not (0 <= chapter_idx < len(spine)):
            return None
        return _raw_for_href(raw_htmls, spine[chapter_idx])

    def wait_for_text_buffer(self, doc_id: str, timeout: float = 120.0) -> bool:
        """Block until the background RAM buffer + book passes finish or `timeout` elapses."""
        session = self.get_session(doc_id)
        if not session:
            return False
        with self._lock:
            status = session.get("status")
            passes_done = bool(session.get("book_passes"))
            event = session.get("filled_event")
        if status == "complete" and passes_done:
            return True
        if event is None:
            return False
        return bool(event.wait(timeout=timeout))

    def get_buffer_status(self, doc_id: str) -> Dict[str, Any]:
        """Tier 2 RAM fill progress. Progress math waits until `ready=True` (post-finalization)."""
        session = self.get_session(doc_id)
        if not session:
            return {"status": "missing", "buffered": 0, "total": 0, "ready": False}
        with self._lock:
            status = session.get("status") or "ready"
            buffered = len(session.get("chapters") or {})
            spine_len = len((session.get("meta") or {}).get("spine") or [])
            passes_done = bool(session.get("book_passes"))
        ready = status == "complete" and passes_done
        return {
            "status": "complete" if ready else status,
            "buffered": buffered,
            "total": spine_len,
            "ready": ready,
        }

    def _fetch_image_bytes(
        self,
        doc_id: str,
        epub_path: Optional[str],
        img_id: str,
        zip_path: str,
    ) -> Optional[bytes]:
        cached = self.get_cached_image_exact(doc_id, img_id)
        if cached is not None:
            return cached
        if not epub_path or not zip_path:
            return None
        try:
            data = call_peeker_single(epub_path, zip_path)
            self.cache_image(doc_id, img_id, data)
            return data
        except Exception:
            return None

    # --- Unified Whole-Book Finalizer (Tier 2 Worker + synthesize_full_content) ---
    def finalize_book_session(
        self,
        doc_id: str,
        meta: Dict[str, Any],
        session: Dict[str, Any],
    ) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, Any], Dict[str, str], str]:
        """Run whole-book passes, post-pass compaction, TOC binding, and conditional `info.json` save.

        Idempotent under `passes_lock` so Tier 2 worker and `synthesize_full_content`
        always produce identical pages, compacted indices, and TOC targets.
        """
        passes_lock = self.get_passes_lock(session)
        with passes_lock:
            with self._lock:
                passes_done = bool(session.get("book_passes"))
                spine = list(meta.get("spine") or [])
                pages = [
                    session["chapters"].get(i, "<p>[Missing Chapter]</p>")
                    for i in range(len(spine))
                ]
                epub_path = meta.get("source_path") or meta.get("path")
                image_map_snapshot = dict(meta.get("image_map") or {})

            if not passes_done and pages:
                stylesheet = self.get_or_build_stylesheet(meta, session=session)
                with self._lock:
                    inline_chunks = list(session.get("inline_css_chunks") or [])
                extra_orn_sheet = (
                    BookStyleSheet.parse("\n".join(inline_chunks)) if inline_chunks else None
                )

                def _fetch_img(img_id: str, zip_path: str) -> Optional[bytes]:
                    return self._fetch_image_bytes(doc_id, epub_path, img_id, zip_path)

                pages = apply_book_passes(
                    pages=pages,
                    stylesheet=stylesheet,
                    image_map=image_map_snapshot,
                    doc_id=doc_id,
                    resolve_image=resolve_image_map_entry,
                    fetch_image_bytes=_fetch_img,
                    extra_ornament_sheet=extra_orn_sheet,
                )

            compaction: Optional[Tuple[Dict[int, int], List[int]]] = None
            with self._lock:
                is_current = self._active_sessions.get(doc_id) is session
                if not passes_done and len(pages) == len(meta.get("spine") or []):
                    for idx, page_html in enumerate(pages):
                        session["chapters"][idx] = page_html

                compaction = compact_empty_reader_pages_in_memory(meta, session["chapters"])
                if compaction is not None:
                    session["note_index_key"] = None
                    session["note_index"] = None

                cur_spine = list(meta.get("spine") or [])
                pages = [
                    session["chapters"].get(i, "<p>[Missing Chapter]</p>")
                    for i in range(len(cur_spine))
                ]
                toc_snapshot = [dict(item) for item in (meta.get("toc_map") or [])]

            # Persist remapped progress/camera indices OUTSIDE `self._lock`, ONLY if book still exists & session is active.
            if compaction is not None and doc_id and is_current and book_info_path(doc_id).exists():
                spine_to_page, kept = compaction
                try:
                    # Ensure lazy migration from legacy progress.json if needed, then remap atomically.
                    load_book_progress(doc_id)
                    progress_db.remap_page_indices(
                        book_progress_db_path(doc_id),
                        doc_id,
                        lambda old_p: remap_page_index(old_p, spine_to_page, kept),
                        allow_shelf=True,
                    )
                except Exception:
                    pass

            toc_map = stamp_peek_toc_targets(pages, toc_snapshot)

            with self._lock:
                is_current = self._active_sessions.get(doc_id) is session
                meta["toc_map"] = toc_map
                session["meta"] = meta
                session["book_passes"] = True
                if len(session["chapters"]) >= len(meta.get("spine") or []):
                    session["status"] = "complete"
                    session["raw_htmls"] = {}
                    event = session.get("filled_event")
                    if event is not None:
                        event.set()
                fingerprint = book_info_fingerprint(meta)
                needs_save = is_current and (fingerprint != session.get("saved_info"))
                info_snapshot = copy.deepcopy(stored_book_info(meta)) if needs_save else None
                public_meta = copy.deepcopy(public_book_meta(meta))
                final_image_map = dict(meta.get("image_map") or {})
                language = meta.get("language", "en")

            if needs_save and info_snapshot is not None and book_info_path(doc_id).exists():
                try:
                    with self._lock:
                        still_current = self._active_sessions.get(doc_id) is session
                    if still_current and book_info_path(doc_id).exists():
                        save_book_info(doc_id, info_snapshot)
                        with self._lock:
                            session["saved_info"] = fingerprint
                except Exception as e:
                    print(f"[Memories] Failed to persist peek maps for {doc_id}: {e}")

            return pages, toc_map, public_meta, final_image_map, language

    # --- Tier 2: Background Text Buffer Preloader ---
    def start_background_text_buffer(
        self,
        doc_id: str,
        meta: dict,
        peeker_caller_fn: Any,
    ) -> None:
        """Spawn background worker to buffer all remaining chapters into RAM."""
        session = self.attach_meta(doc_id, meta)

        with self._lock:
            if session["status"] in ("buffering", "complete"):
                return
            session["status"] = "buffering"
            event = session.get("filled_event")
            if event is None:
                event = threading.Event()
                session["filled_event"] = event
            else:
                event.clear()

        def worker() -> None:
            with self._lock:
                epub_path = meta.get("source_path") or meta.get("path")
                spine = list(meta.get("spine", []) or [])
                event = session.get("filled_event")

            try:
                if not source_epub_is_present(epub_path):
                    with self._lock:
                        session["status"] = "missing"
                    print(f"[Tier 2] Book missing from path: {epub_path}")
                    return

                with self._lock:
                    all_raw_htmls = dict(session.get("raw_htmls") or {})
                if not all_raw_htmls:
                    all_raw_htmls = peeker_caller_fn(epub_path, mode="html")
                    with self._lock:
                        session["raw_htmls"] = all_raw_htmls

                for idx, href in enumerate(spine):
                    with self._lock:
                        if idx in session["chapters"]:
                            continue

                    raw_bytes = _raw_for_href(all_raw_htmls, href)
                    if raw_bytes is None:
                        try:
                            raw_bytes = call_peeker_single(epub_path, href)
                        except Exception:
                            raw_bytes = None
                    if raw_bytes is not None:
                        page_html, _ = self._run_chapter_pipeline(
                            raw_bytes,
                            href,
                            meta,
                            next_has_header=_spine_next_has_header(spine, idx, all_raw_htmls),
                            session=session,
                        )
                        with self._lock:
                            session["chapters"][idx] = page_html
                    elif source_epub_is_present(epub_path):
                        with self._lock:
                            session["chapters"][idx] = "<p>[Missing Chapter]</p>"

                self.finalize_book_session(doc_id, meta, session)
            except Exception as e:
                with self._lock:
                    session["status"] = "error"
                print(f"[Tier 2 Error] Failed to buffer text chapters into RAM: {e}")
            finally:
                if event is not None:
                    event.set()

        threading.Thread(target=worker, daemon=True, name=f"buffer-{doc_id[:8]}").start()

    # --- In-Memory Chapter Pipeline (delegates to `app/parser/chapter_pipeline.py`) ---
    def _run_chapter_pipeline(
        self,
        raw_bytes: bytes,
        chapter_href: str,
        meta: dict,
        next_has_header: bool = False,
        session: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, List[Tuple[str, str]]]:
        """Run the 10-stage DOM-first EPUB chapter pipeline completely in memory."""
        with self._lock:
            doc_id = str(meta.get("id") or "")
            epub_path = meta.get("source_path") or meta.get("path")
            titles, rich = ensure_toc_normalizer_inputs(meta)
            known_toc_titles = set(titles)
            rich_toc_map = dict(rich)
            chapter_ops = (meta.get("refn_ops") or {}).get(document_name(chapter_href))

        stylesheet = self.get_or_build_stylesheet(meta, session=session)
        ctx = ChapterContext(
            doc_id=doc_id,
            chapter_href=chapter_href,
            stylesheet=stylesheet,
            known_toc_titles=known_toc_titles,
            rich_toc_map=rich_toc_map,
            chapter_ops=chapter_ops,
            next_has_header=next_has_header,
            register_image=lambda resolved: self._register_chapter_image(meta, resolved),
            fetch_image_bytes=(
                (lambda img_id, zip_path: self._fetch_image_bytes(doc_id, epub_path, img_id, zip_path))
                if epub_path
                else None
            ),
            on_chapter_css=lambda css_txt: self.record_chapter_css(session, css_txt),
        )
        return run_chapter_pipeline(raw_bytes, ctx)

    # --- Fast In-Memory Global Search (Powered by Tier 2 Buffer) ---
    def search_in_memory(
        self,
        doc_id: str,
        query: str,
        match_case: bool = False,
        whole_word: bool = False,
    ) -> List[Dict[str, Any]]:
        session = self.get_session(doc_id)
        if not session or not query.strip():
            return []
        with self._lock:
            chapters = sorted(session["chapters"].items())
        return search_pages_text(
            chapters,
            query,
            match_case=match_case,
            whole_word=whole_word,
        )

    # --- Cross-Chapter Footnote Resolver (Powered by Tier 2 Buffer) ---
    def resolve_footnote_with_page(
        self,
        doc_id: str,
        target_file: str,
        target_anchor: str,
    ) -> Tuple[Optional[str], int]:
        """Look up footnote definition from cached note_index, then RAM chapter HTML."""
        session = self.get_session(doc_id)
        if not session:
            return None, -1

        with self._lock:
            meta = session.get("meta") or {}
            spine = list(meta.get("spine") or [])
            footnotes = copy.deepcopy(meta.get("footnotes"))
            epub_path = meta.get("source_path") or meta.get("path")

        clean_anchor = urllib.parse.unquote(str(target_anchor or "")).lstrip("#").strip()
        idx_map = self.get_or_build_note_index(doc_id, footnotes, spine)
        note = lookup_note(footnotes, spine, idx_map, target_file, clean_anchor)

        target_page_idx = note.get("page", -1) if note else _spine_page_index(spine, target_file)
        if target_page_idx < 0:
            return None, -1

        with self._lock:
            page_html = session["chapters"].get(target_page_idx)
        if not page_html and target_page_idx < len(spine):
            raw_bytes = self.get_raw_chapter_bytes(doc_id, meta, target_page_idx)
            if raw_bytes is None and source_epub_is_present(epub_path):
                try:
                    raw_bytes = call_peeker_single(epub_path, spine[target_page_idx])
                except Exception:
                    raw_bytes = None
            if raw_bytes is not None:
                page_html = self.get_or_intercept_chapter(doc_id, target_page_idx, raw_bytes, meta)
        if not page_html:
            return None, -1

        jump_id = (note["ids"][0] if note and note.get("ids") else None) or clean_anchor
        fn_html = extract_footnote_html(page_html, jump_id)
        if fn_html is None:
            return None, -1
        return fn_html, target_page_idx

    def resolve_footnote(self, doc_id: str, target_file: str, target_anchor: str) -> Optional[str]:
        footnote_html, _ = self.resolve_footnote_with_page(doc_id, target_file, target_anchor)
        return footnote_html


# Global Hybrid Memory Manager Singleton
memory_manager = HybridMemoryManager()


# ---------------------------------------------------------------------------
# Peek sidecars: userdata/library/<doc_id>/info.json + progress.db
# PDF / legacy sidecars: userdata/metadata/<doc_id>/info.json + progress.db
# ---------------------------------------------------------------------------

def book_sidecar_dir(doc_id: str) -> Path:
    return library_dir / str(doc_id)


def book_info_path(doc_id: str) -> Path:
    return book_sidecar_dir(doc_id) / "info.json"


def book_progress_db_path(doc_id: str) -> Path:
    return progress_db.db_path_for(book_sidecar_dir(doc_id))


def pdf_sidecar_dir(doc_id: str) -> Path:
    return metadata_dir / str(doc_id)


def pdf_info_path(doc_id: str) -> Path:
    return pdf_sidecar_dir(doc_id) / "info.json"


def pdf_progress_db_path(doc_id: str) -> Path:
    return progress_db.db_path_for(pdf_sidecar_dir(doc_id))


def delete_peek_sidecar(doc_id: str) -> None:
    """Remove `userdata/library/<id>/` (info + progress) and drop the RAM session."""
    progress_db.remove_sidecar_dir(book_sidecar_dir(doc_id))
    leftover_meta = metadata_dir / f"{doc_id}.json"
    if leftover_meta.exists():
        leftover_meta.unlink(missing_ok=True)
    memory_manager.drop_session(doc_id)


def delete_pdf_sidecar(doc_id: str) -> None:
    """Remove `userdata/metadata/<id>/` (PDF/legacy info + progress)."""
    progress_db.remove_sidecar_dir(pdf_sidecar_dir(doc_id))


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_book_info(doc_id: str) -> Optional[Dict[str, Any]]:
    return _read_json_file(book_info_path(doc_id))


def save_book_info(doc_id: str, info: Dict[str, Any]) -> None:
    path = book_info_path(doc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_save_json(path, stored_book_info(info), indent=2)


def load_book_progress(doc_id: str) -> Optional[Dict[str, Any]]:
    return progress_db.load_progress(book_progress_db_path(doc_id), doc_id, allow_shelf=True)


def load_book_camera(doc_id: str) -> Optional[Dict[str, Any]]:
    return progress_db.load_camera(book_progress_db_path(doc_id))


def empty_book_progress(doc_id: str) -> Dict[str, Any]:
    return {
        "id": doc_id,
        "currentPage": 0,
        "lastSentenceId": None,
        "lastSentenceIndex": 0,
        "disable_br": False,
        "current_page": 0,
        "total_pages": 1,
        "progress_percent": 0,
    }


def _progress_int(src: Dict[str, Any], *keys: str, default: int = 0) -> int:
    for key in keys:
        if src.get(key) is None:
            continue
        try:
            return int(src.get(key) or 0)
        except (TypeError, ValueError):
            continue
    return default


normalize_shelf_status = progress_db.normalize_shelf_status


def sidecar_kind(doc_id: str) -> Optional[str]:
    if is_peek_book(doc_id):
        return "peek"
    if is_pdf_sidecar_book(doc_id):
        return "pdf"
    return None


def progress_db_for(doc_id: str, kind: Optional[str] = None) -> Path:
    resolved = kind or sidecar_kind(doc_id) or "peek"
    if resolved == "pdf":
        return pdf_progress_db_path(doc_id)
    return book_progress_db_path(doc_id)


def save_book_progress(
    doc_id: str,
    entry: Dict[str, Any],
    kind: Optional[str] = None,
    preserve_mtime: bool = False,
    require_parent: bool = False,
) -> None:
    resolved = kind or sidecar_kind(doc_id) or "peek"
    db_path = progress_db_for(doc_id, resolved)
    progress_db.upsert_progress(
        db_path,
        doc_id,
        entry,
        allow_shelf=(resolved == "peek"),
        touch_accessed=not preserve_mtime,
        require_parent=require_parent,
    )


def save_book_camera(
    doc_id: str,
    payload: Dict[str, Any],
    kind: Optional[str] = None,
    touch_accessed: bool = True,
    require_parent: bool = False,
) -> Dict[str, Any]:
    resolved = kind or sidecar_kind(doc_id) or "peek"
    db_path = progress_db_for(doc_id, resolved)
    return progress_db.upsert_camera(
        db_path,
        payload,
        touch_accessed=touch_accessed,
        require_parent=require_parent,
    )


def touch_book_accessed(
    doc_id: str,
    ts_ms: Optional[int] = None,
    kind: Optional[str] = None,
    require_parent: bool = False,
) -> int:
    resolved = kind or sidecar_kind(doc_id) or "peek"
    db_path = progress_db_for(doc_id, resolved)
    return progress_db.touch_last_accessed(
        db_path,
        doc_id,
        ts_ms=ts_ms,
        allow_shelf=(resolved == "peek"),
        require_parent=require_parent,
    )


def set_book_shelf_status(doc_id: str, status: str) -> Dict[str, Any]:
    """Set KOReader shelf status. `reading` clears the key; `hold`/`finished` are stored."""
    progress_db.update_shelf_status(book_progress_db_path(doc_id), doc_id, status)
    item = peek_catalog_item(doc_id)
    if not item:
        raise FileNotFoundError(doc_id)
    return item


def is_peek_book(doc_id: str) -> bool:
    return book_info_path(doc_id).exists()


def is_pdf_sidecar_book(doc_id: str) -> bool:
    return pdf_info_path(doc_id).exists()


def load_pdf_info(doc_id: str) -> Optional[Dict[str, Any]]:
    return _read_json_file(pdf_info_path(doc_id))


def save_pdf_info(doc_id: str, info: Dict[str, Any]) -> None:
    path = pdf_info_path(doc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_save_json(path, info, indent=2)


def load_pdf_progress(doc_id: str) -> Optional[Dict[str, Any]]:
    return progress_db.load_progress(pdf_progress_db_path(doc_id), doc_id, allow_shelf=False)


def load_pdf_camera(doc_id: str) -> Optional[Dict[str, Any]]:
    return progress_db.load_camera(pdf_progress_db_path(doc_id))


def load_any_progress(doc_id: str) -> Optional[Dict[str, Any]]:
    if is_peek_book(doc_id):
        return load_book_progress(doc_id)
    if is_pdf_sidecar_book(doc_id):
        return load_pdf_progress(doc_id)
    return None


def load_any_camera(doc_id: str) -> Optional[Dict[str, Any]]:
    if is_peek_book(doc_id):
        return load_book_camera(doc_id)
    if is_pdf_sidecar_book(doc_id):
        return load_pdf_camera(doc_id)
    return None


def get_peek_source_path(doc_id: str) -> Optional[str]:
    info = load_book_info(doc_id)
    if not info:
        return None
    return info.get("source_path") or info.get("path")


def _normalize_fs_path_key(raw_path: str) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    try:
        resolved = str(Path(text).resolve())
    except OSError:
        resolved = text
    return os.path.normcase(os.path.normpath(resolved))


def find_peek_id_by_path(epub_path: str) -> Optional[str]:
    target_key = _normalize_fs_path_key(epub_path)
    if not target_key or not library_dir.exists():
        return None
    try:
        for folder in library_dir.iterdir():
            if not folder.is_dir():
                continue
            info = _read_json_file(folder / "info.json")
            if not info:
                continue
            stored = str(info.get("source_path") or info.get("path") or "")
            if stored and _normalize_fs_path_key(stored) == target_key:
                return folder.name
    except Exception:
        return None
    return None


def overlay_catalog_item(row: Dict[str, Any]) -> Dict[str, Any]:
    doc_id = str(row.get("id") or "")
    if not doc_id:
        return row
    info = load_book_info(doc_id)
    if not info:
        return row
    progress = load_book_progress(doc_id) or empty_book_progress(doc_id)
    merged = dict(row)
    merged["id"] = doc_id
    merged["fileName"] = row.get("fileName") or info.get("fileName")
    merged["title"] = row.get("title") or info.get("title")
    merged["source_path"] = info.get("source_path") or info.get("path")
    merged["path"] = info.get("path") or info.get("source_path")
    merged["is_peek"] = True
    merged["bookType"] = "epub"
    if info.get("language"):
        merged["language"] = info.get("language")
    merged["currentPage"] = progress.get("currentPage", 0)
    display_total = progress.get("total_pages")
    try:
        display_total = int(display_total) if display_total is not None else 0
    except (TypeError, ValueError):
        display_total = 0
    merged["totalPages"] = display_total if display_total > 1 else 1
    merged["total_pages"] = merged["totalPages"]
    if progress.get("current_page") is not None:
        merged["current_page"] = progress.get("current_page")
    if progress.get("progress_percent") is not None:
        merged["progress_percent"] = progress.get("progress_percent")
    merged["lastSentenceId"] = progress.get("lastSentenceId")
    merged["lastSentenceIndex"] = progress.get("lastSentenceIndex", 0)
    merged["disable_br"] = bool(progress.get("disable_br"))
    merged["shelf_status"] = normalize_shelf_status(progress.get("shelf_status")) or "reading"
    merged["lastAccessed"] = int(progress.get("lastAccessed") or 0)
    merged["camera"] = load_book_camera(doc_id)
    return merged


def peek_catalog_item(doc_id: str) -> Optional[Dict[str, Any]]:
    info = load_book_info(doc_id)
    if not info:
        return None
    return overlay_catalog_item({
        "id": doc_id,
        "fileName": info.get("fileName") or info.get("title"),
        "title": info.get("title") or info.get("fileName"),
    })


def list_peek_catalog() -> List[Dict[str, Any]]:
    if not library_dir.exists():
        return []
    items: List[Dict[str, Any]] = []
    try:
        entries = list(library_dir.iterdir())
    except Exception:
        return items
    for folder in entries:
        if not folder.is_dir():
            continue
        try:
            item = peek_catalog_item(folder.name)
            if item:
                items.append(item)
        except Exception as exc:
            print(f"[LIBRARY] Skipping unreadable peek book {folder.name}: {exc}")
    return items


def _normalize_legacy_book_type(value: Any) -> Optional[str]:
    kind = str(value or "").strip().lower()
    if kind in ("pdf", "epub"):
        return kind
    return None


def split_pdf_sidecar_row(
    row: Dict[str, Any],
    doc_id: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    total_pages = _progress_int(row, "totalPages", "total_pages", default=1)
    info: Dict[str, Any] = {
        "id": doc_id,
        "fileName": row.get("fileName") or row.get("title") or doc_id,
        "title": row.get("title") or row.get("fileName") or doc_id,
        "bookType": _normalize_legacy_book_type(row.get("bookType")) or "pdf",
        "totalPages": total_pages if total_pages > 0 else 1,
    }
    if row.get("language"):
        info["language"] = row.get("language")
    progress = {
        "id": doc_id,
        "currentPage": row.get("currentPage"),
        "lastSentenceId": row.get("lastSentenceId"),
        "lastSentenceIndex": row.get("lastSentenceIndex"),
        "lastAccessed": row.get("lastAccessed"),
        "disable_br": row.get("disable_br"),
        "current_page": row.get("current_page"),
        "total_pages": row.get("total_pages") if row.get("total_pages") is not None else total_pages,
        "progress_percent": row.get("progress_percent"),
    }
    return info, progress


def upsert_pdf_sidecar(row: Dict[str, Any]) -> Dict[str, Any]:
    doc_id = str(row.get("id") or "")
    if not doc_id:
        raise ValueError("missing book id")
    existing = load_pdf_info(doc_id) or {}
    merged_row = {**existing, **row, "id": doc_id}
    info, progress = split_pdf_sidecar_row(merged_row, doc_id)
    save_pdf_info(doc_id, info)
    save_book_progress(doc_id, progress, kind="pdf")
    return pdf_catalog_item(doc_id) or overlay_pdf_catalog_item(info)


def overlay_pdf_catalog_item(row: Dict[str, Any]) -> Dict[str, Any]:
    doc_id = str(row.get("id") or "")
    if not doc_id:
        return row
    info = load_pdf_info(doc_id)
    if not info:
        return row
    progress = load_pdf_progress(doc_id) or empty_book_progress(doc_id)
    merged: Dict[str, Any] = {
        "id": doc_id,
        "fileName": info.get("fileName") or row.get("fileName") or info.get("title"),
        "title": info.get("title") or info.get("fileName") or row.get("title"),
        "bookType": info.get("bookType") or row.get("bookType") or "pdf",
        "is_peek": False,
    }
    if info.get("language"):
        merged["language"] = info.get("language")
    info_total = _progress_int(info, "totalPages", "total_pages", default=0)
    prog_total = _progress_int(progress, "total_pages", "totalPages", default=0)
    merged["totalPages"] = info_total or prog_total or 1
    merged["total_pages"] = prog_total or merged["totalPages"]
    merged["currentPage"] = progress.get("currentPage", 0)
    if progress.get("current_page") is not None:
        merged["current_page"] = progress.get("current_page")
    if progress.get("progress_percent") is not None:
        merged["progress_percent"] = progress.get("progress_percent")
    merged["lastSentenceId"] = progress.get("lastSentenceId")
    merged["lastSentenceIndex"] = progress.get("lastSentenceIndex", 0)
    merged["disable_br"] = bool(progress.get("disable_br"))
    merged["lastAccessed"] = int(progress.get("lastAccessed") or 0)
    merged["camera"] = load_pdf_camera(doc_id)
    return merged


def pdf_catalog_item(doc_id: str) -> Optional[Dict[str, Any]]:
    if is_peek_book(doc_id):
        return None
    info = load_pdf_info(doc_id)
    if not info:
        return None
    return overlay_pdf_catalog_item({"id": doc_id, "fileName": info.get("fileName")})


def list_pdf_catalog() -> List[Dict[str, Any]]:
    if not metadata_dir.exists():
        return []
    items: List[Dict[str, Any]] = []
    try:
        entries = list(metadata_dir.iterdir())
    except Exception:
        return items
    for folder in entries:
        if not folder.is_dir():
            continue
        try:
            item = pdf_catalog_item(folder.name)
            if item:
                items.append(item)
        except Exception as exc:
            print(f"[LIBRARY] Skipping unreadable PDF sidecar {folder.name}: {exc}")
    return items


def _load_catalog() -> List[Dict[str, Any]]:
    if not library_file.exists():
        return []
    try:
        with open(library_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_catalog(books: List[Dict[str, Any]]) -> None:
    safe_save_json(library_file, books, indent=2)


def migrate_peek_sidecars() -> None:
    """Move leftover `metadata/*.json` files into `userdata/library/<id>/info.json`."""
    library_dir.mkdir(parents=True, exist_ok=True)
    books = _load_catalog()
    by_id = {str(row.get("id")): row for row in books if row.get("id")}

    if metadata_dir.exists():
        for meta_file in list(metadata_dir.glob("*.json")):
            doc_id = meta_file.stem
            dest = book_info_path(doc_id)
            if dest.exists():
                try:
                    meta_file.unlink()
                except OSError:
                    pass
                continue
            info = _read_json_file(meta_file)
            if not info:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                meta_file.replace(dest)
            except OSError:
                try:
                    safe_save_json(dest, info, indent=2)
                    meta_file.unlink()
                except OSError as exc:
                    print(f"[LIBRARY] Failed moving metadata for {doc_id}: {exc}")
                    continue
            row = by_id.get(doc_id) or {}
            if not book_progress_db_path(doc_id).exists():
                if not progress_db.migrate_sidecar_json(book_sidecar_dir(doc_id), doc_id, allow_shelf=True):
                    save_book_progress(doc_id, row)

    for row in books:
        doc_id = str(row.get("id") or "")
        if not doc_id:
            continue
        if book_info_path(doc_id).exists() or row.get("source_path") or row.get("path"):
            if book_info_path(doc_id).exists() and not book_progress_db_path(doc_id).exists():
                if not progress_db.migrate_sidecar_json(book_sidecar_dir(doc_id), doc_id, allow_shelf=True):
                    save_book_progress(doc_id, row)


def retire_library_json() -> None:
    """Delete `userdata/library.json` once every catalog row has a sidecar folder."""
    if not library_file.exists():
        return
    books = _load_catalog()
    pending: List[Dict[str, Any]] = []
    for row in books:
        if not isinstance(row, dict):
            continue
        doc_id = str(row.get("id") or "")
        if not doc_id:
            continue
        if is_peek_book(doc_id) or is_pdf_sidecar_book(doc_id):
            continue
        pending.append(row)
    if pending:
        print(f"[LIBRARY] Keeping library.json: {len(pending)} row(s) failed sidecar migrate")
        _save_catalog(pending)
        return
    try:
        library_file.unlink()
        print("[LIBRARY] Deleted userdata/library.json after sidecar migration")
    except OSError as exc:
        print(f"[LIBRARY] Failed deleting library.json: {exc}")


def migrate_pdf_sidecars() -> None:
    """Split leftover `library.json` PDF/legacy rows into `metadata/<id>/info.json + progress.db`."""
    metadata_dir.mkdir(parents=True, exist_ok=True)
    books = _load_catalog()
    for row in books:
        if not isinstance(row, dict):
            continue
        doc_id = str(row.get("id") or "")
        if not doc_id or is_peek_book(doc_id):
            continue
        if row.get("source_path") or row.get("path"):
            continue
        try:
            if not is_pdf_sidecar_book(doc_id):
                upsert_pdf_sidecar(row)
            elif not pdf_progress_db_path(doc_id).exists():
                if not progress_db.migrate_sidecar_json(pdf_sidecar_dir(doc_id), doc_id, allow_shelf=False):
                    _, progress = split_pdf_sidecar_row(row, doc_id)
                    save_book_progress(doc_id, progress, kind="pdf")
        except Exception as exc:
            print(f"[LIBRARY] Failed migrating PDF sidecar for {doc_id}: {exc}")
    retire_library_json()


def delete_library_book(doc_id: str) -> bool:
    """Remove peek sidecar, PDF sidecar, and extracted content under `userdata/content/<id>/`."""
    found = is_peek_book(doc_id) or is_pdf_sidecar_book(doc_id)
    book_dir = content_dir / doc_id
    if book_dir.exists():
        found = True
        shutil.rmtree(book_dir, ignore_errors=True)
    for ext in [".json", ".pdf", ".epub"]:
        file_path = content_dir / f"{doc_id}{ext}"
        if file_path.exists():
            found = True
            try:
                file_path.unlink()
            except Exception:
                pass
    delete_peek_sidecar(doc_id)
    delete_pdf_sidecar(doc_id)
    return found


# ---------------------------------------------------------------------------
# Master Manifest Interceptor ("Save Only What We Plan")
# ---------------------------------------------------------------------------

_DERIVED_META_KEYS = ("known_toc_titles", "rich_toc_map")
_PRIVATE_META_KEYS = ("refn_ops",)


def stored_book_info(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in meta.items() if key not in _DERIVED_META_KEYS}


def book_info_fingerprint(meta: Dict[str, Any]) -> str:
    return json.dumps(stored_book_info(meta), sort_keys=True, ensure_ascii=False)


def public_book_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    hidden = _DERIVED_META_KEYS + _PRIVATE_META_KEYS
    return copy.deepcopy({key: value for key, value in meta.items() if key not in hidden})


def meta_maps_need_rebuild(meta: Optional[Dict[str, Any]]) -> bool:
    """Rebuild only when a stored map is missing or written by an older parser/detector version."""
    if not meta or not meta.get("reader_pages_filtered"):
        return True
    if not isinstance(meta.get("chapter_images"), dict) or not isinstance(meta.get("toc_map"), list):
        return True
    footnotes = meta.get("footnotes")
    if not isinstance(footnotes, dict) or footnotes.get("v") != REFN_VERSION:
        return True
    return not isinstance(meta.get("refn_ops"), dict)


_IMG_SRC_RE = re.compile(
    r'<(?:img|image)\b[^>]*(?:src|href|xlink:href)=["\']([^"\']+)["\']',
    re.I,
)


def _chapter_image_ids(
    raw: Optional[bytes],
    chapter_href: str,
    image_map: Dict[str, str],
) -> List[str]:
    """Extract resolved `image_map` IDs referenced in raw chapter HTML."""
    if not raw:
        return []
    html_dir = posixpath.dirname(chapter_href)
    found: List[str] = []
    seen = set()
    for m in _IMG_SRC_RE.findall(decode_xhtml(raw)):
        raw_ref = m.strip()
        if not raw_ref or raw_ref.lower().startswith(("data:", "http://", "https://")):
            continue
        ref = urllib.parse.unquote(raw_ref.split("#", 1)[0].split("?", 1)[0].strip()).strip()
        if not ref:
            continue
        if ref.startswith("/"):
            resolved = posixpath.normpath(ref).lstrip("/")
        else:
            resolved = posixpath.normpath(posixpath.join(html_dir, ref)).lstrip("/")
        matched = resolve_image_map_entry(image_map, resolved) or resolve_image_map_entry(
            image_map, posixpath.basename(resolved)
        )
        img_id = matched[0] if matched else sanitize_image_id(resolved)
        if img_id and img_id not in seen:
            found.append(img_id)
            seen.add(img_id)
    return found


def _read_toc_markup(
    cpp_manifest: Dict[str, Any],
    htmls: Dict[str, bytes],
    epub_path: Path,
) -> str:
    toc_file = cpp_manifest.get("toc_file", "")
    if not toc_file:
        return ""
    raw = _raw_for_href(htmls, toc_file)
    if raw is not None:
        return decode_xhtml(raw)
    try:
        return decode_xhtml(call_peeker_single(epub_path, toc_file))
    except Exception:
        return ""


def intercept_manifest(
    cpp_manifest: Dict[str, Any],
    epub_path: Path,
    doc_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build `userdata/library/<doc_id>/info.json` from C++ manifest + one HTML stream."""
    doc_id = doc_id or str(uuid.uuid4())
    epub_path = Path(epub_path).resolve()

    image_map: Dict[str, str] = {}
    for img_path in cpp_manifest.get("images", []):
        image_map[unique_image_map_id(image_map, img_path)] = img_path

    spine = list(cpp_manifest.get("spine", []) or [])
    htmls: Dict[str, bytes] = {}
    if epub_path.exists() and spine:
        try:
            htmls = call_peeker_stream_html(epub_path)
        except Exception as e:
            print(f"[Peeker] HTML stream error during manifest interception: {e}")

    spine = filter_reader_spine(spine, htmls, _raw_for_href)
    toc_map = parse_epub_toc(
        {**cpp_manifest, "spine": spine},
        _read_toc_markup(cpp_manifest, htmls, epub_path),
    )

    try:
        footnotes, refn_ops = analyze_book(htmls, spine, pre_parse_clean)
    except Exception as e:
        print(f"[Memories] Note analysis failed: {e}")
        footnotes, refn_ops = {"v": REFN_VERSION, "notes": []}, {}

    metadata = {
        "id": doc_id,
        "source_path": str(epub_path),
        "path": str(epub_path),
        "fileName": epub_path.stem,
        "title": cpp_manifest.get("title") or epub_path.stem,
        "language": cpp_manifest.get("language", "en"),
        "total_pages": len(spine),
        "totalPages": len(spine),
        "spine": spine,
        "image_map": image_map,
        "chapter_images": {
            str(idx): _chapter_image_ids(_raw_for_href(htmls, href), href, image_map)
            for idx, href in enumerate(spine)
        },
        "toc_map": toc_map,
        "footnotes": footnotes,
        "refn_ops": refn_ops,
        "css": list(cpp_manifest.get("css") or []),
        "reader_pages_filtered": True,
        "bookType": "epub",
        "is_peek": True,
        "created_at": source_epub_mtime(epub_path) or int(time.time()),
    }

    save_book_info(doc_id, metadata)
    if not book_progress_db_path(doc_id).exists():
        if not progress_db.migrate_sidecar_json(book_sidecar_dir(doc_id), doc_id, allow_shelf=True):
            save_book_progress(doc_id, empty_book_progress(doc_id))

    session = memory_manager.register_session(doc_id, metadata)
    if htmls:
        with memory_manager._lock:
            session["raw_htmls"] = htmls

    return metadata


def intercept_chapter(
    raw_bytes: bytes,
    chapter_href: str,
    meta: dict,
    chapter_idx: int,
    doc_id: Optional[str] = None,
) -> str:
    """In-memory DOM-first normalization for a single chapter (caches in RAM when `doc_id` set)."""
    if doc_id is not None:
        return memory_manager.get_or_intercept_chapter(
            doc_id=doc_id,
            chapter_idx=chapter_idx,
            raw_bytes=raw_bytes,
            meta=meta,
        )
    href = chapter_href or f"chapter_{chapter_idx}.xhtml"
    cleaned_html, _ = memory_manager._run_chapter_pipeline(raw_bytes, href, meta)
    return cleaned_html


# ---------------------------------------------------------------------------
# Backward-Compatible Full Content Synthesizer
# ---------------------------------------------------------------------------

def synthesize_full_content(
    doc_id: str,
    meta: Dict[str, Any],
    peeker_caller_fn: Any,
) -> Dict[str, Any]:
    """Synthesize `{ pages, toc_map, metadata, image_map }` completely in RAM."""
    session = memory_manager.attach_meta(doc_id, meta)

    with memory_manager._lock:
        spine = list(meta.get("spine", []) or [])
        buffered_count = len(session["chapters"])
        status = session.get("status")
        epub_path = meta.get("source_path") or meta.get("path")

    if buffered_count < len(spine) and not source_epub_is_present(epub_path):
        raise FileNotFoundError("Book missing from path")

    # Join in-flight Tier 2 worker instead of decompressing twice.
    if buffered_count < len(spine):
        if status != "buffering":
            memory_manager.start_background_text_buffer(doc_id, meta, peeker_caller_fn)
        memory_manager.wait_for_text_buffer(doc_id, timeout=120.0)
        with memory_manager._lock:
            spine = list(meta.get("spine", []) or [])
            buffered_count = len(session["chapters"])
            status = session.get("status")

    if status == "missing" or (
        buffered_count < len(spine) and not source_epub_is_present(epub_path)
    ):
        raise FileNotFoundError("Book missing from path")

    if buffered_count < len(spine):
        # Worker timed out or errored: fill remaining chapters synchronously on this thread.
        with memory_manager._lock:
            all_raw_htmls = dict(session.get("raw_htmls") or {})
        if len(all_raw_htmls) < len(spine):
            all_raw_htmls = peeker_caller_fn(epub_path, mode="html")
            with memory_manager._lock:
                session["raw_htmls"] = all_raw_htmls
        for idx, href in enumerate(spine):
            with memory_manager._lock:
                if idx in session["chapters"]:
                    continue
            raw_bytes = _raw_for_href(all_raw_htmls, href)
            if raw_bytes is None and epub_path:
                try:
                    raw_bytes = call_peeker_single(epub_path, href)
                except Exception:
                    raw_bytes = None
            if raw_bytes is not None:
                cleaned, ch_imgs = memory_manager._run_chapter_pipeline(
                    raw_bytes,
                    href,
                    meta,
                    next_has_header=_spine_next_has_header(spine, idx, all_raw_htmls),
                    session=session,
                )
                with memory_manager._lock:
                    session["chapters"][idx] = cleaned

                if (idx == 0 or idx == meta.get("currentPage", 0)) and ch_imgs and epub_path:
                    for img_id, zip_path in ch_imgs:
                        if memory_manager.get_cached_image_exact(doc_id, img_id) is None:
                            try:
                                img_bytes = call_peeker_single(epub_path, zip_path)
                                memory_manager.cache_image(doc_id, img_id, img_bytes)
                            except Exception:
                                pass
            elif source_epub_is_present(epub_path):
                with memory_manager._lock:
                    session["chapters"][idx] = "<p>[Missing Chapter]</p>"

    pages, toc_map, public_meta, image_map_snapshot, language = (
        memory_manager.finalize_book_session(doc_id, meta, session)
    )

    return {
        "id": doc_id,
        "pages": pages,
        "toc_map": toc_map,
        "metadata": public_meta,
        "image_map": image_map_snapshot,
        "smart_start_page": 0,
        "language": language,
        "bookType": "epub",
        "is_peek": True,
    }
