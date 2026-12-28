"""LocalReader Plus updater instance and CLI entrypoint.

Disabled automatically when launched as a FalcoType submodule (LOCALREADER_MODE=falcotype).
"""

import sys
from pathlib import Path

from ..config import APP_NAME, APP_VERSION, RELEASES_API
from ..runtime import runtime
from .app_updater import AppUpdateSpec, AppUpdater, run_cli

DIST_ROOT = Path(__file__).resolve().parents[2]

PRESERVE_RELPATHS = (
    ".venv",
    "userdata",
    "webview_data",
    "app/models",
    "app/devtool.py",
    "Audio files",
    "bin",
    "error.log",
    "engine_setup.cmd",
    "COPYING",
    "LocalReader Plus.exe",
)

spec = AppUpdateSpec(
    app_name=APP_NAME,
    app_version=APP_VERSION,
    releases_api=RELEASES_API,
    install_root=DIST_ROOT,
    venv_root=DIST_ROOT,
    anchor_relpath="main.py",
    extra_required_relpaths=("app/config.py",),
    entry_script_relpath="main.py",
    preserve_relpaths=PRESERVE_RELPATHS,
    preserve_if_missing_relpaths=("localreader_icons",),
    delete_roots=("app", "speech_core"),
    windows_exe_relpath="LocalReader Plus.exe",
    macos_app_name="LocalReader Plus.app",
    disabled=bool(runtime.submodule),
    disabled_reason="Updates are managed by FalcoType when running in submodule mode." if runtime.submodule else "",
)

updater = AppUpdater(spec)


if __name__ == "__main__":
    raise SystemExit(run_cli(spec, sys.argv[1:]))
