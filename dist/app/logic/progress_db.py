"""
Per-Book SQLite Progress & Camera Store (`progress_db.py`)
----------------------------------------------------------
Lightweight, thread-safe stdlib `sqlite3` persistence layer for per-book
`progress.db` sidecars living right beside `info.json`:

- EPUB peek books:   `userdata/library/<doc_id>/progress.db`
- PDF / legacy books: `userdata/metadata/<doc_id>/progress.db`

Windows lock safety guarantees:
- Always configures `PRAGMA journal_mode=DELETE;`, `PRAGMA synchronous=NORMAL;`,
  and `PRAGMA busy_timeout=5000;` so no lingering `-wal` / `-shm` sidecar files
  remain on disk.
- NEVER keeps long-lived open `sqlite3.Connection` handles: every operation
  opens, executes/commits, and closes inside `finally:`, guarded by a per-path
  `threading.Lock`.
- Maintains a thread-safe in-memory cache `_cache` keyed by normalized DB path
  so repeated `GET /api/library` calls perform zero disk I/O after first load.
  Updates cache on every write and evicts (under the per-path lock) before
  book deletion (`shutil.rmtree`).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

_CREATE_PROGRESS_SQL = """
CREATE TABLE IF NOT EXISTS progress (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    current_page_idx    INTEGER NOT NULL DEFAULT 0,
    last_sentence_id    TEXT,
    last_sentence_index INTEGER NOT NULL DEFAULT 0,
    current_page        INTEGER NOT NULL DEFAULT 0,
    total_pages         INTEGER NOT NULL DEFAULT 1,
    progress_percent    INTEGER NOT NULL DEFAULT 0,
    disable_br          INTEGER NOT NULL DEFAULT 0,
    shelf_status        TEXT,
    last_accessed       INTEGER NOT NULL DEFAULT 0,
    updated_at          INTEGER NOT NULL DEFAULT 0
);
"""

_CREATE_CAMERA_SQL = """
CREATE TABLE IF NOT EXISTS camera (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    focused             INTEGER NOT NULL DEFAULT 1,
    page_index          INTEGER NOT NULL DEFAULT 0,
    href                TEXT,
    block_id            TEXT,
    char_start          INTEGER NOT NULL DEFAULT 0,
    char_end            INTEGER NOT NULL DEFAULT 0,
    sentence_id         TEXT,
    unit_index          INTEGER NOT NULL DEFAULT 0,
    scroll_ratio        REAL NOT NULL DEFAULT 0.0,
    updated_at          INTEGER NOT NULL DEFAULT 0
);
"""

_locks_guard = threading.Lock()
_path_locks: Dict[str, threading.Lock] = {}

_cache_lock = threading.Lock()
_cache: Dict[str, Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]] = {}


def db_path_for(sidecar_dir: Path) -> Path:
    """Return `<sidecar_dir>/progress.db`."""
    return Path(sidecar_dir) / "progress.db"


def _cache_key(db_path: Path) -> str:
    p = Path(db_path)
    try:
        resolved = str(p.resolve())
    except OSError:
        resolved = os.path.abspath(str(p))
    return os.path.normcase(os.path.normpath(resolved))


def _lock_for(db_path: Path) -> Tuple[str, threading.Lock]:
    key = _cache_key(db_path)
    with _locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
        return key, lock


def _now_ms() -> int:
    return int(time.time() * 1000)


def _to_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_ts_ms(value: Any, fallback: int) -> int:
    if value is None:
        return fallback
    try:
        ts = int(value)
        return ts if ts > 0 else fallback
    except (TypeError, ValueError):
        return fallback


def normalize_shelf_status(value: Any) -> Optional[str]:
    """KOReader-style shelf: only hold/finished are stored; reading is the idle default."""
    raw = str(value or "").strip().lower().replace("_", " ")
    if raw in ("hold", "on hold"):
        return "hold"
    if raw in ("finished", "finish"):
        return "finished"
    return None


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
    except Exception:
        conn.close()
        raise
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_PROGRESS_SQL)
    conn.execute(_CREATE_CAMERA_SQL)


def _row_to_progress(row: Optional[sqlite3.Row], doc_id: str) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    total_pages = _to_int(row["total_pages"], 1)
    if total_pages <= 0:
        total_pages = 1
    out: Dict[str, Any] = {
        "id": doc_id,
        "currentPage": _to_int(row["current_page_idx"], 0),
        "lastSentenceId": row["last_sentence_id"],
        "lastSentenceIndex": _to_int(row["last_sentence_index"], 0),
        "disable_br": bool(row["disable_br"]),
        "current_page": _to_int(row["current_page"], 0),
        "total_pages": total_pages,
        "progress_percent": _to_int(row["progress_percent"], 0),
        "lastAccessed": _to_int(row["last_accessed"], 0),
    }
    shelf = normalize_shelf_status(row["shelf_status"])
    if shelf:
        out["shelf_status"] = shelf
    return out


def _row_to_camera(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {
        "focused": bool(row["focused"]),
        "pageIndex": _to_int(row["page_index"], 0),
        "href": row["href"],
        "blockId": row["block_id"],
        "start": _to_int(row["char_start"], 0),
        "end": _to_int(row["char_end"], 0),
        "sentenceId": row["sentence_id"],
        "unitIndex": _to_int(row["unit_index"], 0),
        "scrollRatio": _to_float(row["scroll_ratio"], 0.0),
        "updatedAt": _to_int(row["updated_at"], 0),
    }


def _format_progress(
    prog: Optional[Dict[str, Any]],
    doc_id: str,
    *,
    allow_shelf: bool,
) -> Optional[Dict[str, Any]]:
    if prog is None:
        return None
    out = dict(prog)
    out["id"] = doc_id
    if allow_shelf:
        shelf = normalize_shelf_status(out.get("shelf_status"))
        if shelf:
            out["shelf_status"] = shelf
        else:
            out.pop("shelf_status", None)
    else:
        out.pop("shelf_status", None)
    return out


def _read_both_rows(
    conn: sqlite3.Connection,
    doc_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    prog_row = None
    cam_row = None
    try:
        prog_row = conn.execute("SELECT * FROM progress WHERE id = 1").fetchone()
    except sqlite3.Error:
        prog_row = None
    try:
        cam_row = conn.execute("SELECT * FROM camera WHERE id = 1").fetchone()
    except sqlite3.Error:
        cam_row = None
    return _row_to_progress(prog_row, doc_id), _row_to_camera(cam_row)


def _set_cache(
    key: str,
    prog: Optional[Dict[str, Any]],
    cam: Optional[Dict[str, Any]],
) -> None:
    with _cache_lock:
        _cache[key] = (
            dict(prog) if prog is not None else None,
            dict(cam) if cam is not None else None,
        )


def evict_cache(db_path: Path) -> None:
    """Wait for any in-flight DB op on `db_path` to close and evict its RAM cache entry."""
    key, lock = _lock_for(db_path)
    with lock:
        with _cache_lock:
            _cache.pop(key, None)


def remove_sidecar_dir(sidecar_dir: Path) -> None:
    """Evict RAM cache and delete `sidecar_dir` while holding the per-DB path lock."""
    sidecar_dir = Path(sidecar_dir)
    db_path = db_path_for(sidecar_dir)
    key, lock = _lock_for(db_path)
    with lock:
        with _cache_lock:
            _cache.pop(key, None)
        if sidecar_dir.exists() and sidecar_dir.is_dir():
            shutil.rmtree(sidecar_dir, ignore_errors=True)


def _migrate_sidecar_json_locked(
    sidecar_dir: Path,
    db_path: Path,
    key: str,
    doc_id: str,
    *,
    allow_shelf: bool,
) -> bool:
    """Migrate `<sidecar_dir>/progress.json` -> `progress.db` while holding per-path lock."""
    if db_path.exists():
        return False

    progress_json = sidecar_dir / "progress.json"
    if not progress_json.exists() or not progress_json.is_file():
        return False

    try:
        with open(progress_json, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return False
    except Exception:
        return False

    try:
        mtime_ms = int(progress_json.stat().st_mtime * 1000)
    except OSError:
        mtime_ms = 0

    current_page_idx = _to_int(data.get("currentPage"), 0)
    raw_sid = data.get("lastSentenceId")
    last_sentence_id = str(raw_sid) if raw_sid is not None else None
    last_sentence_index = _to_int(data.get("lastSentenceIndex"), 0)
    current_page = _to_int(data.get("current_page"), 0)
    raw_total = data.get("total_pages")
    if raw_total is None:
        raw_total = data.get("totalPages")
    total_pages = _to_int(raw_total, 1)
    if total_pages <= 0:
        total_pages = 1
    progress_percent = _to_int(data.get("progress_percent"), 0)
    disable_br = 1 if data.get("disable_br") else 0
    shelf_status = normalize_shelf_status(data.get("shelf_status")) if allow_shelf else None
    last_accessed = mtime_ms
    updated_at = mtime_ms or _now_ms()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(db_path)
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO progress (
                    id, current_page_idx, last_sentence_id, last_sentence_index,
                    current_page, total_pages, progress_percent, disable_br,
                    shelf_status, last_accessed, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    current_page_idx    = excluded.current_page_idx,
                    last_sentence_id    = excluded.last_sentence_id,
                    last_sentence_index = excluded.last_sentence_index,
                    current_page        = excluded.current_page,
                    total_pages         = excluded.total_pages,
                    progress_percent    = excluded.progress_percent,
                    disable_br          = excluded.disable_br,
                    shelf_status        = excluded.shelf_status,
                    last_accessed       = excluded.last_accessed,
                    updated_at          = excluded.updated_at
                """,
                (
                    current_page_idx,
                    last_sentence_id,
                    last_sentence_index,
                    current_page,
                    total_pages,
                    progress_percent,
                    disable_br,
                    shelf_status,
                    last_accessed,
                    updated_at,
                ),
            )
            prog, cam = _read_both_rows(conn, doc_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    _set_cache(key, prog, cam)
    return True


def migrate_sidecar_json(
    sidecar_dir: Path,
    doc_id: str,
    *,
    allow_shelf: bool,
) -> bool:
    """Idempotently migrate `<sidecar_dir>/progress.json` into `progress.db` (leaves JSON intact)."""
    sidecar_dir = Path(sidecar_dir)
    db_path = db_path_for(sidecar_dir)
    key, lock = _lock_for(db_path)
    with lock:
        return _migrate_sidecar_json_locked(
            sidecar_dir,
            db_path,
            key,
            doc_id,
            allow_shelf=allow_shelf,
        )


def migrate_all_json_progress(library_dir: Path, metadata_dir: Path) -> int:
    """Scan `library_dir/*` and `metadata_dir/*`, migrating any legacy `progress.json` to SQLite."""
    migrated = 0
    for base_dir, allow_shelf in ((Path(library_dir), True), (Path(metadata_dir), False)):
        if not base_dir.exists() or not base_dir.is_dir():
            continue
        try:
            entries = list(base_dir.iterdir())
        except OSError:
            continue
        for folder in entries:
            if not folder.is_dir():
                continue
            try:
                if migrate_sidecar_json(folder, folder.name, allow_shelf=allow_shelf):
                    migrated += 1
            except Exception as exc:
                print(f"[ProgressDB] Failed migrating {folder.name}: {exc}")
    if migrated:
        print(f"[ProgressDB] Migrated {migrated} book(s) from progress.json to progress.db")
    return migrated


def _is_corrupt_db_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return False
    return (
        "not a database" in msg
        or "malformed" in msg
        or "corrupt" in msg
        or "disk image" in msg
        or (isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError))
    )


def _quarantine_corrupt_db_locked(
    db_path: Path,
    key: str,
    doc_id: str,
    *,
    allow_shelf: bool,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Move a corrupt `progress.db` aside and recover from sibling `progress.json` if present."""
    with _cache_lock:
        _cache.pop(key, None)
    if db_path.exists():
        corrupt_path = db_path.with_name(f"{db_path.name}.corrupt.{_now_ms()}")
        try:
            db_path.replace(corrupt_path)
            print(f"[ProgressDB] Quarantined corrupt DB -> {corrupt_path.name}")
        except OSError:
            try:
                db_path.unlink(missing_ok=True)
            except OSError:
                pass
    if _migrate_sidecar_json_locked(
        db_path.parent,
        db_path,
        key,
        doc_id,
        allow_shelf=allow_shelf,
    ):
        _, prog, cam = _cached_pair(key)
        return prog, cam
    _set_cache(key, None, None)
    return None, None


def _open_write_conn_locked(
    db_path: Path,
    key: str,
    doc_id: str,
    *,
    allow_shelf: bool,
) -> sqlite3.Connection:
    """Open `db_path` for writing, recovering once from file corruption."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        conn = None
        try:
            conn = _connect(db_path)
            _ensure_schema(conn)
            return conn
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if attempt == 0 and _is_corrupt_db_error(exc):
                print(f"[ProgressDB] Recovering corrupt DB on write {db_path}: {exc}")
                _quarantine_corrupt_db_locked(db_path, key, doc_id, allow_shelf=allow_shelf)
                continue
            raise
    raise sqlite3.DatabaseError(f"Unable to open {db_path}")


def load_progress(
    db_path: Path,
    doc_id: str,
    *,
    allow_shelf: bool = True,
) -> Optional[Dict[str, Any]]:
    """Load progress dict from RAM cache or SQLite (with lazy migration from sibling `progress.json`)."""
    db_path = Path(db_path)
    key = _cache_key(db_path)
    with _cache_lock:
        if key in _cache:
            prog, _ = _cache[key]
            return _format_progress(prog, doc_id, allow_shelf=allow_shelf)

    key, lock = _lock_for(db_path)
    with lock:
        with _cache_lock:
            if key in _cache:
                prog, _ = _cache[key]
                return _format_progress(prog, doc_id, allow_shelf=allow_shelf)

        if not db_path.exists():
            migrated = _migrate_sidecar_json_locked(
                db_path.parent,
                db_path,
                key,
                doc_id,
                allow_shelf=allow_shelf,
            )
            if migrated:
                with _cache_lock:
                    prog, _ = _cache.get(key, (None, None))
                return _format_progress(prog, doc_id, allow_shelf=allow_shelf)
            _set_cache(key, None, None)
            return None

        try:
            conn = _connect(db_path)
            try:
                prog, cam = _read_both_rows(conn, doc_id)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            print(f"[ProgressDB] Corrupt or unreadable DB {db_path}: {exc}")
            if _is_corrupt_db_error(exc):
                prog, _ = _quarantine_corrupt_db_locked(
                    db_path, key, doc_id, allow_shelf=allow_shelf
                )
                return _format_progress(prog, doc_id, allow_shelf=allow_shelf)
            return None

        _set_cache(key, prog, cam)
        return _format_progress(prog, doc_id, allow_shelf=allow_shelf)


def load_camera(db_path: Path) -> Optional[Dict[str, Any]]:
    """Load camera dict from RAM cache or SQLite (None if no camera row exists)."""
    db_path = Path(db_path)
    key = _cache_key(db_path)
    with _cache_lock:
        if key in _cache:
            _, cam = _cache[key]
            return dict(cam) if cam is not None else None

    key, lock = _lock_for(db_path)
    with lock:
        with _cache_lock:
            if key in _cache:
                _, cam = _cache[key]
                return dict(cam) if cam is not None else None

        if not db_path.exists():
            # Do not poison cache if a sibling progress.json still awaits lazy migration.
            if not (db_path.parent / "progress.json").exists():
                _set_cache(key, None, None)
            return None

        try:
            conn = _connect(db_path)
            try:
                prog, cam = _read_both_rows(conn, db_path.parent.name)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            print(f"[ProgressDB] Corrupt or unreadable DB {db_path}: {exc}")
            if _is_corrupt_db_error(exc):
                _, cam = _quarantine_corrupt_db_locked(
                    db_path, key, db_path.parent.name, allow_shelf=True
                )
                return dict(cam) if cam is not None else None
            return None

        _set_cache(key, prog, cam)
        return dict(cam) if cam is not None else None


def _cached_pair(key: str) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    with _cache_lock:
        if key in _cache:
            prog, cam = _cache[key]
            return True, (dict(prog) if prog is not None else None), (dict(cam) if cam is not None else None)
    return False, None, None


def _ensure_loaded_locked(
    db_path: Path,
    key: str,
    doc_id: str,
    *,
    allow_shelf: bool,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Return `(prog, cam)` from RAM cache or SQLite while holding per-path lock."""
    hit, prog, cam = _cached_pair(key)
    if hit and (prog is not None or cam is not None or not db_path.exists()):
        return prog, cam
    if not db_path.exists():
        _migrate_sidecar_json_locked(
            db_path.parent,
            db_path,
            key,
            doc_id,
            allow_shelf=allow_shelf,
        )
        hit, prog, cam = _cached_pair(key)
        if hit:
            return prog, cam
        return None, None
    try:
        conn = _connect(db_path)
        try:
            prog, cam = _read_both_rows(conn, doc_id)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"[ProgressDB] Corrupt or unreadable DB {db_path}: {exc}")
        if _is_corrupt_db_error(exc):
            return _quarantine_corrupt_db_locked(
                db_path, key, doc_id, allow_shelf=allow_shelf
            )
        return None, None
    _set_cache(key, prog, cam)
    return prog, cam


def upsert_progress(
    db_path: Path,
    doc_id: str,
    entry: Dict[str, Any],
    *,
    allow_shelf: bool = True,
    touch_accessed: bool = True,
    require_parent: bool = False,
) -> Dict[str, Any]:
    """Update only changed columns in the single-row `progress` table; 0 DB writes on no-op."""
    db_path = Path(db_path)
    src = entry or {}
    key, lock = _lock_for(db_path)
    with lock:
        if require_parent and not db_path.parent.exists():
            return {}
        cached_prog, cached_cam = _ensure_loaded_locked(
            db_path, key, doc_id, allow_shelf=allow_shelf
        )

        def _pick_int(*keys: str, existing_key: str, default: int = 0) -> int:
            for k in keys:
                if src.get(k) is not None:
                    return _to_int(src.get(k), default)
            if cached_prog is not None and cached_prog.get(existing_key) is not None:
                return _to_int(cached_prog.get(existing_key), default)
            return default

        current_page_idx = _pick_int("currentPage", "current_page_idx", existing_key="currentPage", default=0)

        if "lastSentenceId" in src:
            raw_sid = src.get("lastSentenceId")
            last_sentence_id = str(raw_sid) if raw_sid is not None else None
        elif cached_prog is not None:
            last_sentence_id = cached_prog.get("lastSentenceId")
        else:
            last_sentence_id = None

        last_sentence_index = _pick_int("lastSentenceIndex", existing_key="lastSentenceIndex", default=0)
        current_page = _pick_int("current_page", existing_key="current_page", default=0)
        total_pages = _pick_int("total_pages", "totalPages", existing_key="total_pages", default=1)
        if total_pages <= 0:
            total_pages = 1
        progress_percent = _pick_int("progress_percent", existing_key="progress_percent", default=0)

        if src.get("disable_br") is not None:
            disable_br = 1 if src.get("disable_br") else 0
        elif cached_prog is not None:
            disable_br = 1 if cached_prog.get("disable_br") else 0
        else:
            disable_br = 0

        if allow_shelf:
            if "shelf_status" in src:
                shelf_status = normalize_shelf_status(src.get("shelf_status"))
            elif cached_prog is not None:
                shelf_status = normalize_shelf_status(cached_prog.get("shelf_status"))
            else:
                shelf_status = None
        else:
            shelf_status = None

        now_ms = _now_ms()
        prev_accessed = _to_int(cached_prog.get("lastAccessed"), 0) if cached_prog is not None else 0
        if touch_accessed:
            last_accessed = _to_ts_ms(src.get("lastAccessed"), now_ms)
        else:
            last_accessed = prev_accessed

        # Fast-path zero-write check when row already exists on disk & in cache.
        changed_cols: Dict[str, Any] = {}
        if cached_prog is not None and db_path.exists():
            col_pairs = (
                ("current_page_idx", current_page_idx, _to_int(cached_prog.get("currentPage"), 0)),
                ("last_sentence_id", last_sentence_id, cached_prog.get("lastSentenceId")),
                ("last_sentence_index", last_sentence_index, _to_int(cached_prog.get("lastSentenceIndex"), 0)),
                ("current_page", current_page, _to_int(cached_prog.get("current_page"), 0)),
                ("total_pages", total_pages, _to_int(cached_prog.get("total_pages"), 1)),
                ("progress_percent", progress_percent, _to_int(cached_prog.get("progress_percent"), 0)),
                ("disable_br", disable_br, 1 if cached_prog.get("disable_br") else 0),
                ("shelf_status", shelf_status, normalize_shelf_status(cached_prog.get("shelf_status")) if allow_shelf else None),
            )
            for col_name, new_val, old_val in col_pairs:
                if new_val != old_val:
                    changed_cols[col_name] = new_val

            if not changed_cols:
                # Bump last_accessed only when an explicit newer open timestamp is passed.
                explicit_ts = _to_ts_ms(src.get("lastAccessed"), 0) if (touch_accessed and src.get("lastAccessed") is not None) else 0
                if not (explicit_ts > prev_accessed):
                    return _format_progress(cached_prog, doc_id, allow_shelf=allow_shelf) or {}
                changed_cols["last_accessed"] = explicit_ts
            elif touch_accessed and last_accessed != prev_accessed:
                changed_cols["last_accessed"] = last_accessed

        conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=allow_shelf)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if cached_prog is not None and changed_cols:
                    changed_cols["updated_at"] = now_ms
                    set_clause = ", ".join(f"{col} = ?" for col in changed_cols)
                    params = list(changed_cols.values())
                    cur = conn.execute(f"UPDATE progress SET {set_clause} WHERE id = 1", params)
                    if cur.rowcount == 0:
                        conn.execute(
                            """
                            INSERT INTO progress (
                                id, current_page_idx, last_sentence_id, last_sentence_index,
                                current_page, total_pages, progress_percent, disable_br,
                                shelf_status, last_accessed, updated_at
                            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                current_page_idx,
                                last_sentence_id,
                                last_sentence_index,
                                current_page,
                                total_pages,
                                progress_percent,
                                disable_br,
                                shelf_status,
                                last_accessed,
                                now_ms,
                            ),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO progress (
                            id, current_page_idx, last_sentence_id, last_sentence_index,
                            current_page, total_pages, progress_percent, disable_br,
                            shelf_status, last_accessed, updated_at
                        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            current_page_idx    = excluded.current_page_idx,
                            last_sentence_id    = excluded.last_sentence_id,
                            last_sentence_index = excluded.last_sentence_index,
                            current_page        = excluded.current_page,
                            total_pages         = excluded.total_pages,
                            progress_percent    = excluded.progress_percent,
                            disable_br          = excluded.disable_br,
                            shelf_status        = excluded.shelf_status,
                            last_accessed       = excluded.last_accessed,
                            updated_at          = excluded.updated_at
                        """,
                        (
                            current_page_idx,
                            last_sentence_id,
                            last_sentence_index,
                            current_page,
                            total_pages,
                            progress_percent,
                            disable_br,
                            shelf_status,
                            last_accessed,
                            now_ms,
                        ),
                    )
                prog, cam = _read_both_rows(conn, doc_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        _set_cache(key, prog, cam)
        return _format_progress(prog, doc_id, allow_shelf=allow_shelf) or {}


def touch_last_accessed(
    db_path: Path,
    doc_id: str,
    ts_ms: Optional[int] = None,
    *,
    allow_shelf: bool = True,
    require_parent: bool = False,
) -> int:
    """Bump ONLY `last_accessed` + `updated_at` without touching reading position or sentence IDs."""
    db_path = Path(db_path)
    key, lock = _lock_for(db_path)
    with lock:
        if require_parent and not db_path.parent.exists():
            return 0
        cached_prog, _ = _ensure_loaded_locked(db_path, key, doc_id, allow_shelf=allow_shelf)
        now_ms = _now_ms()
        target_ms = _to_ts_ms(ts_ms, now_ms)
        prev_accessed = _to_int(cached_prog.get("lastAccessed"), 0) if cached_prog is not None else 0
        if cached_prog is not None and db_path.exists() and prev_accessed >= target_ms:
            return prev_accessed

        conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=allow_shelf)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO progress (id, last_accessed, updated_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        last_accessed = MAX(last_accessed, excluded.last_accessed),
                        updated_at    = excluded.updated_at
                    """,
                    (target_ms, now_ms),
                )
                prog, cam = _read_both_rows(conn, doc_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        _set_cache(key, prog, cam)
        return _to_int(prog.get("lastAccessed"), target_ms) if prog is not None else target_ms


def update_shelf_status(
    db_path: Path,
    doc_id: str,
    status: Optional[str],
) -> Dict[str, Any]:
    """Update ONLY `shelf_status` and `updated_at` without touching `last_accessed`; 0 DB writes on no-op."""
    db_path = Path(db_path)
    shelf = normalize_shelf_status(status)
    key, lock = _lock_for(db_path)
    with lock:
        cached_prog, _ = _ensure_loaded_locked(db_path, key, doc_id, allow_shelf=True)
        if cached_prog is not None and db_path.exists():
            if normalize_shelf_status(cached_prog.get("shelf_status")) == shelf:
                return _format_progress(cached_prog, doc_id, allow_shelf=True) or {}

        conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_ms = _now_ms()
                conn.execute(
                    """
                    INSERT INTO progress (id, shelf_status, updated_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        shelf_status = excluded.shelf_status,
                        updated_at   = excluded.updated_at
                    """,
                    (shelf, now_ms),
                )
                prog, cam = _read_both_rows(conn, doc_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        _set_cache(key, prog, cam)
        return _format_progress(prog, doc_id, allow_shelf=True) or {}


def upsert_camera(
    db_path: Path,
    payload: Dict[str, Any],
    *,
    touch_accessed: bool = True,
    require_parent: bool = False,
) -> Dict[str, Any]:
    """Update only changed columns in the single-row `camera` table; 0 DB writes on no-op."""
    db_path = Path(db_path)
    src = payload or {}
    doc_id = db_path.parent.name
    key, lock = _lock_for(db_path)
    with lock:
        if require_parent and not db_path.parent.exists():
            return {}
        cached_prog, cached_cam = _ensure_loaded_locked(
            db_path, key, doc_id, allow_shelf=True
        )

        focused = bool(src.get("focused"))
        now_ms = _now_ms()

        # Fast-path zero-write check for `focused=True`.
        if focused:
            if cached_cam is not None and db_path.exists() and bool(cached_cam.get("focused")) is True:
                return dict(cached_cam)
            conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=True)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO camera (id, focused, updated_at)
                        VALUES (1, 1, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            focused    = 1,
                            updated_at = excluded.updated_at
                        """,
                        (now_ms,),
                    )
                    if touch_accessed and cached_prog is not None:
                        bump_ms = _to_ts_ms(src.get("lastAccessed"), now_ms)
                        prev_accessed = _to_int(cached_prog.get("lastAccessed"), 0)
                        if bump_ms > prev_accessed:
                            conn.execute(
                                """
                                UPDATE progress
                                SET last_accessed = MAX(last_accessed, ?)
                                WHERE id = 1
                                """,
                                (bump_ms,),
                            )
                    prog, cam = _read_both_rows(conn, doc_id)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
            _set_cache(key, prog, cam)
            return dict(cam) if cam is not None else {}

        page_index = _to_int(src.get("pageIndex"), 0)
        raw_href = src.get("href")
        href = str(raw_href) if raw_href is not None else None
        raw_block = src.get("blockId")
        block_id = str(raw_block) if raw_block is not None else None
        char_start = _to_int(src.get("start"), 0)
        char_end = _to_int(src.get("end"), 0)
        raw_sid = src.get("sentenceId")
        sentence_id = str(raw_sid) if raw_sid is not None else None
        unit_index = _to_int(src.get("unitIndex"), 0)
        scroll_ratio = round(_to_float(src.get("scrollRatio"), 0.0), 4)

        changed_cols: Dict[str, Any] = {}
        if cached_cam is not None and db_path.exists():
            col_pairs = (
                ("focused", 0, 1 if cached_cam.get("focused") else 0),
                ("page_index", page_index, _to_int(cached_cam.get("pageIndex"), 0)),
                ("href", href, cached_cam.get("href")),
                ("block_id", block_id, cached_cam.get("blockId")),
                ("char_start", char_start, _to_int(cached_cam.get("start"), 0)),
                ("char_end", char_end, _to_int(cached_cam.get("end"), 0)),
                ("sentence_id", sentence_id, cached_cam.get("sentenceId")),
                ("unit_index", unit_index, _to_int(cached_cam.get("unitIndex"), 0)),
                ("scroll_ratio", scroll_ratio, round(_to_float(cached_cam.get("scrollRatio"), 0.0), 4)),
            )
            for col_name, new_val, old_val in col_pairs:
                if new_val != old_val:
                    changed_cols[col_name] = new_val
            if not changed_cols:
                return dict(cached_cam)

        conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if cached_cam is not None and changed_cols:
                    changed_cols["updated_at"] = now_ms
                    set_clause = ", ".join(f"{col} = ?" for col in changed_cols)
                    params = list(changed_cols.values())
                    cur = conn.execute(f"UPDATE camera SET {set_clause} WHERE id = 1", params)
                    if cur.rowcount == 0:
                        conn.execute(
                            """
                            INSERT INTO camera (
                                id, focused, page_index, href, block_id,
                                char_start, char_end, sentence_id, unit_index,
                                scroll_ratio, updated_at
                            ) VALUES (1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                page_index,
                                href,
                                block_id,
                                char_start,
                                char_end,
                                sentence_id,
                                unit_index,
                                scroll_ratio,
                                now_ms,
                            ),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO camera (
                            id, focused, page_index, href, block_id,
                            char_start, char_end, sentence_id, unit_index,
                            scroll_ratio, updated_at
                        ) VALUES (1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            focused      = 0,
                            page_index   = excluded.page_index,
                            href         = excluded.href,
                            block_id     = excluded.block_id,
                            char_start   = excluded.char_start,
                            char_end     = excluded.char_end,
                            sentence_id  = excluded.sentence_id,
                            unit_index   = excluded.unit_index,
                            scroll_ratio = excluded.scroll_ratio,
                            updated_at   = excluded.updated_at
                        """,
                        (
                            page_index,
                            href,
                            block_id,
                            char_start,
                            char_end,
                            sentence_id,
                            unit_index,
                            scroll_ratio,
                            now_ms,
                        ),
                    )

                if touch_accessed and cached_prog is not None:
                    bump_ms = _to_ts_ms(src.get("lastAccessed"), now_ms)
                    prev_accessed = _to_int(cached_prog.get("lastAccessed"), 0)
                    if bump_ms > prev_accessed:
                        conn.execute(
                            """
                            UPDATE progress
                            SET last_accessed = MAX(last_accessed, ?)
                            WHERE id = 1
                            """,
                            (bump_ms,),
                        )

                prog, cam = _read_both_rows(conn, doc_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        _set_cache(key, prog, cam)
        return dict(cam) if cam is not None else {}


def remap_page_indices(
    db_path: Path,
    doc_id: str,
    remap_fn: Callable[[int], int],
    *,
    allow_shelf: bool = True,
) -> None:
    """Remap `progress.current_page_idx` and `camera.page_index` only when changed; 0 DB writes on no-op."""
    db_path = Path(db_path)
    key, lock = _lock_for(db_path)
    with lock:
        cached_prog, cached_cam = _ensure_loaded_locked(
            db_path, key, doc_id, allow_shelf=allow_shelf
        )
        if not db_path.exists():
            return

        new_prog_page: Optional[int] = None
        if cached_prog is not None:
            old_p = _to_int(cached_prog.get("currentPage"), 0)
            if old_p >= 0:
                mapped_p = int(remap_fn(old_p))
                if mapped_p != old_p:
                    new_prog_page = mapped_p

        new_cam_page: Optional[int] = None
        if cached_cam is not None:
            old_c = _to_int(cached_cam.get("pageIndex"), 0)
            if old_c >= 0:
                mapped_c = int(remap_fn(old_c))
                if mapped_c != old_c:
                    new_cam_page = mapped_c

        if new_prog_page is None and new_cam_page is None:
            return

        conn = _open_write_conn_locked(db_path, key, doc_id, allow_shelf=allow_shelf)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_ms = _now_ms()
                if new_prog_page is not None:
                    conn.execute(
                        "UPDATE progress SET current_page_idx = ?, updated_at = ? WHERE id = 1",
                        (new_prog_page, now_ms),
                    )
                if new_cam_page is not None:
                    conn.execute(
                        "UPDATE camera SET page_index = ?, updated_at = ? WHERE id = 1",
                        (new_cam_page, now_ms),
                    )

                prog, cam = _read_both_rows(conn, doc_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        _set_cache(key, prog, cam)
