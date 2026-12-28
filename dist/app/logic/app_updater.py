"""Shared in-app & CLI updater for LocalReader Plus and FalcoType.

Standard-library only so both apps share one updater through shared_files.json
and deferred restart apply runs this module directly via base Python (`-I -S -B`)
without loading or locking any `.venv` third-party `.pyd`/`.dll` files.

Design:
- Three install modes with automatic detection:
  1. Windows Inno Setup (`.exe` / `unins*.exe`): disables in-app code apply and
     directs to the Release Page `.exe` installer while keeping update notices
     and in-app dependency upgrades enabled.
  2. Git checkout (`.git` present): updates via safe `git` commands pinned to
     the release tag commit on `main` (`git merge --ff-only <release_sha>` plus
     `git submodule update --init --recursive` when `.gitmodules` is present),
     refusing dirty tracked files, non-main branches, or diverged commits.
  3. Standalone `.zip` / macOS `install.sh`: unified stage-then-apply-on-restart
     flow with atomic `manifest.json`, scoped mirror-delete, and transactional
     backup/rollback.
- Shared `onnxruntime-gpu` safeguard for both apps: detects CUDA libraries or
  `onnxruntime_gpu-*.dist-info`, removes CPU `onnxruntime` pulled by
  `kokoro-onnx`, reinstalls `onnxruntime-gpu` with `--reinstall-package`, and
  verifies `import onnxruntime` succeeds.
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from typing import Callable, Optional

MIN_UV_VERSION = (0, 9, 17)
UV_RELEASE_BASE = "https://github.com/astral-sh/uv/releases/latest/download"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_MAX_ZIP_ENTRIES = 50_000
_MAX_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_LOG_MAX_BYTES = 512 * 1024
_LOG_TAIL_LINES = 40
_WAIT_PID_TIMEOUT_S = 45.0
_RESTART_WATCHDOG_S = 50.0


@dataclass(frozen=True)
class AppUpdateSpec:
    app_name: str
    app_version: str
    releases_api: str
    install_root: Path
    venv_root: Path
    anchor_relpath: str
    entry_script_relpath: str
    preserve_relpaths: tuple[str, ...]
    extra_required_relpaths: tuple[str, ...] = ()
    preserve_if_missing_relpaths: tuple[str, ...] = ()
    sync_roots: tuple[str, ...] = ()
    delete_roots: tuple[str, ...] = ()
    extra_requirements_relpaths: tuple[str, ...] = ()
    extra_venv_roots: tuple[str, ...] = ()
    submodule_relpath: str = ""
    submodule_anchor_relpath: str = ""
    submodule_repo: str = ""
    submodule_pin_config_relpath: str = ""
    submodule_pin_var: str = "READER_PINNED_VERSION"
    submodule_version_config_relpath: str = ""
    windows_exe_relpath: str = ""
    macos_app_name: str = ""
    disabled: bool = False
    disabled_reason: str = ""
    before_sync_hook: Optional[Callable[[], None]] = field(default=None, compare=False, repr=False)
    before_restart_hook: Optional[Callable[[], None]] = field(default=None, compare=False, repr=False)


class SyncRollbackError(RuntimeError):
    """Raised when transactional tree sync fails and attempts rollback."""

    def __init__(self, cause: Exception, *, rolled_back: bool, rollback_error: str = ""):
        self.cause = cause
        self.rolled_back = rolled_back
        self.rollback_error = rollback_error
        suffix = " (previous version restored)" if rolled_back else f" (rollback error: {rollback_error})"
        super().__init__(f"{cause}{suffix}")


class GitUpdateError(RuntimeError):
    """Raised when a git-based update fails (optionally after rolling back HEAD)."""

    def __init__(self, message: str, *, rolled_back: bool = False):
        self.rolled_back = rolled_back
        super().__init__(message)


# ---------------------------------------------------------------------------
# Small filesystem, JSON, logging & filename helpers
# ---------------------------------------------------------------------------

def _sanitize_filename(name: str, fallback: str = "release.zip") -> str:
    leaf = Path(str(name or "").replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", leaf).strip("._")
    return cleaned or fallback


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(128 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json_file(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _tail_lines(text: str, max_lines: int = _LOG_TAIL_LINES) -> str:
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(lines)


def _log_line(log_file: Path, msg: str) -> None:
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if log_file.is_file() and log_file.stat().st_size > _LOG_MAX_BYTES:
            rotated = log_file.with_name(log_file.name + ".1")
            try:
                os.replace(log_file, rotated)
            except OSError:
                pass
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a", encoding="utf-8") as fh:
            for line in (msg or "").splitlines() or [""]:
                fh.write(f"[{stamp}] {line}\n")
    except Exception:
        pass


def _make_writable(path: Path) -> None:
    try:
        st = path.lstat()
        if not stat.S_ISLNK(st.st_mode):
            os.chmod(path, st.st_mode | stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _onerror_rmtree(func, path, _exc_info) -> None:
    _make_writable(Path(path))
    func(path)


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _copy_with_retry(src: Path, dst: Path, attempts: int = 12, delay: float = 0.35) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    for i in range(attempts):
        try:
            if dst.exists():
                _make_writable(dst)
            shutil.copy2(src, dst)
            return
        except (PermissionError, OSError):
            if dst.exists():
                _make_writable(dst)
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _remove_with_retry(path: Path, attempts: int = 12, delay: float = 0.35) -> None:
    for i in range(attempts):
        try:
            if not path.exists() and not path.is_symlink():
                return
            _make_writable(path)
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, onerror=_onerror_rmtree)
            else:
                path.unlink(missing_ok=True)
            return
        except (PermissionError, OSError):
            _make_writable(path)
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _move_with_retry(src: Path, dst: Path, attempts: int = 12, delay: float = 0.35) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    for i in range(attempts):
        try:
            if dst.exists() or dst.is_symlink():
                _remove_with_retry(dst, attempts=3, delay=0.1)
            _make_writable(src)
            try:
                os.replace(src, dst)
            except OSError:
                shutil.move(str(src), str(dst))
            return
        except (PermissionError, OSError):
            _make_writable(src)
            if i == attempts - 1:
                raise
            time.sleep(delay)


# ---------------------------------------------------------------------------
# Version & GitHub Release helpers
# ---------------------------------------------------------------------------

def parse_version_numbers(text: str) -> tuple[int, ...]:
    match = re.search(r"\d+(?:\.\d+)*", text or "")
    parts = [int(n) for n in match.group().split(".")] if match else []
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _http_headers(app_name: str, accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Accept": accept,
        "User-Agent": app_name or "LocalReaderUpdater",
    }


def releases_page_url(releases_api: str) -> str:
    """Derive the human-facing GitHub Releases page URL from the API endpoint."""
    match = re.match(r"^https://api\.github\.com/repos/([^/]+/[^/]+)/releases(?:/.*)?$", (releases_api or "").strip())
    if match:
        return f"https://github.com/{match.group(1)}/releases"
    return ""


def _fetch_release_status(
    releases_api: str,
    app_name: str,
    timeout: float = 8.0,
) -> tuple[Optional[dict], str, str]:
    """Fetch release JSON and distinguish ok / rate_limited / not_found / offline."""
    request = urllib.request.Request(releases_api, headers=_http_headers(app_name))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
            if isinstance(data, dict):
                return data, "ok", ""
            return None, "offline", "Unexpected response from GitHub Releases."
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        if code in (403, 429):
            return None, "rate_limited", "GitHub API rate limit reached. Try again later or open the Release Page."
        if code == 404:
            return None, "not_found", "No releases published yet on GitHub."
        return None, "offline", f"GitHub Releases returned HTTP {code}."
    except Exception as exc:
        return None, "offline", str(exc) or "Could not reach GitHub Releases."


def fetch_latest_release(releases_api: str, app_name: str, timeout: float = 8.0) -> Optional[dict]:
    data, status, _ = _fetch_release_status(releases_api, app_name, timeout=timeout)
    return data if status == "ok" else None


def _asset_os_tags(lower_name: str) -> set[str]:
    tags: set[str] = set()
    if re.search(r"(?:^|[-_.])(win(?:32|64)?|windows)(?:[-_.]|$)", lower_name):
        tags.add("windows")
    if re.search(r"(?:^|[-_.])(macos|darwin|osx)(?:[-_.]|$)", lower_name):
        tags.add("darwin")
    if re.search(r"(?:^|[-_.])linux(?:[-_.]|$)", lower_name):
        tags.add("linux")
    return tags


def _asset_arch_tags(lower_name: str) -> set[str]:
    tags: set[str] = set()
    if re.search(r"(?:^|[-_.])(arm64|aarch64)(?:[-_.]|$)", lower_name):
        tags.add("arm64")
    if re.search(r"(?:^|[-_.])(x64|x86_64|amd64|x86-64)(?:[-_.]|$)", lower_name):
        tags.add("x64")
    return tags


def _current_arch_tag() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    return machine


def pick_release_zip_asset(release: dict) -> Optional[dict]:
    """Select a compatible attached release .zip asset, falling back to GitHub's zipball_url."""
    sys_name = platform.system().lower()
    cur_os = "windows" if sys_name == "windows" else "darwin" if sys_name == "darwin" else "linux"
    cur_arch = _current_arch_tag()

    assets = release.get("assets")
    candidates = []
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            lower = name.lower()
            if not lower.endswith(".zip"):
                continue
            if not url.startswith("https://github.com/"):
                continue
            os_tags = _asset_os_tags(lower)
            if os_tags and cur_os not in os_tags:
                continue
            arch_tags = _asset_arch_tags(lower)
            if arch_tags and cur_arch not in arch_tags:
                continue
            digest_raw = str(asset.get("digest") or "").strip()
            sha256 = ""
            if digest_raw.lower().startswith("sha256:"):
                cand_hex = digest_raw.split(":", 1)[1].strip().lower()
                if re.fullmatch(r"[0-9a-f]{64}", cand_hex):
                    sha256 = cand_hex
            candidates.append({
                "name": _sanitize_filename(name, "release.zip"),
                "url": url,
                "size": int(asset.get("size") or 0),
                "sha256": sha256,
                "_os_specific": bool(os_tags),
                "_arch_specific": bool(arch_tags),
            })

    if candidates:
        candidates.sort(
            key=lambda item: (
                0 if item["_os_specific"] else 1,
                0 if item["_arch_specific"] else 1,
                item["name"].lower(),
            )
        )
        chosen = candidates[0]
        return {
            "name": chosen["name"],
            "url": chosen["url"],
            "size": chosen["size"],
            "sha256": chosen["sha256"],
        }

    # Fall back to GitHub's auto-generated source archive zipball for the tag.
    zipball = str(release.get("zipball_url") or "")
    if zipball.startswith(("https://api.github.com/", "https://github.com/")):
        tag = str(release.get("tag_name") or "release").strip()
        return {
            "name": _sanitize_filename(f"{tag}.zip", "release.zip"),
            "url": zipball,
            "size": 0,
            "sha256": "",
        }
    return None


def _read_py_string_constant(file_path: Path, var_name: str) -> str:
    """Extract a simple top-level string assignment like VAR_NAME = "2.4" without executing code."""
    if not file_path.is_file() or not var_name:
        return ""
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    match = re.search(rf"^\s*{re.escape(var_name)}\s*=\s*['\"]([^'\"]+)['\"]", text, flags=re.MULTILINE)
    return match.group(1).strip() if match else ""


def _fetch_repo_release(repo: str, pinned_version: str, app_name: str, timeout: float = 15.0) -> Optional[dict]:
    """Fetch a GitHub release by pinned version tag (vX.Y, v-X.Y, X.Y), or latest when unpinned."""
    repo_clean = (repo or "").strip().strip("/")
    if not repo_clean:
        return None
    urls: list[str] = []
    ver = (pinned_version or "").strip()
    if ver:
        clean = re.sub(r"^[vV]-?", "", ver)
        for tag_candidate in (f"v{clean}", f"v-{clean}", clean):
            url = f"https://api.github.com/repos/{repo_clean}/releases/tags/{tag_candidate}"
            if url not in urls:
                urls.append(url)
    else:
        urls.append(f"https://api.github.com/repos/{repo_clean}/releases/latest")
    for url in urls:
        rel = fetch_latest_release(url, app_name, timeout=timeout)
        if isinstance(rel, dict) and (rel.get("tag_name") or rel.get("zipball_url")):
            return rel
    return None


def _prepare_submodule_and_preserve(
    spec: AppUpdateSpec,
    extracted_root: Path,
    work_dir: Path,
    on_status: Optional[Callable[[str], None]] = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Populate bundled submodule when needed and compute effective preserve & delete_roots."""
    def _report(msg: str) -> None:
        if on_status:
            on_status(msg)

    preserve = list(spec.preserve_relpaths)
    delete_roots = list(spec.delete_roots)
    sub_preserved = False

    if spec.submodule_relpath and spec.submodule_anchor_relpath:
        sub_rel = spec.submodule_relpath.replace("\\", "/").strip("/")
        sub_anchor = spec.submodule_anchor_relpath.replace("\\", "/").strip("/")
        sub_target_dir = extracted_root / Path(*sub_rel.split("/"))
        sub_in_zip = sub_target_dir / Path(*sub_anchor.split("/"))

        if not sub_in_zip.is_file():
            pinned_ver = ""
            if spec.submodule_pin_config_relpath:
                pinned_ver = _read_py_string_constant(
                    extracted_root / Path(*spec.submodule_pin_config_relpath.replace("\\", "/").split("/")),
                    spec.submodule_pin_var,
                )
            installed_ver = ""
            if spec.submodule_version_config_relpath:
                installed_ver = _read_py_string_constant(
                    spec.install_root / Path(*spec.submodule_version_config_relpath.replace("\\", "/").split("/")),
                    "APP_VERSION",
                )
            installed_anchor = spec.install_root / Path(*sub_rel.split("/")) / Path(*sub_anchor.split("/"))
            pinned_nums = parse_version_numbers(pinned_ver)
            installed_nums = parse_version_numbers(installed_ver)

            if installed_anchor.is_file() and pinned_nums and installed_nums == pinned_nums:
                top_dir = sub_rel.split("/")[0]
                if top_dir not in preserve:
                    preserve.append(top_dir)
                if sub_rel not in preserve:
                    preserve.append(sub_rel)
                sub_preserved = True
            else:
                if not spec.submodule_repo:
                    raise RuntimeError(
                        f"Release archive did not include {sub_rel}/{sub_anchor} and no submodule repo is configured."
                    )
                ver_label = f"v{pinned_ver.lstrip('vV')}" if pinned_ver else "latest"
                _report(f"Fetching LocalReader Plus ({ver_label})...")
                sub_rel_data = _fetch_repo_release(spec.submodule_repo, pinned_ver, spec.app_name, timeout=15.0)
                if not sub_rel_data:
                    raise RuntimeError(f"Could not fetch release metadata for {spec.submodule_repo} ({ver_label}).")
                sub_asset = pick_release_zip_asset(sub_rel_data)
                if not sub_asset or not sub_asset.get("url"):
                    raise RuntimeError(f"No .zip package found for {spec.submodule_repo} ({ver_label}).")

                sub_work = work_dir / "submodule"
                sub_zip = sub_work / _sanitize_filename(sub_asset.get("name") or "submodule.zip", "submodule.zip")
                sub_extract = sub_work / "extracted"
                sub_extract.mkdir(parents=True, exist_ok=True)
                _report(f"Downloading LocalReader Plus ({sub_rel_data.get('tag_name') or ver_label})...")
                download_file(
                    sub_asset["url"],
                    sub_zip,
                    app_name=spec.app_name,
                    expected_size=int(sub_asset.get("size") or 0),
                    expected_sha256=str(sub_asset.get("sha256") or ""),
                )
                _report("Extracting LocalReader Plus...")
                safe_extract_zip(sub_zip, sub_extract)
                sub_src_root = find_extracted_root(sub_extract, sub_anchor, ("app/config.py",))
                if sub_target_dir.exists():
                    shutil.rmtree(sub_target_dir, onerror=_onerror_rmtree)
                sub_target_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(sub_src_root, sub_target_dir)
                shutil.rmtree(sub_work, ignore_errors=True)

                if not sub_in_zip.is_file():
                    raise RuntimeError(f"Downloaded submodule did not contain {sub_rel}/{sub_anchor}.")

    for rel in spec.preserve_if_missing_relpaths:
        clean_rel = rel.replace("\\", "/").strip("/")
        if not clean_rel:
            continue
        if (extracted_root / Path(*clean_rel.split("/"))).exists():
            # When the release actually ships an optional directory (e.g. localreader_icons),
            # include it in delete_roots if not already covered by an owning root.
            if not _path_in_roots(clean_rel, tuple(delete_roots)):
                delete_roots.append(clean_rel)
        elif clean_rel not in preserve:
            preserve.append(clean_rel)

    if sub_preserved and spec.submodule_relpath:
        sub_norm = spec.submodule_relpath.replace("\\", "/").strip("/").lower()
        delete_roots = [r for r in delete_roots if r.replace("\\", "/").strip("/").lower() != sub_norm]

    return tuple(preserve), tuple(delete_roots)


def _notice_from_release(spec: AppUpdateSpec, release: dict) -> Optional[dict]:
    tag = str(release.get("tag_name") or "")
    url = str(release.get("html_url") or "")
    latest = parse_version_numbers(tag)
    if not latest or latest <= parse_version_numbers(spec.app_version) or not url.startswith("https://github.com/"):
        return None
    ver_match = re.search(r"\d+(?:\.\d+)*", tag)
    version = "v" + (ver_match.group() if ver_match else tag.lstrip("vV"))
    asset = pick_release_zip_asset(release)
    return {
        "version": version,
        "tag_name": tag.strip(),
        "current_version": "v" + spec.app_version.lstrip("vV"),
        "url": url,
        "zip_url": asset["url"] if asset else "",
        "zip_name": asset["name"] if asset else "",
        "zip_size": asset["size"] if asset else 0,
        "zip_sha256": asset.get("sha256", "") if asset else "",
        "can_auto_update": bool(asset and asset["url"]),
    }


def check_release_notice(spec: AppUpdateSpec, timeout: float = 5.0) -> Optional[dict]:
    """Return latest newer release details, or None if up to date / offline / disabled."""
    if spec.disabled:
        return None
    release = fetch_latest_release(spec.releases_api, spec.app_name, timeout=timeout)
    if not isinstance(release, dict):
        return None
    return _notice_from_release(spec, release)


def find_git_root(spec: AppUpdateSpec) -> Optional[Path]:
    """Return the enclosing git repository root when running from a git checkout."""
    root = spec.install_root.resolve()
    candidates = [root]
    if root.name.lower() == "dist":
        candidates.append(root.parent)
    for candidate in candidates:
        if (candidate / ".git").exists():
            return candidate
    return None


def is_dev_checkout(spec: AppUpdateSpec) -> bool:
    """True when running inside a git working copy."""
    if os.environ.get("APP_ALLOW_DEV_UPDATE") == "1":
        return False
    return find_git_root(spec) is not None


def is_installer_managed(spec: AppUpdateSpec) -> bool:
    """True on Windows when installed via the Inno Setup .exe package.

    Detects Inno Setup's unins*.exe at install_root, or the Windows launcher
    .exe when not inside a git checkout (the launcher .exe is not shipped on
    git or install.sh). When True, in-app code updates are disabled in favor
    of the Release Page .exe installer while update notices and in-app
    dependency upgrades continue working.
    """
    if os.name != "nt":
        return False
    if os.environ.get("APP_ALLOW_ZIP_UPDATE") == "1":
        return False
    root = spec.install_root
    try:
        if any(root.glob("unins*.exe")):
            return True
    except OSError:
        pass
    if find_git_root(spec) is not None:
        return False
    if spec.windows_exe_relpath:
        exe = root / Path(*spec.windows_exe_relpath.replace("\\", "/").split("/"))
        if exe.is_file():
            return True
    return False


def is_git_managed(spec: AppUpdateSpec) -> bool:
    """True when updates should use git commands instead of release .zip sync."""
    if is_installer_managed(spec):
        return False
    if os.environ.get("APP_ALLOW_DEV_UPDATE") == "1":
        return False
    if os.environ.get("APP_UPDATE_MODE", "").strip().lower() == "zip":
        return False
    return find_git_root(spec) is not None


# ---------------------------------------------------------------------------
# Git-based self-update helpers (pinned to release tag commit, fast-forward only)
# ---------------------------------------------------------------------------

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_GIT_TAG_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")


def _find_git_bin() -> Optional[str]:
    found = shutil.which("git")
    if found and Path(found).is_file():
        return found
    candidates: list[Path] = []
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / "Git" / "cmd" / "git.exe")
                candidates.append(Path(base) / "Git" / "bin" / "git.exe")
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "Git" / "cmd" / "git.exe")
    else:
        candidates.extend([
            Path("/opt/homebrew/bin/git"),
            Path("/usr/local/bin/git"),
            Path("/usr/bin/git"),
        ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _run_git(
    git_bin: str,
    cwd: Path,
    args: list[str],
    *,
    timeout: float = 120.0,
    on_line: Optional[Callable[[str], None]] = None,
) -> tuple[int, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        res = subprocess.run(
            [git_bin, *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {args[0] if args else ''} timed out after {int(timeout)}s.") from exc
    combined = "\n".join(part for part in ((res.stdout or "").strip(), (res.stderr or "").strip()) if part)
    if on_line and combined:
        for line in combined.splitlines():
            stripped = line.strip()
            if stripped:
                on_line(stripped)
    return res.returncode, combined


def _git_tracked_dirty_summary(git_bin: str, repo_dir: Path) -> str:
    rc, out = _run_git(git_bin, repo_dir, ["status", "--porcelain", "--untracked-files=no"], timeout=30.0)
    if rc != 0:
        raise RuntimeError(f"Could not inspect git status in {repo_dir}:\n{out}")
    return out.strip()


def _git_submodule_paths(git_bin: str, git_root: Path) -> list[str]:
    if not (git_root / ".gitmodules").is_file():
        return []
    rc, out = _run_git(
        git_bin,
        git_root,
        ["config", "--file", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"],
        timeout=15.0,
    )
    if rc != 0 or not out.strip():
        return []
    paths: list[str] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1].strip():
            paths.append(parts[1].strip())
    return paths


def _git_submodules_need_sync(git_bin: str, git_root: Path) -> bool:
    if not (git_root / ".gitmodules").is_file():
        return False
    rc, out = _run_git(git_bin, git_root, ["submodule", "status", "--recursive"], timeout=30.0)
    if rc != 0:
        return True
    for line in out.splitlines():
        if line.startswith(("-", "+", "U")):
            return True
    return False


def _validate_git_clean_and_branch(
    git_bin: str,
    git_root: Path,
    *,
    expected_branch: Optional[str] = None,
) -> str:
    rc, branch_out = _run_git(git_bin, git_root, ["symbolic-ref", "--short", "HEAD"], timeout=15.0)
    if rc != 0 or not branch_out.strip():
        raise RuntimeError(
            "Git repository is in a detached HEAD state. Switch to 'main' to use in-app Git updates."
        )
    branch = branch_out.strip().splitlines()[0].strip()
    if expected_branch:
        if branch != expected_branch:
            raise RuntimeError(f"Git branch changed from '{expected_branch}' to '{branch}'.")
    elif branch not in ("main", "master"):
        raise RuntimeError(
            f"Checked out on branch '{branch}'. Switch to 'main' to use in-app Git updates."
        )

    rc_rem, _ = _run_git(git_bin, git_root, ["remote", "get-url", "origin"], timeout=15.0)
    if rc_rem != 0:
        raise RuntimeError("Git remote 'origin' is not configured for this repository.")

    dirty = _git_tracked_dirty_summary(git_bin, git_root)
    if dirty:
        raise RuntimeError(
            "Local uncommitted changes detected in this git repository. "
            "Commit or stash your changes before updating."
        )

    for sub_rel in _git_submodule_paths(git_bin, git_root):
        sub_dir = git_root / Path(*sub_rel.replace("\\", "/").split("/"))
        if (sub_dir / ".git").exists():
            sub_dirty = _git_tracked_dirty_summary(git_bin, sub_dir)
            if sub_dirty:
                raise RuntimeError(
                    f"Local uncommitted changes detected in submodule '{sub_rel}'. "
                    "Commit or stash your changes before updating."
                )
    return branch


def _git_is_ancestor(git_bin: str, git_root: Path, ancestor: str, descendant: str) -> bool:
    rc, _ = _run_git(git_bin, git_root, ["merge-base", "--is-ancestor", ancestor, descendant], timeout=20.0)
    return rc == 0


def _git_rev_parse_commit(git_bin: str, git_root: Path, rev: str) -> str:
    rc, out = _run_git(git_bin, git_root, ["rev-parse", "--verify", f"{rev}^{{commit}}"], timeout=15.0)
    if rc != 0:
        raise RuntimeError(f"Could not resolve git commit '{rev}':\n{out}")
    sha = out.strip().splitlines()[0].strip()
    if not _GIT_SHA_RE.fullmatch(sha):
        raise RuntimeError(f"Unexpected git commit hash for '{rev}': {sha}")
    return sha


def _git_safe_tag(tag: str) -> str:
    clean = (tag or "").strip()
    if not clean or clean.startswith("-") or not _GIT_TAG_RE.fullmatch(clean):
        return ""
    return clean


def prepare_git_update(
    spec: AppUpdateSpec,
    *,
    target_tag: str = "",
    target_version: str = "",
    on_status: Optional[Callable[[str], None]] = None,
) -> dict:
    """Preflight a git checkout, fetch from origin, and pin the exact release commit on main."""
    def _report(msg: str) -> None:
        if on_status:
            on_status(msg)

    git_root = find_git_root(spec)
    if git_root is None:
        raise RuntimeError("Installation is not a git repository.")
    git_bin = _find_git_bin()
    if not git_bin:
        raise RuntimeError("Git was not found in PATH. Install Git or update manually.")

    _report("Checking git repository state...")
    branch = _validate_git_clean_and_branch(git_bin, git_root)
    head_sha = _git_rev_parse_commit(git_bin, git_root, "HEAD")

    # Unshallow shallow clones so fast-forward ancestry checks succeed cleanly.
    rc_sh, out_sh = _run_git(git_bin, git_root, ["rev-parse", "--is-shallow-repository"], timeout=15.0)
    if rc_sh == 0 and out_sh.strip().lower() == "true":
        _report("Fetching full git history for shallow clone...")
        _run_git(git_bin, git_root, ["fetch", "--unshallow", "origin", branch], timeout=120.0)

    _report(f"Fetching latest commits from origin/{branch}...")
    rc_fetch, out_fetch = _run_git(
        git_bin,
        git_root,
        ["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
        timeout=120.0,
    )
    if rc_fetch != 0:
        raise RuntimeError(f"git fetch origin {branch} failed:\n{out_fetch}")
    branch_sha = _git_rev_parse_commit(git_bin, git_root, f"refs/remotes/origin/{branch}")

    safe_tag = _git_safe_tag(target_tag)
    target_sha = ""
    target_ref_label = f"origin/{branch}"
    submodules_need_sync = _git_submodules_need_sync(git_bin, git_root)

    if safe_tag:
        _report(f"Resolving release tag {safe_tag}...")
        rc_tag, _ = _run_git(git_bin, git_root, ["fetch", "origin", f"refs/tags/{safe_tag}"], timeout=60.0)
        if rc_tag == 0:
            tag_sha = _git_rev_parse_commit(git_bin, git_root, "FETCH_HEAD")
            if _git_is_ancestor(git_bin, git_root, tag_sha, head_sha):
                if head_sha == tag_sha and submodules_need_sync:
                    target_sha = tag_sha
                    target_ref_label = f"tag {safe_tag}"
                else:
                    raise RuntimeError(
                        f"Git checkout already includes release {safe_tag} ({head_sha[:8]})."
                    )
            elif _git_is_ancestor(git_bin, git_root, head_sha, tag_sha) and _git_is_ancestor(
                git_bin, git_root, tag_sha, branch_sha
            ):
                target_sha = tag_sha
                target_ref_label = f"tag {safe_tag}"
            elif not _git_is_ancestor(git_bin, git_root, head_sha, branch_sha):
                raise RuntimeError(
                    f"Local branch '{branch}' has unpushed commits or diverged from origin/{branch}. "
                    "Update manually with git."
                )

    if not target_sha:
        if not _git_is_ancestor(git_bin, git_root, head_sha, branch_sha):
            raise RuntimeError(
                f"Local branch '{branch}' has unpushed commits or diverged from origin/{branch}. "
                "Update manually with git."
            )
        target_sha = branch_sha
        target_ref_label = f"origin/{branch}"

    if head_sha == target_sha and not submodules_need_sync:
        raise RuntimeError(f"Git checkout is already up to date ({target_ref_label}, {head_sha[:8]}).")

    return {
        "git_bin": git_bin,
        "git_root": str(git_root),
        "branch": branch,
        "target_sha": target_sha,
        "target_tag": safe_tag,
        "target_version": target_version,
        "target_ref_label": target_ref_label,
        "has_submodules": (git_root / ".gitmodules").is_file(),
    }


def apply_git_update(
    git_root: Path,
    *,
    branch: str,
    target_sha: str,
    target_tag: str = "",
    has_submodules: bool = False,
    git_bin: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_line: Optional[Callable[[str], None]] = None,
) -> None:
    """Fast-forward local branch to target_sha and sync submodules cleanly."""
    def _report(msg: str) -> None:
        if on_status:
            on_status(msg)

    git_root = git_root.resolve()
    git_exe = git_bin if (git_bin and Path(git_bin).is_file()) else _find_git_bin()
    if not git_exe:
        raise GitUpdateError("Git was not found in PATH.", rolled_back=False)
    if not _GIT_SHA_RE.fullmatch(target_sha or ""):
        raise GitUpdateError(f"Invalid target git commit hash: {target_sha!r}", rolled_back=False)

    try:
        _validate_git_clean_and_branch(git_exe, git_root, expected_branch=branch)
    except Exception as exc:
        raise GitUpdateError(str(exc), rolled_back=False) from exc

    # Ensure target_sha is present in local object database (re-fetch if needed).
    rc_cat, _ = _run_git(git_exe, git_root, ["cat-file", "-e", f"{target_sha}^{{commit}}"], timeout=15.0)
    if rc_cat != 0:
        _report(f"Fetching origin/{branch}...")
        _run_git(git_exe, git_root, ["fetch", "origin", branch], timeout=120.0, on_line=on_line)
        safe_tag = _git_safe_tag(target_tag)
        if safe_tag:
            _run_git(git_exe, git_root, ["fetch", "origin", f"refs/tags/{safe_tag}"], timeout=60.0, on_line=on_line)

    prev_head = _git_rev_parse_commit(git_exe, git_root, "HEAD")
    moved_head = False
    if prev_head != target_sha:
        _report(f"Updating repository to {target_sha[:8]} via git...")
        rc_merge, out_merge = _run_git(
            git_exe,
            git_root,
            ["merge", "--ff-only", target_sha],
            timeout=120.0,
            on_line=on_line,
        )
        if rc_merge != 0:
            raise GitUpdateError(f"git merge --ff-only {target_sha[:8]} failed:\n{out_merge}", rolled_back=False)
        moved_head = True

    if has_submodules or (git_root / ".gitmodules").is_file():
        _report("Updating git submodules...")
        _run_git(git_exe, git_root, ["submodule", "sync", "--recursive"], timeout=60.0, on_line=on_line)
        rc_sub, out_sub = _run_git(
            git_exe,
            git_root,
            ["submodule", "update", "--init", "--recursive"],
            timeout=180.0,
            on_line=on_line,
        )
        if rc_sub != 0:
            rolled_back = False
            if moved_head:
                # Safe rollback: working tree was verified clean before fast-forward;
                # reset --hard only resets tracked files and never deletes untracked/ignored data.
                rc_rb, _ = _run_git(git_exe, git_root, ["reset", "--hard", prev_head], timeout=60.0, on_line=on_line)
                if rc_rb == 0:
                    _run_git(git_exe, git_root, ["submodule", "update", "--init", "--recursive"], timeout=60.0)
                    rolled_back = True
            raise GitUpdateError(
                f"git submodule update --init --recursive failed:\n{out_sub}",
                rolled_back=rolled_back,
            )


# ---------------------------------------------------------------------------
# uv discovery, version verification (>= 0.9.17), and dependency upgrade
# ---------------------------------------------------------------------------

def _parse_uv_version(output: str) -> Optional[tuple[int, int, int]]:
    for line in (output or "").splitlines():
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", line)
        if match:
            return int(match.group(1)), int(match.group(2)), int(match.group(3))
    return None


def _uv_version_ok(uv_path: str) -> bool:
    try:
        res = subprocess.run(
            [uv_path, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_NO_WINDOW,
        )
        if res.returncode != 0:
            return False
        ver = _parse_uv_version((res.stdout or "") + "\n" + (res.stderr or ""))
        return bool(ver and ver >= MIN_UV_VERSION)
    except Exception:
        return False


def find_uv() -> Optional[str]:
    home = Path.home()
    exe = "uv.exe" if os.name == "nt" else "uv"
    candidates = [home / ".local" / "bin" / exe]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "uv" / "bin" / exe)
        candidates.append(home / ".cargo" / "bin" / exe)
    else:
        candidates.extend([
            home / ".cargo" / "bin" / exe,
            Path("/opt/homebrew/bin") / exe,
            Path("/usr/local/bin") / exe,
        ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    found = shutil.which("uv")
    return found if found and Path(found).is_file() else None


def _uv_download_spec() -> tuple[str, str]:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if sys_name == "windows":
        return f"{UV_RELEASE_BASE}/uv-x86_64-pc-windows-msvc.zip", "zip"
    if sys_name == "darwin":
        arch = "aarch64" if machine in ("arm64", "aarch64") else "x86_64"
        return f"{UV_RELEASE_BASE}/uv-{arch}-apple-darwin.tar.gz", "tar.gz"
    if sys_name == "linux":
        arch = "aarch64" if machine in ("arm64", "aarch64") else "x86_64"
        return f"{UV_RELEASE_BASE}/uv-{arch}-unknown-linux-gnu.tar.gz", "tar.gz"
    raise RuntimeError(f"Unsupported OS for automatic uv install: {platform.system()}")


def ensure_uv(app_name: str = "Updater", on_status: Optional[Callable[[str], None]] = None) -> str:
    """Locate uv >= 0.9.17, self-updating or downloading it into ~/.local/bin if needed."""
    def _report(msg: str) -> None:
        if on_status:
            on_status(msg)

    existing = find_uv()
    if existing:
        if _uv_version_ok(existing):
            return existing
        _report("Updating uv package manager...")
        try:
            subprocess.run(
                [existing, "self", "update"],
                capture_output=True,
                text=True,
                timeout=90,
                creationflags=_NO_WINDOW,
            )
        except Exception:
            pass
        if _uv_version_ok(existing):
            return existing

    _report("Downloading uv package manager...")
    url, kind = _uv_download_spec()
    bin_dir = Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "uv.exe" if os.name == "nt" else "uv"
    target = bin_dir / exe_name

    with tempfile.TemporaryDirectory(prefix="uv_dl_") as tmp:
        archive = Path(tmp) / ("uv.zip" if kind == "zip" else "uv.tar.gz")
        download_file(url, archive, app_name=app_name)

        extract_dir = Path(tmp) / "extract"
        extract_dir.mkdir()
        if kind == "zip":
            safe_extract_zip(archive, extract_dir)
        else:
            with tarfile.open(archive, "r:gz") as tf:
                try:
                    tf.extractall(extract_dir, filter="data")
                except TypeError:
                    tf.extractall(extract_dir)

        found_bin = None
        for candidate in extract_dir.rglob(exe_name):
            if candidate.is_file():
                found_bin = candidate
                break
        if found_bin is None:
            raise RuntimeError(f"Downloaded uv archive did not contain {exe_name}.")

        tmp_target = target.with_name(f"{exe_name}.{os.getpid()}.tmp")
        shutil.copy2(found_bin, tmp_target)
        if os.name != "nt":
            tmp_target.chmod(tmp_target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_target, target)

        uvx_name = "uvx.exe" if os.name == "nt" else "uvx"
        sibling_uvx = found_bin.with_name(uvx_name)
        if sibling_uvx.is_file():
            uvx_target = bin_dir / uvx_name
            tmp_uvx = uvx_target.with_name(f"{uvx_name}.{os.getpid()}.tmp")
            shutil.copy2(sibling_uvx, tmp_uvx)
            if os.name != "nt":
                tmp_uvx.chmod(tmp_uvx.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            os.replace(tmp_uvx, uvx_target)

    if not _uv_version_ok(str(target)):
        raise RuntimeError(f"Installed uv at {target} failed version check.")
    return str(target)


def venv_python_path(venv_root: Path) -> Path:
    if os.name == "nt":
        return venv_root / ".venv" / "Scripts" / "python.exe"
    return venv_root / ".venv" / "bin" / "python"


def _venv_site_packages_dirs(venv_root: Path) -> list[Path]:
    venv_dir = venv_root / ".venv"
    if not venv_dir.is_dir():
        return []
    if os.name == "nt":
        sp = venv_dir / "Lib" / "site-packages"
        return [sp] if sp.is_dir() else []
    dirs: list[Path] = []
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        for py_dir in sorted(lib_dir.glob("python*")):
            sp = py_dir / "site-packages"
            if sp.is_dir():
                dirs.append(sp)
    return dirs


def _has_onnxruntime_gpu_libs(venv_root: Path) -> bool:
    for sp in _venv_site_packages_dirs(venv_root):
        capi = sp / "onnxruntime" / "capi"
        if (capi / "onnxruntime_providers_cuda.dll").is_file() or (
            capi / "libonnxruntime_providers_cuda.so"
        ).is_file():
            return True
    return False


def _has_onnxruntime_gpu(venv_root: Path) -> bool:
    """Detect onnxruntime-gpu across Windows/Linux via CUDA libs or dist-info metadata."""
    if _has_onnxruntime_gpu_libs(venv_root):
        return True
    for sp in _venv_site_packages_dirs(venv_root):
        if any(sp.glob("onnxruntime_gpu-*.dist-info")):
            return True
    return False


def _run_logged(argv: list[str], cwd: Path, on_line: Optional[Callable[[str], None]] = None) -> tuple[int, str]:
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_NO_WINDOW,
    )
    tail: list[str] = []
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.strip()
        if line:
            tail.append(line)
            if len(tail) > _LOG_TAIL_LINES:
                tail.pop(0)
            if on_line:
                on_line(line)
    code = proc.wait()
    return code, "\n".join(tail)


def _verify_onnxruntime_import(venv_root: Path, py_path: Path, expect_gpu: bool) -> tuple[bool, str]:
    code, out = _run_logged(
        [
            str(py_path),
            "-c",
            "import onnxruntime as ort; assert hasattr(ort, 'InferenceSession'); "
            "print(ort.__version__, ort.get_available_providers())",
        ],
        venv_root,
    )
    if code != 0:
        return False, out or f"onnxruntime import check exited with code {code}"
    if expect_gpu and not _has_onnxruntime_gpu_libs(venv_root):
        return False, "onnxruntime-gpu CUDA provider library is missing after restore."
    return True, out


def _usable_uv_bin(uv_bin: Optional[str]) -> Optional[str]:
    if not uv_bin:
        return None
    try:
        return uv_bin if Path(uv_bin).is_file() else None
    except OSError:
        return None


def update_dependencies(
    venv_root: Path,
    *,
    app_name: str = "Updater",
    uv_bin: Optional[str] = None,
    extra_requirements: tuple[Path, ...] = (),
    on_status: Optional[Callable[[str], None]] = None,
    on_line: Optional[Callable[[str], None]] = None,
) -> None:
    """Ensure .venv exists, upgrade deps via uv, and preserve onnxruntime-gpu when installed."""
    def _report(msg: str) -> None:
        if on_status:
            on_status(msg)

    req_file = venv_root / "requirements.txt"
    if not req_file.is_file():
        raise FileNotFoundError(f"requirements.txt not found in {venv_root}")

    req_files: list[Path] = [req_file]
    seen_reqs = {str(req_file.resolve()).lower()}
    for extra in extra_requirements:
        if extra and extra.is_file():
            key = str(extra.resolve()).lower()
            if key not in seen_reqs:
                seen_reqs.add(key)
                req_files.append(extra)

    uv_path = _usable_uv_bin(uv_bin) or ensure_uv(app_name=app_name, on_status=on_status)
    py_path = venv_python_path(venv_root)
    if not py_path.is_file():
        _report("Creating Python 3.13 virtual environment...")
        code, out = _run_logged([uv_path, "venv", "--clear", "--python", "3.13"], venv_root, on_line=on_line)
        if code != 0 or not py_path.is_file():
            raise RuntimeError(f"Failed to create .venv:\n{out}")

    had_gpu_ort = _has_onnxruntime_gpu(venv_root)

    _report("Upgrading Python dependencies...")
    cmd = [
        uv_path,
        "pip",
        "install",
        "--python",
        str(py_path),
        "--no-cache",
        "--only-binary",
        "PyMuPDF",
        "--upgrade",
    ]
    for rf in req_files:
        cmd.extend(["-r", str(rf)])

    code, out = _run_logged(cmd, venv_root, on_line=on_line)
    if code != 0:
        raise RuntimeError(f"Dependency upgrade failed:\n{out}")

    if had_gpu_ort:
        _report("Preserving onnxruntime-gpu...")
        _run_logged(
            [uv_path, "pip", "uninstall", "--python", str(py_path), "onnxruntime", "onnxruntime-gpu"],
            venv_root,
            on_line=on_line,
        )
        gpu_cmd = [
            uv_path,
            "pip",
            "install",
            "--python",
            str(py_path),
            "--no-cache",
            "--upgrade",
            "--reinstall-package",
            "onnxruntime-gpu",
            "onnxruntime-gpu",
        ]
        code, out = _run_logged(gpu_cmd, venv_root, on_line=on_line)
        if code != 0:
            raise RuntimeError(f"Failed to restore onnxruntime-gpu:\n{out}")

        ok, verify_out = _verify_onnxruntime_import(venv_root, py_path, expect_gpu=True)
        if not ok:
            raise RuntimeError(f"onnxruntime-gpu verification failed:\n{verify_out}")


def update_all_dependencies(
    install_root: Path,
    primary_venv_root: Path,
    extra_requirements_relpaths: tuple[str, ...] = (),
    extra_venv_roots: tuple[str, ...] = (),
    *,
    app_name: str = "Updater",
    uv_bin: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_line: Optional[Callable[[str], None]] = None,
) -> None:
    """Upgrade primary venv plus any separate submodule venv (or fold submodule requirements into primary)."""
    install_root = install_root.resolve()
    primary_venv_root = primary_venv_root.resolve()

    separate_venvs: list[Path] = []
    covered_req_keys: set[str] = set()
    for rel in extra_venv_roots:
        clean = rel.replace("\\", "/").strip("/")
        if not clean:
            continue
        cand_root = (install_root / Path(*clean.split("/"))).resolve()
        if cand_root == primary_venv_root:
            continue
        if venv_python_path(cand_root).is_file() and (cand_root / "requirements.txt").is_file():
            separate_venvs.append(cand_root)
            covered_req_keys.add(str((cand_root / "requirements.txt").resolve()).lower())

    primary_extras: list[Path] = []
    for rel in extra_requirements_relpaths:
        clean = rel.replace("\\", "/").strip("/")
        if not clean:
            continue
        req_path = (install_root / Path(*clean.split("/"))).resolve()
        if req_path.is_file() and str(req_path).lower() not in covered_req_keys:
            primary_extras.append(req_path)

    uv_path = _usable_uv_bin(uv_bin) or ensure_uv(app_name=app_name, on_status=on_status)
    update_dependencies(
        primary_venv_root,
        app_name=app_name,
        uv_bin=uv_path,
        extra_requirements=tuple(primary_extras),
        on_status=on_status,
        on_line=on_line,
    )

    for sub_venv in separate_venvs:
        if on_status:
            on_status(f"Upgrading {sub_venv.name} Python dependencies...")
        update_dependencies(
            sub_venv,
            app_name=app_name,
            uv_bin=uv_path,
            on_status=on_status,
            on_line=on_line,
        )


# ---------------------------------------------------------------------------
# Zip download, integrity verification, safe extraction & manifest
# ---------------------------------------------------------------------------

def download_file(
    url: str,
    dest: Path,
    *,
    app_name: str = "Updater",
    expected_size: int = 0,
    expected_sha256: str = "",
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers=_http_headers(app_name, accept="*/*"))
    downloaded = 0
    hasher = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            header_len = int(resp.headers.get("Content-Length") or 0)
            total = header_len or expected_size or 0
            with open(part_path, "wb") as out:
                while True:
                    chunk = resp.read(128 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if on_progress:
                        on_progress(downloaded, total)
        if downloaded <= 0:
            raise RuntimeError("Downloaded file is empty.")
        if header_len > 0 and downloaded != header_len:
            raise RuntimeError(f"Downloaded file truncated ({downloaded} of {header_len} bytes).")
        if expected_size > 0 and downloaded != expected_size:
            raise RuntimeError(f"Downloaded file size mismatch ({downloaded} != expected {expected_size} bytes).")
        if expected_sha256:
            actual = hasher.hexdigest().lower()
            if actual != expected_sha256.lower():
                raise RuntimeError("Downloaded file SHA-256 checksum mismatch.")
        os.replace(part_path, dest)
        return dest
    except Exception:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise ValueError(f"Release archive contains too many entries ({len(infos)}).")
        for info in infos:
            name = info.filename
            if not name or name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"Unsafe zip entry path: {name}")
            if any(ord(ch) < 32 for ch in name):
                raise ValueError(f"Control character in zip entry path: {name!r}")
            # Reject NTFS alternate data streams (e.g. file.txt:stream) or drive prefixes.
            norm_parts = name.replace("\\", "/").split("/")
            if any(":" in part for part in norm_parts):
                raise ValueError(f"Unsafe colon in zip entry path: {name}")
            # Reject symlink entries inside archives.
            mode_type = (info.external_attr >> 16) & 0o170000
            if mode_type == stat.S_IFLNK:
                raise ValueError(f"Unsafe symlink entry in release archive: {name}")

            target = (dest_resolved / name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"Zip entry escapes target directory: {name}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        buf = src.read(128 * 1024)
                        if not buf:
                            break
                        total_bytes += len(buf)
                        if total_bytes > _MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError("Release archive exceeds maximum allowed uncompressed size.")
                        dst.write(buf)
                if os.name != "nt":
                    mode = (info.external_attr >> 16) & 0o777
                    if mode & 0o111:
                        target.chmod(target.stat().st_mode | (mode & 0o755))


def find_extracted_root(
    extract_dir: Path,
    anchor_relpath: str,
    extra_required_relpaths: tuple[str, ...] = (),
) -> Path:
    """Locate the directory inside extract_dir that contains anchor_relpath (and any required siblings)."""
    anchor = Path(*anchor_relpath.replace("\\", "/").split("/"))
    extra = [Path(*p.replace("\\", "/").split("/")) for p in extra_required_relpaths]

    def _has_extras(root: Path) -> bool:
        return all((root / rel).is_file() for rel in extra)

    if (extract_dir / anchor).is_file() and _has_extras(extract_dir):
        return extract_dir
    anchor_leaf = anchor.name
    matches = []
    for candidate in extract_dir.rglob(anchor_leaf):
        if not candidate.is_file():
            continue
        rel = candidate.relative_to(extract_dir)
        parts = rel.parts
        anchor_parts = anchor.parts
        if len(parts) >= len(anchor_parts) and parts[-len(anchor_parts):] == anchor_parts:
            prefix = parts[:-len(anchor_parts)]
            root = extract_dir.joinpath(*prefix) if prefix else extract_dir
            if _has_extras(root):
                matches.append((len(prefix), root))
    if not matches:
        missing_hint = ", ".join((anchor_relpath, *extra_required_relpaths))
        raise RuntimeError(f"Release archive did not contain expected files: {missing_hint}")
    matches.sort(key=lambda item: item[0])
    return matches[0][1]


# ---------------------------------------------------------------------------
# Preserve / scope rules, manifest verification, and transactional sync
# ---------------------------------------------------------------------------

def _norm_rel(path: Path) -> str:
    return path.as_posix().strip("/")


def _entry_key(rel_posix: str) -> str:
    return rel_posix.lower() if os.name == "nt" else rel_posix


def _path_in_roots(rel_posix: str, roots: tuple[str, ...]) -> bool:
    if not roots:
        return True
    clean = rel_posix.replace("\\", "/").strip("/")
    if not clean:
        return False
    key = _entry_key(clean)
    for root in roots:
        r = root.replace("\\", "/").strip("/")
        if not r:
            continue
        rk = _entry_key(r)
        if key == rk or key.startswith(rk + "/"):
            return True
    return False


def _is_ancestor_of_roots(rel_posix: str, roots: tuple[str, ...]) -> bool:
    if not roots:
        return True
    clean = rel_posix.replace("\\", "/").strip("/")
    if not clean:
        return True
    prefix = _entry_key(clean) + "/"
    for root in roots:
        r = root.replace("\\", "/").strip("/")
        if r and _entry_key(r).startswith(prefix):
            return True
    return False


def _is_preserved(rel_posix: str, preserve_set: tuple[str, ...]) -> bool:
    if not rel_posix:
        return True
    parts = rel_posix.split("/")
    if ".git" in parts or "__pycache__" in parts:
        return True
    # Always guard updater's own staging & state directories even if preserve_set is minimal.
    lower_parts = [p.lower() for p in parts]
    for i in range(len(lower_parts) - 1):
        if lower_parts[i] == "userdata" and lower_parts[i + 1] in ("update_staging", "update_state"):
            return True
    # Protect Windows Inno Setup uninstaller files at install root.
    if len(parts) == 1 and (
        fnmatch.fnmatch(parts[0].lower(), "unins*.exe")
        or fnmatch.fnmatch(parts[0].lower(), "unins*.dat")
        or fnmatch.fnmatch(parts[0].lower(), "unins*.msg")
    ):
        return True
    lower = rel_posix.lower()
    for protected in preserve_set:
        p = protected.replace("\\", "/").lower().strip("/")
        if p and (lower == p or lower.startswith(p + "/")):
            return True
    return False


def _is_ancestor_of_preserved(rel_posix: str, preserve_set: tuple[str, ...]) -> bool:
    lower = rel_posix.replace("\\", "/").lower().strip("/")
    if not lower:
        return True
    prefix = lower + "/"
    for protected in preserve_set:
        p = protected.replace("\\", "/").lower().strip("/")
        if p and p.startswith(prefix):
            return True
    return False


def build_staging_manifest(
    src_root: Path,
    *,
    app_name: str,
    from_version: str,
    target_version: str,
    anchor_relpath: str,
    extra_required_relpaths: tuple[str, ...],
    preserve_relpaths: tuple[str, ...],
    sync_roots: tuple[str, ...],
    delete_roots: tuple[str, ...],
) -> dict:
    """Walk staged payload and build a verifiable manifest before saving pending_update."""
    src_root = src_root.resolve()
    if not src_root.is_dir():
        raise RuntimeError(f"Staged payload directory is missing: {src_root}")

    anchor_clean = anchor_relpath.replace("\\", "/").strip("/")
    anchor_file = src_root / Path(*anchor_clean.split("/"))
    if not anchor_file.is_file():
        raise RuntimeError(f"Staged payload is missing anchor file: {anchor_clean}")
    for req_rel in extra_required_relpaths:
        req_clean = req_rel.replace("\\", "/").strip("/")
        if req_clean and not (src_root / Path(*req_clean.split("/"))).is_file():
            raise RuntimeError(f"Staged payload is missing required file: {req_clean}")

    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(src_root, onerror=_raise_walk_error):
        rel_dir = Path(dirpath).relative_to(src_root)
        kept: list[str] = []
        for d in sorted(dirnames):
            rel_d = _norm_rel(rel_dir / d)
            if _is_preserved(rel_d, preserve_relpaths):
                continue
            if sync_roots and not (_path_in_roots(rel_d, sync_roots) or _is_ancestor_of_roots(rel_d, sync_roots)):
                continue
            kept.append(d)
        dirnames[:] = kept

        for f in sorted(filenames):
            rel_f = _norm_rel(rel_dir / f)
            if _is_preserved(rel_f, preserve_relpaths):
                continue
            if sync_roots and not _path_in_roots(rel_f, sync_roots):
                continue
            files.append(rel_f)

    if not files:
        raise RuntimeError("Staged payload contains no files to sync.")

    files.sort()
    return {
        "schema": 1,
        "app_name": app_name,
        "from_version": from_version,
        "target_version": target_version,
        "anchor_relpath": anchor_clean,
        "extra_required_relpaths": [p.replace("\\", "/").strip("/") for p in extra_required_relpaths if p],
        "anchor_sha256": _sha256_file(anchor_file),
        "sync_roots": [p.replace("\\", "/").strip("/") for p in sync_roots if p],
        "delete_roots": [p.replace("\\", "/").strip("/") for p in delete_roots if p],
        "preserve_relpaths": list(preserve_relpaths),
        "file_count": len(files),
        "files": files,
        "created_at": int(time.time()),
    }


def verify_staged_payload(src_root: Path, manifest_path: Path) -> dict:
    """Verify staged directory and every file listed in manifest.json still exist intact."""
    src_root = src_root.resolve()
    if not src_root.is_dir():
        raise RuntimeError(f"Staged update folder is missing: {src_root}")
    manifest = _read_json_file(manifest_path)
    if not manifest or manifest.get("schema") != 1:
        raise RuntimeError(f"Staged update manifest is missing or invalid: {manifest_path}")

    files = manifest.get("files")
    file_count = int(manifest.get("file_count") or 0)
    if not isinstance(files, list) or file_count <= 0 or len(files) != file_count:
        raise RuntimeError("Staged update manifest file list is empty or corrupted.")

    anchor_rel = str(manifest.get("anchor_relpath") or "").replace("\\", "/").strip("/")
    if not anchor_rel:
        raise RuntimeError("Staged update manifest is missing anchor_relpath.")
    anchor_file = src_root / Path(*anchor_rel.split("/"))
    if not anchor_file.is_file():
        raise RuntimeError(f"Staged anchor file is missing: {anchor_rel}")

    expected_hash = str(manifest.get("anchor_sha256") or "").strip().lower()
    if expected_hash and _sha256_file(anchor_file).lower() != expected_hash:
        raise RuntimeError("Staged anchor file checksum mismatch.")

    for req_rel in manifest.get("extra_required_relpaths") or []:
        req_clean = str(req_rel).replace("\\", "/").strip("/")
        if req_clean and not (src_root / Path(*req_clean.split("/"))).is_file():
            raise RuntimeError(f"Staged required file is missing: {req_clean}")

    missing = 0
    first_missing = ""
    for rel_f in files:
        if not isinstance(rel_f, str) or not rel_f:
            raise RuntimeError("Invalid entry in staged update manifest.")
        p = src_root / Path(*rel_f.split("/"))
        if not p.is_file():
            missing += 1
            if not first_missing:
                first_missing = rel_f
    if missing:
        raise RuntimeError(
            f"Staged update is incomplete ({missing} file(s) missing, e.g. {first_missing}). "
            "No installed files were modified."
        )
    return manifest


def sync_tree_transactional(
    src_root: Path,
    dst_root: Path,
    preserve_relpaths: tuple[str, ...],
    *,
    backup_root: Path,
    sync_roots: tuple[str, ...] = (),
    delete_roots: tuple[str, ...] = (),
    previous_manifest_files: tuple[str, ...] = (),
) -> list[str]:
    """Copy staged files and scoped-delete stale files with full backup & rollback on failure."""
    src_root = src_root.resolve()
    dst_root = dst_root.resolve()
    backup_root = backup_root.resolve()
    if not src_root.is_dir():
        raise RuntimeError(f"Source directory does not exist: {src_root}")

    dst_root.mkdir(parents=True, exist_ok=True)
    if backup_root.exists():
        _remove_with_retry(backup_root)
    backup_items_dir = backup_root / "items"
    backup_items_dir.mkdir(parents=True, exist_ok=True)

    backed_up: list[tuple[str, Path]] = []
    created_files: list[Path] = []
    created_dirs: list[Path] = []
    removed_dirs: list[Path] = []
    backup_seq = 0

    def _backup_existing(rel_posix: str, target_path: Path) -> None:
        nonlocal backup_seq
        backup_seq += 1
        slot = backup_items_dir / str(backup_seq)
        _move_with_retry(target_path, slot)
        backed_up.append((rel_posix, slot))

    def _ensure_dst_dir(dir_path: Path) -> None:
        if dir_path.is_dir() and not dir_path.is_symlink():
            return
        missing_chain: list[Path] = []
        cur = dir_path
        while cur != dst_root and not cur.exists():
            missing_chain.append(cur)
            cur = cur.parent
        dir_path.mkdir(parents=True, exist_ok=True)
        for d in reversed(missing_chain):
            created_dirs.append(d)

    src_entries: set[str] = set()
    synced_files: list[str] = []

    try:
        # Pass 1: Copy / overwrite files inside sync_roots (or all of src_root when sync_roots is empty).
        for dirpath, dirnames, filenames in os.walk(src_root, onerror=_raise_walk_error):
            rel_dir = Path(dirpath).relative_to(src_root)
            rel_dir_posix = _norm_rel(rel_dir)

            kept_dirs: list[str] = []
            for d in dirnames:
                rel_d = _norm_rel(rel_dir / d)
                if _is_preserved(rel_d, preserve_relpaths):
                    continue
                if sync_roots and not (_path_in_roots(rel_d, sync_roots) or _is_ancestor_of_roots(rel_d, sync_roots)):
                    continue
                kept_dirs.append(d)
                if not sync_roots or _path_in_roots(rel_d, sync_roots):
                    src_entries.add(_entry_key(rel_d))
            dirnames[:] = kept_dirs

            if not sync_roots or (rel_dir_posix and _path_in_roots(rel_dir_posix, sync_roots)):
                dst_dir = dst_root / rel_dir
                if (dst_dir.exists() or dst_dir.is_symlink()) and (not dst_dir.is_dir() or dst_dir.is_symlink()):
                    _backup_existing(rel_dir_posix, dst_dir)
                _ensure_dst_dir(dst_dir)

            for f in filenames:
                rel_f = _norm_rel(rel_dir / f)
                if _is_preserved(rel_f, preserve_relpaths):
                    continue
                if sync_roots and not _path_in_roots(rel_f, sync_roots):
                    continue
                src_entries.add(_entry_key(rel_f))
                synced_files.append(rel_f)
                dst_file = dst_root / rel_dir / f
                _ensure_dst_dir(dst_file.parent)
                if dst_file.exists() or dst_file.is_symlink():
                    _backup_existing(rel_f, dst_file)
                else:
                    created_files.append(dst_file)
                _copy_with_retry(Path(dirpath) / f, dst_file)

        if not synced_files:
            raise RuntimeError("No files were copied during update sync.")

        # Pass 2a: Scoped mirror-delete inside delete_roots ONLY (never global dst_root).
        for root_rel in delete_roots:
            clean_root = root_rel.replace("\\", "/").strip("/")
            if not clean_root or _is_preserved(clean_root, preserve_relpaths):
                continue
            target_root = dst_root / Path(*clean_root.split("/"))
            if not target_root.is_dir() or target_root.is_symlink():
                continue

            for dirpath, dirnames, filenames in os.walk(target_root, topdown=False, onerror=_raise_walk_error):
                rel_dir = Path(dirpath).relative_to(dst_root)
                for f in filenames:
                    rel_f = _norm_rel(rel_dir / f)
                    if _is_preserved(rel_f, preserve_relpaths):
                        continue
                    if _entry_key(rel_f) not in src_entries:
                        _backup_existing(rel_f, Path(dirpath) / f)

                for d in dirnames:
                    rel_d = _norm_rel(rel_dir / d)
                    if _is_preserved(rel_d, preserve_relpaths) or _is_ancestor_of_preserved(rel_d, preserve_relpaths):
                        continue
                    if _entry_key(rel_d) not in src_entries:
                        stale_dir = Path(dirpath) / d
                        if stale_dir.is_symlink():
                            _backup_existing(rel_d, stale_dir)
                        elif stale_dir.is_dir():
                            try:
                                _make_writable(stale_dir)
                                stale_dir.rmdir()
                                removed_dirs.append(stale_dir)
                            except OSError:
                                # Non-empty (e.g. contains preserved descendant); keep it.
                                pass

        # Pass 2b: Remove exact stale files owned by the previous install's manifest.
        for prev_rel in previous_manifest_files:
            clean_rel = str(prev_rel or "").replace("\\", "/").strip("/")
            if not clean_rel or _is_preserved(clean_rel, preserve_relpaths):
                continue
            if _entry_key(clean_rel) in src_entries:
                continue
            stale_path = dst_root / Path(*clean_rel.split("/"))
            if stale_path.is_file() or stale_path.is_symlink():
                _backup_existing(clean_rel, stale_path)

        synced_files.sort()
        return synced_files
    except Exception as orig_exc:
        rollback_errors: list[str] = []
        for path in reversed(created_files):
            try:
                if path.exists() or path.is_symlink():
                    _remove_with_retry(path, attempts=4, delay=0.15)
            except Exception as exc:
                rollback_errors.append(f"remove {path}: {exc}")
        for d in reversed(created_dirs):
            try:
                if d.is_dir() and not d.is_symlink():
                    d.rmdir()
            except OSError:
                pass
        for d in reversed(removed_dirs):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                rollback_errors.append(f"mkdir {d}: {exc}")
        for rel_posix, slot in reversed(backed_up):
            target = dst_root / Path(*rel_posix.split("/"))
            try:
                if target.exists() or target.is_symlink():
                    _remove_with_retry(target, attempts=4, delay=0.15)
                _move_with_retry(slot, target, attempts=6, delay=0.2)
            except Exception as exc:
                rollback_errors.append(f"restore {rel_posix}: {exc}")
        raise SyncRollbackError(
            orig_exc,
            rolled_back=not rollback_errors,
            rollback_error="; ".join(rollback_errors[:5]),
        ) from orig_exc


def sync_tree(
    src_root: Path,
    dst_root: Path,
    preserve_relpaths: tuple[str, ...],
    *,
    sync_roots: tuple[str, ...] = (),
    delete_roots: tuple[str, ...] = (),
    previous_manifest_files: tuple[str, ...] = (),
) -> list[str]:
    """Compatibility wrapper over sync_tree_transactional using a temporary backup directory."""
    with tempfile.TemporaryDirectory(prefix="app_sync_bak_", dir=str(dst_root.resolve())) as bak:
        bak_path = Path(bak)
        preserve = tuple(preserve_relpaths) + (_norm_rel(bak_path.relative_to(dst_root.resolve())),)
        return sync_tree_transactional(
            src_root,
            dst_root,
            preserve,
            backup_root=bak_path / "backup",
            sync_roots=sync_roots,
            delete_roots=delete_roots,
            previous_manifest_files=previous_manifest_files,
        )


def codesign_macos_dylibs(install_root: Path) -> None:
    """Ad-hoc sign bundled .dylib files on macOS so Apple Silicon loads updated libraries."""
    if platform.system() != "Darwin" or not shutil.which("codesign"):
        return
    skip_dirs = {".venv", ".git", "__pycache__", "userdata", "webview_data", "models"}
    for dirpath, dirnames, filenames in os.walk(install_root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for name in filenames:
            if not name.endswith(".dylib"):
                continue
            dylib = Path(dirpath) / name
            try:
                subprocess.run(
                    ["codesign", "--force", "--sign", "-", str(dylib)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except Exception:
                pass


def refresh_macos_app_plist_version(macos_app_name: str, new_version: str) -> None:
    """Update CFBundleShortVersionString in ~/Applications/<App>.app if present."""
    if platform.system() != "Darwin" or not macos_app_name or not new_version:
        return
    plist = Path.home() / "Applications" / macos_app_name / "Contents" / "Info.plist"
    if not plist.is_file():
        return
    try:
        clean_ver = new_version.lstrip("vV")
        text = plist.read_text(encoding="utf-8")
        updated = re.sub(
            r"(<key>CFBundleShortVersionString</key>\s*<string>)[^<]*(</string>)",
            rf"\g<1>{clean_ver}\g<2>",
            text,
            count=1,
        )
        updated = re.sub(
            r"(<key>CFBundleVersion</key>\s*<string>)[^<]*(</string>)",
            rf"\g<1>{clean_ver}\g<2>",
            updated,
            count=1,
        )
        if updated != text:
            plist.write_text(updated, encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Detached apply runner (base Python -I -S -B, PID/supervisor wait, --apply)
# ---------------------------------------------------------------------------

def _relaunch_argv(spec: AppUpdateSpec) -> list[str]:
    if os.name == "nt" and spec.windows_exe_relpath:
        exe = spec.install_root / Path(*spec.windows_exe_relpath.split("/"))
        if exe.is_file():
            return [str(exe)]
    if platform.system() == "Darwin" and spec.macos_app_name:
        bundle = Path.home() / "Applications" / spec.macos_app_name
        if bundle.exists():
            return ["open", "-n", str(bundle)]
    py = venv_python_path(spec.venv_root)
    python_exe = str(py) if py.is_file() else sys.executable
    entry = spec.install_root / Path(*spec.entry_script_relpath.split("/"))
    return [python_exe, "-B", str(entry)]


def _helper_python_exe(venv_root: Path) -> str:
    """Resolve base Python outside .venv so the detached helper holds zero .venv handles."""
    cfg = venv_root / ".venv" / "pyvenv.cfg"
    if cfg.is_file():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip().lower() == "home":
                    home_dir = Path(val.strip())
                    names = ("pythonw.exe", "python.exe") if os.name == "nt" else ("python3", "python")
                    for name in names:
                        cand = home_dir / name
                        if cand.is_file():
                            return str(cand)
        except OSError:
            pass

    base_exe = getattr(sys, "_base_executable", "")
    if base_exe and Path(base_exe).is_file():
        base_path = Path(base_exe)
        if os.name == "nt":
            pw = base_path.with_name("pythonw.exe")
            if pw.is_file():
                return str(pw)
        return str(base_path)

    py = venv_python_path(venv_root)
    python_exe = str(py) if py.is_file() else sys.executable
    if os.name == "nt":
        pw = Path(python_exe).with_name("pythonw.exe")
        if pw.is_file():
            return str(pw)
    return python_exe


if os.name == "nt":
    import ctypes.wintypes as _wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", _wintypes.DWORD), ("dwHighDateTime", _wintypes.DWORD)]

    def _win_kernel32():
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = _wintypes.HANDLE
        k32.OpenProcess.argtypes = [_wintypes.DWORD, _wintypes.BOOL, _wintypes.DWORD]
        k32.OpenProcess.restype = _wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            _wintypes.HANDLE,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        k32.GetProcessTimes.restype = _wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            _wintypes.HANDLE,
            _wintypes.DWORD,
            _wintypes.LPWSTR,
            ctypes.POINTER(_wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = _wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [_wintypes.HANDLE, _wintypes.DWORD]
        k32.WaitForSingleObject.restype = _wintypes.DWORD
        k32.CloseHandle.argtypes = [_wintypes.HANDLE]
        k32.CloseHandle.restype = _wintypes.BOOL
        return k32

    def _win_handle_create_time(k32, handle) -> int:
        c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return 0
        return (int(c.dwHighDateTime) << 32) | int(c.dwLowDateTime)


def _current_process_create_time() -> int:
    if os.name != "nt":
        return 0
    try:
        k32 = _win_kernel32()
        return _win_handle_create_time(k32, k32.GetCurrentProcess())
    except Exception:
        return 0


def _parent_supervisor_info(spec: AppUpdateSpec) -> tuple[int, int]:
    """On Windows, detect if os.getppid() is our own launcher exe (Supervisor role)."""
    if os.name != "nt" or not spec.windows_exe_relpath:
        return 0, 0
    ppid = os.getppid()
    if ppid <= 0:
        return 0, 0
    expected_exe = (spec.install_root / Path(*spec.windows_exe_relpath.split("/"))).resolve()
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = _win_kernel32()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(ppid))
        if not handle:
            return 0, 0
        try:
            buf_len = _wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                return 0, 0
            actual_exe = Path(buf.value).resolve()
            if str(actual_exe).lower() == str(expected_exe).lower():
                return ppid, _win_handle_create_time(k32, handle)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        pass
    return 0, 0


def _wait_for_pid(
    pid: int,
    timeout_s: float = _WAIT_PID_TIMEOUT_S,
    expected_create_time: int = 0,
    log_file: Optional[Path] = None,
) -> bool:
    if pid <= 0:
        return True
    if os.name == "nt":
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        WAIT_OBJECT_0 = 0x00000000
        ERROR_INVALID_PARAMETER = 87
        k32 = _win_kernel32()
        handle = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return True
            if log_file:
                _log_line(log_file, f"OpenProcess({pid}) with query failed (err={err}); retrying SYNCHRONIZE-only.")
            handle = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
            if not handle:
                err2 = ctypes.get_last_error()
                if err2 == ERROR_INVALID_PARAMETER:
                    return True
                if log_file:
                    _log_line(log_file, f"OpenProcess({pid}) failed (err={err2}); assuming exited.")
                return True
            actual_ct = 0
        else:
            actual_ct = _win_handle_create_time(k32, handle)
        try:
            if expected_create_time > 0 and actual_ct > 0 and actual_ct != expected_create_time:
                if log_file:
                    _log_line(log_file, f"PID {pid} was reused by another process; original parent already exited.")
                return True
            wait_res = k32.WaitForSingleObject(handle, int(timeout_s * 1000))
        finally:
            k32.CloseHandle(handle)
        if wait_res != WAIT_OBJECT_0:
            return False
        time.sleep(0.4)
        return True

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            time.sleep(0.3)
            return True
        except PermissionError:
            pass
        time.sleep(0.15)
    return False


def _spawn_relaunch(relaunch_argv: list[str], cwd: Path, log_file: Path) -> None:
    if not relaunch_argv:
        return
    _log_line(log_file, f"Relaunching: {relaunch_argv}")
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(relaunch_argv, **kwargs)


def _run_apply_mode(cfg_path: Path) -> int:
    """Detached apply worker invoked via `base_python -I -S -B apply_runner.py --apply cfg.json`."""
    cfg = _read_json_file(cfg_path)
    if not cfg:
        return 2

    log_file = Path(cfg["log_file"])
    state_dir = Path(cfg["state_dir"])
    result_file = state_dir / "last_result.json"
    installed_manifest_file = state_dir / "installed_manifest.json"
    staging_base = Path(cfg["staging_base"]) if cfg.get("staging_base") else None
    venv_root = Path(cfg["venv_root"])
    install_root = Path(cfg["install_root"])
    relaunch_argv = list(cfg.get("relaunch_argv") or [])
    job = str(cfg.get("job") or "app")
    target_version = str(cfg.get("target_version") or "")
    app_name = str(cfg.get("app_name") or "App")
    apply_staging = bool(cfg.get("apply_staging"))
    apply_git = bool(cfg.get("apply_git"))
    code_updated = apply_staging or apply_git
    run_deps_upgrade = bool(cfg.get("run_deps_upgrade"))

    _log_line(
        log_file,
        f"Apply runner started (job={job}, mode={'git' if apply_git else 'zip' if apply_staging else 'deps'}, "
        f"target={target_version or 'deps'}, parent={cfg.get('parent_pid')})",
    )

    should_relaunch = False
    clean_staging_payload = False
    exit_code = 0

    def _write_result(
        *,
        status: str,
        message: str,
        error: str = "",
        step: str = "",
        rolled_back: bool = False,
        deps_pending: bool = False,
    ) -> None:
        payload = {
            "status": status,  # ok | error | deps_failed | aborted
            "job": job,
            "target_version": target_version,
            "step": step,
            "rolled_back": rolled_back,
            "deps_pending": deps_pending,
            "message": message,
            "error": _tail_lines(error),
            "timestamp": int(time.time()),
        }
        try:
            _write_json_atomic(result_file, payload)
        except Exception as exc:
            _log_line(log_file, f"Failed to write last_result.json: {exc!r}")

    try:
        parent_pid = int(cfg.get("parent_pid") or 0)
        parent_ct = int(cfg.get("parent_create_time") or 0)
        if not _wait_for_pid(parent_pid, timeout_s=_WAIT_PID_TIMEOUT_S, expected_create_time=parent_ct, log_file=log_file):
            msg = "Application did not close in time; update was not applied."
            _log_line(log_file, f"ABORT: {msg}")
            _write_result(status="aborted", step="wait_exit", message=msg)
            return 1

        sup_pid = int(cfg.get("supervisor_pid") or 0)
        sup_ct = int(cfg.get("supervisor_create_time") or 0)
        if sup_pid > 0:
            _wait_for_pid(sup_pid, timeout_s=8.0, expected_create_time=sup_ct, log_file=log_file)

        # Parent has exited; always relaunch in finally.
        should_relaunch = True

        if apply_staging:
            src_root = Path(cfg["staged_root"])
            manifest_path = Path(cfg["manifest_path"])
            backup_root = (staging_base / "backup") if staging_base else (venv_root / "userdata" / "update_staging" / "backup")

            try:
                manifest = verify_staged_payload(src_root, manifest_path)
            except Exception as exc:
                _log_line(log_file, f"ERROR: Staged payload verification failed: {exc}")
                _write_result(
                    status="error",
                    step="verify",
                    rolled_back=False,
                    message="Update files were missing or incomplete; no installed files were modified.",
                    error=str(exc),
                )
                clean_staging_payload = True
                return 1

            prev_manifest = _read_json_file(installed_manifest_file) or {}
            prev_files = tuple(prev_manifest.get("files") or ())
            preserve = tuple(cfg.get("preserve_relpaths") or ())
            sync_roots = tuple(manifest.get("sync_roots") or cfg.get("sync_roots") or ())
            delete_roots = tuple(manifest.get("delete_roots") or cfg.get("delete_roots") or ())

            _log_line(log_file, f"Syncing {src_root} -> {install_root} (files={manifest.get('file_count')})")
            try:
                synced_files = sync_tree_transactional(
                    src_root,
                    install_root,
                    preserve,
                    backup_root=backup_root,
                    sync_roots=sync_roots,
                    delete_roots=delete_roots,
                    previous_manifest_files=prev_files,
                )
            except SyncRollbackError as err:
                _log_line(log_file, f"ERROR: Sync failed (rolled_back={err.rolled_back}): {err}")
                if err.rolled_back and backup_root.exists():
                    shutil.rmtree(backup_root, ignore_errors=True)
                _write_result(
                    status="error",
                    step="sync",
                    rolled_back=err.rolled_back,
                    message=(
                        "Update could not replace application files and was rolled back to the previous version."
                        if err.rolled_back
                        else "Update failed while replacing files and rollback reported errors. See updater.log."
                    ),
                    error=str(err),
                )
                return 1

            try:
                _write_json_atomic(
                    installed_manifest_file,
                    {
                        "schema": 1,
                        "app_name": app_name,
                        "version": target_version,
                        "files": synced_files,
                        "updated_at": int(time.time()),
                    },
                )
            except Exception as exc:
                _log_line(log_file, f"Warning: could not save installed_manifest.json: {exc!r}")

            codesign_macos_dylibs(install_root)
            refresh_macos_app_plist_version(str(cfg.get("macos_app_name") or ""), target_version)

            if backup_root.exists():
                shutil.rmtree(backup_root, ignore_errors=True)
            clean_staging_payload = True

        if apply_git:
            git_info = cfg.get("git_info") if isinstance(cfg.get("git_info"), dict) else {}
            git_root_raw = str(git_info.get("git_root") or "")
            branch = str(git_info.get("branch") or "")
            target_sha = str(git_info.get("target_sha") or "")
            target_tag = str(git_info.get("target_tag") or "")
            has_submodules = bool(git_info.get("has_submodules"))
            git_bin = str(git_info.get("git_bin") or "") or None
            clean_staging_payload = True

            if not git_root_raw or not branch or not target_sha:
                msg = "Prepared git update metadata was incomplete; no repository files were modified."
                _log_line(log_file, f"ERROR: {msg}")
                _write_result(status="error", step="git", rolled_back=False, message=msg)
                return 1

            _log_line(
                log_file,
                f"Applying git update in {git_root_raw} (branch={branch}, target={target_sha[:8]}, "
                f"tag={target_tag or 'branch'}, submodules={has_submodules})",
            )
            try:
                apply_git_update(
                    Path(git_root_raw),
                    branch=branch,
                    target_sha=target_sha,
                    target_tag=target_tag,
                    has_submodules=has_submodules,
                    git_bin=git_bin,
                    on_status=lambda m: _log_line(log_file, m),
                    on_line=lambda ln: _log_line(log_file, ln),
                )
            except GitUpdateError as err:
                _log_line(log_file, f"ERROR: Git update failed (rolled_back={err.rolled_back}): {err}")
                _write_result(
                    status="error",
                    step="git",
                    rolled_back=err.rolled_back,
                    message=(
                        "Git update failed and was rolled back to the previous commit."
                        if err.rolled_back
                        else "Git update could not be applied; repository was left unchanged."
                    ),
                    error=str(err),
                )
                return 1

            codesign_macos_dylibs(install_root)
            refresh_macos_app_plist_version(str(cfg.get("macos_app_name") or ""), target_version)

        if run_deps_upgrade or code_updated:
            uv_bin = str(cfg.get("uv_bin") or "") or None
            extra_reqs = tuple(cfg.get("extra_requirements_relpaths") or ())
            extra_venvs = tuple(cfg.get("extra_venv_roots") or ())
            try:
                update_all_dependencies(
                    install_root,
                    venv_root,
                    extra_requirements_relpaths=extra_reqs,
                    extra_venv_roots=extra_venvs,
                    app_name=app_name,
                    uv_bin=uv_bin,
                    on_status=lambda m: _log_line(log_file, m),
                    on_line=lambda ln: _log_line(log_file, ln),
                )
            except Exception as exc:
                _log_line(log_file, f"ERROR: Dependency upgrade failed: {exc}")
                msg = (
                    f"{app_name} updated to {target_version}, but Python dependencies failed to upgrade."
                    if code_updated and target_version
                    else "Python dependencies failed to upgrade."
                )
                _write_result(
                    status="deps_failed",
                    step="deps",
                    deps_pending=True,
                    message=msg,
                    error=str(exc),
                )
                return 1

        ok_msg = (
            f"Updated {app_name} to {target_version} via Git."
            if apply_git and target_version
            else f"Updated {app_name} to {target_version}."
            if apply_staging and target_version
            else "Python dependencies updated successfully."
        )
        _log_line(log_file, f"SUCCESS: {ok_msg}")
        _write_result(status="ok", step="done", deps_pending=False, message=ok_msg)
        return 0
    except Exception as exc:
        exit_code = 1
        _log_line(log_file, f"Apply runner unexpected error: {exc!r}")
        _write_result(
            status="error",
            step="apply",
            rolled_back=False,
            message="Update failed unexpectedly. See updater.log for details.",
            error=repr(exc),
        )
        return exit_code
    finally:
        if clean_staging_payload and staging_base and staging_base.exists():
            for child_name in ("payload", "work", "manifest.json", "pending_update.json"):
                child = staging_base / child_name
                if child.exists():
                    try:
                        _remove_with_retry(child, attempts=3, delay=0.1)
                    except Exception:
                        pass
        if should_relaunch:
            try:
                _spawn_relaunch(relaunch_argv, venv_root, log_file)
            except Exception as exc:
                _log_line(log_file, f"ERROR: Failed to relaunch app: {exc!r}")
        try:
            cfg_path.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            runner_path = Path(__file__).resolve()
            if runner_path.name.startswith("apply_runner"):
                runner_path.unlink(missing_ok=True)
        except Exception:
            pass
        if clean_staging_payload and staging_base and staging_base.is_dir():
            try:
                staging_base.rmdir()
            except OSError:
                pass


def _spawn_apply_runner(payload: dict, staging_base: Path, venv_root: Path) -> None:
    staging_base.mkdir(parents=True, exist_ok=True)
    stamp = f"{os.getpid()}_{int(time.time() * 1000)}"
    runner_py = staging_base / f"apply_runner_{stamp}.py"
    cfg_json = staging_base / f"apply_cfg_{stamp}.json"
    shutil.copy2(Path(__file__).resolve(), runner_py)
    _write_json_atomic(cfg_json, payload)

    helper_py = _helper_python_exe(venv_root)
    argv = [helper_py, "-I", "-S", "-B", str(runner_py), "--apply", str(cfg_json)]
    kwargs: dict = {
        "cwd": str(staging_base),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(argv, **kwargs)
    except Exception:
        for f in (runner_py, cfg_json):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Stateful in-app update manager
# ---------------------------------------------------------------------------

class AppUpdater:
    def __init__(self, spec: AppUpdateSpec):
        self.spec = spec
        self._lock = threading.Lock()
        self._state_dir = spec.venv_root / "userdata" / "update_state"
        self._staging_base = spec.venv_root / "userdata" / "update_staging"
        self._staged_root: Optional[Path] = None
        self._manifest_path: Optional[Path] = None
        self._git_info: Optional[dict] = None
        self._effective_preserve: tuple[str, ...] = spec.preserve_relpaths
        self._effective_delete_roots: tuple[str, ...] = spec.delete_roots
        self._uv_bin: Optional[str] = None
        self._target_version: str = ""
        self._restart_token: int = 0
        installer_managed = is_installer_managed(spec)
        git_managed = is_git_managed(spec)
        self._state: dict = {
            "state": "idle",  # idle | checking | downloading | extracting | syncing | updating_deps | ready_to_restart | restarting | error
            "job": "",  # "" | "app" | "deps"
            "stage": "",
            "progress": 0,
            "error": "",
            "notice": None,
            "check_status": "",  # "" | "update_available" | "up_to_date" | "offline" | "rate_limited" | "not_found"
            "check_error": "",
            "checked_at": 0,
            "releases_url": releases_page_url(spec.releases_api),
            "deferred_apply": True,
            "disabled": spec.disabled,
            "disabled_reason": spec.disabled_reason,
            "dev_checkout": is_dev_checkout(spec),
            "installer_managed": installer_managed,
            "git_managed": git_managed,
            "update_mode": "installer" if installer_managed else "git" if git_managed else "zip",
            "app_name": spec.app_name,
            "current_version": "v" + spec.app_version.lstrip("vV"),
            "last_result": None,
        }
        if not spec.disabled:
            self._restore_on_startup()

    def _restore_on_startup(self) -> None:
        result_file = self._state_dir / "last_result.json"
        last_res = _read_json_file(result_file)
        if last_res:
            self._state["last_result"] = last_res

        if not self._staging_base.exists():
            return

        if is_installer_managed(self.spec):
            shutil.rmtree(self._staging_base, ignore_errors=True)
            return

        pending = _read_json_file(self._staging_base / "pending_update.json")
        if not pending or pending.get("job") != "app":
            shutil.rmtree(self._staging_base, ignore_errors=True)
            return

        target_ver = str(pending.get("target_version") or "")
        target_nums = parse_version_numbers(target_ver)
        cur_nums = parse_version_numbers(self.spec.app_version)

        if not target_nums or target_nums <= cur_nums:
            shutil.rmtree(self._staging_base, ignore_errors=True)
            return

        pending_mode = str(pending.get("update_mode") or "zip").lower()
        if pending_mode == "git":
            git_info = pending.get("git_info")
            if (
                not is_git_managed(self.spec)
                or not isinstance(git_info, dict)
                or not str(git_info.get("git_root") or "")
                or not str(git_info.get("branch") or "")
                or not _GIT_SHA_RE.fullmatch(str(git_info.get("target_sha") or ""))
            ):
                shutil.rmtree(self._staging_base, ignore_errors=True)
                return
            self._git_info = dict(git_info)
            self._staged_root = None
            self._manifest_path = None
            self._uv_bin = _usable_uv_bin(str(pending.get("uv_bin") or "")) or find_uv()
            self._target_version = target_ver
            self._state.update(
                state="ready_to_restart",
                job="app",
                stage=f"{target_ver} is ready via Git. Restart to update repository and upgrade dependencies.",
                progress=100,
                notice=pending.get("notice"),
                check_status="update_available",
                deferred_apply=True,
            )
            return

        staged_root = self._staging_base / "payload"
        manifest_path = self._staging_base / "manifest.json"
        try:
            manifest = verify_staged_payload(staged_root, manifest_path)
        except Exception:
            shutil.rmtree(self._staging_base, ignore_errors=True)
            return

        self._git_info = None
        self._staged_root = staged_root
        self._manifest_path = manifest_path
        self._effective_preserve = tuple(manifest.get("preserve_relpaths") or self.spec.preserve_relpaths)
        self._effective_delete_roots = tuple(manifest.get("delete_roots") or self.spec.delete_roots)
        self._uv_bin = _usable_uv_bin(str(pending.get("uv_bin") or "")) or find_uv()
        self._target_version = target_ver
        self._state.update(
            state="ready_to_restart",
            job="app",
            stage=f"{target_ver} is ready. Restart to apply files and upgrade dependencies.",
            progress=100,
            notice=pending.get("notice"),
            check_status="update_available",
            deferred_apply=True,
        )

    def _set(self, **changes) -> None:
        with self._lock:
            self._state = {**self._state, **changes}

    def _is_busy_locked(self) -> bool:
        return self._state["state"] in (
            "checking", "downloading", "extracting", "syncing", "updating_deps", "restarting"
        )

    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self._state)
            installer_managed = is_installer_managed(self.spec)
            git_managed = is_git_managed(self.spec)
            snap["dev_checkout"] = is_dev_checkout(self.spec)
            snap["installer_managed"] = installer_managed
            snap["git_managed"] = git_managed
            snap["update_mode"] = "installer" if installer_managed else "git" if git_managed else "zip"
            snap["disabled"] = self.spec.disabled
            snap["disabled_reason"] = self.spec.disabled_reason
            return snap

    def dismiss_last_result(self) -> dict:
        with self._lock:
            self._state["last_result"] = None
        try:
            (self._state_dir / "last_result.json").unlink(missing_ok=True)
        except OSError:
            pass
        return self.snapshot()

    def check_notice(self, timeout: float = 5.0) -> Optional[dict]:
        if self.spec.disabled:
            return None
        with self._lock:
            if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                return self._state.get("notice")
        release, status, detail = _fetch_release_status(self.spec.releases_api, self.spec.app_name, timeout=timeout)
        now_ms = int(time.time() * 1000)
        if status != "ok" or not isinstance(release, dict):
            return None
        notice = _notice_from_release(self.spec, release)
        if not notice:
            with self._lock:
                if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                    return self._state.get("notice")
                self._state["notice"] = None
                self._state["check_status"] = "up_to_date"
                self._state["check_error"] = ""
                self._state["checked_at"] = now_ms
            return None
        with self._lock:
            if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                return self._state.get("notice")
            self._state["notice"] = notice
            self._state["check_status"] = "update_available"
            self._state["check_error"] = ""
            self._state["checked_at"] = now_ms
        return notice

    def check_now(self, timeout: float = 10.0) -> dict:
        if self.spec.disabled:
            raise PermissionError(self.spec.disabled_reason or "Updates are disabled in this mode.")
        with self._lock:
            if self._is_busy_locked() or (self._state["state"] == "ready_to_restart" and self._state.get("job") == "app"):
                return dict(self._state)
        release, status, detail = _fetch_release_status(self.spec.releases_api, self.spec.app_name, timeout=timeout)
        now_ms = int(time.time() * 1000)
        if status != "ok" or not isinstance(release, dict):
            with self._lock:
                if not self._is_busy_locked() and not (self._state["state"] == "ready_to_restart" and self._state.get("job") == "app"):
                    self._state["check_status"] = status
                    self._state["check_error"] = detail
                    self._state["checked_at"] = now_ms
                return dict(self._state)

        notice = _notice_from_release(self.spec, release)
        if not notice:
            with self._lock:
                if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                    return dict(self._state)
                self._state["notice"] = None
                self._state["check_status"] = "up_to_date"
                self._state["check_error"] = ""
                self._state["checked_at"] = now_ms
                if self._state["state"] == "error" and self._state.get("job") == "app":
                    self._state.update(state="idle", job="", stage="", error="", progress=0)
                return dict(self._state)

        with self._lock:
            if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                return dict(self._state)
            self._state["notice"] = notice
            self._state["check_status"] = "update_available"
            self._state["check_error"] = ""
            self._state["checked_at"] = now_ms
            if self._state["state"] == "error" and self._state.get("job") == "app":
                self._state.update(state="idle", job="", stage="", error="", progress=0)
            return dict(self._state)

    def start_update(self) -> dict:
        if self.spec.disabled:
            raise PermissionError(self.spec.disabled_reason or "Updates are disabled in this mode.")
        if is_installer_managed(self.spec):
            raise RuntimeError(
                "This Windows installation is managed by the Inno Setup installer. "
                "Download and run the latest .exe installer from the Release Page to update."
            )
        with self._lock:
            if self._is_busy_locked():
                return dict(self._state)
            if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                return dict(self._state)
            self._state.update(
                state="checking",
                job="app",
                stage="Checking latest release...",
                progress=2,
                error="",
                deferred_apply=True,
            )
        threading.Thread(target=self._run_update, daemon=True, name="app-updater").start()
        return self.snapshot()

    def start_deps_update(self) -> dict:
        if self.spec.disabled:
            raise PermissionError(self.spec.disabled_reason or "Updates are disabled in this mode.")
        with self._lock:
            if self._is_busy_locked():
                return dict(self._state)
            if self._state["state"] == "ready_to_restart" and self._state.get("job") == "app":
                raise RuntimeError("An app update is already ready to restart. Restart to finish it first.")
            self._state.update(
                state="updating_deps",
                job="deps",
                stage="Checking uv package manager...",
                progress=15,
                error="",
                deferred_apply=True,
            )
        threading.Thread(target=self._run_deps_update, daemon=True, name="app-deps-updater").start()
        return self.snapshot()

    def _run_deps_update(self) -> None:
        try:
            uv_bin = ensure_uv(
                app_name=self.spec.app_name,
                on_status=lambda msg: self._set(stage=msg, progress=40),
            )
            py_path = venv_python_path(self.spec.venv_root)
            if not py_path.is_file():
                self._set(stage="Creating Python 3.13 virtual environment...", progress=70)
                code, out = _run_logged([uv_bin, "venv", "--clear", "--python", "3.13"], self.spec.venv_root)
                if code != 0 or not py_path.is_file():
                    raise RuntimeError(f"Failed to create .venv:\n{out}")
            with self._lock:
                self._uv_bin = uv_bin
            self._set(
                state="ready_to_restart",
                job="deps",
                stage="Ready to upgrade dependencies. Restart to apply updates and relaunch.",
                progress=100,
                deferred_apply=True,
            )
        except Exception as exc:
            self._set(
                state="error",
                job="deps",
                stage="Dependency update preparation failed.",
                error=str(exc) or exc.__class__.__name__,
            )

    def _run_update(self) -> None:
        staging_base = self._staging_base
        work_dir = staging_base / "work"
        payload_dir = staging_base / "payload"
        manifest_path = staging_base / "manifest.json"
        pending_path = staging_base / "pending_update.json"
        keep_staging = False
        try:
            release, status, detail = _fetch_release_status(self.spec.releases_api, self.spec.app_name, timeout=15.0)
            if status != "ok" or not isinstance(release, dict):
                raise RuntimeError(detail or "Unable to reach GitHub Releases.")
            notice = _notice_from_release(self.spec, release)
            if not notice:
                raise RuntimeError("Already up to date.")
            self._set(notice=notice, check_status="update_available", check_error="")

            if is_git_managed(self.spec):
                self._set(state="downloading", stage=f"Fetching {notice['version']} via Git...", progress=20)
                git_info = prepare_git_update(
                    self.spec,
                    target_tag=str(notice.get("tag_name") or ""),
                    target_version=notice["version"],
                    on_status=lambda msg: self._set(stage=msg, progress=45),
                )
                self._set(state="updating_deps", stage="Checking uv package manager...", progress=80)
                uv_bin = ensure_uv(
                    app_name=self.spec.app_name,
                    on_status=lambda msg: self._set(stage=msg),
                )
                if staging_base.exists():
                    _remove_with_retry(staging_base)
                staging_base.mkdir(parents=True, exist_ok=True)
                _write_json_atomic(
                    pending_path,
                    {
                        "schema": 1,
                        "job": "app",
                        "update_mode": "git",
                        "target_version": notice["version"],
                        "notice": notice,
                        "uv_bin": uv_bin,
                        "git_info": git_info,
                        "created_at": int(time.time()),
                    },
                )
                with self._lock:
                    self._git_info = git_info
                    self._staged_root = None
                    self._manifest_path = None
                    self._uv_bin = uv_bin
                    self._target_version = notice["version"]
                keep_staging = True
                ref_label = git_info.get("target_ref_label") or notice["version"]
                self._set(
                    state="ready_to_restart",
                    stage=f"{notice['version']} ({ref_label}) is ready via Git. Restart to update repository and upgrade dependencies.",
                    progress=100,
                    deferred_apply=True,
                )
                return

            zip_url = notice.get("zip_url") or ""
            if not zip_url:
                raise RuntimeError(
                    f"Release {notice['version']} does not have a .zip package attached. Use the release page instead."
                )

            if staging_base.exists():
                _remove_with_retry(staging_base)
            work_dir.mkdir(parents=True, exist_ok=True)

            zip_path = work_dir / _sanitize_filename(notice.get("zip_name") or "release.zip", "release.zip")
            extract_dir = work_dir / "extracted"
            extract_dir.mkdir(parents=True, exist_ok=True)

            self._set(state="downloading", stage=f"Downloading {notice['version']}...", progress=5)

            def on_dl(done: int, total: int) -> None:
                mb_done = done / (1024 * 1024)
                if total > 0:
                    pct = 5 + int((done / total) * 55)
                    mb_tot = total / (1024 * 1024)
                    self._set(
                        progress=min(60, pct),
                        stage=f"Downloading {notice['version']} ({mb_done:.1f} / {mb_tot:.1f} MB)...",
                    )
                else:
                    self._set(
                        progress=min(55, 10 + int(mb_done * 2)),
                        stage=f"Downloading {notice['version']} ({mb_done:.1f} MB)...",
                    )

            download_file(
                zip_url,
                zip_path,
                app_name=self.spec.app_name,
                expected_size=int(notice.get("zip_size") or 0),
                expected_sha256=str(notice.get("zip_sha256") or ""),
                on_progress=on_dl,
            )

            self._set(state="extracting", stage="Extracting release archive...", progress=65)
            safe_extract_zip(zip_path, extract_dir)
            extracted_root = find_extracted_root(
                extract_dir,
                self.spec.anchor_relpath,
                self.spec.extra_required_relpaths,
            )
            zip_path.unlink(missing_ok=True)

            effective_preserve, effective_delete_roots = _prepare_submodule_and_preserve(
                self.spec,
                extracted_root,
                work_dir,
                on_status=lambda msg: self._set(stage=msg, progress=74),
            )

            self._set(state="extracting", stage="Verifying staged files...", progress=80)
            if payload_dir.exists():
                _remove_with_retry(payload_dir)
            _move_with_retry(extracted_root, payload_dir)

            manifest = build_staging_manifest(
                payload_dir,
                app_name=self.spec.app_name,
                from_version=self.spec.app_version,
                target_version=notice["version"],
                anchor_relpath=self.spec.anchor_relpath,
                extra_required_relpaths=self.spec.extra_required_relpaths,
                preserve_relpaths=effective_preserve,
                sync_roots=self.spec.sync_roots,
                delete_roots=effective_delete_roots,
            )
            _write_json_atomic(manifest_path, manifest)
            verify_staged_payload(payload_dir, manifest_path)

            self._set(state="updating_deps", stage="Checking uv package manager...", progress=88)
            uv_bin = ensure_uv(
                app_name=self.spec.app_name,
                on_status=lambda msg: self._set(stage=msg),
            )

            _write_json_atomic(
                pending_path,
                {
                    "schema": 1,
                    "job": "app",
                    "update_mode": "zip",
                    "target_version": notice["version"],
                    "notice": notice,
                    "uv_bin": uv_bin,
                    "created_at": int(time.time()),
                },
            )

            shutil.rmtree(work_dir, ignore_errors=True)
            with self._lock:
                self._git_info = None
                self._staged_root = payload_dir
                self._manifest_path = manifest_path
                self._effective_preserve = effective_preserve
                self._effective_delete_roots = effective_delete_roots
                self._uv_bin = uv_bin
                self._target_version = notice["version"]
            keep_staging = True
            self._set(
                state="ready_to_restart",
                stage=f"{notice['version']} is ready. Restart to apply files and upgrade dependencies.",
                progress=100,
                deferred_apply=True,
            )
        except Exception as exc:
            self._set(state="error", stage="Update failed.", error=str(exc) or exc.__class__.__name__)
        finally:
            if not keep_staging and staging_base.exists():
                shutil.rmtree(staging_base, ignore_errors=True)

    def _on_restart_timeout(self, token: int) -> None:
        with self._lock:
            if self._restart_token != token or self._state["state"] != "restarting":
                return
            self._state.update(
                state="ready_to_restart",
                stage="App did not close automatically. Click Restart again or close the app manually.",
            )

    def schedule_restart(self) -> dict:
        if self.spec.disabled:
            raise PermissionError(self.spec.disabled_reason or "Updates are disabled in this mode.")
        with self._lock:
            if self._state["state"] != "ready_to_restart":
                raise RuntimeError("No completed update is ready to restart.")
            job = self._state.get("job") or "app"
            prev_stage = self._state.get("stage", "")
            staged_root = self._staged_root
            manifest_path = self._manifest_path
            git_info = dict(self._git_info) if self._git_info else None
            effective_preserve = self._effective_preserve
            effective_delete_roots = self._effective_delete_roots
            uv_bin = _usable_uv_bin(self._uv_bin)
            target_version = self._target_version
            # Atomically claim the restarting transition before releasing the lock
            # so concurrent requests cannot spawn duplicate apply_runner workers.
            self._restart_token += 1
            token = self._restart_token
            self._state["state"] = "restarting"
            self._state["stage"] = "Restarting..."

        apply_git = bool(job == "app" and git_info)
        apply_staging = bool(job == "app" and not apply_git and staged_root and manifest_path)
        if job == "app":
            if apply_git:
                assert git_info is not None
                if not str(git_info.get("git_root") or "") or not _GIT_SHA_RE.fullmatch(str(git_info.get("target_sha") or "")):
                    self._set(state="error", stage="Update failed.", error="Prepared git update metadata is missing. Please retry.")
                    raise RuntimeError("Prepared git update metadata is missing. Please retry.")
            elif not apply_staging:
                self._set(state="error", stage="Update failed.", error="Staged update files are missing. Please retry.")
                raise RuntimeError("Staged update files are missing. Please retry.")
            else:
                try:
                    assert staged_root is not None and manifest_path is not None
                    verify_staged_payload(staged_root, manifest_path)
                except Exception as exc:
                    self._set(state="error", stage="Staged update is no longer valid.", error=str(exc))
                    raise RuntimeError(str(exc)) from exc

        log_file = self.spec.venv_root / "userdata" / "log" / "updater.log"
        sup_pid, sup_ct = _parent_supervisor_info(self.spec)
        payload = {
            "app_name": self.spec.app_name,
            "job": job,
            "target_version": target_version,
            "parent_pid": os.getpid(),
            "parent_create_time": _current_process_create_time(),
            "supervisor_pid": sup_pid,
            "supervisor_create_time": sup_ct,
            "apply_staging": apply_staging,
            "apply_git": apply_git,
            "git_info": git_info or {},
            "run_deps_upgrade": True,
            "staged_root": str(staged_root) if apply_staging and staged_root else "",
            "manifest_path": str(manifest_path) if apply_staging and manifest_path else "",
            "staging_base": str(self._staging_base),
            "state_dir": str(self._state_dir),
            "install_root": str(self.spec.install_root),
            "venv_root": str(self.spec.venv_root),
            "preserve_relpaths": list(effective_preserve),
            "sync_roots": list(self.spec.sync_roots),
            "delete_roots": list(effective_delete_roots),
            "extra_requirements_relpaths": list(self.spec.extra_requirements_relpaths),
            "extra_venv_roots": list(self.spec.extra_venv_roots),
            "macos_app_name": self.spec.macos_app_name,
            "uv_bin": uv_bin or "",
            "relaunch_argv": _relaunch_argv(self.spec),
            "log_file": str(log_file),
        }

        try:
            _spawn_apply_runner(payload, self._staging_base, self.spec.venv_root)
        except Exception:
            self._set(state="ready_to_restart", stage=prev_stage)
            raise

        hook = self.spec.before_restart_hook or self.spec.before_sync_hook
        if hook:
            try:
                hook()
            except Exception:
                pass

        watchdog = threading.Timer(_RESTART_WATCHDOG_S, self._on_restart_timeout, args=(token,))
        watchdog.daemon = True
        watchdog.start()
        return self.snapshot()


# ---------------------------------------------------------------------------
# CLI entrypoint (usable via `python -m app.logic.updater ...`)
# ---------------------------------------------------------------------------

def run_cli(spec: AppUpdateSpec, argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=f"{spec.app_name} updater & dependency manager")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Check GitHub Releases for a newer version")
    group.add_argument("--update", action="store_true", help="Update via Git (in a git checkout) or release .zip, and upgrade dependencies")
    group.add_argument("--update-deps", action="store_true", help="Upgrade Python dependencies via uv only")
    parser.add_argument("--allow-dev", action="store_true", help="Force release .zip update instead of Git commands inside a git checkout")
    args = parser.parse_args(argv)

    if spec.disabled:
        print(f"[UPDATER] Disabled: {spec.disabled_reason}", file=sys.stderr)
        return 2

    if args.allow_dev:
        os.environ["APP_ALLOW_DEV_UPDATE"] = "1"

    if args.check:
        release, status, detail = _fetch_release_status(spec.releases_api, spec.app_name, timeout=10.0)
        if status != "ok" or not isinstance(release, dict):
            print(f"[UPDATER] {detail}", file=sys.stderr)
            return 1
        notice = _notice_from_release(spec, release)
        if not notice:
            print(f"{spec.app_name} v{spec.app_version} is up to date.")
            return 0
        print(json.dumps(notice, indent=2))
        return 0

    if args.update_deps:
        update_all_dependencies(
            spec.install_root,
            spec.venv_root,
            extra_requirements_relpaths=spec.extra_requirements_relpaths,
            extra_venv_roots=spec.extra_venv_roots,
            app_name=spec.app_name,
            on_status=print,
        )
        print("[UPDATER] Dependencies updated.")
        return 0

    if is_installer_managed(spec):
        print(
            "[UPDATER] Windows installer (.exe) detected; download and run the latest .exe installer "
            "from the GitHub Release Page to update.",
            file=sys.stderr,
        )
        return 2

    release, status, detail = _fetch_release_status(spec.releases_api, spec.app_name, timeout=15.0)
    if status != "ok" or not isinstance(release, dict):
        print(f"[UPDATER] {detail}", file=sys.stderr)
        return 1
    notice = _notice_from_release(spec, release)
    if not notice:
        print(f"{spec.app_name} v{spec.app_version} is already up to date.")
        return 0

    if is_git_managed(spec):
        try:
            git_info = prepare_git_update(
                spec,
                target_tag=str(notice.get("tag_name") or ""),
                target_version=notice["version"],
                on_status=lambda msg: print(f"[UPDATER] {msg}"),
            )
            apply_git_update(
                Path(git_info["git_root"]),
                branch=git_info["branch"],
                target_sha=git_info["target_sha"],
                target_tag=str(git_info.get("target_tag") or ""),
                has_submodules=bool(git_info.get("has_submodules")),
                git_bin=git_info.get("git_bin"),
                on_status=lambda msg: print(f"[UPDATER] {msg}"),
                on_line=print,
            )
        except Exception as exc:
            print(f"[UPDATER] Git update failed: {exc}", file=sys.stderr)
            return 1
        codesign_macos_dylibs(spec.install_root)
        refresh_macos_app_plist_version(spec.macos_app_name, notice["version"])
        update_all_dependencies(
            spec.install_root,
            spec.venv_root,
            extra_requirements_relpaths=spec.extra_requirements_relpaths,
            extra_venv_roots=spec.extra_venv_roots,
            app_name=spec.app_name,
            on_status=print,
        )
        print(f"[UPDATER] Successfully updated {spec.app_name} to {notice['version']} via Git.")
        return 0

    zip_url = notice.get("zip_url")
    if not zip_url:
        print(f"[UPDATER] Release {notice['version']} has no .zip asset: {notice['url']}", file=sys.stderr)
        return 1

    staging_base = spec.venv_root / "userdata" / "update_staging"
    state_dir = spec.venv_root / "userdata" / "update_state"
    installed_manifest_file = state_dir / "installed_manifest.json"
    work_dir = staging_base / "work"
    payload_dir = staging_base / "payload"
    manifest_path = staging_base / "manifest.json"
    backup_root = staging_base / "backup"

    try:
        if staging_base.exists():
            _remove_with_retry(staging_base)
        work_dir.mkdir(parents=True, exist_ok=True)
        zip_path = work_dir / _sanitize_filename(notice.get("zip_name") or "release.zip", "release.zip")
        extract_dir = work_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        print(f"[UPDATER] Downloading {notice['version']} from {zip_url}...")
        download_file(
            zip_url,
            zip_path,
            app_name=spec.app_name,
            expected_size=int(notice.get("zip_size") or 0),
            expected_sha256=str(notice.get("zip_sha256") or ""),
        )
        print("[UPDATER] Extracting archive...")
        safe_extract_zip(zip_path, extract_dir)
        extracted_root = find_extracted_root(
            extract_dir,
            spec.anchor_relpath,
            spec.extra_required_relpaths,
        )
        effective_preserve, effective_delete_roots = _prepare_submodule_and_preserve(
            spec,
            extracted_root,
            work_dir,
            on_status=lambda msg: print(f"[UPDATER] {msg}"),
        )
        _move_with_retry(extracted_root, payload_dir)
        manifest = build_staging_manifest(
            payload_dir,
            app_name=spec.app_name,
            from_version=spec.app_version,
            target_version=notice["version"],
            anchor_relpath=spec.anchor_relpath,
            extra_required_relpaths=spec.extra_required_relpaths,
            preserve_relpaths=effective_preserve,
            sync_roots=spec.sync_roots,
            delete_roots=effective_delete_roots,
        )
        _write_json_atomic(manifest_path, manifest)
        verify_staged_payload(payload_dir, manifest_path)

        prev_manifest = _read_json_file(installed_manifest_file) or {}
        prev_files = tuple(prev_manifest.get("files") or ())
        print(f"[UPDATER] Syncing {manifest['file_count']} files into {spec.install_root}...")
        synced_files = sync_tree_transactional(
            payload_dir,
            spec.install_root,
            effective_preserve,
            backup_root=backup_root,
            sync_roots=spec.sync_roots,
            delete_roots=effective_delete_roots,
            previous_manifest_files=prev_files,
        )
        _write_json_atomic(
            installed_manifest_file,
            {
                "schema": 1,
                "app_name": spec.app_name,
                "version": notice["version"],
                "files": synced_files,
                "updated_at": int(time.time()),
            },
        )
        codesign_macos_dylibs(spec.install_root)
        refresh_macos_app_plist_version(spec.macos_app_name, notice["version"])
    finally:
        if staging_base.exists():
            shutil.rmtree(staging_base, ignore_errors=True)

    update_all_dependencies(
        spec.install_root,
        spec.venv_root,
        extra_requirements_relpaths=spec.extra_requirements_relpaths,
        extra_venv_roots=spec.extra_venv_roots,
        app_name=spec.app_name,
        on_status=print,
    )
    print(f"[UPDATER] Successfully updated {spec.app_name} to {notice['version']}.")
    return 0


def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Shared detached update applier")
    parser.add_argument("--apply", metavar="CFG_JSON", required=True, help="Apply staged update config JSON")
    args = parser.parse_args(argv)
    return _run_apply_mode(Path(args.apply))


if __name__ == "__main__":
    raise SystemExit(_main())
