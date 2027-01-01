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

"""Fallback downloader for depot-only adds.

Depot-only adds prepare manifests + a pending ACF and rely on Steam to
download the game content.  That works for apps Steam actually licenses,
but for apps unlocked through SLSsteam's AdditionalApps Steam can mark the
install as completed without downloading anything (manifest request code
is denied and the app ends up "Fully Installed" at 0 B).

These helpers wait briefly for Steam to show real download progress, and
when it does not, download the prepared depots with SteaMidra's native CDN
downloader and finalise the ACF with the real installed size.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# ACF StateFlags bits used by Steam while an update is actually running.
_UPDATE_ACTIVE_FLAGS = (
    256       # UpdateRunning
    | 512     # UpdatePaused
    | 1024    # UpdateStarted
    | 2048    # Uninstalling
    | 8192    # Reconfiguring
    | 16384   # Validating
    | 32768   # AddingFiles
    | 65536   # Preallocating
    | 131072  # Staging
    | 262144  # Committing
)


def _dir_has_content(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        for child in path.iterdir():
            try:
                if child.is_file():
                    if child.stat().st_size > 0:
                        return True
                elif child.is_dir() and _dir_has_content(child):
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _read_acf_state(acf_file: Path) -> dict:
    try:
        from sff.core.storage.vdf import vdf_load
        if not acf_file.exists():
            return {}
        data = vdf_load(acf_file) or {}
        state = data.get("AppState")
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _int_value(value, default: int = 0) -> int:
    try:
        return int(str(value or default).strip() or default)
    except (TypeError, ValueError):
        return default


def _steam_made_progress(state: dict) -> bool:
    if not state:
        return False
    if _int_value(state.get("SizeOnDisk")) > 0:
        return True
    for key in ("BytesDownloaded", "BytesStaged", "BytesToStage"):
        if _int_value(state.get(key)) > 0:
            return True
    return False


def wait_for_steam_download(
    steam_path,
    lib_path,
    app_id,
    installdir,
    *,
    timeout: float = 12.0,
    poll: float = 0.4,
) -> bool:
    """Return True when Steam shows real download/install progress.

    Steam can briefly flip the ACF to "Fully Installed" with 0 B and no
    files on disk when it has nothing to download (the exact 0 B bug).
    Detect that case early so the native fallback can start right away.
    """
    steam_root = Path(steam_path) if steam_path else None
    lib_root = Path(lib_path) if lib_path else steam_root
    if lib_root is None:
        return False
    app_id_str = str(app_id)
    game_dir = lib_root / "steamapps" / "common" / str(installdir or app_id_str)
    dl_dirs = [
        lib_root / "steamapps" / "downloading" / app_id_str,
        lib_root / "steamapps" / "temp" / app_id_str,
    ]
    acf_file = lib_root / "steamapps" / f"appmanifest_{app_id_str}.acf"

    deadline = time.monotonic() + max(0.0, timeout)
    extended = False
    while time.monotonic() < deadline:
        if _dir_has_content(game_dir):
            return True
        for d in dl_dirs:
            if _dir_has_content(d):
                return True

        state = _read_acf_state(acf_file)
        if _steam_made_progress(state):
            return True

        if state:
            flags = _int_value(state.get("StateFlags"))
            if flags & _UPDATE_ACTIVE_FLAGS:
                # Give a real Steam update a little extra time to commit
                # its first non-empty staged files.
                if not extended:
                    deadline = max(deadline, time.monotonic() + 10.0)
                    extended = True
            elif (flags & 4) and not (flags & 2):
                # Steam marked the install fully installed while size and
                # disk content are still zero: nothing was downloaded.
                if _int_value(state.get("SizeOnDisk")) <= 0:
                    return False

        time.sleep(max(0.05, poll))

    return _dir_has_content(game_dir) or _steam_made_progress(
        _read_acf_state(acf_file)
    )


def download_pending_depots(
    app_id,
    depots,
    manifests,
    lib_path,
    steam_path,
    installdir,
    *,
    print_fn=print,
    progress_cb=None,
) -> tuple[bool, int]:
    """Download the prepared depots with the native CDN/DDMod pipeline."""
    from sff.downloads.depot_downloader import run_download

    manifest_map = {
        str(k): str(v)
        for k, v in (manifests or {}).items()
        if str(k).isdigit() and str(v).isdigit()
    }
    depot_map = {}
    for depot_id, value in (depots or {}).items():
        did = str(depot_id)
        if not did.isdigit():
            continue
        if isinstance(value, dict):
            depot_map[did] = value
        else:
            depot_map[did] = {"key": str(value or "")}
    selected = [d for d in manifest_map if d in depot_map]
    if not selected:
        selected = list(manifest_map.keys())
    if not selected:
        return False, 0

    game_data = {
        "appid": str(app_id),
        "depots": depot_map,
        "manifests": manifest_map,
        "installdir": str(installdir or ""),
    }

    def _on_progress(frac):
        if progress_cb is None:
            return
        try:
            progress_cb(max(0.0, min(1.0, float(frac))))
        except Exception:
            pass

    try:
        ok, size = run_download(
            game_data,
            selected,
            Path(lib_path),
            Path(steam_path),
            print_fn=print_fn,
            progress_cb=_on_progress if progress_cb is not None else None,
        )
    except Exception as exc:
        logger.exception("Native fallback download failed for %s: %s", app_id, exc)
        return False, 0
    return bool(ok and int(size or 0) > 0), int(size or 0)


def finalize_downloaded_acf(
    acf_writer,
    parsed_lua,
    manifest_map,
    lib_path,
    size_on_disk,
    game_name,
    app_info=None,
) -> str:
    """Write the post-download (fully installed) ACF and return buildid."""
    buildid = "0"
    acf_manifest_map = {
        str(k): str(v)
        for k, v in (manifest_map or {}).items()
        if str(v).isdigit()
    }
    acf_depot_sizes = {}
    try:
        from sff.lua.writer import depot_sizes_from_app_info
        if isinstance(app_info, dict):
            acf_depot_sizes.update(
                depot_sizes_from_app_info(app_info, acf_manifest_map)
            )
    except Exception:
        pass
    try:
        bid = (
            ((app_info or {}).get("depots", {}) or {})
            .get("branches", {})
            .get("public", {})
            .get("buildid")
        )
        if bid:
            buildid = str(bid)
    except Exception:
        pass
    acf_writer.write_acf_direct(
        parsed_lua,
        acf_manifest_map,
        int(size_on_disk or 0),
        buildid=buildid,
        depot_sizes=acf_depot_sizes,
        game_name=game_name,
        state_flags="4",
    )
    try:
        if hasattr(acf_writer, "patch_workshop_acf"):
            acf_writer.patch_workshop_acf(parsed_lua)
    except Exception:
        pass
    return buildid
