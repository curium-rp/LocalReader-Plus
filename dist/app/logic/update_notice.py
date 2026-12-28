"""Startup update notice: GitHub's latest release against APP_VERSION.

Tags may be written any way that leads with dotted numbers ("v1.4", "v-2.2");
only those numbers are compared. Checked on each startup so a newer release
briefly appears in the UI and fades out. Offline, rate-limited, submodule mode,
or no release yet: None.
"""

from .app_updater import parse_version_numbers as _numbers
from .updater import updater


def pending_notice():
    """Return the latest newer release to announce (with .zip metadata), or None."""
    return updater.check_notice(timeout=5.0)
