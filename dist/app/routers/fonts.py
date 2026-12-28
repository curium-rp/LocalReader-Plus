"""Custom fonts API for LocalReader-Plus.

In standalone mode, reads/writes LocalReader's userdata/fonts/.
When launched as a FalcoType submodule, shares FalcoType's userdata/fonts/ via runtime.fonts_dir.
"""

from pathlib import Path

from .. import config
from ..logic.custom_fonts import create_fonts_router
from ..logic.shell_paths import open_path_in_os
from ..runtime import runtime


def active_fonts_dir() -> Path:
    return runtime.fonts_dir if runtime.fonts_dir is not None else config.fonts_dir


router = create_fonts_router(active_fonts_dir, open_path_in_os)
