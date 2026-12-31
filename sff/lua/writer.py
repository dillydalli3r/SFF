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


import os
import re
import shutil
import time

from dataclasses import dataclass

from pathlib import Path

import sys

from typing import Optional


from pathvalidate import sanitize_filename


from sff.network.http_utils import get_game_name

from sff.ui.prompts import prompt_confirm

from sff.core.storage.vdf import VDFLoadAndDumper, vdf_dump, vdf_load, resolve_existing_installdir

from sff.core.structs import LuaParsedInfo

from sff.core.utils import enter_path

import logging


logger = logging.getLogger(__name__)


def _normalise_manifest_map(manifest_map: Optional[dict]) -> dict[str, str]:
    if not manifest_map:
        return {}
    clean: dict[str, str] = {}
    for depot_id, manifest_id in manifest_map.items():
        depot_str = str(depot_id).strip()
        manifest_str = str(manifest_id).strip()
        if depot_str.isdigit() and manifest_str.isdigit():
            clean[depot_str] = manifest_str
    return clean


def _manifest_map_for_lua(lua: LuaParsedInfo, manifest_override: Optional[dict]) -> dict[str, str]:
    return _normalise_manifest_map(manifest_override) or _normalise_manifest_map(
        getattr(lua, "manifest_overrides", {}) or {}
    )


def depot_sizes_from_app_info(
    app_info: Optional[dict],
    manifest_map: Optional[dict] = None,
) -> dict[str, int]:
    """Return ``{depot_id: manifest_size_bytes}`` from Steam appinfo.

    ACF ``InstalledDepots[*].size`` is what Steam uses to calculate the
    installed size shown in the library.  If those sizes are zero (or the
    size is attached to the wrong OS depot), Steam reports the game as
    ``0 B`` even though its files are on disk.

    Prefer the manifest entry whose GID matches the manifest we actually
    installed; fall back to the public branch size when the appinfo uses a
    different branch label for the same GID.
    """
    sizes: dict[str, int] = {}
    if not isinstance(app_info, dict):
        return sizes
    depots = app_info.get("depots", {})
    if not isinstance(depots, dict):
        return sizes
    wanted = list(manifest_map.items()) if manifest_map else [
        (str(k), None) for k in depots if str(k).isdigit()
    ]
    for depot_id, target_gid in wanted:
        depot_str = str(depot_id)
        meta = depots.get(depot_str)
        if not isinstance(meta, dict):
            continue
        manifests = meta.get("manifests", {})
        if not isinstance(manifests, dict):
            continue
        chosen: int | None = None
        if target_gid:
            for entry in manifests.values():
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("gid") or "") != str(target_gid):
                    continue
                try:
                    value = int(entry.get("size") or 0)
                except (TypeError, ValueError):
                    value = 0
                if value > 0:
                    chosen = value
                    break
        if chosen is None:
            public = manifests.get("public")
            if isinstance(public, dict):
                try:
                    value = int(public.get("size") or 0)
                except (TypeError, ValueError):
                    value = 0
                if value > 0:
                    chosen = value
        if chosen is not None:
            sizes[depot_str] = chosen
    return sizes


def _fill_depot_sizes(
    manifest_sizes: dict[str, int],
    manifest_map: dict[str, str],
    total_size: int = 0,
) -> None:
    """Fill a missing single-depot size from the measured total."""
    if not manifest_map:
        return
    missing = [str(d) for d in manifest_map if not manifest_sizes.get(str(d))]
    if len(missing) == 1 and len(manifest_map) == 1 and total_size:
        manifest_sizes[missing[0]] = int(total_size)


@dataclass

class ACFWriter:

    steam_lib_path: Path

    def write_acf(
        self,
        lua: LuaParsedInfo,
        manifest_override: Optional[dict] = None,
        buildid: str = "0",
        size_on_disk: int = 0,
        depot_sizes: Optional[dict] = None,
        state_flags: str = "4",
        game_name: Optional[str] = None,
        pending_download: bool = False,
        bytes_to_download: Optional[int] = None,
        bytes_downloaded: Optional[int] = None,
    ):
        # On Windows, LumaCore manages app ownership — ACF writing is not needed
        # and can cause Steam to show "Purchase" on secondary accounts.
        if sys.platform == "win32":
            logger.debug("write_acf: skipped on Windows (LumaCore handles ownership)")
            return

        acf_file = self.steam_lib_path / f"steamapps/appmanifest_{lua.app_id}.acf"
        do_write_acf = True
        if acf_file.exists():
            # Never block a GUI worker on an interactive prompt.
            if sys.stdin is not None and sys.stdin.isatty():
                do_write_acf = not prompt_confirm(
                    ".acf file found. Are you updating a game you already have installed"
                    " or is this a new installation?",
                    true_msg="Update",
                    false_msg="New",
                )
            else:
                do_write_acf = True
        if do_write_acf:
            app_name = game_name or get_game_name(lua.app_id)
            app_id_str = str(lua.app_id)
            installdir = resolve_existing_installdir(self.steam_lib_path, app_id_str, app_name)
            manifest_map = _manifest_map_for_lua(lua, manifest_override)
            acf_file.parent.mkdir(parents=True, exist_ok=True)
            if not installdir:
                installdir = app_id_str
                print(
                    f"Warning: could not determine install directory name. "
                    f"Using '{installdir}' as fallback — rename the folder manually if needed."
                )
            print(f"installdir will be set to: {installdir}")

            contents = getattr(lua, "contents", "") or ""
            manifest_sizes: dict[str, int] = {}
            for m in re.finditer(
                r'setManifestid\s*\(\s*(\d+)\s*,\s*["\']\d+["\']\s*,\s*(\d+)\s*\)',
                contents,
            ):
                manifest_sizes[m.group(1)] = int(m.group(2))
            if depot_sizes:
                for _depot_id, _depot_size in depot_sizes.items():
                    try:
                        manifest_sizes[str(_depot_id)] = int(_depot_size)
                    except (TypeError, ValueError):
                        pass
            if str(buildid) in ("", "0", "None"):
                bm = re.search(r"^\s*--\s*Build:\s*(\d+)", contents, re.MULTILINE)
                if bm:
                    buildid = bm.group(1)

            mapped_total = sum(
                manifest_sizes.get(str(depot_id), 0)
                for depot_id in (manifest_map or {})
            )
            if pending_download:
                # Depot-only add: Steam must verify the InstalledDepots
                # manifests against disk and download the missing files.
                size_on_disk = 0
                buildid = "0"
                if bytes_to_download is None:
                    bytes_to_download = mapped_total
                if bytes_downloaded is None:
                    bytes_downloaded = 0
                _fill_depot_sizes(
                    manifest_sizes, manifest_map, int(bytes_to_download or 0)
                )
            else:
                if not size_on_disk:
                    size_on_disk = mapped_total
                if not size_on_disk:
                    try:
                        game_dir = self.steam_lib_path / "steamapps" / "common" / installdir
                        if game_dir.is_dir():
                            size_on_disk = sum(
                                f.stat().st_size
                                for f in game_dir.rglob("*")
                                if f.is_file()
                            )
                    except Exception:
                        pass
                _fill_depot_sizes(manifest_sizes, manifest_map, size_on_disk)
                if bytes_to_download is None:
                    bytes_to_download = 0
                if bytes_downloaded is None:
                    bytes_downloaded = 0

            app_state: dict = {
                "appid": app_id_str,
                "Universe": "1",
                "name": app_name,
                "StateFlags": str(state_flags),
                "installdir": installdir,
                "LastUpdated": str(int(time.time())),
                "LastPlayed": "0",
                "SizeOnDisk": str(size_on_disk),
                "StagingSize": "0",
                "buildid": str(buildid),
                "LastOwner": "0",
                "UpdateResult": "0",
                "BytesToDownload": str(int(bytes_to_download or 0)),
                "BytesDownloaded": str(int(bytes_downloaded or 0)),
                "BytesToStage": "0",
                "BytesStaged": "0",
                "TargetBuildID": str(buildid),
                "AutoUpdateBehavior": "0",
                "AllowOtherDownloadsWhileRunning": "0",
                "ScheduledAutoUpdate": "0",
                "DownloadType": "1",
            }
            if manifest_map:
                depot_list = list(manifest_map.items())
                installed = {}
                for depot_id, manifest_id in depot_list:
                    depot_size = str(manifest_sizes.get(str(depot_id), 0))
                    installed[str(depot_id)] = {"manifest": str(manifest_id), "size": depot_size}
                app_state["InstalledDepots"] = installed
                print(
                    f"InstalledDepots set for {len(manifest_map)} depot(s) -> "
                    + ", ".join(
                        f"{d}:{m}" for d, m in list(manifest_map.items())[:3]
                    )
                    + ("..." if len(manifest_map) > 3 else "")
                )
            acf_contents = {"AppState": app_state}
            try:
                if acf_file.exists():
                    os.chmod(acf_file, 0o644)
            except OSError:
                pass
            vdf_dump(acf_file, acf_contents)
            if pending_download:
                # Leave writable so Steam can commit the download and
                # rewrite StateFlags/SizeOnDisk itself.
                try:
                    os.chmod(acf_file, 0o644)
                except OSError:
                    pass
            print(f"Wrote .acf file to {acf_file}")
        else:
            # Clear stale error state so Steam doesn't keep retrying a
            # failed update — this is what causes "NO INTERNET CONNECTION"
            self._patch_acf_error_state(acf_file)

    def write_acf_direct(
        self,
        lua: LuaParsedInfo,
        manifest_override: Optional[dict] = None,
        size_on_disk: int = 0,
        buildid: str = "0",
        empty_depots: bool = False,
        depot_sizes: Optional[dict] = None,
        game_name: Optional[str] = None,
        state_flags: str = "4",
        pending_download: bool = False,
        bytes_to_download: Optional[int] = None,
        bytes_downloaded: Optional[int] = None,
        readonly: Optional[bool] = None,
    ):
        # On Windows, LumaCore manages app ownership — ACF writing is not needed.
        if sys.platform == "win32":
            logger.debug("write_acf_direct: skipped on Windows (LumaCore handles ownership)")
            return
        app_name = game_name or get_game_name(lua.app_id)
        app_id_str = str(lua.app_id)
        installdir = resolve_existing_installdir(self.steam_lib_path, app_id_str, app_name)
        manifest_map = _manifest_map_for_lua(lua, manifest_override)
        manifest_sizes: dict[str, int] = {}
        if depot_sizes:
            for _depot_id, _depot_size in depot_sizes.items():
                try:
                    _value = int(_depot_size)
                except (TypeError, ValueError):
                    continue
                if _value > 0:
                    manifest_sizes[str(_depot_id)] = _value
        # Older callers passed the full app manifest map (including macOS and
        # Windows depots) together with one total size.  Only actual installed
        # depots belong in InstalledDepots, and each entry needs its own size.
        mapped_total = (
            sum(manifest_sizes.get(str(d), 0) for d in manifest_map)
            if manifest_map else 0
        )
        if pending_download:
            # Fast add path: only depots/manifests are prepared here; Steam
            # downloads the content itself.  Mark the app Update Required so
            # Steam picks the download up instead of believing it is installed.
            size_on_disk = 0
            if bytes_to_download is None:
                bytes_to_download = mapped_total
            if bytes_downloaded is None:
                bytes_downloaded = 0
            _fill_depot_sizes(manifest_sizes, manifest_map, int(bytes_to_download or 0))
        else:
            if not size_on_disk and manifest_map:
                size_on_disk = mapped_total
            if manifest_sizes:
                if mapped_total > 0:
                    size_on_disk = mapped_total
            if not size_on_disk:
                try:
                    game_dir = self.steam_lib_path / "steamapps" / "common" / installdir
                    if game_dir.is_dir():
                        size_on_disk = sum(
                            f.stat().st_size
                            for f in game_dir.rglob("*")
                            if f.is_file()
                        )
                except Exception:
                    pass
            _fill_depot_sizes(manifest_sizes, manifest_map, size_on_disk)
            if bytes_to_download is None:
                bytes_to_download = size_on_disk
            if bytes_downloaded is None:
                bytes_downloaded = size_on_disk
        if not installdir:
            installdir = app_id_str
            print(
                f"Warning: could not determine install directory name. "
                f"Using '{installdir}' as fallback — rename the folder manually if needed."
            )
        print(f"installdir will be set to: {installdir}")
        acf_file = self.steam_lib_path / f"steamapps/appmanifest_{lua.app_id}.acf"
        acf_file.parent.mkdir(parents=True, exist_ok=True)
        app_state: dict = {
            "appid": app_id_str,
            "universe": "1",
            "name": app_name,
            "StateFlags": str(state_flags),
            "installdir": installdir,
            "LastUpdated": str(int(time.time())),
            "SizeOnDisk": str(size_on_disk),
            "StagingSize": "0",
            "buildid": str(buildid),
            "UpdateResult": "0",
            "BytesToDownload": str(int(bytes_to_download or 0)),
            "BytesDownloaded": str(int(bytes_downloaded or 0)),
            "BytesToStage": "0",
            "BytesStaged": "0",
            "TargetBuildID": str(buildid),
            "AutoUpdateBehavior": "0",
            "AllowOtherDownloadsWhileRunning": "0",
            "ScheduledAutoUpdate": "0",
            "DownloadType": "1",
        }
        if manifest_map:
            if empty_depots:
                app_state["InstalledDepots"] = {}
            else:
                depot_list = list(manifest_map.items())
                installed = {}
                for depot_id, manifest_id in depot_list:
                    depot_size = str(manifest_sizes.get(str(depot_id), 0))
                    installed[str(depot_id)] = {"manifest": str(manifest_id), "size": depot_size}
                app_state["InstalledDepots"] = installed
            print(
                f"InstalledDepots set for {len(manifest_map)} depot(s) -> "
                + ", ".join(
                    f"{d}:{m}" for d, m in list(manifest_map.items())[:3]
                )
                + ("..." if len(manifest_map) > 3 else "")
            )
        acf_contents = {"AppState": app_state}
        if acf_file.exists():
            try:
                os.chmod(acf_file, 0o644)
            except OSError:
                pass
        vdf_dump(acf_file, acf_contents)
        if readonly is None:
            readonly = not pending_download
        try:
            os.chmod(acf_file, 0o444 if readonly else 0o644)
        except OSError:
            pass
        print(f"Wrote .acf file to {acf_file}")

    @staticmethod

    def _patch_acf_error_state(acf_file: Path):

        try:
            data = vdf_load(acf_file)
            app_state = data.get("AppState", {})
            patched = False
            for key, clean_val in [
                ("UpdateResult", "0"),
                ("FullValidateAfterNextUpdate", "0"),
                ("ScheduledAutoUpdate", "0"),
                ("BytesToDownload", "0"),
                ("BytesDownloaded", "0"),
                ("BytesToStage", "0"),
                ("BytesStaged", "0"),
                ("StagingSize", "0"),
            ]:
                if app_state.get(key) != clean_val:
                    app_state[key] = clean_val
                    patched = True
            try:
                flags = int(app_state.get("StateFlags", "0"))
                if flags & 16:
                    app_state["StateFlags"] = str(flags & ~16)
                    patched = True
            except (ValueError, TypeError):
                pass
            if patched:
                vdf_dump(acf_file, data)
                try:
                    if sys.platform != "win32":
                        os.chmod(acf_file, 0o444)
                except OSError:
                    pass
                print("Patched .acf error state (cleared UpdateResult / validation flags)")
            else:
                print("Skipped writing to .acf file (no stale error state)")
        except Exception as e:
            logger.warning("Could not patch ACF error state: %s", e)
            print("Skipped writing to .acf file")

    def patch_workshop_acf(self, lua: LuaParsedInfo):

        # Steam runs a Workshop update after validating the game.  If the
        # workshop ACF has NeedsDownload=1 the update will try to fetch
        # workshop manifests the account can't access → "NO INTERNET
        # CONNECTION".  Clear the flag when no workshop content is
        # actually installed (SizeOnDisk=0).
        ws_dir = self.steam_lib_path / "steamapps" / "workshop"
        ws_acf = ws_dir / f"appworkshop_{lua.app_id}.acf"
        if not ws_acf.exists():
            return
        try:
            data = vdf_load(ws_acf)
            ws = data.get("AppWorkshop", {})
            needs_dl = ws.get("NeedsDownload", "0")
            size_on_disk = ws.get("SizeOnDisk", "0")
            if needs_dl != "1":
                return
            # Only wipe when nothing is actually installed
            if size_on_disk not in ("0", ""):
                return
            ws["NeedsDownload"] = "0"
            ws["NeedsUpdate"] = "0"
            # The items aren't installed (SizeOnDisk=0), so tracking
            # them just causes repeated "Access Denied" failures.
            if "WorkshopItemDetails" in ws:
                ws["WorkshopItemDetails"] = {}
            vdf_dump(ws_acf, data)
            try:
                if sys.platform != "win32":
                    os.chmod(ws_acf, 0o444)
            except OSError:
                pass
            print(
                f"Patched workshop ACF — cleared NeedsDownload to prevent "
                f"'NO INTERNET CONNECTION' ({ws_acf.name})"
            )
        except Exception as e:
            logger.warning("Could not patch workshop ACF: %s", e)

    def patch_acf_depot_manifests(self, acf_file: Path, manifest_map: dict):
        """Update InstalledDepots in-place with new manifest GIDs.

        Preserves SizeOnDisk, installdir, StateFlags, and all other existing fields.
        Also clears stale update-error flags. Used by update_all_manifests so that
        Steam does not report '0 B installed' after new manifest GIDs are downloaded.
        """
        if not manifest_map:
            return
        try:
            data = vdf_load(acf_file)
            app_state = data.get("AppState", {})
            installed = app_state.get("InstalledDepots", {})
            for depot_id, manifest_id in manifest_map.items():
                depot_str = str(depot_id)
                manifest_str = str(manifest_id)
                entry = installed.get(depot_str)
                if isinstance(entry, dict):
                    entry["manifest"] = manifest_str
                else:
                    installed[depot_str] = {"manifest": manifest_str, "size": "0"}
            app_state["InstalledDepots"] = installed
            for key, clean_val in [
                ("UpdateResult", "0"),
                ("FullValidateAfterNextUpdate", "0"),
                ("ScheduledAutoUpdate", "0"),
            ]:
                if app_state.get(key, clean_val) != clean_val:
                    app_state[key] = clean_val
            data["AppState"] = app_state
            vdf_dump(acf_file, data)
            try:
                if sys.platform != "win32":
                    os.chmod(acf_file, 0o444)
            except OSError:
                pass
            print(
                f"Patched InstalledDepots for {len(manifest_map)} depot(s) in {acf_file.name}"
            )
        except Exception as e:
            logger.warning("Could not patch ACF depot manifests for %s: %s", acf_file, e)


@dataclass

class ConfigVDFWriter:

    steam_path: Path

    def add_decryption_keys_to_config(self, lua: LuaParsedInfo):

        vdf_file = self.steam_path / "config/config.vdf"
        try:
            shutil.copyfile(vdf_file, (self.steam_path / "config/config.vdf.backup"))
        except (FileNotFoundError, PermissionError, OSError) as e:
            logger.warning("Could not back up config.vdf (Steam may be running): %s", e)
        with VDFLoadAndDumper(vdf_file) as vdf_data:
            for pair in lua.depots:
                depot_id = pair.depot_id
                dec_key = pair.decryption_key
                if dec_key == "":
                    logger.debug(f"Skipping {depot_id} because it's not a depot")
                    continue
                print(
                    f"Depot {depot_id} has decryption key {dec_key}... ",
                    end="",
                    flush=True,
                )
                depots = enter_path(
                    vdf_data,
                    "InstallConfigStore",
                    "Software",
                    "Valve",
                    "Steam",
                    "depots",
                    mutate=True,
                    ignore_case=True,
                )
                if depot_id not in depots:
                    depots[depot_id] = {"DecryptionKey": dec_key}
                    print("Added to config.vdf successfully.")
                else:
                    print("Already in config.vdf.")

    def remove_decryption_keys(self, depot_ids: list) -> int:
        vdf_file = self.steam_path / "config/config.vdf"
        shutil.copyfile(vdf_file, (self.steam_path / "config/config.vdf.backup"))
        removed = 0
        with VDFLoadAndDumper(vdf_file) as vdf_data:
            depots = enter_path(
                vdf_data,
                "InstallConfigStore",
                "Software",
                "Valve",
                "Steam",
                "depots",
                mutate=True,
                ignore_case=True,
            )
            for depot_id in depot_ids:
                depot_id_str = str(depot_id)
                if depot_id_str in depots:
                    del depots[depot_id_str]
                    removed += 1
        return removed

    def ids_in_config(self, ids: list[int]):

        vdf_file = self.steam_path / "config/config.vdf"
        data = vdf_load(vdf_file)
        depots = enter_path(
            data,
            "InstallConfigStore",
            "Software",
            "Valve",
            "Steam",
            "depots",
            mutate=True,
            ignore_case=True,
        )
        return {x: (str(x) in depots) for x in ids}
