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

"""Steam Play compatibility-tool mapping helpers for Linux.

Steam builds its per-app compatibility-tool mapping from appinfo when a new
licence is injected by SLSsteam.  For freshly-added native Linux titles the
first mapping scan can run before Steam has downloaded the app's appinfo,
leaving the app with no mapping.  Launching then fails with:

    Tool 0 "" is unknown for appID <id>.   (AppError_51:
    "compatibility tool configuration failed")

We fix that by telling the running Steam client to use the native tool for
apps that ship a Linux launch option (through the official JS API
``SteamClient.Apps.SpecifyCompatTool(appid, "native")``).  If Steam's CEF
endpoint is unavailable we fall back to writing the same per-app entry to
``config.vdf`` so the next Steam start picks it up.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CEF_DEBUG_URL = "http://127.0.0.1:8080/json"


def app_has_native_linux_launch(app_info: dict | None) -> bool:
    """Return True when Steam appinfo declares a native Linux executable."""
    if not isinstance(app_info, dict):
        return False
    config = app_info.get("config")
    if not isinstance(config, dict):
        return False
    launches = config.get("launch")
    if not isinstance(launches, dict):
        return False
    app_os = ""
    common = app_info.get("common")
    if isinstance(common, dict):
        app_os = str(common.get("oslist") or "").lower()
    app_os_set = {x.strip() for x in app_os.split(",") if x.strip()}
    for entry in launches.values():
        if not isinstance(entry, dict):
            continue
        if not str(entry.get("executable") or "").strip():
            continue
        entry_type = str(entry.get("type") or "").strip().lower()
        if entry_type == "none":
            continue
        lcfg = entry.get("config")
        oslist = ""
        if isinstance(lcfg, dict):
            oslist = str(lcfg.get("oslist") or "").lower()
        if oslist:
            platforms = {x.strip() for x in oslist.split(",") if x.strip()}
            if "linux" in platforms:
                return True
            continue
        if not app_os_set or "linux" in app_os_set:
            return True
    return False


def _compat_mapping_path(steam_path: Path | str) -> Path:
    return Path(steam_path) / "config" / "config.vdf"


def _get_compat_mapping(steam_path: Path | str) -> dict[str, Any]:
    try:
        from sff.core.storage.vdf import vdf_load
        from sff.core.utils import enter_path

        config_path = _compat_mapping_path(steam_path)
        if not config_path.exists():
            return {}
        data = vdf_load(config_path)
        mapping = enter_path(
            data,
            "InstallConfigStore",
            "Software",
            "Valve",
            "Steam",
            "CompatToolMapping",
            ignore_case=True,
        )
        return mapping if isinstance(mapping, dict) else {}
    except Exception:
        return {}


def _has_user_override(steam_path: Path | str, app_id: str) -> bool:
    entry = _get_compat_mapping(steam_path).get(str(app_id))
    if not isinstance(entry, dict):
        return False
    name = str(entry.get("name") or "").strip().lower()
    return bool(name and name != "native")


def _write_mapping_config(steam_path: Path | str, app_id: str, tool_name: str = "native") -> bool:
    """Persist the mapping in config.vdf for the next Steam start."""
    try:
        from sff.core.storage.vdf import VDFLoadAndDumper
        from sff.core.utils import enter_path

        config_path = _compat_mapping_path(steam_path)
        if not config_path.exists():
            return False
        with VDFLoadAndDumper(config_path) as data:
            mapping = enter_path(
                data,
                "InstallConfigStore",
                "Software",
                "Valve",
                "Steam",
                "CompatToolMapping",
                mutate=True,
                ignore_case=True,
            )
            mapping[str(app_id)] = {
                "name": tool_name,
                "config": "",
                "priority": "250",
            }
        return True
    except Exception as exc:
        logger.debug("Could not write compat mapping for %s: %s", app_id, exc)
        return False


def _specify_via_steam_cdp(app_id: str, tool_name: str = "native") -> bool:
    """Call SteamClient.Apps.SpecifyCompatTool in Steam's SharedJSContext."""
    try:
        import httpx
        from sff.store_plugin.cdp_ws import CdpClient
    except Exception:
        return False
    try:
        resp = httpx.get(_CEF_DEBUG_URL, timeout=1.5)
        if resp.status_code != 200:
            return False
        tabs = resp.json()
    except Exception:
        return False
    if isinstance(tabs, dict):
        tabs = tabs.get("data") or []
    if not isinstance(tabs, list):
        return False
    # SharedJSContext is the only Steam CEF target with SteamClient.Apps.
    ordered = sorted(
        (t for t in tabs if isinstance(t, dict)),
        key=lambda t: 0 if str(t.get("title") or "") == "SharedJSContext" else 1,
    )
    expr = (
        "(async()=>{try{"
        "if(!window.SteamClient||!SteamClient.Apps||"
        "typeof SteamClient.Apps.SpecifyCompatTool!=='function')return 'noapi';"
        f"await SteamClient.Apps.SpecifyCompatTool({int(app_id)},{tool_name!r});"
        "return 'ok';"
        "}catch(e){return 'err:'+e}})()"
    )
    for tab in ordered:
        url = str(tab.get("url") or "")
        title = str(tab.get("title") or "")
        if title != "SharedJSContext" and "steamloopback.host" not in url:
            continue
        ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            continue
        client = None
        try:
            client = CdpClient(ws_url, timeout=3.0)
            result = client.call(
                "Runtime.evaluate",
                {
                    "expression": expr,
                    "returnByValue": True,
                    "awaitPromise": True,
                },
                timeout=4.0,
            )
            value = (result.get("result") or {}).get("value")
            if value == "ok":
                return True
        except Exception:
            continue
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    return False


def ensure_native_compat_tool(
    steam_path: Path | str | None,
    app_id: Any,
    app_info: dict | None = None,
    *,
    log=None,
) -> bool:
    """Ensure Steam maps a native Linux app to its native runtime.

    Preserves an explicit user-selected Proton/compat-tool override.
    Returns True when the app is native-Linux and has a mapping (or mapping
    was successfully applied).
    """
    if not sys.platform.startswith("linux"):
        return False
    if steam_path is None:
        return False
    app_id_str = str(app_id or "").strip()
    if not app_id_str.isdigit():
        return False
    if _has_user_override(steam_path, app_id_str):
        logger.debug(
            "Preserving existing compatibility-tool override for app %s",
            app_id_str,
        )
        return False

    info = app_info if isinstance(app_info, dict) and app_info else None
    if not info or not isinstance(info.get("config"), dict):
        try:
            from sff.lua.metadata import fetch_app_info_fast
            info = fetch_app_info_fast(app_id_str, timeout=2.5) or info
        except Exception:
            info = info or {}
    if not app_has_native_linux_launch(info):
        return False

    existing = _get_compat_mapping(steam_path).get(app_id_str)
    existing_name = (
        str(existing.get("name") or "").strip().lower()
        if isinstance(existing, dict) else ""
    )
    if existing_name == "native":
        # Already mapped; still ensure the in-memory Steam client knows if
        # CDP is available (cheap no-op when it already does).
        _specify_via_steam_cdp(app_id_str, "native")
        return True

    ok = _specify_via_steam_cdp(app_id_str, "native")
    if not ok:
        ok = _write_mapping_config(steam_path, app_id_str, "native")
    if ok:
        logger.info(
            "Steam compatibility tool mapped to native for app %s (%s)",
            app_id_str,
            "live client" if _specify_via_steam_cdp is not None else "config",
        )
        if callable(log):
            try:
                log(f"Compatibility tool: native mapping ensured for app {app_id_str}")
            except Exception:
                pass
    else:
        logger.debug(
            "Could not ensure native compatibility mapping for app %s",
            app_id_str,
        )
    return ok


def heal_managed_native_compat_tools(steam_path: Path | str | None) -> int:
    """Backfill missing native mappings for existing SteaMidra Lua entries."""
    if not sys.platform.startswith("linux") or steam_path is None:
        return 0
    fixed = 0
    try:
        from sff.store_plugin.dlc_state import iter_local_lua_entries

        mapping = _get_compat_mapping(steam_path)
        seen: set[str] = set()
        for app_id, _path, _source in iter_local_lua_entries(steam_path):
            aid = str(app_id or "").strip()
            if not aid.isdigit() or aid in seen:
                continue
            seen.add(aid)
            if len(seen) > 80:
                break
            entry = mapping.get(aid)
            if isinstance(entry, dict) and str(entry.get("name") or "").strip():
                continue
            try:
                if ensure_native_compat_tool(steam_path, aid):
                    fixed += 1
            except Exception:
                continue
    except Exception as exc:
        logger.debug("heal_managed_native_compat_tools failed: %s", exc)
    return fixed
