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

"""Local Steam library state lookup for the store-page button."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _steam_libraries(steam_path: Path) -> list[Path]:
    libs: list[Path] = []
    try:
        from sff.core.storage.vdf import get_steam_libs

        for lib in get_steam_libs(steam_path):
            p = Path(lib)
            if p not in libs:
                libs.append(p)
    except Exception:
        pass
    default = steam_path / "steamapps"
    if default.exists() and default.parent not in libs:
        libs.insert(0, default.parent)
    # Some installs keep a separate steamapps library folder under steam_path.
    if steam_path not in libs:
        libs.append(steam_path)
    return libs


def _appmanifest_paths(steam_path: Path, app_id: str) -> list[Path]:
    found: list[Path] = []
    for lib in _steam_libraries(steam_path):
        for candidate in (
            lib / "steamapps" / f"appmanifest_{app_id}.acf",
            lib / f"appmanifest_{app_id}.acf",
        ):
            if candidate.exists() and candidate not in found:
                found.append(candidate)
    return found


def _slssteam_has_app(app_id: str, steam_path: Path) -> bool:
    try:
        from sff.linux.slssteam import detect_steam_type, get_slssteam_config_dir
    except Exception:
        return False
    candidates = []
    try:
        candidates.append(get_slssteam_config_dir(detect_steam_type()) / "config.yaml")
    except Exception:
        pass
    env_cfg = Path.home() / ".config" / "SLSsteam" / "config.yaml"
    if env_cfg not in candidates:
        candidates.append(env_cfg)
    for cfg in candidates:
        if not cfg.exists():
            continue
        try:
            text = cfg.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        # Match the app id only inside AppIds / AdditionalApps / DlcData
        # sections so comments or unrelated settings do not false-positive.
        for section in ("AppIds", "AdditionalApps", "DlcData", "FakeAppIds"):
            m = re.search(
                rf"^{section}:\s*(.*?)(?=^[A-Za-z_]|\Z)",
                text,
                re.MULTILINE | re.DOTALL,
            )
            if not m:
                continue
            if re.search(rf"(?m)^\s*(?:-\s*)?['\"]?{re.escape(app_id)}['\"]?\s*:", m.group(1)):
                return True
            if re.search(rf"(?m)^\s*-\s*['\"]?{re.escape(app_id)}['\"]?(?:\s|$|#)", m.group(1)):
                return True
    return False


def _vdf_apps_contains(path: Path, app_id: str, root_keys: tuple[str, ...]) -> bool:
    try:
        from sff.core.storage.vdf import vdf_load

        data = vdf_load(path)
    except Exception:
        return False
    cur: Any = data
    for key in root_keys:
        if not isinstance(cur, dict):
            return False
        cur = cur.get(key)
        if cur is None:
            return False
    if isinstance(cur, dict):
        return app_id in {str(k) for k in cur.keys()}
    return False


def _steam_owned_or_known(steam_path: Path, app_id: str) -> bool:
    """Best-effort check of Steam localconfig app records."""
    # User localconfig apps include owned/launched/injected titles.
    userdata = steam_path / "userdata"
    try:
        if userdata.exists():
            for cfg in userdata.glob("*/config/localconfig.vdf"):
                if _vdf_apps_contains(
                    cfg,
                    app_id,
                    ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps"),
                ):
                    return True
    except Exception:
        pass
    # InstallConfigStore lists installed/known apps on some builds.
    try:
        if _vdf_apps_contains(
            steam_path / "config" / "config.vdf",
            app_id,
            ("InstallConfigStore", "Software", "Valve", "Steam", "apps"),
        ):
            return True
    except Exception:
        pass
    return False


def check_library_state(
    steam_path: Path | str | None,
    app_id: str,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    app_id = str(app_id or "").strip()
    result = {
        "appid": app_id,
        "in_library": False,
        "installed": False,
        "registered": False,
        "owned": False,
        "reasons": [],
    }
    if not steam_path or not app_id.isdigit():
        return result
    steam = Path(steam_path)

    manifests = _appmanifest_paths(steam, app_id)
    if manifests:
        result["installed"] = True
        result["in_library"] = True
        result["reasons"].append("appmanifest")

    # Lua installed by SteaMidra / LumaCore / SteamTools.
    for lua_dir in (
        steam / "config" / "stplug-in",
        steam / "config" / "stplug_in",
    ):
        if (lua_dir / f"{app_id}.lua").exists() or (lua_dir / f"{app_id}.lua.disabled").exists():
            result["registered"] = True
            result["in_library"] = True
            if "lua" not in result["reasons"]:
                result["reasons"].append("lua")
            break

    # Saved Lua backup (SteaMidra data dir + legacy cwd folder).
    saved_dirs = []
    if data_dir:
        saved_dirs.append(Path(data_dir) / "saved_lua")
    saved_dirs.append(Path.cwd() / "saved_lua")
    for saved in saved_dirs:
        try:
            if (saved / f"{app_id}.lua").exists():
                result["registered"] = True
                result["in_library"] = True
                if "saved_lua" not in result["reasons"]:
                    result["reasons"].append("saved_lua")
                break
        except Exception:
            pass

    if _slssteam_has_app(app_id, steam):
        result["registered"] = True
        result["in_library"] = True
        if "slssteam" not in result["reasons"]:
            result["reasons"].append("slssteam")

    if _steam_owned_or_known(steam, app_id):
        result["owned"] = True
        result["in_library"] = True
        if "steam_account" not in result["reasons"]:
            result["reasons"].append("steam_account")

    return result
