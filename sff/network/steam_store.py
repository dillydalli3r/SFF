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

"""
Fetch game names and app details from Steam store (HTTP). No Steam client login.
Used when local ACF is missing and as fallback for DLC check when Steam API times out.
"""

import re
import logging
import threading
import time

import httpx

logger = logging.getLogger(__name__)

# Store page title: "Game Name on Steam" or "Save 60% on Game Name on Steam"
_STEAM_TITLE_RE = re.compile(
    r"<title>\s*(.+)\s+(?:on|en)\s+Steam\s*</title>",
    re.IGNORECASE | re.DOTALL,
)
_STORE_TIMEOUT = 12.0
_STORE_DETAILS_TTL = 6 * 3600
_STORE_NEGATIVE_TTL = 60.0
_STORE_NEGATIVE_CACHE: dict[str, float] = {}
_STORE_CACHE_LOCK = threading.Lock()
_STORE_API_DELAY = 0.4  # seconds between store API calls to avoid rate limit
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _store_get_json(url, timeout=None):
    try:
        resp = httpx.get(
            url,
            timeout=_STORE_TIMEOUT if timeout is None else timeout,
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        return resp.json()
    except (httpx.TimeoutException, httpx.RequestError, ValueError) as e:
        logger.debug("Store API request failed: %s", e)
        return None


def _store_cache_get(key):
    try:
        from sff.core.cache import get_cache
        return get_cache().get(key)
    except Exception:
        return None


def _store_cache_set(key, value):
    try:
        from sff.core.cache import get_cache
        get_cache().set(key, value, ttl=_STORE_DETAILS_TTL)
    except Exception:
        pass


def get_app_details_from_store(app_id, timeout=None):
    """
    Fetch app details from Steam Store API (no login).
    Returns dict with "name" (str) and "dlc" (list of int app ids), or None on failure.
    Results are cached on disk for a few hours and failures are negatively
    cached briefly so repeated DLC checks never stall on the store API.
    """
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return None
    cache_key = f"store_details_{app_id}"
    cached = _store_cache_get(cache_key)
    if isinstance(cached, dict):
        return cached
    now = time.time()
    with _STORE_CACHE_LOCK:
        miss_expires = _STORE_NEGATIVE_CACHE.get(cache_key, 0.0)
    if miss_expires > now:
        return None
    url = f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=english"
    data = _store_get_json(url, timeout=timeout)
    if not data or not isinstance(data, dict):
        with _STORE_CACHE_LOCK:
            _STORE_NEGATIVE_CACHE[cache_key] = now + _STORE_NEGATIVE_TTL
        return None
    app_data = data.get(app_id)
    if not app_data or not app_data.get("success") or "data" not in app_data:
        with _STORE_CACHE_LOCK:
            _STORE_NEGATIVE_CACHE[cache_key] = now + _STORE_NEGATIVE_TTL
        return None
    inner = app_data["data"]
    name = inner.get("name") or ""
    dlc = inner.get("dlc")
    if not isinstance(dlc, list):
        dlc = []
    dlc_ids = [int(x) for x in dlc if isinstance(x, (int, str)) and str(x).isdigit()]
    result = {"name": name, "type": str(inner.get("type") or ""), "dlc": dlc_ids}
    with _STORE_CACHE_LOCK:
        _STORE_NEGATIVE_CACHE.pop(cache_key, None)
    _store_cache_set(cache_key, result)
    return result


def get_dlc_list_from_store(base_id):
    """
    Get base app name and DLC app id list from Store API (no Steam client).
    Returns (base_name, dlc_ids) or None on failure.
    """
    details = get_app_details_from_store(base_id)
    if not details:
        return None
    return (details["name"] or f"App {base_id}", details["dlc"])


def get_dlc_names_from_store(dlc_ids):
    """
    Fetch DLC names from Store API (one request per id, with short delay).
    Returns dict mapping app_id -> name; missing names are "DLC <id>".
    """
    result = {}
    for i, app_id in enumerate(dlc_ids):
        if i > 0:
            time.sleep(_STORE_API_DELAY)
        details = get_app_details_from_store(app_id)
        if details and details.get("name"):
            result[app_id] = details["name"]
        else:
            result[app_id] = f"DLC {app_id}"
    return result


def get_app_name_from_store(app_id):
    """
    Fetch app name from Steam store page (no Steam client login).
    Returns None on failure or if title cannot be parsed.
    """
    url = f"https://store.steampowered.com/app/{app_id}/"
    try:
        resp = httpx.get(
            url,
            timeout=_STORE_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        html = resp.text
    except (httpx.TimeoutException, httpx.RequestError) as e:
        logger.debug("Store fetch failed for %s: %s", app_id, e)
        return None

    m = _STEAM_TITLE_RE.search(html)
    if not m:
        return None
    name = m.group(1).strip()
    # Trim " en " suffix if present (e.g. Spanish page)
    if " en " in name:
        name = name.split(" en ")[-1].strip()
    # Optional: strip "Save N% on " prefix for cleaner display
    if name.lower().startswith("save ") and " on " in name:
        parts = name.split(" on ", 1)
        if len(parts) == 2 and parts[0].strip().endswith("%"):
            name = parts[1].strip()
    return name if name else None
