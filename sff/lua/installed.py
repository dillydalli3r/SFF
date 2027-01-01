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

"""Inspect, re-apply, and cleanly remove imported Lua registrations.

This is the single source of truth used by the Lua Manager UI, the Library
"Remove Game" flow, and helper cleanup. A Lua import touches several places
(stplug-in, saved_lua, SLSsteam config.yaml, config.vdf keys, manifests, ACF),
so deleting just one copy used to leave the game stuck in Steam's library or
leave stale SLSsteam AdditionalApps entries behind.
"""

from __future__ import annotations

import logging
import re
import shutil
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_STPLUG_DIR = ("config", "stplug-in")
_SKIP_LUA_NAMES = {"00_letupdate_override.lua", "letupdate_override.lua"}
_ADDAPPID_ANY_RE = re.compile(r"addappid\s*\(\s*(\d+)", re.IGNORECASE)
_ADDAPPID_COMMENT_RE = re.compile(
    r"addappid\s*\(\s*(\d+)[^)]*\)\s*--\s*(.+)", re.IGNORECASE
)
_MANIFEST_RE = re.compile(r"^(\d+)_(\d+)\.manifest$", re.IGNORECASE)


def _dedupe_paths(paths) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            p = Path(raw)
            key = str(p.resolve()) if p.exists() else str(p.absolute())
        except Exception:
            key = str(raw)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def saved_lua_dirs() -> list[Path]:
    dirs: list[Path] = []
    try:
        dirs.append(Path.cwd() / "saved_lua")
    except Exception:
        pass
    try:
        from sff.core.utils import root_folder, sff_data_dir
        dirs.append(Path(root_folder(outside_internal=True)) / "saved_lua")
        dirs.append(Path(sff_data_dir()) / "saved_lua")
    except Exception:
        pass
    return _dedupe_paths(dirs)


def saved_lua_dir() -> Path:
    dirs = saved_lua_dirs()
    for d in dirs:
        if d.exists():
            return d
    return dirs[0] if dirs else (Path.cwd() / "saved_lua")


def _read_text(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
        except OSError:
            return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _appid_from_filename(path: Path) -> str | None:
    stem = path.stem.strip()
    if stem.isdigit():
        return stem
    return None


def _safe_parse_lua(text: str, path: Path, app_id_hint=None):
    try:
        from sff.lua.manager import parse_lua_contents
        return parse_lua_contents(text, path, app_id_hint=app_id_hint)
    except Exception as exc:
        logger.debug("installed: parse failed for %s: %s", path, exc)
        return None


def _name_from_lua_comment(app_id: str, text: str) -> str:
    for match in _ADDAPPID_COMMENT_RE.finditer(text or ""):
        if match.group(1) == str(app_id):
            name = match.group(2).strip()
            if name and not name.lower().startswith(("depot ", "shared from app")):
                return name
    return ""


def _iter_lua_files(steam_path) -> list[tuple[str, Path, str]]:
    """Yield (app_id, path, source) for every numeric-backed Lua file."""
    found: list[tuple[str, Path, str]] = []
    seen_paths: set[str] = set()

    def add(path: Path, source: str):
        try:
            if not path.is_file():
                return
            if path.name.lower() in _SKIP_LUA_NAMES or "letupdate_override" in path.name.lower():
                return
            try:
                key = str(path.resolve())
            except Exception:
                key = str(path)
            if key in seen_paths:
                return
            app_id = _appid_from_filename(path)
            if app_id is None and path.parent.name.isdigit():
                app_id = path.parent.name
            if app_id is None:
                text = _read_text(path)
                parsed = _safe_parse_lua(text, path)
                if parsed is None:
                    return
                app_id = str(parsed.app_id)
            seen_paths.add(key)
            found.append((str(app_id), path, source))
        except Exception:
            return

    for root in saved_lua_dirs():
        try:
            if root.is_dir():
                for p in sorted(root.glob("*.lua")):
                    add(p, "saved_lua")
                for p in sorted(root.glob("*/*.lua")):
                    add(p, "saved_lua")
        except OSError:
            continue

    if steam_path:
        steam = Path(steam_path)
        stplug = steam.joinpath(*_STPLUG_DIR)
        try:
            if stplug.is_dir():
                for p in sorted(stplug.glob("*.lua")):
                    add(p, "stplug-in")
                for p in sorted(stplug.glob("*/*.lua")):
                    add(p, "stplug-in")
        except OSError:
            pass
        for sub in (steam / "config", steam / "config" / "lua"):
            try:
                if sub.is_dir():
                    for p in sorted(sub.glob("*.lua")):
                        add(p, "steam-config")
            except OSError:
                pass
    return found


def _slssteam_config_path() -> Path | None:
    candidates: list[Path] = []
    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings
        saved = get_setting(Settings.SLS_CONFIG_LOCATION)
        if saved:
            candidates.append(Path(saved))
    except Exception:
        pass
    try:
        if sys.platform.startswith("linux"):
            from sff.linux.slssteam import detect_steam_type, get_slssteam_config_dir
            candidates.append(get_slssteam_config_dir(detect_steam_type()) / "config.yaml")
    except Exception:
        pass
    try:
        from sff.linux.yaml_config import get_user_config_path
        candidates.append(get_user_config_path())
    except Exception:
        pass
    for c in _dedupe_paths(candidates):
        if c.exists():
            return c
    return None


def _sls_additional_apps(config_path: Path | None) -> set[str]:
    if not config_path:
        return set()
    try:
        from sff.linux.yaml_config import get_additional_apps
        return set(get_additional_apps(config_path))
    except Exception:
        return set()


def _steamidra_sls_entries(config_path: Path | None) -> list[tuple[str, str]]:
    """Return (app_id, comment) for SLSsteam AdditionalApps added by us."""
    if not config_path or not config_path.exists():
        return []
    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    m = re.search(r"^AdditionalApps:\s*(?:#.*)?$", content, re.MULTILINE)
    if not m:
        return []
    rest = content[m.end():]
    end_m = re.search(r"^[A-Za-z]", rest, re.MULTILINE)
    section = rest[:end_m.start()] if end_m else rest
    for line in section.splitlines():
        em = re.match(r"^\s*-\s*(\d+)\s*(?:#\s*(.*))?$", line)
        if not em:
            continue
        app_id, comment = em.group(1), (em.group(2) or "").strip()
        low = comment.lower()
        if "steamidra" in low or low.startswith("dlc for "):
            out.append((app_id, comment))
    return out


def _acf_info_for_app(steam_path, app_id: str) -> list[dict]:
    if not steam_path:
        return []
    infos: list[dict] = []
    try:
        from sff.core.storage.vdf import get_steam_libs, vdf_load
        libs = get_steam_libs(steam_path)
    except Exception:
        return []
    for lib in libs:
        acf = Path(lib) / "steamapps" / f"appmanifest_{app_id}.acf"
        if not acf.exists():
            continue
        info = {
            "lib": Path(lib),
            "acf_path": acf,
            "name": "",
            "installdir": "",
            "buildid": "",
            "state_flags": "",
            "size_on_disk": 0,
            "game_path": None,
            "has_game_files": False,
        }
        try:
            data = vdf_load(acf)
            state = data.get("AppState", {}) if isinstance(data, dict) else {}
            info["name"] = str(state.get("name", "") or "")
            info["installdir"] = str(state.get("installdir", "") or "")
            info["buildid"] = str(state.get("buildid", "") or "")
            info["state_flags"] = str(state.get("StateFlags", "") or "")
            try:
                info["size_on_disk"] = int(str(state.get("SizeOnDisk", "0") or 0))
            except Exception:
                info["size_on_disk"] = 0
        except Exception:
            text = _read_text(acf)
            for line in text.splitlines():
                line = line.strip()
                if '"name"' in line and not info["name"]:
                    info["name"] = line.split('"')[-2] if '"' in line else ""
                elif '"installdir"' in line:
                    info["installdir"] = line.split('"')[-2] if '"' in line else ""
                elif '"buildid"' in line:
                    info["buildid"] = line.split('"')[-2] if '"' in line else ""
        if info["installdir"]:
            gp = Path(lib) / "steamapps" / "common" / info["installdir"]
            info["game_path"] = gp
            try:
                info["has_game_files"] = gp.is_dir() and any(gp.iterdir())
            except OSError:
                info["has_game_files"] = False
        infos.append(info)
    return infos


def _manifest_search_dirs(steam_path) -> list[Path]:
    dirs: list[Path] = []
    try:
        from sff.core.utils import manifests_staging_dir
        dirs.append(manifests_staging_dir())
    except Exception:
        pass
    if steam_path:
        steam = Path(steam_path)
        dirs.extend([
            steam / "depotcache",
            steam / "config" / "depotcache",
            steam / "steamapps" / "depotcache",
        ])
        try:
            from sff.core.storage.vdf import get_steam_libs
            for lib in get_steam_libs(steam):
                dirs.append(Path(lib) / "depotcache")
                dirs.append(Path(lib) / "steamapps" / "depotcache")
        except Exception:
            pass
    return _dedupe_paths(dirs)


def _available_manifest_depots(steam_path) -> set[str]:
    """Return all depot IDs that have at least one cached manifest file."""
    found: set[str] = set()
    for d in _manifest_search_dirs(steam_path):
        try:
            if not d.is_dir():
                continue
            for p in d.glob("*.manifest"):
                m = _MANIFEST_RE.match(p.name)
                if m:
                    found.add(m.group(1))
        except OSError:
            continue
    return found


def _count_manifests_ready(steam_path, depots: set[str]) -> int:
    if not depots:
        return 0
    return len(set(depots) & _available_manifest_depots(steam_path))


def _installed_app_ids(steam_path) -> list[str]:
    """Return every app id that has an appmanifest_*.acf in Steam libraries."""
    if not steam_path:
        return []
    ids: list[str] = []
    seen: set[str] = set()
    libs: list[Path] = []
    try:
        from sff.core.storage.vdf import get_steam_libs
        libs.extend(Path(x) for x in get_steam_libs(steam_path))
    except Exception:
        pass
    libs.append(Path(steam_path))
    for lib in libs:
        for base in (lib / "steamapps", lib):
            try:
                if not base.is_dir():
                    continue
                for acf in base.glob("appmanifest_*.acf"):
                    m = re.match(r"appmanifest_(\d+)\.acf$", acf.name)
                    if not m:
                        continue
                    aid = m.group(1)
                    if aid not in seen:
                        seen.add(aid)
                        ids.append(aid)
            except Exception:
                continue
    return ids


def list_managed_luas(steam_path=None) -> list[dict]:
    """Return JSON-serialisable records for imported Luas, installed apps and DLC."""
    records: dict[str, dict] = {}
    lua_files = _iter_lua_files(steam_path)
    for app_id, path, source in lua_files:
        rec = records.setdefault(app_id, {
            "app_id": app_id,
            "sources": [],
            "files": [],
            "lua_path": "",
            "lua_text": "",
            "mtime": 0.0,
        })
        if source not in rec["sources"]:
            rec["sources"].append(source)
        rec["files"].append(str(path))
        try:
            mtime = path.stat().st_mtime
            if mtime > rec["mtime"]:
                rec["mtime"] = mtime
        except OSError:
            pass
        if not rec["lua_path"] or source == "saved_lua":
            rec["lua_path"] = str(path)
            rec["lua_text"] = _read_text(path)

    sls_config = _slssteam_config_path()
    sls_apps = _sls_additional_apps(sls_config)
    # Include stale SteaMidra-created SLSsteam entries that no longer have a
    # Lua file on disk so users can clean them up from the same manager.
    for app_id, comment in _steamidra_sls_entries(sls_config):
        if app_id in records:
            continue
        records[app_id] = {
            "app_id": app_id,
            "sources": ["slssteam"],
            "files": [],
            "lua_path": "",
            "lua_text": "",
            "mtime": 0.0,
            "sls_comment": comment,
        }

    # DLC map from SLSsteam DlcData + keyless addappid lines in local Luas.
    try:
        from sff.store_plugin import dlc_state as _dlc_state
        dlc_map = _dlc_state.get_local_dlc_map(steam_path)
        addappid_info = _dlc_state.get_lua_addappid_info(steam_path)
    except Exception:
        _dlc_state = None
        dlc_map = {}
        addappid_info = {}

    reverse_dlc_parent: dict[str, str] = {}
    for parent, children in dlc_map.items():
        for child in children:
            if str(child) != str(parent):
                reverse_dlc_parent[str(child)] = str(parent)

    # Installed ACFs cache for DLC entries.
    acf_cache: dict[str, list[dict]] = {}

    def _acfs_for(aid: str) -> list[dict]:
        if aid not in acf_cache:
            acf_cache[aid] = _acf_info_for_app(steam_path, aid)
        return acf_cache[aid]

    # Index cached manifest depot IDs once instead of rescanning every
    # depotcache folder per managed app.
    try:
        available_manifest_depots = _available_manifest_depots(steam_path)
    except Exception:
        available_manifest_depots = set()

    out: list[dict] = []
    for app_id, rec in records.items():
        text = rec.get("lua_text", "") or ""
        parsed = _safe_parse_lua(text, Path(rec.get("lua_path") or f"{app_id}.lua"), app_id_hint=app_id) if text else None
        depots = []
        manifest_overrides: dict[str, str] = {}
        if parsed is not None:
            try:
                depots = [str(p.depot_id) for p in parsed.depots]
            except Exception:
                depots = []
            manifest_overrides = dict(getattr(parsed, "manifest_overrides", {}) or {})
        else:
            # Fall back to raw addappid lines so stale/broken Lua is still
            # removable.
            depots = list(dict.fromkeys(_ADDAPPID_ANY_RE.findall(text)))
        acfs = _acfs_for(app_id)
        acf = acfs[0] if acfs else None
        name = ""
        if acf and acf.get("name"):
            name = acf["name"]
        if not name:
            name = _name_from_lua_comment(app_id, text)
        if not name:
            try:
                from sff.lua.metadata import cached_game_name
                name = cached_game_name(app_id)
            except Exception:
                name = ""
        if not name:
            name = f"App {app_id}"

        key_count = 0
        base_keyed_depots = set()
        if parsed is not None:
            try:
                for p in parsed.depots:
                    if str(getattr(p, "decryption_key", "") or ""):
                        key_count += 1
                        base_keyed_depots.add(str(p.depot_id))
            except Exception:
                key_count = 0
        in_sls = app_id in sls_apps
        sources = list(rec.get("sources") or [])
        if in_sls and "slssteam" not in sources:
            sources.append("slssteam")

        # Enrich with DLC list and each DLC's specific Lua file(s).
        dlc_entries: list[dict] = []
        for child in sorted(dlc_map.get(str(app_id), set())):
            cid = str(child)
            if cid == str(app_id):
                continue
            clua_paths: list[str] = []
            if _dlc_state is not None:
                try:
                    clua_paths = _dlc_state.find_dlc_lua_paths(
                        steam_path, cid, str(app_id), addappid_info
                    )
                except Exception:
                    clua_paths = []
            if not clua_paths and cid in records and rec.get("lua_path"):
                # DLC has its own saved/stplug Lua record.
                clua_paths = list(records[cid].get("files") or [])
            c_acfs = _acfs_for(cid)
            c_name = ""
            if c_acfs and c_acfs[0].get("name"):
                c_name = c_acfs[0]["name"]
            if not c_name and _dlc_state is not None:
                try:
                    c_name = str(_dlc_state.get_dlc_name(cid) or "")
                except Exception:
                    c_name = ""
            if not c_name:
                try:
                    from sff.lua.metadata import cached_game_name
                    c_name = str(cached_game_name(cid) or "")
                except Exception:
                    c_name = ""
            if not c_name:
                c_name = f"DLC {cid}"
            c_type = ""
            if _dlc_state is not None:
                try:
                    c_type = str(_dlc_state.get_dlc_type(cid) or "")
                except Exception:
                    c_type = ""
            c_is_music = (
                c_type == "music"
                or "soundtrack" in c_name.lower()
                or " ost" in c_name.lower()
            )
            dlc_entries.append({
                "app_id": cid,
                "name": c_name,
                "type": c_type or ("music" if c_is_music else "dlc"),
                "is_music": c_is_music,
                "lua_path": clua_paths[0] if clua_paths else "",
                "lua_paths": clua_paths,
                "lua_files": [Path(p).name for p in clua_paths],
                "managed": bool(clua_paths or cid in sls_apps or cid in records),
                "installed": bool(c_acfs),
                "in_slssteam": cid in sls_apps,
                "in_lua": bool(clua_paths),
            })

        # Also reflect DLC rows stored as separate managed Lua records.
        if not dlc_entries:
            for cid, parent in reverse_dlc_parent.items():
                if str(parent) == str(app_id) and cid in records:
                    c_rec = records[cid]
                    cname = c_rec.get("name") or f"DLC {cid}"
                    ctype = ""
                    if _dlc_state is not None:
                        try:
                            ctype = str(_dlc_state.get_dlc_type(cid) or "")
                        except Exception:
                            ctype = ""
                    cis_music = ctype == "music" or "soundtrack" in cname.lower() or " ost" in cname.lower()
                    dlc_entries.append({
                        "app_id": cid,
                        "name": cname,
                        "type": ctype or ("music" if cis_music else "dlc"),
                        "is_music": cis_music,
                        "lua_path": c_rec.get("lua_path") or "",
                        "lua_paths": list(c_rec.get("files") or []),
                        "lua_files": [Path(p).name for p in (c_rec.get("files") or [])],
                        "managed": True,
                        "installed": bool(_acfs_for(cid)),
                        "in_slssteam": cid in sls_apps,
                        "in_lua": True,
                    })

        has_saved = "saved_lua" in rec.get("sources", [])
        has_stplug = "stplug-in" in rec.get("sources", [])
        is_dlc_record = str(app_id) in reverse_dlc_parent
        parent_id = reverse_dlc_parent.get(str(app_id), "")

        if is_dlc_record:
            kind = "dlc"
            kind_label = "DLC"
        elif has_saved:
            kind = "imported"
            kind_label = "Imported via SteaMidra"
        elif dlc_entries and (has_stplug or in_sls) and (acf or has_stplug):
            # A library/owned title whose Lua was only created/updated to add
            # DLC (usually keyless addappid(parent) + DLC lines, no saved_lua).
            kind = "dlc_added"
            kind_label = "Library game · DLC added via SteaMidra"
        elif has_stplug:
            kind = "managed_lua"
            kind_label = "Managed Lua (no saved backup)"
        else:
            kind = "stale_sls"
            kind_label = "SteaMidra library entry"

        out.append({
            "app_id": str(app_id),
            "name": name,
            "sources": sorted(sources),
            "lua_path": rec.get("lua_path") or "",
            "files": rec.get("files") or [],
            "has_saved_lua": has_saved,
            "has_stplug_lua": has_stplug,
            "in_slssteam": bool(in_sls),
            "depot_count": len(depots),
            "key_count": key_count,
            "manifest_count": len(manifest_overrides),
            "manifests_ready": len(
                (set(manifest_overrides.keys()) or set(depots)) & available_manifest_depots
            ),
            "has_acf": bool(acf),
            "has_game_files": bool(acf and acf.get("has_game_files")),
            "game_path": str(acf.get("game_path")) if acf and acf.get("game_path") else "",
            "buildid": acf.get("buildid", "") if acf else "",
            "size_on_disk": acf.get("size_on_disk", 0) if acf else 0,
            "mtime": float(rec.get("mtime") or 0.0),
            "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(rec.get("mtime") or 0)) if rec.get("mtime") else "",
            "kind": kind,
            "kind_label": kind_label,
            "is_dlc": is_dlc_record,
            "parent_app_id": parent_id,
            "dlc_count": len(dlc_entries),
            "dlc_ids": [e["app_id"] for e in dlc_entries],
            "dlc_entries": dlc_entries,
            "dlc_lua_files": sorted({
                p for e in dlc_entries for p in (e.get("lua_paths") or [])
            }),
        })

    # Hide standalone DLC child records when their parent is already listed
    # (the DLC + its LUA path is shown inside the parent card). Keep orphans.
    parent_ids = {r["app_id"] for r in out if not r.get("is_dlc")}
    filtered = [
        r for r in out
        if not r.get("is_dlc") or not r.get("parent_app_id") or r.get("parent_app_id") not in parent_ids
    ]
    filtered.sort(key=lambda r: (r.get("name") or "").lower())
    return filtered


def _all_addappid_in_file(path: Path) -> set[str]:
    text = _read_text(path)
    return set(_ADDAPPID_ANY_RE.findall(text or ""))


def _remaining_referenced_ids(steam_path, removed_app_id: str) -> set[str]:
    remaining: set[str] = set()
    for app_id, path, _source in _iter_lua_files(steam_path):
        if str(app_id) == str(removed_app_id):
            continue
        remaining.update(_all_addappid_in_file(path))
        remaining.add(str(app_id))
    return remaining


def _remove_paths(paths: list[Path]) -> list[str]:
    removed: list[str] = []
    for p in paths:
        try:
            if p.is_file() or p.is_symlink():
                p.unlink()
                removed.append(str(p))
            elif p.is_dir():
                # Only remove nested per-app helper files, leave unrelated data.
                for child in p.glob("*.lua"):
                    try:
                        child.unlink()
                        removed.append(str(child))
                    except OSError:
                        pass
                try:
                    p.rmdir()
                except OSError:
                    pass
        except OSError as exc:
            logger.warning("installed: failed to remove %s: %s", p, exc)
    return removed


def _remove_library_app_entry(steam_path, app_id: str) -> None:
    try:
        from sff.core.storage.vdf import _library_table, _libraryfolders_path, vdf_dump
        lib_path = _libraryfolders_path(steam_path)
        if not lib_path.exists():
            return
        data, folders = _library_table(steam_path)
        changed = False
        for _key, lib in folders.items():
            if not isinstance(lib, dict):
                continue
            apps = lib.get("apps")
            if isinstance(apps, dict) and str(app_id) in apps:
                del apps[str(app_id)]
                changed = True
        if changed:
            vdf_dump(lib_path, data)
    except Exception as exc:
        logger.debug("installed: libraryfolders cleanup failed: %s", exc)


def remove_managed_lua(steam_path, app_id: str, mode: str = "library", game_path: str = "") -> dict:
    """Remove an imported Lua and everything that registered it.

    mode:
      * ``lua``     - remove Lua copies + SLSsteam registration + keys +
                      manifests; keep ACF and game files.
      * ``library`` - same plus remove ACF / library entry; keep game files.
      * ``full``    - same plus delete the game folder from disk.

    SLSsteam watches config.yaml and LumaCore watches stplug-in, so the
    changes apply to a running Steam without a restart.
    """
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return {"ok": False, "error": "Invalid App ID", "app_id": app_id}
    steam = Path(steam_path) if steam_path else None
    if not steam:
        return {"ok": False, "error": "No Steam path configured", "app_id": app_id}
    mode = mode if mode in ("lua", "library", "full") else "library"

    removed_lua: list[str] = []
    target_texts: list[tuple[Path, str]] = []
    all_target_addappid: set[str] = {app_id}
    depots: set[str] = set()
    manifest_overrides: dict[str, str] = {}

    for aid, path, _source in _iter_lua_files(steam):
        if str(aid) != app_id:
            continue
        text = _read_text(path)
        target_texts.append((path, text))
        all_target_addappid.update(_ADDAPPID_ANY_RE.findall(text or ""))
        parsed = _safe_parse_lua(text, path, app_id_hint=app_id)
        if parsed is not None:
            all_target_addappid.add(str(parsed.app_id))
            for pair in parsed.depots:
                try:
                    did = str(pair.depot_id)
                    depots.add(did)
                    if not str(pair.decryption_key or ""):
                        all_target_addappid.add(did)
                except Exception:
                    continue
            manifest_overrides.update(getattr(parsed, "manifest_overrides", {}) or {})

    # Also collect app-id/depot references from any copy even if iter didn't
    # see it (e.g. a non-numeric helper name).
    for root in saved_lua_dirs():
        for p in (root / f"{app_id}.lua",):
            if p.exists():
                text = _read_text(p)
                target_texts.append((p, text))
                all_target_addappid.update(_ADDAPPID_ANY_RE.findall(text or ""))
    if steam:
        stplug = steam.joinpath(*_STPLUG_DIR)
        for p in (stplug / f"{app_id}.lua", steam / "config" / f"{app_id}.lua", steam / "config" / "lua" / f"{app_id}.lua"):
            if p.exists():
                text = _read_text(p)
                target_texts.append((p, text))
                all_target_addappid.update(_ADDAPPID_ANY_RE.findall(text or ""))

    # Parse primary text for depots/pins if the earlier loop didn't.
    if target_texts and not manifest_overrides:
        primary_path, primary_text = target_texts[0]
        parsed = _safe_parse_lua(primary_text, primary_path, app_id_hint=app_id)
        if parsed is not None:
            for pair in parsed.depots:
                try:
                    depots.add(str(pair.depot_id))
                except Exception:
                    pass
            manifest_overrides.update(getattr(parsed, "manifest_overrides", {}) or {})

    # Determine what is still referenced by other Lua files before deleting.
    remaining_ids = _remaining_referenced_ids(steam, app_id)

    # 1) Lua files in all known locations + per-app helper dir.
    lua_targets: list[Path] = []
    for root in saved_lua_dirs():
        lua_targets.append(root / f"{app_id}.lua")
        lua_targets.append(root / app_id)
    if steam:
        lua_targets.extend([
            steam.joinpath(*_STPLUG_DIR) / f"{app_id}.lua",
            steam.joinpath(*_STPLUG_DIR) / app_id,
            steam / "config" / f"{app_id}.lua",
            steam / "config" / "lua" / f"{app_id}.lua",
        ])
    removed_lua = _remove_paths(_dedupe_paths(lua_targets))

    # 2) SLSsteam config (hot reloads on save).
    sls_removed: list[str] = []
    sls_config = _slssteam_config_path()
    if sls_config and sls_config.exists():
        try:
            from sff.linux.yaml_config import (
                remove_additional_app,
                remove_app_token,
                remove_dlc_data,
            )
            ids_to_remove = {
                str(i) for i in all_target_addappid
                if str(i) == app_id or str(i) not in remaining_ids
            }
            # Ensure the app id itself is always attempted.
            ids_to_remove.add(app_id)
            for rid in sorted(ids_to_remove, key=lambda x: int(x) if x.isdigit() else 0):
                try:
                    if remove_additional_app(sls_config, rid):
                        sls_removed.append(rid)
                except Exception:
                    pass
                try:
                    remove_app_token(sls_config, rid)
                except Exception:
                    pass
            try:
                remove_dlc_data(sls_config, app_id)
            except Exception:
                pass
        except Exception as exc:
            logger.debug("installed: SLSsteam cleanup failed: %s", exc)

    # 3) config.vdf decryption keys for depots not used by another Lua.
    keys_removed = 0
    keys_to_remove = sorted(
        d for d in depots
        if d.isdigit() and d != app_id and d not in remaining_ids
    )
    if keys_to_remove:
        try:
            from sff.lua.writer import ConfigVDFWriter
            cfg = steam / "config" / "config.vdf"
            if cfg.exists():
                keys_removed = int(ConfigVDFWriter(steam).remove_decryption_keys(keys_to_remove) or 0)
        except Exception as exc:
            logger.debug("installed: config.vdf key cleanup failed: %s", exc)

    # 4) Manifests for depots not referenced by another Lua.
    manifests_removed: list[str] = []
    depots_to_clean = {d for d in (depots | set(manifest_overrides.keys())) if d.isdigit() and d not in remaining_ids}
    if depots_to_clean:
        for mdir in _manifest_search_dirs(steam):
            try:
                if not mdir.is_dir():
                    continue
                for mf in mdir.glob("*.manifest"):
                    m = _MANIFEST_RE.match(mf.name)
                    if not m or m.group(1) not in depots_to_clean:
                        continue
                    try:
                        mf.unlink()
                        manifests_removed.append(str(mf))
                    except OSError:
                        pass
            except OSError:
                continue
    # Also delete exact pinned gid names if they somehow used nonstandard names.
    for depot_id, gid in (manifest_overrides or {}).items():
        if str(depot_id) in remaining_ids:
            continue
        fname = f"{depot_id}_{gid}.manifest"
        for mdir in _manifest_search_dirs(steam):
            p = mdir / fname
            if p.exists():
                try:
                    p.unlink()
                    manifests_removed.append(str(p))
                except OSError:
                    pass
    manifests_removed = list(dict.fromkeys(manifests_removed))

    # 5) ACF / library entry / optional game files.
    acfs = _acf_info_for_app(steam, app_id)
    display_name = ""
    if acfs:
        display_name = acfs[0].get("name", "") or ""
    if not display_name and target_texts:
        display_name = _name_from_lua_comment(app_id, target_texts[0][1])
    if not display_name:
        try:
            from sff.lua.metadata import cached_game_name
            display_name = cached_game_name(app_id)
        except Exception:
            display_name = ""
    display_name = display_name or f"App {app_id}"

    acf_removed: list[str] = []
    game_dirs_removed: list[str] = []
    if mode in ("library", "full"):
        for info in acfs:
            acf_path = info.get("acf_path")
            gp = info.get("game_path")
            if mode == "full":
                candidates = []
                if game_path:
                    candidates.append(Path(game_path))
                if gp:
                    candidates.append(Path(gp))
                for cand in _dedupe_paths(candidates):
                    try:
                        if not cand.is_dir():
                            continue
                        # Refuse obviously dangerous paths.
                        parts = {p.lower() for p in cand.parts}
                        if not parts or cand == Path(cand.anchor) or cand.name.lower() in ("common", "steamapps"):
                            continue
                        shutil.rmtree(cand, ignore_errors=False)
                        game_dirs_removed.append(str(cand))
                    except Exception as exc:
                        logger.warning("installed: could not delete game folder %s: %s", cand, exc)
            if acf_path and Path(acf_path).exists():
                try:
                    Path(acf_path).unlink()
                    acf_removed.append(str(acf_path))
                except OSError as exc:
                    logger.warning("installed: could not delete ACF %s: %s", acf_path, exc)
        if acf_removed:
            _remove_library_app_entry(steam, app_id)
    elif mode == "full" and game_path:
        # No ACF found but UI passed a folder explicitly.
        cand = Path(game_path)
        try:
            if cand.is_dir() and cand.name.lower() not in ("common", "steamapps"):
                shutil.rmtree(cand, ignore_errors=False)
                game_dirs_removed.append(str(cand))
        except Exception as exc:
            logger.warning("installed: could not delete game folder %s: %s", cand, exc)

    # 6) Recent files list: drop the removed app's source? Leave recent list as
    # is; those files may still exist under Downloads and can be re-imported.

    removed_anything = bool(
        removed_lua or sls_removed or keys_removed or manifests_removed
        or acf_removed or game_dirs_removed or target_texts
    )
    if not removed_anything:
        return {
            "ok": False,
            "app_id": app_id,
            "error": f"No Lua or registration found for App {app_id}",
        }

    if mode == "full":
        msg = f"Removed {display_name} (App {app_id}) and its game files."
    elif mode == "library":
        msg = f"Removed {display_name} (App {app_id}) from Steam. Game files kept on disk."
    else:
        msg = f"Removed Lua registration for {display_name} (App {app_id})."
    msg += " Applied immediately — no Steam restart needed."

    return {
        "ok": True,
        "app_id": app_id,
        "name": display_name,
        "mode": mode,
        "message": msg,
        "removed_lua": removed_lua,
        "slssteam_removed": sls_removed,
        "keys_removed": keys_removed,
        "manifests_removed": manifests_removed,
        "acf_removed": acf_removed,
        "game_dirs_removed": game_dirs_removed,
    }


def reapply_managed_lua(steam_path, app_id: str) -> dict:
    """Re-register an existing saved/stplug-in Lua without downloading."""
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return {"ok": False, "error": "Invalid App ID"}
    steam = Path(steam_path) if steam_path else None
    if not steam:
        return {"ok": False, "error": "No Steam path configured"}

    lua_path = None
    for aid, path, source in _iter_lua_files(steam):
        if str(aid) != app_id:
            continue
        if source == "saved_lua" or lua_path is None:
            lua_path = path
        if source == "saved_lua":
            break
    if not lua_path:
        return {"ok": False, "error": f"No Lua file found for App {app_id}"}
    try:
        from sff.lua.manager import strip_manifest_pins_from_lua
        strip_manifest_pins_from_lua(lua_path)
        for _aid, _path, _src in _iter_lua_files(steam):
            if str(_aid) == app_id:
                strip_manifest_pins_from_lua(_path)
    except Exception:
        pass

    text = _read_text(lua_path)
    parsed = _safe_parse_lua(text, lua_path, app_id_hint=app_id)
    if parsed is None:
        return {"ok": False, "error": "Could not parse saved Lua"}

    try:
        from sff.lua.writer import ConfigVDFWriter
        ConfigVDFWriter(steam).add_decryption_keys_to_config(parsed)
    except Exception as exc:
        logger.warning("reapply: decryption keys failed: %s", exc)

    if sys.platform == "win32":
        try:
            from sff.steam_tools_compat import install_lua_to_steam
            install_lua_to_steam(steam, app_id, lua_path)
        except Exception as exc:
            return {"ok": False, "error": f"Installing Lua failed: {exc}"}
    else:
        try:
            from sff.linux.slssteam import ensure_slssteam_registration
            if not ensure_slssteam_registration(steam, parsed):
                return {"ok": False, "error": "SLSsteam registration failed"}
        except Exception as exc:
            return {"ok": False, "error": f"SLSsteam registration failed: {exc}"}

    return {
        "ok": True,
        "app_id": app_id,
        "message": f"Re-applied Lua for App {app_id}. Applied immediately — no Steam restart needed.",
    }
