"""Custom font file storage, validation, and FastAPI router factory.

Shared by LocalReader-Plus and FalcoType via shared_files.json so both apps
support the same font formats (.ttf, .otf, .woff2, .woff), validation, and API.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile
from typing import BinaryIO, Callable, Iterable
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

CUSTOM_FONT_PREFIX = "custom:"
MAX_FONT_BYTES = 50 * 1024 * 1024  # 50 MB (allows large CJK fonts)
MAX_SETTING_ID_CHARS = 200  # Must fit settings_schema.Text.font_family max_length=200
MAX_FILENAME_CHARS = 160
MAX_FILENAME_UTF8_BYTES = 240  # Leaves room for "." + ".part" under POSIX 255-byte limit
MAX_UPLOAD_FILES = 64
STREAM_CHUNK_BYTES = 64 * 1024

# extension -> (MIME type, CSS @font-face format())
ALLOWED_EXTENSIONS: dict[str, tuple[str, str]] = {
    ".ttf": ("font/ttf", "truetype"),
    ".otf": ("font/otf", "opentype"),
    ".woff2": ("font/woff2", "woff2"),
    ".woff": ("font/woff", "woff"),
}
SUPPORTED_EXTENSIONS = (".ttf", ".otf", ".woff2", ".woff")

# OpenType allows both TrueType (00 01 00 00 / true / typ1) and CFF (OTTO) outlines in .ttf/.otf.
_SFNT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1")
_UNSAFE_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SPACE_RE = re.compile(r"\s+")
# (resolved_path, mtime_ns, size) -> sha256 hex digest
_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_MAX_HASH_CACHE = 512


def _truncate_stem(stem: str, max_chars: int, max_bytes: int) -> str:
    """Truncate stem on whole Unicode codepoints to fit both char and UTF-8 byte limits."""
    out: list[str] = []
    used_bytes = 0
    for ch in stem:
        if len(out) >= max_chars:
            break
        ch_bytes = len(ch.encode("utf-8"))
        if used_bytes + ch_bytes > max_bytes:
            break
        out.append(ch)
        used_bytes += ch_bytes
    return "".join(out).rstrip(" .") or "font"


def is_valid_font_header(ext: str, head: bytes) -> bool:
    """Verify minimum header length (>=12 bytes) and 4-byte font format signature."""
    ext = ext.lower()
    if ext not in ALLOWED_EXTENSIONS or len(head) < 12:
        return False
    magic = head[:4]
    if ext in (".ttf", ".otf"):
        return magic in _SFNT_MAGICS
    if ext == ".woff":
        return magic == b"wOFF"
    if ext == ".woff2":
        return magic == b"wOF2"
    return False


def is_valid_font_bytes(ext: str, data: bytes) -> bool:
    """Verify length bounds and 4-byte file header signature for supported font formats."""
    if len(data) > MAX_FONT_BYTES:
        return False
    return is_valid_font_header(ext, data)


def sanitize_font_filename(raw_name: str) -> str:
    """Return a safe single-segment font filename, or raise ValueError."""
    base = Path(str(raw_name or "").replace("\\", "/")).name.strip()
    if not base or base in (".", ".."):
        raise ValueError("Missing filename")
    ext = Path(base).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        supported = ", ".join(SUPPORTED_EXTENSIONS)
        raise ValueError(f"Unsupported format ({ext or 'none'}). Supported: {supported}")
    stem = _UNSAFE_CHARS_RE.sub(" ", Path(base).stem)
    stem = _SPACE_RE.sub(" ", stem).strip(" .") or "font"
    ext_bytes = len(ext.encode("utf-8"))
    max_chars = max(1, min(MAX_FILENAME_CHARS, MAX_SETTING_ID_CHARS - len(CUSTOM_FONT_PREFIX)) - len(ext))
    max_bytes = max(1, MAX_FILENAME_UTF8_BYTES - ext_bytes)
    stem = _truncate_stem(stem, max_chars, max_bytes)
    return f"{stem}{ext}"


def display_label(filename: str) -> str:
    """Human-friendly font label derived from its filename stem."""
    stem = Path(filename).stem
    return _SPACE_RE.sub(" ", stem.replace("_", " ")).strip() or filename


def css_family_for(filename: str) -> str:
    """Deterministic ASCII CSS font-family name that never collides with OS fonts."""
    digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:12]
    return f"lr-cfont-{digest}"


def font_entry(path: Path, fonts_dir: Path | None = None) -> dict | None:
    """Describe one font file on disk, or None if unsupported, unsafe, or unreadable."""
    if not path.is_file() or path.name.startswith("."):
        return None
    if len(f"{CUSTOM_FONT_PREFIX}{path.name}") > MAX_SETTING_ID_CHARS:
        return None
    ext = path.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None
    if fonts_dir is not None:
        try:
            if path.resolve().parent != fonts_dir.resolve():
                return None
        except OSError:
            return None
    try:
        stat = path.stat()
    except OSError:
        return None
    if stat.st_size < 12 or stat.st_size > MAX_FONT_BYTES:
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(12)
    except OSError:
        return None
    if not is_valid_font_header(ext, head):
        return None
    revision = f"{stat.st_mtime_ns}-{stat.st_size}"
    _, css_format = ALLOWED_EXTENSIONS[ext]
    return {
        "id": f"{CUSTOM_FONT_PREFIX}{path.name}",
        "filename": path.name,
        "label": display_label(path.name),
        "css_family": css_family_for(path.name),
        "ext": ext,
        "format": css_format,
        "size": stat.st_size,
        "revision": revision,
        "url": f"/api/fonts/file/{quote(path.name, safe='')}?v={revision}",
    }


def list_fonts(fonts_dir: Path) -> list[dict]:
    """Scan fonts_dir and return sorted metadata for valid custom font files."""
    if not fonts_dir.is_dir():
        return []
    entries: list[dict] = []
    try:
        candidates = list(fonts_dir.iterdir())
    except OSError:
        return []
    for path in candidates:
        item = font_entry(path, fonts_dir=fonts_dir)
        if item is not None:
            entries.append(item)
    entries.sort(key=lambda item: (item["label"].casefold(), item["filename"].casefold(), item["filename"]))
    return entries


def _file_sha256(path: Path, stat: os.stat_result) -> str:
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _HASH_CACHE.get(key)
    if cached is not None:
        return cached
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if len(_HASH_CACHE) >= _MAX_HASH_CACHE:
        _HASH_CACHE.clear()
    _HASH_CACHE[key] = digest
    return digest


def _existing_hashes(fonts_dir: Path) -> dict[str, Path]:
    """Map sha256 digest -> path for existing valid font files in fonts_dir."""
    hashes: dict[str, Path] = {}
    if not fonts_dir.is_dir():
        return hashes
    try:
        root = fonts_dir.resolve()
        candidates = list(fonts_dir.iterdir())
    except OSError:
        return hashes
    for path in candidates:
        if not path.is_file() or path.name.startswith(".") or path.suffix.lower() not in ALLOWED_EXTENSIONS:
            continue
        try:
            if path.resolve().parent != root:
                continue
            stat = path.stat()
            if stat.st_size < 12 or stat.st_size > MAX_FONT_BYTES:
                continue
            digest = _file_sha256(path, stat)
        except OSError:
            continue
        hashes.setdefault(digest, path)
    return hashes


def _candidate_name(filename: str, index: int) -> str:
    """Return filename (index == 1) or an auto-suffixed variant fitting char & UTF-8 byte limits."""
    if index <= 1:
        return filename
    stem = Path(filename).stem
    ext = Path(filename).suffix
    suffix = f" ({index})"
    max_chars = max(1, min(MAX_FILENAME_CHARS, MAX_SETTING_ID_CHARS - len(CUSTOM_FONT_PREFIX)) - len(ext) - len(suffix))
    max_bytes = max(1, MAX_FILENAME_UTF8_BYTES - len(ext.encode("utf-8")) - len(suffix.encode("utf-8")))
    trimmed = _truncate_stem(stem, max_chars, max_bytes)
    return f"{trimmed}{suffix}{ext}"


def _commit_unique_file(fonts_dir: Path, temp_path: Path, filename: str) -> Path:
    """Move temp_path into fonts_dir under filename or a unique suffixed name without overwriting."""
    existing_lower = {p.name.casefold() for p in fonts_dir.iterdir()} if fonts_dir.is_dir() else set()
    index = 1
    while True:
        candidate = _candidate_name(filename, index)
        index += 1
        if candidate.casefold() in existing_lower:
            continue
        target = fonts_dir / candidate
        try:
            # Atomic no-overwrite commit across processes sharing userdata/fonts/.
            os.link(temp_path, target)
            temp_path.unlink(missing_ok=True)
            return target
        except FileExistsError:
            existing_lower.add(candidate.casefold())
            continue
        except OSError as exc:
            # Fall back to replace only on filesystems that disallow hard links (e.g. FAT32).
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS, getattr(errno, "ENOTSUP", -1)):
                raise
            if target.exists():
                existing_lower.add(candidate.casefold())
                continue
            temp_path.replace(target)
            return target


def _stream_validate_to_temp(fonts_dir: Path, ext: str, stream: BinaryIO) -> tuple[Path, str]:
    """Stream a single upload into a unique temp file while hashing and checking header/size."""
    hasher = hashlib.sha256()
    head = bytearray()
    total = 0
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=fonts_dir, prefix=".", suffix=".part", delete=False) as handle:
            temp_path = Path(handle.name)
            while True:
                chunk = stream.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FONT_BYTES:
                    raise ValueError("Font file exceeds 50 MB limit")
                if len(head) < 12:
                    need = 12 - len(head)
                    head.extend(chunk[:need])
                    if len(head) >= 12 and not is_valid_font_header(ext, bytes(head)):
                        raise ValueError("Invalid or corrupted font file")
                hasher.update(chunk)
                handle.write(chunk)
        if not is_valid_font_header(ext, bytes(head)):
            raise ValueError("Invalid or corrupted font file")
        return temp_path, hasher.hexdigest()
    except Exception:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def import_font_streams(fonts_dir: Path, uploads: Iterable[tuple[str, BinaryIO]]) -> dict:
    """Validate and copy uploaded (filename, binary_stream) pairs into fonts_dir one at a time."""
    fonts_dir.mkdir(parents=True, exist_ok=True)
    hashes = _existing_hashes(fonts_dir)
    imported: list[dict] = []
    existing: list[dict] = []
    skipped: list[dict] = []

    for raw_name, stream in uploads:
        display_name = Path(str(raw_name or "").replace("\\", "/")).name or "(unnamed)"
        try:
            safe_name = sanitize_font_filename(raw_name)
        except ValueError as exc:
            skipped.append({"filename": display_name, "reason": str(exc)})
            continue
        ext = Path(safe_name).suffix.lower()
        temp_path: Path | None = None
        try:
            temp_path, digest = _stream_validate_to_temp(fonts_dir, ext, stream)
        except ValueError as exc:
            skipped.append({"filename": display_name, "reason": str(exc)})
            continue
        except OSError as exc:
            skipped.append({"filename": display_name, "reason": f"Could not save font: {exc}"})
            continue

        matched_path = hashes.get(digest)
        if matched_path is not None:
            temp_path.unlink(missing_ok=True)
            item = font_entry(matched_path, fonts_dir=fonts_dir)
            if item is not None:
                existing.append(item)
                continue

        try:
            target = _commit_unique_file(fonts_dir, temp_path, safe_name)
        except OSError as exc:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            skipped.append({"filename": display_name, "reason": f"Could not save font: {exc}"})
            continue

        hashes[digest] = target
        try:
            stat = target.stat()
            if len(_HASH_CACHE) >= _MAX_HASH_CACHE:
                _HASH_CACHE.clear()
            _HASH_CACHE[(str(target), stat.st_mtime_ns, stat.st_size)] = digest
        except OSError:
            pass
        item = font_entry(target, fonts_dir=fonts_dir)
        if item is not None:
            imported.append(item)

    return {
        "imported": imported,
        "existing": existing,
        "skipped": skipped,
        "fonts": list_fonts(fonts_dir),
    }


def import_font_payloads(fonts_dir: Path, payloads: Iterable[tuple[str, bytes]]) -> dict:
    """Validate and copy in-memory (filename, bytes) pairs into fonts_dir."""
    return import_font_streams(fonts_dir, ((name, io.BytesIO(data)) for name, data in payloads))


def resolve_font_file(fonts_dir: Path, filename: str) -> tuple[Path, str]:
    """Safely resolve a single font file inside fonts_dir and return (path, media_type)."""
    if not filename or Path(filename).name != filename or filename.startswith("."):
        raise HTTPException(404, "Font file not found")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(404, "Font file not found")
    root = fonts_dir.resolve()
    target = (fonts_dir / filename).resolve()
    if target.parent != root or not target.is_file():
        raise HTTPException(404, "Font file not found")
    mime, _ = ALLOWED_EXTENSIONS[ext]
    return target, mime


def create_fonts_router(
    get_fonts_dir: Callable[[], Path],
    open_path_fn: Callable[[str], bool],
) -> APIRouter:
    """Create the /api/fonts router bound to the active app's fonts directory."""
    router = APIRouter(prefix="/api/fonts", tags=["fonts"])

    @router.get("")
    def get_fonts():
        directory = Path(get_fonts_dir())
        return {
            "folder": str(directory),
            "fonts": list_fonts(directory),
            "supported_extensions": list(SUPPORTED_EXTENSIONS),
        }

    # Sync def so FastAPI runs streaming disk I/O + hashing in its worker threadpool
    # without blocking the asyncio event loop or Book sync heartbeats.
    @router.post("/upload")
    def upload_fonts(files: list[UploadFile] = File(...)):
        if not files:
            raise HTTPException(422, "No font files were provided")
        if len(files) > MAX_UPLOAD_FILES:
            raise HTTPException(422, f"Select at most {MAX_UPLOAD_FILES} font files at a time")

        def iter_uploads():
            for upload in files:
                try:
                    yield upload.filename or "", upload.file
                finally:
                    try:
                        upload.file.close()
                    except Exception:
                        pass

        result = import_font_streams(Path(get_fonts_dir()), iter_uploads())
        if not result["imported"] and not result["existing"] and result["skipped"]:
            reasons = "; ".join(f"{item['filename']}: {item['reason']}" for item in result["skipped"][:3])
            if len(result["skipped"]) > 3:
                reasons += f" (+{len(result['skipped']) - 3} more)"
            raise HTTPException(422, reasons)
        return result

    @router.get("/file/{filename}")
    def get_font_file(filename: str, v: str = ""):
        target, mime = resolve_font_file(Path(get_fonts_dir()), filename)
        headers = {"Cache-Control": "public, max-age=31536000, immutable"} if v else {"Cache-Control": "no-cache"}
        return FileResponse(target, media_type=mime, headers=headers)

    @router.post("/open")
    def open_fonts_folder():
        directory = Path(get_fonts_dir())
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if not open_path_fn(str(directory)):
                raise HTTPException(503, "Could not open the fonts folder")
        except HTTPException:
            raise
        except OSError as exc:
            raise HTTPException(503, "Could not open the fonts folder") from exc
        return {"status": "opened", "folder": str(directory)}

    return router
