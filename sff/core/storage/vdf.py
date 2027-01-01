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

import re
import shutil
from collections import OrderedDict
from pathlib import Path
from types import TracebackType
from typing import Any, Optional, overload

import vdf  # type: ignore


def vdf_dump(vdf_file, obj):
    from pathlib import Path as _P
    import tempfile
    target = _P(vdf_file)
    try:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    except (FileNotFoundError, PermissionError, OSError):
        return False
    try:
        with open(tmp_fd, "w", encoding="utf-8") as handle:
            vdf.dump(obj, handle, pretty=True)  # type: ignore
        _P(tmp_name).replace(target)
    except (FileNotFoundError, PermissionError, OSError):
        pass
    finally:
        try:
            _P(tmp_name).unlink(missing_ok=True)
        except Exception:
            pass


@overload
def vdf_load(vdf_file: Path, mapper: type[OrderedDict[Any, Any]]): ...


@overload
def vdf_load(vdf_file, mapper): ...


@overload
def vdf_load(vdf_file): ...


def vdf_load(vdf_file, mapper=dict):
    with Path(vdf_file).open(encoding="utf-8") as handle:
        return vdf.load(handle, mapper=mapper)  # type: ignore


class VDFLoadAndDumper:
    """Load a VDF on enter and write it back if the block succeeds."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = vdf.VDFDict()

    def __enter__(self):
        self.data = vdf_load(self.path, mapper=vdf.VDFDict)
        return self.data

    def __exit__(self, *exc_info):
        if exc_info[0] is None:
            vdf_dump(self.path, self.data)
        return None


def _libraryfolders_path(steam_path) -> Path:
    return Path(steam_path) / "config" / "libraryfolders.vdf"


def _library_table(steam_path):
    data = vdf_load(_libraryfolders_path(steam_path))
    return data, data.get("libraryfolders", {})


def _iter_real_libraries(folders):
    for key, library in folders.items():
        if key == "contentstatsid" or not isinstance(library, dict):
            continue
        yield key, library


def _existing_library_path(library):
    try:
        path = Path(library["path"])
        return path if path.exists() else None
    except (OSError, Exception):
        return None


def get_steam_libs(steam_path):
    _data, folders = _library_table(steam_path)
    paths = []
    for _key, library in _iter_real_libraries(folders):
        path = _existing_library_path(library)
        if path is not None:
            paths.append(path)
    return paths


def _same_resolved_path(left, right) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except Exception:
        return False


def _next_library_index(folders) -> str:
    highest = -1
    for key in folders:
        if str(key).isdigit():
            highest = max(highest, int(key))
    return str(highest + 1)


def _find_library_key(folders, library_path) -> str | None:
    for key, library in _iter_real_libraries(folders):
        if _same_resolved_path(library.get("path", ""), library_path):
            return str(key)
    return None


def _norm_game_folder_name(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', str(name or '').lower())


def pick_steam_library(steam_path, app_id=None, game_name=None, active_library=None):
    """Choose the Steam library folder a game belongs in.

    Order:
      1. A library whose steamapps/common already contains the game folder.
      2. A library that already has appmanifest_<app_id>.acf.
      3. The explicitly selected active library.
      4. The library with the most installed apps (tie-break: free space).
    """
    steam_path = Path(steam_path) if steam_path else None
    libs = []
    if steam_path:
        try:
            libs = [Path(p) for p in get_steam_libs(steam_path)]
        except Exception:
            libs = []
    active = None
    if active_library:
        try:
            active = Path(active_library)
        except Exception:
            active = None

    names = set()
    if game_name:
        raw = str(game_name).strip()
        if raw:
            names.add(raw.lower())
        safe = re.sub(r'[<>:"/\\|?*]', '_', str(game_name)).strip()
        if safe:
            names.add(safe.lower())
        norm = _norm_game_folder_name(game_name)
        if norm:
            names.add(norm)
    if not game_name and app_id:
        try:
            from sff.network.http_utils import get_game_name
            fetched = get_game_name(str(app_id))
            if fetched:
                raw = str(fetched).strip()
                if raw:
                    names.add(raw.lower())
                safe = re.sub(r'[<>:"/\\|?*]', '_', str(fetched)).strip()
                if safe:
                    names.add(safe.lower())
                norm = _norm_game_folder_name(fetched)
                if norm:
                    names.add(norm)
        except Exception:
            pass

    # 1) existing install folder (ignore empty leftover folders)
    if names:
        norm_names = {_norm_game_folder_name(n) for n in names}
        folder_matches = []
        for lib in libs:
            try:
                common = lib / "steamapps" / "common"
                if not common.is_dir():
                    continue
                for child in common.iterdir():
                    if not child.is_dir():
                        continue
                    # Compare names first; only touch child directories that
                    # actually match so libraries with hundreds of games don't
                    # pay an iterdir() per folder on every import.
                    cname = child.name.lower()
                    if cname not in names and _norm_game_folder_name(child.name) not in norm_names:
                        continue
                    try:
                        if not any(child.iterdir()):
                            continue
                    except OSError:
                        continue
                    folder_matches.append(lib)
                    break
            except Exception:
                continue
        if folder_matches:
            if app_id:
                app_id_str = str(app_id)
                for lib in folder_matches:
                    try:
                        if (lib / "steamapps" / f"appmanifest_{app_id_str}.acf").is_file():
                            return lib
                    except Exception:
                        pass
            return folder_matches[0]

    # 2) existing ACF anywhere
    if app_id:
        app_id_str = str(app_id)
        for lib in libs:
            try:
                if (lib / "steamapps" / f"appmanifest_{app_id_str}.acf").is_file():
                    return lib
            except Exception:
                continue

    # 3) explicit active library
    if active is not None:
        for lib in libs:
            if _same_resolved_path(lib, active):
                return lib
        if active.exists():
            return active

    # 4) default: most apps, then most free space
    if libs:
        counts = {}
        try:
            _data, folders = _library_table(steam_path)
            for key, library in _iter_real_libraries(folders):
                try:
                    p = Path(library.get("path", ""))
                    counts[str(p.resolve())] = len(library.get("apps", {}) or {})
                except Exception:
                    pass
        except Exception:
            pass

        def _rank(lib):
            try:
                cnt = counts.get(str(Path(lib).resolve()), 0)
            except Exception:
                cnt = 0
            try:
                free = shutil.disk_usage(str(lib)).free
            except Exception:
                free = 0
            return (cnt, free)

        return Path(max(libs, key=_rank))
    return steam_path or active


def resolve_existing_installdir(library_path, app_id=None, game_name=None):
    """Return the actual existing install-folder name when a non-empty game
    folder matching the app name/app id already exists in this library.

    Existing DepotDownloader/manual installs often use underscores or other
    punctuation differences (e.g. "JOHN_GLEEP" vs "JOHN GLEEP"). Reusing the
    real folder name keeps the ACF, Steam and DDMod pointed at the same files.
    Falls back to the sanitized game name (or app id).
    """
    try:
        from pathvalidate import sanitize_filename
        safe = sanitize_filename(str(game_name or "")).replace("'", "").strip()
    except Exception:
        safe = str(game_name or "").strip()
    fallback = safe or str(app_id or "")

    wanted_raw = [str(game_name or ""), safe, str(app_id or "")]
    wanted_norm = {_norm_game_folder_name(x) for x in wanted_raw if str(x).strip()}
    wanted_norm.discard("")

    common = Path(library_path) / "steamapps" / "common"
    if not wanted_norm or not common.is_dir():
        return fallback

    matches = []
    try:
        children = list(common.iterdir())
    except OSError:
        return fallback
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        # Cheap name check before inspecting directory contents.
        norm = _norm_game_folder_name(child.name)
        if norm not in wanted_norm:
            continue
        try:
            if not any(child.iterdir()):
                continue
        except OSError:
            continue
        lname = child.name.lower()
        if lname == safe.lower():
            score = 3
        elif lname == str(game_name or "").strip().lower():
            score = 2
        else:
            score = 1
        matches.append((score, child.name))
    if not matches:
        return fallback
    matches.sort(key=lambda x: (-x[0], x[1].lower()))
    return matches[0][1]


def ensure_library_has_app(steam_path, library_path, app_id):
    lib_folders = _libraryfolders_path(steam_path)
    if not lib_folders.exists():
        return False

    try:
        vdf_data, folders = _library_table(steam_path)
        lib_path_str = str(Path(library_path).resolve())
        folder_key = _find_library_key(folders, lib_path_str)
        if folder_key is None:
            folder_key = _next_library_index(folders)
            folders[folder_key] = {"path": lib_path_str, "apps": {}}

        apps = folders[folder_key].setdefault("apps", {})
        app_id_str = str(app_id)
        if apps.get(app_id_str) == "1":
            return False

        apps[app_id_str] = "1"
        vdf_dump(lib_folders, vdf_data)
        return True
    except Exception:
        return False
