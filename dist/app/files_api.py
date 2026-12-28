import os
import json
import time
import uuid
import ipaddress
import subprocess
import platform
import threading
import copy
from functools import wraps
from pathlib import Path
from typing import Optional, Dict, Any, List
try:
    from fastapi import APIRouter, HTTPException, Request
    from pydantic import BaseModel
    router = APIRouter(prefix="/api/explorer", tags=["explorer"])
except ImportError:
    class HTTPException(Exception):
        def __init__(self, status_code: int = 500, detail: str = ""):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail
    class BaseModel:
        pass
    router = None

from .config import master_tree_file, tree_dir, columepx_file
from .utils import safe_save_json
from .logic.shell_paths import open_path_in_os
from .logic.memories import (
    call_peeker_manifest,
    intercept_manifest,
    find_peek_id_by_path,
    peek_catalog_item,
    load_book_info,
)

_tree_cache_lock = threading.RLock()
_shelf_add_lock = threading.Lock()
_columepx_lock = threading.Lock()
_folder_picker_lock = threading.Lock()
_tree_cache_session = uuid.uuid4().hex
_tree_ram_cache = {}
_tree_revisions = {}
_full_tree_serials = {}
_folder_refresh_serials = {}
_scan_serial = 0


def _next_scan_serial():
    global _scan_serial
    _scan_serial += 1
    return _scan_serial


def _folder_display_name(path: Path) -> str:
    return path.name or str(path)


def _path_display_name(raw_path: str) -> str:
    p_str = str(raw_path or "").strip()
    if not p_str:
        return ""
    return Path(p_str).name or p_str


def _norm_path_key(raw_path: str) -> str:
    p_str = str(raw_path or "").strip()
    if not p_str:
        return ""
    try:
        resolved = str(Path(p_str).resolve())
    except OSError:
        resolved = p_str
    return os.path.normcase(os.path.normpath(resolved))


def _evict_path_cache(path_id: str) -> None:
    target_id = str(path_id)
    _tree_ram_cache.pop(target_id, None)
    _tree_revisions.pop(target_id, None)
    _full_tree_serials.pop(target_id, None)
    for key in list(_folder_refresh_serials):
        if key[0] == target_id:
            del _folder_refresh_serials[key]


def _is_link_or_junction(path: Path, dir_entry: Optional[os.DirEntry] = None) -> bool:
    try:
        if dir_entry is not None:
            if dir_entry.is_symlink():
                return True
        elif path.is_symlink():
            return True
        if hasattr(path, "is_junction") and path.is_junction():
            return True
    except OSError:
        return True
    return False


def _tree_data_only(data):
    """Saved trees contain inventory only; scan times live in the master registry."""
    clean = copy.deepcopy(data)
    last_scan = 0
    for key in ("scanned_at", "updated_at", "last_scanned_at"):
        try:
            last_scan = max(last_scan, float(clean.pop(key, 0) or 0))
        except (TypeError, ValueError):
            pass
    clean.pop("revision", None)
    clean.pop("cache_session", None)
    clean.pop("collapsed", None)
    def clear_folder(node):
        nonlocal last_scan
        if not isinstance(node, dict):
            return
        try:
            last_scan = max(last_scan, float(node.pop("scanned_at", 0) or 0))
        except (TypeError, ValueError):
            pass
        node.pop("path_id", None)
        node.pop("root_name", None)
        for book in node.get("files", []):
            if isinstance(book, dict):
                book.pop("path_id", None)
                book.pop("root_name", None)
        for child in node.get("subfolders", []):
            clear_folder(child)
    clear_folder(clean.get("tree"))
    for book in clean.get("flat_list", []):
        if isinstance(book, dict):
            book.pop("path_id", None)
            book.pop("root_name", None)
    return clean, last_scan


def _cache_signature(file):
    try:
        stat = file.stat()
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def _ensure_cached_tree(path_id, root_path):
    """Ensure the live RAM tree entry is loaded and up-to-date. Caller holds _tree_cache_lock."""
    path_id = str(path_id)
    file = get_tree_file_for_id(path_id)
    signature = _cache_signature(file)
    cached = _tree_ram_cache.get(path_id)
    if not cached or cached["signature"] != signature or _norm_path_key(cached["root_path"]) != _norm_path_key(str(root_path)):
        raw_root = str(root_path or "").strip()
        data = {
            "root_path": str(root_path),
            "root_name": _path_display_name(raw_root),
            "total_books": 0,
            "tree": _empty_folder(Path(raw_root) if raw_root else None),
            "flat_list": [],
        }
        if signature is not None:
            try:
                with file.open("r", encoding="utf-8") as handle:
                    saved = json.load(handle)
                if isinstance(saved, dict) and _norm_path_key(saved.get("root_path", "")) == _norm_path_key(str(root_path)):
                    data, legacy_time = _tree_data_only(saved)
                    if data != saved:
                        # One-time migration of scan logs previously embedded in trees.
                        master = load_master_tree()
                        if legacy_time > master["last_scanned_at"]:
                            master["last_scanned_at"] = legacy_time
                            save_master_tree(master)
                        safe_save_json(file, data, indent=2)
                        signature = _cache_signature(file)
            except (OSError, ValueError, TypeError) as error:
                print(f"[FilesAPI] Error reading {file.name}: {error}")
        _tree_revisions[path_id] = _next_scan_serial()
        _full_tree_serials[path_id] = _tree_revisions[path_id]
        cached = {"root_path": str(root_path), "signature": signature, "data": data}
        _tree_ram_cache[path_id] = cached
    return cached


def _cached_tree(path_id, root_path):
    """Return a copy of the live RAM tree, reloading if its saved snapshot changed."""
    path_id = str(path_id)
    with _tree_cache_lock:
        cached = _ensure_cached_tree(path_id, root_path)
        result = copy.deepcopy(cached["data"])
        result["revision"] = _tree_revisions[path_id]
        result["cache_session"] = _tree_cache_session
        return result


def _with_tree_cache_lock(function):
    @wraps(function)
    def write(*args, **kwargs):
        with _tree_cache_lock:
            return function(*args, **kwargs)
    return write


def _empty_folder(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {
            "name": "", "path": "", "is_dir": True,
            "type": "File folder", "subfolders": [], "files": [],
            "book_count": 0, "size_bytes": 0, "size_formatted": "",
        }
    return {
        "name": _folder_display_name(path), "path": str(path), "is_dir": True,
        "type": "File folder", "subfolders": [], "files": [],
        "book_count": 0, "size_bytes": 0, "size_formatted": "",
    }


def _find_folder(node: Dict[str, Any], target_key: str):
    if _norm_path_key(node.get("path", "")) == target_key:
        return node
    for child in node.get("subfolders", []):
        found = _find_folder(child, target_key)
        if found is not None:
            return found
    return None


def format_file_size(size_in_bytes: int) -> str:
    """Format bytes to human readable string (KB, MB, GB)."""
    if size_in_bytes < 1024:
        return f"{size_in_bytes} B"
    elif size_in_bytes < 1024 * 1024:
        return f"{size_in_bytes / 1024:.1f} KB"
    elif size_in_bytes < 1024 * 1024 * 1024:
        return f"{size_in_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_in_bytes / (1024 * 1024 * 1024):.2f} GB"


def pick_folder_native() -> str:
    """
    Open native folder dialog across Windows, macOS, and Linux.
    - Desktop pywebview window: window.create_file_dialog(FOLDER)
      (marshaled onto the WinForms STA UI thread on Windows)
    - macOS fallback: AppleScript (osascript choose folder) -> Tkinter (main thread only)
    - Linux fallback: zenity -> kdialog -> Tkinter (main thread only)
    - Windows fallback: Tkinter (main thread only) -> PowerShell FolderBrowserDialog
    """
    if not _folder_picker_lock.acquire(blocking=False):
        return ""
    try:
        return _pick_folder_native_impl()
    finally:
        _folder_picker_lock.release()


def _pick_folder_native_impl() -> str:
    # 0. Prefer pywebview's native dialog when running in the desktop window
    try:
        import webview
        if getattr(webview, "windows", None):
            window = webview.windows[0]
            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "FOLDER_DIALOG", None)
            if dialog_type is not None:
                try:
                    home = Path.home()
                    initial_dir = str(home) if home.is_dir() else ""
                except Exception:
                    initial_dir = ""

                form = getattr(window, "native", None)
                if form is not None and getattr(form, "InvokeRequired", False):
                    # WinForms OpenFolderDialog uses COM IFileDialog and requires the STA UI thread.
                    if (
                        getattr(form, "IsHandleCreated", False)
                        and not getattr(form, "Disposing", False)
                        and not getattr(form, "IsDisposed", False)
                    ):
                        from System import Action

                        done = threading.Event()
                        box: Dict[str, Any] = {"picked": None, "error": None}

                        def _run_on_ui():
                            try:
                                box["picked"] = window.create_file_dialog(dialog_type, directory=initial_dir)
                            except Exception as exc:
                                box["error"] = exc
                            finally:
                                done.set()

                        form.BeginInvoke(Action(_run_on_ui))
                        done.wait()
                        if box["error"] is not None:
                            raise box["error"]
                        picked = box["picked"]
                    else:
                        return ""
                else:
                    picked = window.create_file_dialog(dialog_type, directory=initial_dir)

                if not picked:
                    return ""  # User cancelled — do NOT fall through to another dialog!
                chosen = picked[0] if isinstance(picked, (list, tuple)) else str(picked)
                if chosen and Path(chosen).is_dir():
                    return str(Path(chosen).resolve())
                return ""
    except Exception as e:
        print(f"[Manager] pywebview folder dialog failed: {e}")

    system = platform.system().lower()

    # 1. macOS Native Dialog via osascript
    if system == "darwin":
        for cmd in (
            [
                "osascript",
                "-e",
                'tell application (path to frontmost application as text) to set myFolder to choose folder with prompt "Select Book Folder"',
                "-e",
                "POSIX path of myFolder",
            ],
            ["osascript", "-e", 'POSIX path of (choose folder with prompt "Select Book Folder")'],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=None)
                if proc.returncode != 0:
                    stderr_l = (proc.stderr or "").lower()
                    if "user canceled" in stderr_l or "user cancelled" in stderr_l or "-128" in stderr_l:
                        return ""
                    continue
                out = proc.stdout.strip()
                if out and Path(out).is_dir():
                    return str(Path(out).resolve())
                return ""
            except FileNotFoundError:
                break
            except Exception as e:
                print(f"[Manager] macOS AppleScript dialog failed: {e}")

    # 2. Linux Native Dialog via zenity or kdialog
    elif system == "linux":
        if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            return ""

        linux_cmds = (
            ("zenity", ["zenity", "--file-selection", "--directory", "--title=Select Book Folder"]),
            ("kdialog", ["kdialog", "--getexistingdirectory", ".", "--title", "Select Book Folder"]),
        )
        for tool_name, cmd in linux_cmds:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=None)
                if proc.returncode == 0:
                    out = proc.stdout.strip()
                    if out and Path(out).is_dir():
                        return str(Path(out).resolve())
                    return ""
                if proc.returncode == 1:
                    return ""
            except FileNotFoundError:
                continue
            except Exception as e:
                print(f"[Manager] Linux {tool_name} dialog failed: {e}")

    # 3. Cross-Platform Tkinter (only safe on the main thread)
    if threading.current_thread() is threading.main_thread():
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askdirectory(title="Select Book Folder")
            root.destroy()
            if selected and Path(selected).is_dir():
                return str(Path(selected).resolve())
            return ""
        except Exception as e:
            print(f"[Manager] Tkinter dialog failed: {e}")

    # 4. Windows PowerShell Fallback
    if system == "windows":
        try:
            ps_script = """
            [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
            Add-Type -AssemblyName System.Windows.Forms
            $f = New-Object System.Windows.Forms.FolderBrowserDialog
            $f.Description = 'Select Book Folder'
            $f.ShowNewFolderButton = $false
            if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
                Write-Output $f.SelectedPath
            }
            """
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (proc.stdout or "").strip()
            if out and Path(out).is_dir():
                return str(Path(out).resolve())
        except Exception as e:
            print(f"[Manager] PowerShell dialog failed: {e}")

    return ""


IGNORED_DIR_NAMES = {
    "$recycle.bin",
    "system volume information",
    "node_modules",
    ".git",
    ".gemini",
    "__pycache__",
    ".vscode",
    ".idea",
}


def scan_folder_tree(root_path: Path, *, strict: bool = False) -> Dict[str, Any]:
    """
    Recursively scans the folder hierarchy for .epub files (mimicking tree /f).
    The root folder is the top of the tree.
    Returns both hierarchical tree structure and flat file list for instant searching.
    """
    root_path = root_path.resolve()
    if not root_path.exists() or not root_path.is_dir():
        raise ValueError(f"Directory does not exist or is not a folder: {root_path}")

    flat_list: List[Dict[str, Any]] = []

    def _safe_is_dir(entry: Path) -> bool:
        try:
            return entry.is_dir()
        except OSError:
            return False

    def _walk_dir(current_dir: Path) -> Dict[str, Any]:
        node: Dict[str, Any] = {
            "name": _folder_display_name(current_dir),
            "path": str(current_dir),
            "is_dir": True,
            "type": "File folder",
            "subfolders": [],
            "files": [],
            "book_count": 0,
            "size_bytes": 0,
            "size_formatted": "",
        }

        try:
            entries = sorted(list(current_dir.iterdir()), key=lambda e: (not _safe_is_dir(e), e.name.lower()))
        except (PermissionError, OSError) as err:
            if strict and current_dir == root_path:
                raise
            print(f"[Manager] Access denied skipping: {current_dir} ({err})")
            return node

        for entry in entries:
            # Skip hidden and system folders
            if entry.name.startswith(".") or entry.name.lower() in IGNORED_DIR_NAMES:
                continue

            # Consistently skip child symlinks and junctions to avoid loops and match shallow refresh
            if _is_link_or_junction(entry):
                continue

            try:
                is_dir = entry.is_dir()
                is_file = (not is_dir) and entry.is_file()
            except OSError:
                continue

            if is_dir:
                sub_node = _walk_dir(entry)
                # Keep subfolders even if empty or containing books
                node["subfolders"].append(sub_node)
                node["book_count"] += sub_node["book_count"]
            elif is_file:
                if entry.suffix.lower() == ".epub":
                    try:
                        stat = entry.stat()
                        size_bytes = stat.st_size
                        mtime = stat.st_mtime
                    except OSError:
                        continue

                    file_info = {
                        "name": entry.name,
                        "title": entry.stem,
                        "path": str(entry),
                        "is_dir": False,
                        "type": "EPUB",
                        "size_bytes": size_bytes,
                        "size_formatted": format_file_size(size_bytes),
                        "mtime": mtime,
                        "ext": ".epub",
                    }
                    node["files"].append(file_info)
                    node["book_count"] += 1

                    try:
                        rel_path = str(entry.relative_to(root_path))
                    except ValueError:
                        rel_path = entry.name

                    flat_list.append({
                        "name": entry.name,
                        "title": entry.stem,
                        "path": str(entry),
                        "rel_path": rel_path,
                        "is_dir": False,
                        "type": "EPUB",
                        "size_bytes": size_bytes,
                        "size_formatted": format_file_size(size_bytes),
                        "mtime": mtime,
                    })

        return node

    tree_node = _walk_dir(root_path)

    tree_data = {
        "root_path": str(root_path),
        "root_name": _folder_display_name(root_path),
        "total_books": len(flat_list),
        "tree": tree_node,
        "flat_list": flat_list,
    }

    return tree_data


def load_master_tree() -> Dict[str, Any]:
    """Load userdata/tree/master_tree.json or return an empty template."""
    if master_tree_file.exists():
        try:
            with open(master_tree_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "paths" in data:
                    data.setdefault("last_full_scan_at", 0)
                    data.setdefault("last_scanned_at", max(
                        [data["last_full_scan_at"]] + [p.get("scanned_at", 0) or 0 for p in data["paths"]]))
                    for p in data["paths"]:
                        if "collapsed" not in p:
                            p["collapsed"] = False
                    return data
        except Exception as e:
            print(f"[FilesAPI] Error reading master_tree.json: {e}")

    return {"active_id": None, "paths": [], "last_full_scan_at": 0, "last_scanned_at": 0}


def save_master_tree(data: Dict[str, Any]) -> None:
    """Save master paths registry to userdata/tree/master_tree.json."""
    safe_save_json(master_tree_file, data, indent=2)


def get_tree_file_for_id(path_id: str) -> Path:
    """Return Path for userdata/tree/tree_<id>.json."""
    clean_id = "".join(c for c in str(path_id) if c.isalnum() or c in ("-", "_"))
    return tree_dir / f"tree_{clean_id}.json"



def stamp_tree_library(node: Any, path_id: str, root_name: str) -> None:
    """Stamp path_id, root_name, is_dir, and type onto nested folders/files without a rescan."""
    if not isinstance(node, dict):
        return
    node["path_id"] = path_id
    node["root_name"] = root_name
    if node.get("is_dir") is not False:
        node["is_dir"] = True
        node.setdefault("type", "File folder")
        node.setdefault("size_bytes", 0)
        node.setdefault("size_formatted", "")
    for sub in node.get("subfolders") or []:
        stamp_tree_library(sub, path_id, root_name)
    for book in node.get("files") or []:
        if not isinstance(book, dict):
            continue
        book["path_id"] = path_id
        book["root_name"] = root_name
        book["is_dir"] = False
        book.setdefault("type", "EPUB")


def _stamp_tree_payload(data: Dict[str, Any], path_id: str, root_name: str) -> Dict[str, Any]:
    """Stamp path_id, root_name, is_dir, and type onto a tree copy and its flat_list."""
    pid = str(path_id)
    rname = root_name or _path_display_name(data.get("root_path", ""))
    data["id"] = pid
    data["root_name"] = rname
    if isinstance(data.get("tree"), dict):
        stamp_tree_library(data["tree"], pid, rname)
    stamped_flat: List[Dict[str, Any]] = []
    for book in data.get("flat_list") or []:
        if not isinstance(book, dict):
            continue
        b_copy = dict(book)
        b_copy["path_id"] = pid
        b_copy["root_name"] = rname
        b_copy["is_dir"] = False
        b_copy.setdefault("type", "EPUB")
        stamped_flat.append(b_copy)
    data["flat_list"] = stamped_flat
    return data


@_with_tree_cache_lock
def load_tree_log(path_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Load tree structure for a given path_id, or the currently active path in master_tree.
    """
    master = load_master_tree()
    target_id = path_id or master.get("active_id")

    if target_id:
        entry = next((p for p in master.get("paths", []) if str(p.get("id")) == str(target_id)), None)
        if entry is not None:
            pid = str(target_id)
            data = _cached_tree(pid, entry.get("path", ""))
            root_name = entry.get("name") or data.get("root_name") or _path_display_name(entry.get("path", ""))
            _stamp_tree_payload(data, pid, root_name)
            data["collapsed"] = bool(entry.get("collapsed", False))
            return data

    return {
        "root_path": "",
        "root_name": "",
        "total_books": 0,
        "tree": None,
        "flat_list": [],
    }


@_with_tree_cache_lock
def load_all_trees() -> Dict[str, Any]:
    """
    Loads all registered paths from master_tree.json and their respective tree structures.
    Returns combined multi-root trees, aggregated book count, and unified flat list.
    """
    master = load_master_tree()
    paths = master.get("paths", [])
    trees: List[Dict[str, Any]] = []
    total_books = 0
    flat_list_all: List[Dict[str, Any]] = []

    for p in paths:
        pid = str(p.get("id"))
        raw_path = p.get("path", "")
        tdata = _cached_tree(pid, raw_path)
        if tdata.get("tree") is None:
            raw_clean = str(raw_path or "").strip()
            tdata["tree"] = _empty_folder(Path(raw_clean) if raw_clean else None)

        root_name = p.get("name") or _path_display_name(raw_path)
        _stamp_tree_payload(tdata, pid, root_name)

        tree_node = tdata["tree"]
        p_flat_list = tdata["flat_list"]
        flat_list_all.extend(p_flat_list)

        p_books = len(p_flat_list)
        total_books += p_books

        trees.append({
            "id": pid,
            "name": root_name,
            "path": raw_path,
            "total_books": p_books,
            "collapsed": bool(p.get("collapsed", False)),
            "revision": tdata["revision"],
            "cache_session": tdata["cache_session"],
            "tree": tree_node,
            "flat_list": p_flat_list,
        })

    latest_master = load_master_tree()
    return {
        "active_id": master.get("active_id"),
        "last_full_scan_at": latest_master.get("last_full_scan_at", 0),
        "last_scanned_at": latest_master.get("last_scanned_at", 0),
        "paths": paths,
        "trees": trees,
        "total_books": total_books,
        "flat_list": flat_list_all,
    }


def refresh_folder(folder_path: str, path_id: str) -> Dict[str, Any]:
    """Refresh immediate entries of one cached folder without walking descendants."""
    if not folder_path or not str(folder_path).strip():
        raise HTTPException(status_code=400, detail="Folder path is required")
    if not path_id or not str(path_id).strip():
        raise HTTPException(status_code=400, detail="Library path ID is required")
    pid = str(path_id).strip()

    with _tree_cache_lock:
        master = load_master_tree()
        entry = next((p for p in master.get("paths", []) if str(p.get("id")) == pid), None)
        if not entry:
            raise HTTPException(status_code=404, detail="Library path is no longer registered")
        entry_path = entry["path"]

    try:
        root = Path(entry_path).resolve()
        folder = Path(str(folder_path).strip()).resolve()
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Invalid folder path: {error}") from error

    if not folder.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Folder is outside this library path")
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="Folder no longer exists")

    with _tree_cache_lock:
        # Load the baseline before issuing a ticket, so a newly loaded snapshot
        # does not invalidate its own first folder refresh.
        _ensure_cached_tree(pid, entry_path)
        scan_serial = _next_scan_serial()

    folders, files = [], []
    try:
        with os.scandir(folder) as entries:
            for item in entries:
                if item.name.startswith(".") or item.name.lower() in IGNORED_DIR_NAMES:
                    continue
                path = Path(item.path)
                # Background refresh must not follow links into other directories.
                if _is_link_or_junction(path, item):
                    continue
                try:
                    is_dir = item.is_dir(follow_symlinks=False)
                    is_file = (not is_dir) and item.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    folders.append(path)
                elif is_file and path.suffix.lower() == ".epub":
                    try:
                        stat = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append({
                        "name": path.name, "title": path.stem, "path": str(path),
                        "is_dir": False, "type": "EPUB", "ext": ".epub",
                        "size_bytes": stat.st_size, "size_formatted": format_file_size(stat.st_size),
                        "mtime": stat.st_mtime,
                    })
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Could not refresh folder: {error}") from error

    with _tree_cache_lock:
        # A path can be edited/removed while its directory is being read.
        latest = load_master_tree()
        current = next((p for p in latest.get("paths", []) if str(p.get("id")) == pid), None)
        if current is None or _norm_path_key(current.get("path", "")) != _norm_path_key(str(root)):
            raise HTTPException(status_code=409, detail="Library path changed during refresh")

        cached = _ensure_cached_tree(pid, current["path"])
        folder_key = (pid, str(root), str(folder))
        if max(_full_tree_serials.get(pid, 0), _folder_refresh_serials.get(folder_key, 0)) > scan_serial:
            result = load_tree_log(pid)
            result["last_scanned_at"] = latest.get("last_scanned_at", 0)
            return result

        data = copy.deepcopy(cached["data"])
        tree = data.get("tree")
        root_key = _norm_path_key(str(root))
        if not isinstance(tree, dict) or _norm_path_key(data.get("root_path", "")) != root_key:
            tree = _empty_folder(root)
            data = {
                "id": pid,
                "root_path": str(root),
                "root_name": _folder_display_name(root),
                "tree": tree,
            }
        node = _find_folder(tree, _norm_path_key(str(folder)))
        if node is None:
            raise HTTPException(status_code=409, detail="Folder is no longer in the cached tree")

        old_folders = {
            _norm_path_key(child.get("path", "")): child
            for child in node.get("subfolders", [])
            if isinstance(child, dict) and child.get("path")
        }
        node["subfolders"] = [
            old_folders.get(_norm_path_key(str(path)), _empty_folder(path))
            for path in sorted(folders, key=lambda path: path.name.lower())
        ]
        node["files"] = sorted(files, key=lambda item: item["name"].lower())

        # Rebuild counts/search from RAM; no descendant folders are read from disk.
        flat_list = []
        def rebuild(cached_node):
            count = len(cached_node.get("files", []))
            for book in cached_node.get("files", []):
                try:
                    rel_path = str(Path(book["path"]).relative_to(root))
                except ValueError:
                    rel_path = book.get("rel_path") or book.get("name") or Path(book["path"]).name
                flat_list.append({**book, "rel_path": rel_path})
            for child in cached_node.get("subfolders", []):
                count += rebuild(child)
            cached_node["book_count"] = count
            return count

        data["id"] = pid
        data["root_path"] = str(root)
        data["root_name"] = current.get("name") or _folder_display_name(root)
        data["total_books"] = rebuild(tree)
        data["flat_list"] = flat_list

        target_file = get_tree_file_for_id(pid)
        safe_save_json(target_file, data, indent=2)

        scanned_at = time.time()
        current["total_books"] = data["total_books"]
        latest["last_scanned_at"] = scanned_at
        save_master_tree(latest)

        rev = _next_scan_serial()
        _tree_revisions[pid] = rev
        _folder_refresh_serials[folder_key] = scan_serial
        _tree_ram_cache[pid] = {
            "root_path": str(root),
            "signature": _cache_signature(target_file),
            "data": data,
        }

        result = copy.deepcopy(data)
        result["revision"] = rev
        result["cache_session"] = _tree_cache_session
        result["collapsed"] = bool(current.get("collapsed", False))
        result["last_scanned_at"] = scanned_at
        return _stamp_tree_payload(result, pid, data["root_name"])


def rescan_path(path_id: str) -> Dict[str, Any]:
    """Rescan one registered tree, preserving the registry and other libraries."""
    path_id = str(path_id)
    with _tree_cache_lock:
        master = load_master_tree()
        entry = next((p for p in master.get("paths", []) if str(p.get("id")) == path_id), None)
        if entry is None:
            raise HTTPException(status_code=404, detail="Library path is no longer registered")
        root = Path(entry["path"]).resolve()
        _ensure_cached_tree(path_id, entry["path"])
        scan_serial = _next_scan_serial()
    try:
        data = scan_folder_tree(root, strict=True)
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=400, detail=f"Could not rescan library path: {error}") from error

    with _tree_cache_lock:
        latest = load_master_tree()
        current = next((p for p in latest.get("paths", []) if str(p.get("id")) == path_id), None)
        if current is None or _norm_path_key(current.get("path", "")) != _norm_path_key(str(root)):
            raise HTTPException(status_code=409, detail="Library path changed during rescan")
        if _full_tree_serials.get(path_id, 0) > scan_serial:
            result = load_tree_log(path_id)
            result["last_scanned_at"] = latest.get("last_scanned_at", 0)
            return result
        save_tree_log(data, path_id, activate=False)
        refreshed_master = load_master_tree()
        result = load_tree_log(path_id)
        result["last_scanned_at"] = refreshed_master.get("last_scanned_at", 0)
        return result


@_with_tree_cache_lock
def save_tree_log(tree_data: Dict[str, Any], path_id: Optional[str] = None, *, activate: bool = True) -> str:
    """
    Save tree structure to userdata/tree_<id>.json and register in master_tree.json.
    Returns the path_id.
    """
    master = load_master_tree()
    scanned_at = time.time()
    target_path = str(tree_data.get("root_path", "")).strip()
    target_key = _norm_path_key(target_path)

    matched_entry = None
    if path_id:
        for p in master["paths"]:
            if str(p.get("id")) == str(path_id):
                matched_entry = p
                break

    if not matched_entry and target_key:
        for p in master["paths"]:
            if _norm_path_key(p.get("path", "")) == target_key:
                matched_entry = p
                break

    if matched_entry:
        assigned_id = str(matched_entry["id"])
        matched_entry["path"] = target_path
        matched_entry["name"] = tree_data.get("root_name") or _path_display_name(target_path)
        matched_entry["scanned_at"] = scanned_at
        matched_entry["total_books"] = tree_data.get("total_books") or 0
        matched_entry["file"] = f"tree_{assigned_id}.json"
    else:
        existing_ids = [int(p["id"]) for p in master["paths"] if str(p.get("id", "")).isdigit()]
        next_num = max(existing_ids) + 1 if existing_ids else 1
        assigned_id = str(next_num)
        new_entry = {
            "id": assigned_id,
            "file": f"tree_{assigned_id}.json",
            "path": target_path,
            "name": tree_data.get("root_name") or _path_display_name(target_path),
            "scanned_at": scanned_at,
            "total_books": tree_data.get("total_books") or 0,
            "collapsed": False,
        }
        master["paths"].append(new_entry)

    if activate:
        master["active_id"] = assigned_id
    master["last_full_scan_at"] = scanned_at
    master["last_scanned_at"] = scanned_at
    target_file = get_tree_file_for_id(assigned_id)
    tree_data["id"] = assigned_id
    clean, _ = _tree_data_only(tree_data)
    safe_save_json(target_file, clean, indent=2)
    save_master_tree(master)
    rev = _next_scan_serial()
    _tree_revisions[assigned_id] = rev
    _full_tree_serials[assigned_id] = rev
    _tree_ram_cache[assigned_id] = {
        "root_path": str(clean.get("root_path", target_path)),
        "signature": _cache_signature(target_file),
        "data": clean,
    }

    return assigned_id


@_with_tree_cache_lock
def delete_tree_path(path_id: str) -> Dict[str, Any]:
    """
    Deletes path entry from master_tree.json and removes tree_<id>.json.
    If the active path was deleted, sets active_id to next available or None.
    """
    master = load_master_tree()
    target_id = str(path_id)
    _evict_path_cache(target_id)

    target_file = get_tree_file_for_id(target_id)
    if target_file.exists():
        try:
            target_file.unlink(missing_ok=True)
        except Exception as e:
            print(f"[Manager] Failed to remove {target_file}: {e}")

    master["paths"] = [p for p in master["paths"] if str(p.get("id")) != target_id]

    if str(master.get("active_id")) == target_id:
        master["active_id"] = master["paths"][0]["id"] if master["paths"] else None

    save_master_tree(master)
    new_active_tree = load_tree_log(master.get("active_id")) if master.get("active_id") else None

    return {
        "status": "ok",
        "deleted_id": target_id,
        "active_id": master.get("active_id"),
        "master": master,
        "active_tree": new_active_tree,
        "all_trees": load_all_trees(),
    }


@_with_tree_cache_lock
def save_paths_order(ordered_paths: List[Dict[str, Any]], active_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Saves the user-arranged or A-Z sorted list of paths into master_tree.json.
    Validates entries, deduplicates by ID and normalized path, cleans up removed
    tree files/caches, and invalidates stale caches when an existing ID's path changed.
    """
    master = load_master_tree()
    prev_by_id = {
        str(p.get("id")): p
        for p in master.get("paths", [])
        if p.get("id") is not None and str(p.get("id")).strip()
    }

    cleaned_paths: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_path_keys = set()
    changed_path_ids = set()

    for entry in ordered_paths:
        if not isinstance(entry, dict):
            raise HTTPException(status_code=400, detail="Invalid path entry format")
        raw_path = str(entry.get("path") or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="Path entry cannot have an empty path")
        raw_id = entry.get("id")
        if raw_id is None or not str(raw_id).strip():
            raise HTTPException(status_code=400, detail=f"Path entry is missing a valid id: {raw_path}")
        pid = str(raw_id).strip()
        clean_file_id = "".join(c for c in pid if c.isalnum() or c in ("-", "_"))
        if not clean_file_id:
            raise HTTPException(status_code=400, detail=f"Invalid path id: {raw_id}")

        try:
            resolved_path = str(Path(raw_path).resolve())
        except OSError:
            resolved_path = raw_path

        norm_key = _norm_path_key(resolved_path)
        if pid in seen_ids or (norm_key and norm_key in seen_path_keys):
            continue
        seen_ids.add(pid)
        if norm_key:
            seen_path_keys.add(norm_key)

        prev = prev_by_id.get(pid)
        path_changed = prev is not None and _norm_path_key(prev.get("path", "")) != norm_key
        if path_changed:
            changed_path_ids.add(pid)

        raw_name = str(entry.get("name") or "").strip()
        name = raw_name or _path_display_name(resolved_path)
        if "collapsed" in entry:
            collapsed = bool(entry.get("collapsed"))
        elif prev is not None:
            collapsed = bool(prev.get("collapsed", False))
        else:
            collapsed = False

        prev_scanned = 0 if (path_changed or prev is None) else (prev.get("scanned_at", 0) or 0)
        prev_books = 0 if (path_changed or prev is None) else (prev.get("total_books", 0) or 0)

        try:
            incoming_scanned = float(entry.get("scanned_at") or 0)
        except (TypeError, ValueError):
            incoming_scanned = 0
        try:
            incoming_books = int(entry.get("total_books")) if entry.get("total_books") is not None else None
        except (TypeError, ValueError):
            incoming_books = None

        if not path_changed and prev is not None and prev_scanned > incoming_scanned:
            scanned_at = prev_scanned
            total_books = prev_books
        else:
            scanned_at = incoming_scanned if incoming_scanned > 0 else prev_scanned
            total_books = incoming_books if incoming_books is not None else prev_books

        cleaned_paths.append({
            "id": pid,
            "file": f"tree_{clean_file_id}.json",
            "path": resolved_path,
            "name": name,
            "scanned_at": scanned_at,
            "total_books": total_books,
            "collapsed": collapsed,
        })

    kept_ids = {p["id"] for p in cleaned_paths}
    new_by_id = {p["id"]: p for p in cleaned_paths}

    # Remove orphaned tree files and evict caches for deleted IDs
    for old_id in prev_by_id:
        if old_id not in kept_ids:
            _evict_path_cache(old_id)
            old_file = get_tree_file_for_id(old_id)
            try:
                old_file.unlink(missing_ok=True)
            except OSError as e:
                print(f"[Manager] Failed to remove orphaned tree file {old_file}: {e}")

    # Evict caches and remove stale tree files when an existing ID changed its path
    for pid in changed_path_ids:
        _evict_path_cache(pid)
        tree_file = get_tree_file_for_id(pid)
        if tree_file.exists():
            expected_key = _norm_path_key(new_by_id[pid]["path"])
            remove_stale = False
            try:
                with tree_file.open("r", encoding="utf-8") as handle:
                    saved = json.load(handle)
                if not isinstance(saved, dict) or _norm_path_key(saved.get("root_path", "")) != expected_key:
                    remove_stale = True
            except (OSError, ValueError, TypeError):
                remove_stale = True
            if remove_stale:
                try:
                    tree_file.unlink(missing_ok=True)
                except OSError as e:
                    print(f"[Manager] Failed to remove stale tree file {tree_file}: {e}")

    master["paths"] = cleaned_paths
    if active_id is not None:
        req_active = str(active_id).strip() if active_id else None
        if not req_active:
            master["active_id"] = None
        elif req_active in kept_ids:
            master["active_id"] = req_active
        else:
            master["active_id"] = cleaned_paths[0]["id"] if cleaned_paths else None
    elif str(master.get("active_id")) not in kept_ids:
        master["active_id"] = cleaned_paths[0]["id"] if cleaned_paths else None

    save_master_tree(master)
    return {"status": "ok", "master": master}


def add_book_to_shelf(epub_path_str: str) -> Dict[str, Any]:
    """
    Registers an external EPUB path as userdata/library/<id>/info.json (no library.json row).
    """
    if not epub_path_str or not str(epub_path_str).strip():
        raise HTTPException(status_code=400, detail="EPUB path is required")
    try:
        epub_path = Path(str(epub_path_str).strip()).resolve()
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Invalid file path: {e}") from e
    if not epub_path.exists() or not epub_path.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {epub_path_str}")

    if epub_path.suffix.lower() != ".epub":
        raise HTTPException(status_code=400, detail="Only .epub files are supported for path binding")

    target_str = str(epub_path)
    with _shelf_add_lock:
        existing_id = find_peek_id_by_path(target_str)
        if existing_id:
            info = load_book_info(existing_id) or {}
            existing = peek_catalog_item(existing_id) or {
                "id": existing_id,
                "fileName": info.get("fileName") or epub_path.stem,
                "title": info.get("title") or epub_path.stem,
            }
            return {"status": "already_in_shelf", "book": existing, "is_new": False}

        doc_id = str(uuid.uuid4())
        book_title = epub_path.stem

        try:
            cpp_manifest = call_peeker_manifest(epub_path)
            meta = intercept_manifest(cpp_manifest, epub_path, doc_id=doc_id)
            book_title = meta.get("title") or meta.get("fileName") or book_title
        except Exception as e:
            print(f"[Manager] Manifest intercept on add-to-shelf failed: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to index EPUB: {e}")

        new_book = peek_catalog_item(doc_id) or {
            "id": doc_id,
            "fileName": book_title,
            "title": book_title,
        }
        return {"status": "ok", "book": new_book, "is_new": True}


# --- API Models ---
class PathPayload(BaseModel):
    path: str
    id: Optional[str] = None


class AddToShelfPayload(BaseModel):
    epub_path: str


class SavePathsPayload(BaseModel):
    paths: List[Dict[str, Any]]
    active_id: Optional[str] = None


class CollapsePayload(BaseModel):
    id: str
    collapsed: bool


class OpenPathPayload(BaseModel):
    path: str


class ColumnUpdateRequest(BaseModel):
    view: str
    widths: Dict[str, Any]


def read_columepx() -> Dict[str, Any]:
    with _columepx_lock:
        if columepx_file.exists():
            try:
                with open(columepx_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}


def save_columepx_data(view: str, widths: Dict[str, Any]) -> Dict[str, Any]:
    clean_view = str(view or "").strip()
    if not clean_view:
        raise HTTPException(status_code=400, detail="View name is required")
    if not isinstance(widths, dict):
        raise HTTPException(status_code=400, detail="Widths must be an object")
    with _columepx_lock:
        current: Dict[str, Any] = {}
        if columepx_file.exists():
            try:
                with open(columepx_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    current = loaded
            except Exception:
                current = {}
        current[clean_view] = widths
        columepx_file.parent.mkdir(parents=True, exist_ok=True)
        safe_save_json(columepx_file, current, indent=2)
        return current


# --- Router Endpoints ---
if router is not None:
    @router.post("/pick-folder")
    def api_pick_folder():
        """Trigger the native OS folder picker dialog."""
        selected = pick_folder_native()
        return {"path": selected}

    @router.get("/paths")
    def api_get_paths():
        """Return master_tree.json containing all registered book paths."""
        with _tree_cache_lock:
            return load_master_tree()

    @router.post("/paths/save")
    def api_save_paths(payload: SavePathsPayload):
        """Save reordered or sorted list of paths."""
        return save_paths_order(payload.paths, payload.active_id)

    @router.post("/paths/collapse")
    def api_collapse_path(payload: CollapsePayload):
        """Update and persist collapsed status for a master path."""
        with _tree_cache_lock:
            master = load_master_tree()
            target_id = str(payload.id)
            matched = False
            for p in master.get("paths", []):
                if str(p.get("id")) == target_id:
                    p["collapsed"] = bool(payload.collapsed)
                    matched = True
                    break
            if matched:
                save_master_tree(master)
        return {"status": "ok", "id": target_id, "collapsed": bool(payload.collapsed), "master": master}

    @router.delete("/path/{path_id}")
    def api_delete_path(path_id: str):
        """Delete a path from the master registry and remove its tree file."""
        return delete_tree_path(path_id)

    @router.post("/scan")
    def api_scan_folder(payload: PathPayload):
        """Scan directory path and write tree structure to userdata/tree_<id>.json + master_tree.json."""
        raw_path = (payload.path or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="Folder path is required")
        try:
            folder_path = Path(raw_path).resolve()
        except OSError as e:
            raise HTTPException(status_code=400, detail=f"Invalid folder path: {payload.path}") from e
        if not folder_path.exists() or not folder_path.is_dir():
            raise HTTPException(status_code=400, detail=f"Invalid folder path: {payload.path}")

        try:
            tree_data = scan_folder_tree(folder_path)
            assigned_id = save_tree_log(tree_data, payload.id)
            return {
                "status": "ok",
                "id": assigned_id,
                "data": load_tree_log(assigned_id),
                "all_trees": load_all_trees(),
            }
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to scan directory: {str(e)}")

    @router.post("/refresh-folder")
    def api_refresh_folder(payload: PathPayload):
        if not payload.id or not str(payload.id).strip():
            raise HTTPException(status_code=400, detail="Library path ID is required")
        data = refresh_folder(payload.path, payload.id)
        return {
            "status": "ok",
            "id": str(payload.id).strip(),
            "data": data,
            "last_scanned_at": data.get("last_scanned_at", 0),
        }

    @router.post("/path/{path_id}/rescan")
    def api_rescan_path(path_id: str):
        data = rescan_path(path_id)
        return {
            "status": "ok",
            "id": str(path_id),
            "data": data,
            "last_scanned_at": data.get("last_scanned_at", 0),
        }

    @router.get("/trees")
    def api_get_all_trees():
        """Return all registered book trees and aggregated metadata."""
        data = load_all_trees()
        return {"status": "ok", "data": data}

    @router.get("/tree")
    def api_get_tree(id: Optional[str] = None, all: Optional[bool] = False):
        """Return tree structure. If all=true or no id, returns all trees; otherwise single tree."""
        if id and not all:
            data = load_tree_log(id)
            return {"status": "ok", "data": data}
        data = load_all_trees()
        return {"status": "ok", "data": data}

    @router.post("/open-in-os")
    def api_open_in_os(payload: OpenPathPayload):
        """Open a directory or file in the native OS file explorer."""
        raw_path = (payload.path or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="Path is required")
        try:
            resolved = Path(raw_path).resolve()
        except OSError as e:
            raise HTTPException(status_code=400, detail=f"Invalid path: {e}") from e
        if not resolved.exists() and not resolved.parent.exists():
            raise HTTPException(status_code=404, detail="Path does not exist on disk")
        success = open_path_in_os(str(resolved))
        if not success:
            raise HTTPException(status_code=500, detail="Failed to launch OS file explorer")
        return {"status": "ok", "path": payload.path}

    @router.post("/add-to-shelf")
    def api_add_to_shelf(payload: AddToShelfPayload):
        """1-Click Add book path to active library shelf."""
        try:
            result = add_book_to_shelf(payload.epub_path)
            return result
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to add book to shelf: {str(e)}")

    @router.get("/read-file")
    async def api_read_file(path: str, request: Request):
        """Read a local dropped PDF for processing (same-origin loopback only)."""
        host = request.url.hostname or ""
        is_loopback = host == "localhost"
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loopback = False
        if not is_loopback:
            raise HTTPException(status_code=403, detail="Local loopback host required")
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise HTTPException(status_code=403, detail="Cross-site file read forbidden")
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(status_code=403, detail="Cross-origin file read forbidden")
        if not path or not str(path).strip():
            raise HTTPException(status_code=400, detail="File path is required")
        try:
            p = Path(str(path).strip()).resolve()
        except (OSError, ValueError) as e:
            raise HTTPException(status_code=400, detail=f"Invalid file path: {e}") from e
        if p.suffix.lower() != ".pdf":
            raise HTTPException(status_code=400, detail="Only PDF files are supported")
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        from fastapi.responses import FileResponse
        return FileResponse(str(p), media_type="application/pdf")

    @router.get("/columepx")
    def api_get_columepx():
        """Return stored column pixel widths from userdata/log/columepx.json."""
        return read_columepx()

    @router.post("/columepx")
    def api_save_columepx(payload: ColumnUpdateRequest):
        """Update column pixel widths for a view and persist to disk."""
        data = save_columepx_data(payload.view, payload.widths)
        return {"status": "ok", "data": data}
