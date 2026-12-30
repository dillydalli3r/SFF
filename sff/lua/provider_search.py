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

"""Search Hubcap Manifest + Ryuu Manifests for importable Lua games."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from sff.network import ryuu_http as _ryuu_http

logger = logging.getLogger(__name__)

RYUU_GAMES_URL = "https://generator.ryuu.lol/files/games.json"
_RYUU_CACHE_TTL = 24 * 60 * 60
_ryuu_lock = threading.Lock()
_ryuu_games: list[tuple[str, str, str]] | None = None
_ryuu_loaded_at = 0.0


def _ryuu_cache_path() -> Path:
    try:
        from sff.core.utils import sff_data_dir

        return sff_data_dir() / "ryuu_games_cache.json"
    except Exception:
        return Path.cwd() / "ryuu_games_cache.json"


def _load_ryuu_cache_file() -> tuple[list[tuple[str, str, str]], float]:
    path = _ryuu_cache_path()
    try:
        if not path.is_file():
            return [], 0.0
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return [], 0.0
        fetched_at = float(data.get("fetched_at") or 0.0)
        rows = []
        for row in data.get("games") or []:
            if isinstance(row, list) and len(row) >= 2:
                rows.append((str(row[0]), str(row[1]), str(row[2]) if len(row) > 2 else "game"))
        return rows, fetched_at
    except Exception as exc:
        logger.debug("Ryuu games cache read failed: %s", exc)
        return [], 0.0


def _fetch_ryuu_games(timeout: float = 60.0) -> list[tuple[str, str, str]]:
    try:
        resp = _ryuu_http.get(
            RYUU_GAMES_URL,
            headers={"User-Agent": "SteaMidra"},
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            logger.debug("Ryuu games.json returned HTTP %s", resp.status_code)
            return []
        data = resp.json()
    except Exception as exc:
        logger.debug("Ryuu games.json fetch failed: %s", exc)
        return []
    rows: list[tuple[str, str, str]] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("appid") or item.get("app_id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not aid.isdigit() or not name:
                continue
            rows.append((aid, name, str(item.get("type") or "game")))
    elif isinstance(data, dict):
        # Some mirrors expose {appid: name} or {appid: {...}}.
        for aid, value in data.items():
            if not str(aid).isdigit():
                continue
            if isinstance(value, str):
                rows.append((str(aid), value, "game"))
            elif isinstance(value, dict):
                name = str(value.get("name") or "").strip()
                if name:
                    rows.append((str(aid), name, str(value.get("type") or "game")))
    if rows:
        try:
            path = _ryuu_cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"fetched_at": time.time(), "games": rows}),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception as exc:
            logger.debug("Ryuu games cache write failed: %s", exc)
    return rows


def get_ryuu_games(*, force: bool = False) -> list[tuple[str, str, str]]:
    global _ryuu_games, _ryuu_loaded_at
    now = time.time()
    with _ryuu_lock:
        if (
            not force
            and _ryuu_games is not None
            and now - _ryuu_loaded_at < _RYUU_CACHE_TTL
        ):
            return list(_ryuu_games)
        if not force:
            file_rows, fetched_at = _load_ryuu_cache_file()
            if file_rows and (now - fetched_at) < _RYUU_CACHE_TTL:
                _ryuu_games = file_rows
                _ryuu_loaded_at = now
                return list(file_rows)
    rows = _fetch_ryuu_games()
    if rows:
        with _ryuu_lock:
            _ryuu_games = rows
            _ryuu_loaded_at = time.time()
        return list(rows)
    # Fall back to even a stale cache if the fetch failed.
    with _ryuu_lock:
        if _ryuu_games is None:
            stale, _ts = _load_ryuu_cache_file()
            if stale:
                _ryuu_games = stale
                _ryuu_loaded_at = 0.0
            else:
                _ryuu_games = []
        return list(_ryuu_games or [])


def _hubcap_search(query: str, limit: int = 60) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings
        from sff.network.store_browser import StoreApiClient

        key = (get_setting(Settings.HUBCAP_KEY) or "").strip()
        if not key:
            return results
        client = StoreApiClient(key, timeout=12.0)
        try:
            page = client.get_library(limit=100, offset=0, search=query, sort_by="updated")
            for g in page.games or []:
                if not g.app_id:
                    continue
                results[str(g.app_id)] = {
                    "app_id": str(g.app_id),
                    "name": g.name or f"App {g.app_id}",
                    "providers": ["hubcap"],
                    "hubcap_available": bool(g.status),
                    "last_updated": g.last_updated or "",
                }
            try:
                search_hits = client.search_library(query, limit=50, search_by_appid=False)
            except Exception:
                search_hits = []
            for g in search_hits or []:
                if not g.app_id:
                    continue
                aid = str(g.app_id)
                if aid in results:
                    continue
                results[aid] = {
                    "app_id": aid,
                    "name": g.name or f"App {g.app_id}",
                    "providers": ["hubcap"],
                    "hubcap_available": bool(g.status),
                    "last_updated": g.last_updated or "",
                }
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Hubcap provider search failed: %s", exc)
    return results


def _ryuu_search(query: str, limit: int = 60) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings

        if not (
            (get_setting(Settings.RYUU_API_KEY) or "").strip()
            or (get_setting(Settings.RYUU_KEY) or "").strip()
        ):
            return results
    except Exception:
        pass
    rows = get_ryuu_games()
    q = query.strip().lower()
    if not q:
        return results
    starts: list[tuple[str, str, str]] = []
    contains: list[tuple[str, str, str]] = []
    for aid, name, gtype in rows:
        lname = name.lower()
        if aid == q or lname.startswith(q):
            starts.append((aid, name, gtype))
        elif q in lname or q in aid:
            contains.append((aid, name, gtype))
        if len(starts) + len(contains) > limit * 4:
            break
    for aid, name, gtype in (starts + contains)[:limit]:
        results[aid] = {
            "app_id": aid,
            "name": name,
            "providers": ["ryuu"],
            "ryuu_type": gtype,
        }
    return results


def search_provider_games(query: str, source: str = "auto", limit: int = 40) -> dict[str, Any]:
    query = str(query or "").strip()
    if not query:
        return {"ok": True, "query": query, "games": [], "providers": {}}
    source = (source or "auto").strip().lower()
    if source not in ("auto", "hubcap", "ryuu", "oureveryday"):
        source = "auto"

    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings

        has_hubcap = bool((get_setting(Settings.HUBCAP_KEY) or "").strip())
        has_ryuu = bool(
            (get_setting(Settings.RYUU_API_KEY) or "").strip()
            or (get_setting(Settings.RYUU_KEY) or "").strip()
        )
    except Exception:
        has_hubcap = has_ryuu = False

    merged: dict[str, dict[str, Any]] = {}
    if source in ("auto", "hubcap") and has_hubcap:
        merged.update(_hubcap_search(query))
    if source in ("auto", "ryuu") and has_ryuu:
        ryuu = _ryuu_search(query)
        for aid, row in ryuu.items():
            if aid in merged:
                if "ryuu" not in merged[aid]["providers"]:
                    merged[aid]["providers"].append("ryuu")
                merged[aid]["ryuu_type"] = row.get("ryuu_type", "game")
            else:
                merged[aid] = row
    # Local catalog names can enrich results but never claim availability.
    try:
        from sff.game_list_fallback import search_games_json

        local = search_games_json(query, limit=limit * 2) or {}
        for g in local.get("games") or []:
            aid = str(g.get("app_id") or g.get("appid") or "").strip()
            if aid and aid not in merged:
                merged[aid] = {
                    "app_id": aid,
                    "name": str(g.get("name") or f"App {aid}"),
                    "providers": [],
                }
    except Exception:
        pass

    qlow = query.lower()
    games = list(merged.values())
    for g in games:
        g["providers"] = sorted(set(g.get("providers") or []), key=lambda x: (x != "hubcap", x))
        g["has_provider"] = bool(g["providers"])
    games.sort(
        key=lambda g: (
            0 if g["providers"] else 1,
            0 if (str(g.get("name") or "").lower().startswith(qlow) or g["app_id"] == query) else 1,
            str(g.get("name") or "").lower(),
        )
    )
    games = games[: max(1, min(limit, 100))]
    return {
        "ok": True,
        "query": query,
        "source": source,
        "games": games,
        "providers": {
            "hubcap_configured": has_hubcap,
            "ryuu_configured": has_ryuu,
        },
    }
