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

"""Fast, non-blocking metadata lookups for imports and Lua management.

The old import path fell back to the Steam CM session with a 35 second
timeout when the HTTP mirror had no entry. On Linux that made a two-file
import take minutes before anything was written. These helpers only use the
persistent cache, the bundled local store catalogue, and short-timeout HTTP
lookups; they never open a Steam CM connection and never prompt on stdin.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

_APP_INFO_TTL = 7 * 24 * 3600
_HTTP_TIMEOUT = 4.0
_NEGATIVE_TTL = 60.0
_NEGATIVE_CACHE: dict[str, float] = {}
_NEGATIVE_LOCK = threading.Lock()


def _app_cache_key(app_id) -> str:
    return f"app_info_{app_id}"


def _cached_app_info(app_id) -> dict:
    try:
        from sff.core.cache import get_cache
        data = get_cache().get_stale(_app_cache_key(app_id))
        if isinstance(data, dict) and (data.get("common") or data.get("depots")):
            return data
    except Exception:
        pass
    return {}


def _store_app_info(app_id, payload: dict) -> None:
    try:
        from sff.core.cache import get_cache
        get_cache().set(_app_cache_key(app_id), payload, ttl=_APP_INFO_TTL)
    except Exception:
        pass


def cached_game_name(app_id) -> str:
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return ""
    info = _cached_app_info(app_id)
    name = str(((info.get("common") or {}) if isinstance(info, dict) else {}).get("name") or "")
    if name:
        return name
    try:
        from sff.game_list_fallback import get_app_name_cached
        name = get_app_name_cached(app_id)
        if name:
            return name
    except Exception:
        pass
    return ""


def fetch_app_info_fast(app_id, timeout: float = _HTTP_TIMEOUT) -> dict:
    """Fetch app metadata with a hard, short network budget.

    Order: persistent cache -> local fallback name -> SteamCMD HTTP mirror.
    Never touches Steam CM (which used to add a 35s timeout per import).
    """
    app_id = str(app_id or "").strip()
    if not app_id.isdigit() or len(app_id) > 12:
        return {}

    cached = _cached_app_info(app_id)
    local_name = ""
    try:
        from sff.game_list_fallback import get_app_name_cached
        local_name = get_app_name_cached(app_id)
    except Exception:
        local_name = ""

    if cached:
        # Ensure the local name is present even if the cached payload only
        # carried depot metadata.
        if local_name and not ((cached.get("common") or {}).get("name")):
            cached.setdefault("common", {})["name"] = local_name
        return cached

    now = time.time()
    with _NEGATIVE_LOCK:
        miss_expires = _NEGATIVE_CACHE.get(app_id, 0.0)
    if miss_expires > now:
        if local_name:
            return {"common": {"name": local_name}, "depots": {}}
        return {}

    payload = None
    try:
        from sff.network.steam_client import fetch_app_info_http
        payload = fetch_app_info_http(app_id, timeout=timeout)
    except Exception as exc:
        logger.debug("fetch_app_info_fast mirror failed for %s: %s", app_id, exc)
        payload = None

    if isinstance(payload, dict) and payload:
        with _NEGATIVE_LOCK:
            _NEGATIVE_CACHE.pop(app_id, None)
        if local_name and not ((payload.get("common") or {}).get("name")):
            payload.setdefault("common", {})["name"] = local_name
        _store_app_info(app_id, payload)
        return payload

    with _NEGATIVE_LOCK:
        _NEGATIVE_CACHE[app_id] = now + _NEGATIVE_TTL
    if local_name:
        return {"common": {"name": local_name}, "depots": {}}
    return {}


def lookup_game_name(app_id, app_info: dict | None = None, timeout: float = _HTTP_TIMEOUT) -> str:
    """Resolve a display name quickly and without any stdin prompt."""
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return ""
    if isinstance(app_info, dict):
        name = str((app_info.get("common") or {}).get("name") or "").strip()
        if name:
            return name
    info = _cached_app_info(app_id)
    if info:
        name = str((info.get("common") or {}).get("name") or "").strip()
        if name:
            return name
    try:
        from sff.game_list_fallback import get_app_name_cached
        name = str(get_app_name_cached(app_id) or "").strip()
        if name:
            return name
    except Exception:
        pass
    # Last resort: short Steam store appdetails request (no Steam CM login).
    try:
        import httpx
        resp = httpx.get(
            f"https://store.steampowered.com/api/appdetails/?appids={app_id}&l=english",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code == 200:
            data = resp.json() or {}
            entry = data.get(app_id) if isinstance(data, dict) else None
            if isinstance(entry, dict) and entry.get("success"):
                name = str((entry.get("data") or {}).get("name") or "").strip()
                if name:
                    return name
    except Exception as exc:
        logger.debug("lookup_game_name store fallback failed for %s: %s", app_id, exc)
    return ""
