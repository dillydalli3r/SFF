# SteaMidra - Steam game setup and manifest tool (SFF)
# Copyright (c) 2025-2026 Midrag (https://github.com/Midrags)
#
# This file is part of SteaMidra.
#
# SteaMidra is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# SteaMidra is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with SteaMidra.  If not, see <https://www.gnu.org/licenses/>.

"""User-session autostart integration.

On Linux, KDE Plasma (and other freedesktop desktops) run applications listed
in ``$XDG_CONFIG_HOME/autostart`` when the user signs in.  The entry created
here launches SteaMidra with ``--tray`` so the main window stays hidden and
only the tray icon appears.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

AUTOSTART_FILENAME = "steamidra.desktop"
TRAY_FLAG = "--tray"


def is_enabled_value(value) -> bool:
    """Normalise bool/string settings values."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def autostart_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart" / AUTOSTART_FILENAME


def _quote_exec_arg(arg: str) -> str:
    """Quote one argument for the freedesktop ``Exec=`` key."""
    text = str(arg).replace("%", "%%")
    needs_quotes = not text or any(
        ch in text for ch in ' \t\n"\'\\><~|&;$*?#()`'
    )
    if needs_quotes:
        text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def launch_command() -> list[str]:
    """Build the command used by the autostart entry.

    In an AppImage, ``sys.executable`` points inside the ephemeral mount
    (``/tmp/.mount_...``) which disappears after exit.  ``$APPIMAGE`` is the
    real AppImage path and must be used instead.
    """
    appimage = (os.environ.get("APPIMAGE") or "").strip()
    if appimage:
        return [appimage, TRAY_FLAG]
    if getattr(sys, "frozen", False):
        return [sys.executable, TRAY_FLAG]
    # Source checkout: python /path/to/Main_gui.py --tray
    script = Path(sys.argv[0]) if sys.argv else Path("Main_gui.py")
    try:
        script = script.resolve()
    except Exception:
        pass
    if script.suffix == ".py" and script.exists():
        return [sys.executable, str(script), TRAY_FLAG]
    return [sys.executable, "-m", "Main_gui", TRAY_FLAG]


def build_desktop_entry() -> str:
    exec_line = " ".join(_quote_exec_arg(arg) for arg in launch_command())
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=SteaMidra\n"
        "Comment=Steam game setup and manifest tool\n"
        f"Exec={exec_line}\n"
        "Icon=SteaMidra\n"
        "Terminal=false\n"
        "Categories=Utility;\n"
        "StartupNotify=false\n"
        "Hidden=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def enable_autostart() -> bool:
    """Create/update the per-user autostart entry."""
    path = autostart_file()
    try:
        content = build_desktop_entry()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                if path.read_text(encoding="utf-8", errors="ignore") == content:
                    return True
            except Exception:
                pass
        fd, tmp_name = tempfile.mkstemp(
            prefix="steamidra-autostart.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(tmp_name, 0o644)
            Path(tmp_name).replace(path)
        finally:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except Exception:
                pass
        logger.info("Autostart entry enabled: %s", path)
        return True
    except Exception as exc:
        logger.warning("Could not enable autostart entry %s: %s", path, exc)
        return False


def disable_autostart() -> bool:
    """Remove our per-user autostart entry if present."""
    path = autostart_file()
    try:
        path.unlink(missing_ok=True)
        logger.info("Autostart entry disabled: %s", path)
        return True
    except Exception as exc:
        logger.warning("Could not remove autostart entry %s: %s", path, exc)
        return False


def sync_autostart(enabled) -> bool:
    if is_enabled_value(enabled):
        return enable_autostart()
    return disable_autostart()
