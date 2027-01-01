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

"""DLC state helpers for the store button, library DLC section and Lua Manager."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_ADDAPPID_CALL_RE = re.compile(r"addappid\s*\(\s*(\d+)\s*(?:,([^)]*))?\)", re.IGNORECASE)
_KEYLESS_ADDAPPID_RE = re.compile(r"addappid\s*\(\s*(\d+)\s*\)", re.IGNORECASE)
_STORE_DLC_CACHE: dict[str, tuple[float, list[int]]] = {}
_STORE_DLC_NEG_CACHE: dict[str, float] = {}
_STORE_DLC_LOCK = threading.Lock()
_STORE_DLC_TTL = 600.0
_STORE_DLC_NEG_TTL = 60.0
_DLC_NAME_CACHE: dict[str, str] = {}
_DLC_TYPE_CACHE: dict[str, str] = {}
_DLC_NAME_LOCK = threading.RLock()
_DLC_META_LOADED = False
_DLC_META_DIRTY = False


def _dlc_meta_cache_path() -> Path | None:
    try:
        from sff.core.utils import sff_data_dir
        return sff_data_dir() / "dlc_names_cache.json"
    except Exception:
        return None


def _ensure_dlc_meta_loaded() -> None:
    global _DLC_META_LOADED
    with _DLC_NAME_LOCK:
        if _DLC_META_LOADED:
            return
        _DLC_META_LOADED = True
        path = _dlc_meta_cache_path()
        if not path or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, target in (("names", _DLC_NAME_CACHE), ("types", _DLC_TYPE_CACHE)):
                    values = data.get(key)
                    if isinstance(values, dict):
                        for aid, val in values.items():
                            if str(aid).strip() and isinstance(val, str) and val:
                                target[str(aid)] = val
        except Exception as exc:
            logger.debug("dlc_state: failed to load name cache: %s", exc)


def _save_dlc_meta_cache() -> None:
    global _DLC_META_DIRTY
    with _DLC_NAME_LOCK:
        if not _DLC_META_DIRTY:
            return
        path = _dlc_meta_cache_path()
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "names": dict(_DLC_NAME_CACHE),
                "types": dict(_DLC_TYPE_CACHE),
            }
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            _DLC_META_DIRTY = False
        except Exception as exc:
            logger.debug("dlc_state: failed to save name cache: %s", exc)


def lua_search_dirs(steam_path: Path | str | None) -> list[Path]:
    dirs: list[Path] = []
    try:
        from sff.lua.installed import saved_lua_dirs

        dirs.extend(saved_lua_dirs())
    except Exception:
        pass
    if steam_path:
        steam = Path(steam_path)
        dirs.extend(
            [
                steam / "config" / "stplug-in",
                steam / "config" / "stplug_in",
                steam / "config" / "lua",
            ]
        )
    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        try:
            key = str(d.resolve()) if d.exists() else str(d)
        except Exception:
            key = str(d)
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


def _slssteam_config_path() -> Path | None:
    try:
        from sff.lua.installed import _slssteam_config_path as _p

        return _p()
    except Exception:
        candidates = [Path.home() / ".config" / "SLSsteam" / "config.yaml"]
        for c in candidates:
            if c.exists():
                return c
        return None


def _sls_sections(config_path: Path | None) -> dict[str, str]:
    if not config_path or not config_path.exists():
        return {}
    try:
        text = config_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return {}
    out: dict[str, str] = {}
    for section in ("AppIds", "AdditionalApps", "DlcData", "FakeAppIds", "AppTokens"):
        m = re.search(
            rf"^{section}:\s*(.*?)(?=^[A-Za-z_]|\Z)",
            text,
            re.MULTILINE | re.DOTALL,
        )
        if m:
            out[section] = m.group(1)
    return out


def _sls_dlc_map(sections: dict[str, str]) -> dict[str, set[str]]:
    """Parse DlcData section mapping parent appid -> child DLC appids."""
    mapping: dict[str, set[str]] = {}
    block = sections.get("DlcData", "")
    if not block.strip():
        return mapping
    current_parent: str | None = None
    for raw_line in block.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        m_parent = re.match(r"^\s{0,4}(\d+):\s*$", line)
        if m_parent:
            current_parent = m_parent.group(1)
            mapping.setdefault(current_parent, set())
            continue
        m_child = re.match(r"^\s+(\d+):\s*", line)
        if m_child and current_parent:
            mapping.setdefault(current_parent, set()).add(m_child.group(1))
            continue
        # inline mapping parent: {child: name} or flow style
        m_inline = re.match(r"^\s*(\d+):\s*\{(.*)\}\s*$", line)
        if m_inline:
            parent = m_inline.group(1)
            mapping.setdefault(parent, set())
            for cid in re.findall(r"(\d+)\s*:", m_inline.group(2)):
                if cid != parent:
                    mapping[parent].add(cid)
    return mapping


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _lua_file_app_id(path: Path) -> str | None:
    stem = path.stem.strip()
    if stem.isdigit():
        return stem
    if path.parent.name.isdigit():
        return path.parent.name
    return None


def iter_local_lua_entries(steam_path: Path | str | None) -> list[tuple[str, Path, str]]:
    entries: list[tuple[str, Path, str]] = []
    seen: set[str] = set()
    for d in lua_search_dirs(steam_path):
        try:
            if not d.is_dir():
                continue
            files = list(d.glob("*.lua")) + list(d.glob("*/*.lua"))
        except Exception:
            continue
        for p in sorted(files):
            if "letupdate_override" in p.name.lower():
                continue
            try:
                key = str(p.resolve())
            except Exception:
                key = str(p)
            if key in seen:
                continue
            aid = _lua_file_app_id(p)
            if not aid:
                continue
            seen.add(key)
            source = "saved_lua" if "saved_lua" in str(d) else "stplug-in"
            entries.append((aid, p, source))
    return entries


def get_lua_addappid_info(steam_path: Path | str | None) -> dict[str, dict[str, list[str]]]:
    """Return parent appid -> {addappid_id: [lua paths]} for local Lua files."""
    out: dict[str, dict[str, list[str]]] = {}
    for parent_id, path, _source in iter_local_lua_entries(steam_path):
        text = _read_text(path)
        parent_map = out.setdefault(parent_id, {})
        for m in _ADDAPPID_CALL_RE.finditer(text or ""):
            aid = m.group(1)
            args = m.group(2)
            if aid == parent_id:
                continue
            # Keep both keyless and keyed references for lookup; keyless
            # addappid lines are the signals used for DLC/OST app ids.
            lst = parent_map.setdefault(aid, [])
            ps = str(path)
            if ps not in lst:
                lst.append(ps)
    return out


def get_local_dlc_map(steam_path: Path | str | None) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    sections = _sls_sections(_slssteam_config_path())
    for parent, children in _sls_dlc_map(sections).items():
        mapping.setdefault(parent, set()).update(children)
    # Keyless addappid lines inside a parent Lua are DLC/OST app ids in
    # SLSsteam/LumaCore's model (matches SLSManager.add_ids heuristic).
    for parent_id, path, _source in iter_local_lua_entries(steam_path):
        text = _read_text(path)
        keyless = set(_KEYLESS_ADDAPPID_RE.findall(text or ""))
        keyless.discard(parent_id)
        if keyless:
            mapping.setdefault(parent_id, set()).update(keyless)
    return mapping


def get_local_registered_ids(
    steam_path: Path | str | None,
    data_dir: Path | str | None = None,
) -> set[str]:
    ids: set[str] = set()
    steam = Path(steam_path) if steam_path else None
    if steam is not None:
        # Installed appmanifests in all libraries.
        try:
            from sff.core.storage.vdf import get_steam_libs

            libs = list(get_steam_libs(steam))
        except Exception:
            libs = []
        libs.append(steam)
        for lib in libs:
            for base in (Path(lib) / "steamapps", Path(lib)):
                try:
                    if not base.is_dir():
                        continue
                    for acf in base.glob("appmanifest_*.acf"):
                        m = re.match(r"appmanifest_(\d+)\.acf$", acf.name)
                        if m:
                            ids.add(m.group(1))
                except Exception:
                    pass
    # Lua file names and addappid references.
    for app_id, path, _source in iter_local_lua_entries(steam_path):
        ids.add(app_id)
        try:
            text = _read_text(path)
            ids.update(_ADDAPPID_CALL_RE.findall(text or ""))
            # findall with a capturing group returns tuples; handled below.
        except Exception:
            pass
    # Normalise tuples from regex findall when there are multiple groups.
    fixed: set[str] = set()
    for item in ids:
        if isinstance(item, tuple):
            fixed.add(str(item[0]))
        else:
            fixed.add(str(item))
    ids = fixed

    if data_dir:
        try:
            saved = Path(data_dir) / "saved_lua"
            if saved.is_dir():
                for p in saved.glob("*.lua"):
                    if p.stem.isdigit():
                        ids.add(p.stem)
                    fixed.update(re.findall(r"addappid\s*\(\s*(\d+)", _read_text(p), re.I))
        except Exception:
            pass

    sections = _sls_sections(_slssteam_config_path())
    for name, block in sections.items():
        if name == "DlcData":
            for parent, children in _sls_dlc_map(sections).items():
                ids.add(parent)
                ids.update(children)
        else:
            for token in re.findall(r"(?<!\d)(\d{2,})(?!\d)", block):
                ids.add(token)
    # Owned / played app records in user localconfig as well.
    if steam is not None:
        userdata = steam / "userdata"
        try:
            if userdata.is_dir():
                for cfg in userdata.glob("*/config/localconfig.vdf"):
                    try:
                        from sff.core.storage.vdf import vdf_load

                        data = vdf_load(cfg)
                        apps = (
                            data.get("UserLocalConfigStore", {})
                            .get("Software", {})
                            .get("Valve", {})
                            .get("Steam", {})
                            .get("apps", {})
                        )
                        if isinstance(apps, dict):
                            ids.update(str(k) for k in apps.keys())
                    except Exception:
                        continue
        except Exception:
            pass
    return ids


def get_store_dlc_ids(app_id: str, *, force: bool = False) -> list[int]:
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return []
    now = time.time()
    if not force:
        with _STORE_DLC_LOCK:
            hit = _STORE_DLC_CACHE.get(app_id)
            if hit and now - hit[0] < _STORE_DLC_TTL:
                return list(hit[1])
            neg_until = _STORE_DLC_NEG_CACHE.get(app_id, 0.0)
            if neg_until > now:
                return []
    # Prefer the cached Steam appinfo (already fetched during imports/status)
    # so the common case never waits on the Steam store appdetails endpoint.
    try:
        from sff.lua.metadata import _cached_app_info
        info = _cached_app_info(app_id)
        extended = info.get("extended") if isinstance(info, dict) else None
        raw = str((extended or {}).get("listofdlc") or "") if isinstance(extended, dict) else ""
        from_info = [int(x.strip()) for x in raw.split(",") if x.strip().isdigit()]
        if from_info:
            with _STORE_DLC_LOCK:
                _STORE_DLC_CACHE[app_id] = (now, from_info)
                _STORE_DLC_NEG_CACHE.pop(app_id, None)
            return list(from_info)
    except Exception:
        pass
    try:
        from sff.network.steam_store import get_app_details_from_store

        details = get_app_details_from_store(app_id, timeout=4.0)
    except Exception:
        details = None
    if not details:
        with _STORE_DLC_LOCK:
            _STORE_DLC_NEG_CACHE[app_id] = now + _STORE_DLC_NEG_TTL
        return []
    dlc = [int(x) for x in (details.get("dlc") or []) if str(x).isdigit()]
    with _STORE_DLC_LOCK:
        _STORE_DLC_CACHE[app_id] = (now, dlc)
        _STORE_DLC_NEG_CACHE.pop(app_id, None)
    return list(dlc)


def get_dlc_name(app_id: str) -> str:
    aid = str(app_id or "").strip()
    if not aid:
        return ""
    _ensure_dlc_meta_loaded()
    with _DLC_NAME_LOCK:
        cached = _DLC_NAME_CACHE.get(aid)
    if cached:
        return cached
    try:
        from sff.lua.metadata import cached_game_name

        name = str(cached_game_name(aid) or "").strip()
    except Exception:
        name = ""
    if name:
        global _DLC_META_DIRTY
        with _DLC_NAME_LOCK:
            _DLC_NAME_CACHE[aid] = name
            _DLC_META_DIRTY = True
    return name


def get_dlc_type(app_id: str) -> str:
    aid = str(app_id or "").strip()
    if not aid:
        return ""
    _ensure_dlc_meta_loaded()
    with _DLC_NAME_LOCK:
        cached = _DLC_TYPE_CACHE.get(aid)
    return cached or ""


def resolve_dlc_names(app_ids, *, timeout: float = 5.0) -> dict[str, str]:
    """Resolve friendly DLC names/types via the Steam store and cache them."""
    global _DLC_META_DIRTY
    _ensure_dlc_meta_loaded()
    ids = []
    for raw in app_ids or []:
        aid = str(raw or "").strip()
        if aid.isdigit() and aid not in ids:
            ids.append(aid)
    out: dict[str, str] = {}
    missing: list[str] = []
    for aid in ids:
        name = get_dlc_name(aid)
        dtype = get_dlc_type(aid)
        if name:
            out[aid] = name
        if not name or not dtype:
            missing.append(aid)
    if not missing:
        _save_dlc_meta_cache()
        return out

    def _fetch_one(aid: str) -> tuple[str, str, str]:
        try:
            import httpx

            resp = httpx.get(
                f"https://store.steampowered.com/api/appdetails?appids={aid}&l=english",
                timeout=min(4.0, timeout),
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                follow_redirects=True,
            )
            if resp.status_code != 200:
                return aid, "", ""
            data = resp.json() or {}
            entry = data.get(aid)
            if isinstance(entry, dict) and entry.get("success"):
                inner = entry.get("data") or {}
                return (
                    aid,
                    str(inner.get("name") or "").strip(),
                    str(inner.get("type") or "").strip().lower(),
                )
        except Exception:
            pass
        return aid, "", ""

    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(missing)))) as pool:
            for aid, name, dtype in pool.map(_fetch_one, missing):
                if name:
                    with _DLC_NAME_LOCK:
                        _DLC_NAME_CACHE[aid] = name
                        _DLC_META_DIRTY = True
                    out[aid] = name
                if dtype:
                    with _DLC_NAME_LOCK:
                        _DLC_TYPE_CACHE[aid] = dtype
                        _DLC_META_DIRTY = True
    except Exception as exc:
        logger.debug("resolve_dlc_names failed: %s", exc)
    _save_dlc_meta_cache()
    return out


def find_dlc_lua_paths(
    steam_path: Path | str | None,
    dlc_id: str,
    parent_id: str,
    addappid_info: dict[str, dict[str, list[str]]] | None = None,
) -> list[str]:
    """Return lua files that carry this DLC (own <dlc>.lua or parent addappid)."""
    paths: list[str] = []
    for d in lua_search_dirs(steam_path):
        try:
            own = d / f"{dlc_id}.lua"
            if own.is_file():
                paths.append(str(own))
            nested = d / str(dlc_id)
            if nested.is_dir():
                for p in nested.glob("*.lua"):
                    paths.append(str(p))
        except Exception:
            pass
    info = addappid_info if addappid_info is not None else get_lua_addappid_info(steam_path)
    for p in (info.get(str(parent_id), {}) or {}).get(str(dlc_id), []) or []:
        if p not in paths:
            paths.append(p)
    return paths


def get_dlc_status(
    steam_path: Path | str | None,
    app_id: str,
    *,
    data_dir: Path | str | None = None,
    force_store: bool = False,
) -> dict[str, Any]:
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return {
            "appid": app_id,
            "total": 0,
            "dlc_ids": [],
            "missing_ids": [],
            "missing_count": 0,
            "added_count": 0,
            "entries": [],
            "ok": False,
        }
    dlc_ids = get_store_dlc_ids(app_id, force=force_store)
    source = "store"
    if not dlc_ids:
        dlc_ids = sorted(get_local_dlc_map(steam_path).get(app_id, set()))
        source = "local" if dlc_ids else "none"
    dlc_ids = sorted({int(x) for x in dlc_ids if str(x).isdigit() and str(x) != app_id})

    local_ids = get_local_registered_ids(steam_path, data_dir=data_dir)
    addappid_info = get_lua_addappid_info(steam_path)
    # Populate friendly names and store types (dlc vs music/soundtrack).
    try:
        resolve_dlc_names([str(x) for x in dlc_ids])
    except Exception:
        pass
    missing: list[str] = []
    entries: list[dict[str, Any]] = []
    for did in dlc_ids:
        sid = str(did)
        lua_paths = find_dlc_lua_paths(steam_path, sid, app_id, addappid_info)
        in_local = sid in local_ids
        # A DLC is considered added when its app id is locally registered or
        # referenced by a Lua addappid line.
        added = bool(in_local or lua_paths)
        if not added:
            missing.append(sid)
        name = get_dlc_name(sid)
        dtype = get_dlc_type(sid)
        display_name = name or f"DLC {sid}"
        is_music = dtype == "music" or "soundtrack" in display_name.lower() or " ost" in display_name.lower()
        entries.append(
            {
                "app_id": sid,
                "name": display_name,
                "type": dtype or ("music" if is_music else "dlc"),
                "is_music": bool(is_music),
                "added": added,
                "lua_paths": lua_paths,
                "lua_path": lua_paths[0] if lua_paths else "",
            }
        )

    dlc_count = sum(1 for e in entries if not e.get("is_music"))
    music_count = sum(1 for e in entries if e.get("is_music"))
    return {
        "ok": True,
        "appid": app_id,
        "source": source,
        "total": len(dlc_ids),
        "dlc_count": dlc_count,
        "music_count": music_count,
        "dlc_ids": [str(x) for x in dlc_ids],
        "missing_ids": missing,
        "missing_count": len(missing),
        "added_count": len(dlc_ids) - len(missing),
        "entries": entries,
    }
