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
Download-domain bridge functions extracted from web_bridge.py.

All functions accept ``bridge`` as their first argument (the WebBridge instance).
Convert ``self.xxx`` → ``bridge.xxx`` when adapting from the original class methods.

Shared helpers (kept in web_bridge.py): _run_async, _emit_task_result, _maybe_auto_contribute_provider.
"""

import concurrent.futures as _concurrent
import io
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time as _time
from pathlib import Path

from PyQt6.QtCore import QTimer

logger = logging.getLogger(__name__)

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
_DDMOD_PCT_RE = re.compile(r"^\s*(\d{1,3}(?:\.\d+)?)%\s")


def _fast_import_metadata(app_id):
    """No-prompt, short-timeout metadata + display name for imports."""
    try:
        from sff.gui.bulk_import import resolve_import_metadata
        return resolve_import_metadata(str(app_id))
    except Exception:
        return {}, f"App {app_id}"



# ── Private helpers used ONLY by download-domain methods ──────────────

def _bridge_auto_update_was_registered(bridge, app_id) -> bool:
    try:
        from sff.game.auto_update_defaults import steam_game_has_pins

        return steam_game_has_pins(bridge._steam_path, app_id)
    except Exception:
        return False


def _bridge_apply_auto_update_default(bridge, app_id, was_registered=False):
    if sys.platform != "win32":
        return
    try:
        from sff.game.auto_update_defaults import apply_new_game_update_default

        result = apply_new_game_update_default(
            bridge._steam_path,
            app_id,
            was_registered=bool(was_registered),
            log=lambda msg: logger.info(msg),
        )
        if result.get("applied"):
            bridge._installed_games_cache = None
    except Exception as exc:
        logger.debug("auto-update default skipped for %s: %s", app_id, exc)


def _bridge_track_download(bridge, app_id, game_name, success):
    try:
        if not game_name or game_name == f"App {app_id}":
            from sff.game_list_fallback import search_name_fallback
            fallback_name = search_name_fallback(app_id)
            if fallback_name:
                game_name = fallback_name
        if hasattr(bridge._ui, 'download_manager') and bridge._ui.download_manager:
            dl_id = bridge._ui.download_manager.track_external(
                app_id=str(app_id),
                game_name=str(game_name),
            )
            bridge._ui.download_manager.complete_external(dl_id, success=success)
    except Exception:
        pass


def _bridge_unlock_steam_readonly(bridge):
    if sys.platform != "win32":
        return
    try:
        from sff.core.storage.vdf import get_steam_libs
        def _unlock(folder):
            try:
                import subprocess
                subprocess.run(["attrib", "-r", str(folder)],
                               capture_output=True, timeout=5, shell=True)
            except Exception:
                pass
        if bridge._steam_path:
            _unlock(bridge._steam_path)
        for lib in get_steam_libs(bridge._steam_path) if bridge._steam_path else []:
            _unlock(lib)
    except Exception:
        pass


def _bridge_show_linux_fastest_workflow_notice(bridge, app_id):
    if getattr(bridge, "_linux_fastest_notice_shown", False):
        return
    bridge._linux_fastest_notice_shown = True
    bridge.download_progress.emit(json.dumps({
        "app_id": app_id,
        "status": (
            "ACF and library entry written. Open Steam, find the game, "
            "click Update — SLSSteam pulls the content directly."
        ),
        "progress": -1,
        "info": True,
    }))



# ── Public download-domain functions (were @pyqtSlot methods) ────────

def _bridge_download_game_fastest(bridge, app_id):
    """Platform-aware fastest download (auto-selects source).
    Windows: prompt-free 11-step pipeline mirroring process_lua_full().
    Linux: auto-selects latest manifests, wraps process_from_store().
    Emits download_progress + task_finished signals."""
    if not app_id or not app_id.strip().isdigit():
        bridge._emit_task_result("download_fastest", False, f"Invalid App ID: '{app_id}'")
        return
    def _do():
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Starting", "progress": 0
        })

        if sys.platform == "win32":
            return _bridge_run_windows_fastest(bridge, app_id)
        else:
            return _bridge_run_linux_fastest(bridge, app_id)

    def _on_done(result):
        success = result is True
        if success:
            QTimer.singleShot(1000, bridge._maybe_auto_contribute_provider)
        bridge._emit_task_result(
            "download_fastest",
            success,
            f"Download {'completed' if success else 'failed'} for App {app_id}",
            app_id=app_id,
            no_progress=True,
        )

    bridge._run_async(_do, on_done=_on_done)


def _bridge_download_game_with_source(bridge, app_id, source, request_update='0', lua_path='', manifest_folder='', branch='', file_type=''):
    """Fastest download with explicit source choice ('hubcap', 'oureveryday', 'ryuu', or 'local').
    Emits download_progress + task_finished signals.
    When source='local', lua_path is required (path to .lua/.zip/.rar/.7z),
    manifest_folder is optional (path to folder with .manifest files)."""
    if not app_id or not app_id.strip().isdigit():
        bridge._emit_task_result("download_fastest", False, f"Invalid App ID: '{app_id}'")
        return
    def _do():
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Starting", "progress": 0
        })
        # Local source: bypass all API calls, import directly
        if source == "local":
            return _bridge_run_local_import(bridge, app_id, lua_path, manifest_folder)
        if sys.platform == "win32":
            return _bridge_run_windows_fastest(
                bridge,
                app_id,
                source=source,
                request_update=(request_update == '1'),
                branch=branch,
                file_type=file_type,
            )
        else:
            return _bridge_run_linux_fastest(
                bridge,
                app_id,
                source=source,
                request_update=(request_update == '1'),
                branch=branch,
                file_type=file_type,
            )

    def _on_done(result):
        success = result is True
        if success:
            message = f"Added App {app_id} — depots ready, Steam will download the files"
        else:
            message = f"Failed to add App {app_id} to the library"
        bridge._emit_task_result(
            "download_fastest",
            success,
            message,
            app_id=app_id,
            is_windows=sys.platform == "win32",
            no_progress=True,
        )

    bridge._run_async(_do, on_done=_on_done)


# ── Internal pipeline helpers ─────────────────────────────────────────

def _emit_quick_progress(bridge, payload):
    """Emit status for quick depot/Lua metadata tasks without a progress bar."""
    if isinstance(payload, dict):
        payload = dict(payload)
        payload["no_progress"] = True
        payload.pop("progress", None)
    bridge.download_progress.emit(json.dumps(payload))


def _bridge_run_local_import(bridge, app_id, lua_path, manifest_folder=''):
    """Import a local Lua/archive without provider APIs or content downloads.

    Installs the Lua, decryption keys and depot manifests, then writes an
    update-required ACF so Steam downloads the game files itself.
    """
    def _emit(status_text, pct=None):
        _emit_quick_progress(bridge, {"app_id": app_id, "status": status_text})

    try:
        from pathlib import Path as _Path
        from sff.lua.manager import parse_lua_contents
        from sff.steam_tools_compat import install_lua_to_steam
        from sff.lua.writer import ACFWriter, ConfigVDFWriter
        from sff.core.storage.vdf import ensure_library_has_app
        from sff.gui.bulk_import import prepare_lua_depots

        steam_path = bridge._steam_path
        dest = _Path(bridge._active_library) if bridge._active_library else steam_path
        lua_file = _Path(lua_path) if lua_path else None
        if not steam_path or not dest:
            _emit("Error: No Steam path/library selected")
            return False
        if not lua_file or not lua_file.exists():
            _emit(f"Error: Lua file not found: {lua_path}")
            return False

        _emit("Reading local Lua…")
        lua_install_file = lua_file
        if lua_file.suffix.lower() in (".zip", ".rar", ".7z"):
            _dc = (steam_path / "depotcache") if steam_path else None
            from sff.zip import read_lua_bundle_from_archive
            lua_text, lua_hint = read_lua_bundle_from_archive(
                lua_file, decode=True, depotcache=_dc
            )
            if not lua_text:
                _emit("Error: Could not find .lua file inside archive")
                return False
        else:
            lua_text = lua_file.read_text(encoding="utf-8", errors="replace")
            lua_hint = lua_file.stem
        # Never keep setManifestid pins from local Lua/archives; parse and
        # save the pin-free text so the manifest resolver always picks the
        # current public manifests.
        try:
            from sff.lua.manager import strip_manifest_pins_from_text
            lua_text, _pins_removed = strip_manifest_pins_from_text(lua_text)
        except Exception:
            pass
        parsed = parse_lua_contents(lua_text, lua_file, app_id_hint=lua_hint)
        if not parsed:
            _emit("Error: Failed to parse Lua")
            return False
        actual_app_id = str(parsed.app_id)
        try:
            from sff.lua.installed import saved_lua_dir as _saved_lua_dir
            saved_dir = _saved_lua_dir()
            saved_dir.mkdir(parents=True, exist_ok=True)
            lua_install_file = saved_dir / f"{actual_app_id}.lua"
            lua_install_file.write_text(lua_text, encoding="utf-8")
            if str(app_id) != actual_app_id:
                try:
                    (saved_dir / f"{app_id}.lua").unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass
        app_info, _gn = _fast_import_metadata(actual_app_id)
        try:
            from sff.core.storage.vdf import pick_steam_library as _pick_lib
            _picked = _pick_lib(steam_path, app_id=actual_app_id, game_name=_gn, active_library=bridge._active_library)
            if _picked is not None:
                dest = _picked
        except Exception:
            pass
        _auto_update_was_registered = _bridge_auto_update_was_registered(bridge, actual_app_id)

        # Copy manifests from manifest_folder if provided (local operation only).
        if manifest_folder:
            import shutil as _shutil
            from sff.core.utils import manifests_staging_dir
            staging = manifests_staging_dir()
            depotcache = steam_path / "depotcache"
            depotcache.mkdir(parents=True, exist_ok=True)
            mf_path = _Path(manifest_folder)
            if mf_path.exists() and mf_path.is_dir():
                _emit("Staging manifests…")
                for mf in mf_path.glob("*.manifest"):
                    _shutil.copy2(mf, staging / mf.name)
                    _shutil.copy2(mf, depotcache / mf.name)

        _emit("Installing Lua to Steam…")
        install_lua_to_steam(steam_path, actual_app_id, lua_install_file)
        _bridge_apply_auto_update_default(bridge, actual_app_id, _auto_update_was_registered)

        _emit("Writing decryption keys…")
        ConfigVDFWriter(steam_path).add_decryption_keys_to_config(parsed)

        if hasattr(bridge._ui, "app_list_man") and bridge._ui.app_list_man:
            bridge._ui.app_list_man.add_ids(parsed)

        dl_result = None
        if sys.platform.startswith("linux"):
            _emit("Preparing depot manifests…")
            try:
                dl_result = prepare_lua_depots(
                    parsed, dest, steam_path,
                    app_info=app_info, game_name=_gn,
                    print_fn=lambda msg: logger.info("[depots] %s", str(msg).strip()),
                )
            except Exception as exc:
                logger.warning("local import depot prep failed: %s", exc)
                dl_result = None
            if dl_result is not None and not dl_result.get("ok"):
                _emit("Error: Could not resolve depot manifests (see log)")
                return False

        _emit("Writing ACF…")
        acf = ACFWriter(dest)
        acf_kwargs = {}
        if dl_result is not None:
            acf_kwargs = dict(
                manifest_override=dl_result.get("manifests") or None,
                buildid="0",
                size_on_disk=0,
                depot_sizes=dl_result.get("depot_sizes") or None,
                state_flags="2",
                pending_download=True,
                game_name=dl_result.get("game_name") or _gn or None,
            )
        acf.write_acf(parsed, **acf_kwargs)
        if hasattr(acf, "patch_workshop_acf"):
            acf.patch_workshop_acf(parsed)

        _emit("Registering library entry…")
        ensure_library_has_app(steam_path, dest, actual_app_id)
        if sys.platform.startswith("linux"):
            try:
                from sff.linux.steam_compat import ensure_native_compat_tool
                ensure_native_compat_tool(steam_path, actual_app_id, app_info=app_info)
            except Exception:
                pass

        # Register with SLSsteam last so a running Steam client hot-adds the
        # app after the manifests + ACF are ready.
        if sys.platform == "linux" and not (
            hasattr(bridge._ui, "app_list_man") and bridge._ui.app_list_man
        ):
            try:
                from sff.linux.slssteam import (
                    ensure_slssteam_registration,
                    detect_steam_type,
                    patch_slssteam_config,
                )
                if not ensure_slssteam_registration(steam_path, parsed, ui=bridge._ui):
                    return False
                try:
                    patch_slssteam_config(detect_steam_type(), lambda _: None)
                except Exception:
                    pass
            except Exception as exc:
                logger.warning("SLSsteam registration failed: %s", exc)
                return False

        if dl_result is not None and not dl_result.get("ok"):
            _emit("Error: Could not resolve depot manifests (see log)")
            return False

        # Steam can silently finish the pending update at 0 B for apps it
        # cannot properly license/download (e.g. SLSsteam AdditionalApps).
        # Wait briefly for real Steam progress, then download natively.
        _manifest_map = (dl_result or {}).get("manifests") or {}
        if _manifest_map and sys.platform.startswith("linux"):
            try:
                from sff.core.storage.vdf import (
                    resolve_existing_installdir as _resolve_installdir,
                )
                from sff.downloads.post_add import (
                    wait_for_steam_download,
                    download_pending_depots,
                    finalize_downloaded_acf,
                )
                _install_dir = (
                    (dl_result or {}).get("installdir")
                    or _resolve_installdir(dest, actual_app_id, _gn)
                )
                _emit("Waiting for Steam to start the download…")
                _steam_downloaded = wait_for_steam_download(
                    steam_path,
                    dest,
                    actual_app_id,
                    _install_dir,
                )
                if not _steam_downloaded:
                    _emit(
                        "Steam did not start the download — downloading via SteaMidra…"
                    )
                    _depots_for_dl = {
                        str(dp.depot_id): str(dp.decryption_key)
                        for dp in (parsed.depots or [])
                        if getattr(dp, "decryption_key", "")
                        and str(dp.depot_id) in _manifest_map
                    }

                    def _local_fallback_progress(frac):
                        try:
                            pct = int(max(0.0, min(1.0, float(frac))) * 100)
                            _emit(f"Downloading game files… {pct}%")
                        except Exception:
                            pass

                    _fallback_ok, _fallback_size = download_pending_depots(
                        actual_app_id,
                        _depots_for_dl,
                        _manifest_map,
                        dest,
                        steam_path,
                        _install_dir,
                        print_fn=lambda msg: logger.info("[depots] %s", str(msg).strip()),
                        progress_cb=_local_fallback_progress,
                    )
                    if _fallback_ok:
                        finalize_downloaded_acf(
                            acf,
                            parsed,
                            _manifest_map,
                            dest,
                            _fallback_size,
                            (dl_result or {}).get("game_name") or _gn,
                            app_info=app_info,
                        )
                        _emit("Download complete — ready to play")
                    else:
                        try:
                            acf.write_acf(
                                parsed,
                                manifest_override=_manifest_map,
                                buildid="0",
                                size_on_disk=0,
                                depot_sizes=(dl_result or {}).get("depot_sizes") or None,
                                state_flags="2",
                                pending_download=True,
                                game_name=(dl_result or {}).get("game_name") or _gn or None,
                            )
                        except Exception:
                            pass
                        _emit("Error: Could not download game files (see log)")
                        return False
                else:
                    _emit("Added to library — Steam will download the files")
            except Exception as _fallback_exc:
                logger.exception("Local import download fallback failed: %s", _fallback_exc)
                _emit(f"Error: {_fallback_exc}")
                return False
        else:
            _emit("Added to library — Steam will download the files")
        return True
    except Exception as exc:
        logger.exception("Local import failed: %s", exc)
        _emit(f"Error: {exc}")
        return False


def _bridge_run_windows_fastest(bridge, app_id, source='', request_update=False, branch='', file_type=''):
    """Prompt-free 11-step pipeline for Windows."""
    try:
        from sff.lua.choices import download_lua_direct
        from sff.lua.manager import parse_lua_contents
        from sff.lua.writer import ACFWriter, ConfigVDFWriter
        from sff.steam_tools_compat import install_lua_to_steam
        from sff.core.storage.vdf import ensure_library_has_app
        from sff.core.structs import LuaEndpoint

        steam_path = bridge._steam_path
        lib_path = Path(bridge._active_library) if bridge._active_library else steam_path

        # Step 1: download lua
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Fetching Lua", "progress": 10
        })
        if source == "hubcap":
            selected_source = LuaEndpoint.HUBCAP
        elif source == "oureveryday":
            selected_source = LuaEndpoint.OUREVERYDAY
        elif source == "ryuu":
            selected_source = LuaEndpoint.RYUU
        elif source == "depotbox":
            selected_source = LuaEndpoint.DEPOTBOX
        else:
            # Auto/empty source: download_lua_direct resolves the provider
            # fallback chain from configured keys + live daily quota.
            selected_source = None
        # Download lua into the per-user backup folder, NOT into
        # <steam>/config/. install_lua_to_steam then copies it into
        # <steam>/config/stplug-in/. Writing to <steam>/config/ directly
        # left a stray <steam>/config/<app_id>.lua next to stplug-in/
        # that the Remove from Library helper never cleans up.
        saved_lua_root = Path.cwd() / "saved_lua"
        saved_lua_root.mkdir(exist_ok=True)
        lua_path = download_lua_direct(
            dest=saved_lua_root,
            app_id=app_id,
            source=selected_source,
            steam_path=steam_path,
            request_update=request_update,
        )
        if not lua_path:
            # Surface a clear failure to the UI so the bar doesnt sit at
            # 10% forever. download_lua_direct returns None on timeout
            # against the Steam CM (30s ceiling) or any other source
            # error. The user can switch source and retry.
            _emit_quick_progress(bridge, {
                "task": "download_fastest",
                "app_id": app_id,
                "status": (
                    "Lua download failed. Steam CM may be down or the "
                    "selected source returned nothing. Try a different "
                    "provider (Hubcap / MidraEveryDay) and retry."
                ),
                "progress": 0,
            })
            return False

        saved_lua = saved_lua_root
        backup_target = saved_lua / f"{app_id}.lua"
        try:
            if lua_path != backup_target:
                shutil.copyfile(lua_path, backup_target)
        except Exception:
            pass

        # Step 2: parse lua
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Parsing Lua", "progress": 20
        })
        lua_contents = lua_path.read_text(encoding="utf-8", errors="replace")
        parsed = parse_lua_contents(lua_contents, lua_path)
        if not parsed:
            return False
        # Seed only the depot manifests (no content download): reuse provider
        # ZIP-extracted/local manifests first, then fetch any missing GIDs via
        # the fast HTTP metadata path (never Steam CM).
        try:
            from sff.manifest.downloader import ManifestDownloader
            from sff.manifest.depot_history import get_current_manifests_for_app
            _keyed_ids = {
                str(dp.depot_id)
                for dp in (parsed.depots or [])
                if getattr(dp, "decryption_key", "")
            }
            if _keyed_ids:
                _dl = ManifestDownloader(None, Path(steam_path))
                _manifest_map: dict[str, str] = {}
                for _did in _keyed_ids:
                    try:
                        _latest = _dl._find_latest_local_manifest_id(_did)
                    except Exception:
                        _latest = None
                    if _latest:
                        _manifest_map[_did] = str(_latest[0])
                _missing_manifests = _keyed_ids - set(_manifest_map)
                if _missing_manifests:
                    try:
                        _resolved = get_current_manifests_for_app(app_id, timeout=2.5)
                    except Exception:
                        _resolved = {}
                    for _did in _missing_manifests:
                        if _did in _resolved:
                            _manifest_map[_did] = str(_resolved[_did])
                if _manifest_map:
                    _dl.download_manifests_parallel(
                        parsed, auto_manifest=False, manifest_override=_manifest_map
                    )
        except Exception as _mf_exc:
            logger.debug("Windows fastest manifest prep skipped: %s", _mf_exc)
        _auto_update_was_registered = _bridge_auto_update_was_registered(bridge, app_id)

        # Step 4: register app ID for injection
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Registering app ID", "progress": 40
        })
        if hasattr(bridge._ui, 'app_list_man') and bridge._ui.app_list_man:
            try:
                bridge._ui.app_list_man.add_ids(parsed)
            except Exception as e:
                logger.warning("add_ids failed: %s", e)

        # Step 5: write decryption keys
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Writing decryption keys", "progress": 50
        })
        config_writer = ConfigVDFWriter(steam_path)
        try:
            config_writer.add_decryption_keys_to_config(parsed)
        except Exception as e:
            logger.warning("add_decryption_keys failed: %s", e)

        # Step 6: backup & install lua to Steam plugin dir
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Installing Lua to Steam", "progress": 60
        })
        try:
            install_lua_to_steam(steam_path, app_id, lua_path)
            _bridge_apply_auto_update_default(bridge, app_id, _auto_update_was_registered)
        except Exception as e:
            logger.warning("install_lua_to_steam failed: %s", e)

        # Step 7: write ACF + patch workshop ACF
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Writing ACF files", "progress": 70
        })
        acf_writer = ACFWriter(lib_path)
        try:
            acf_writer.write_acf(parsed)
        except Exception as e:
            logger.warning("write_acf failed: %s", e)
        try:
            if hasattr(acf_writer, 'patch_workshop_acf'):
                acf_writer.patch_workshop_acf(parsed)
        except Exception as e:
            logger.warning("patch_workshop_acf failed: %s", e)

        # Step 8: register in libraryfolders.vdf
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Registering in library", "progress": 80
        })
        try:
            ensure_library_has_app(steam_path, lib_path, app_id)
        except Exception as e:
            logger.warning("ensure_library_has_app failed: %s", e)

        # Step 9: manifests were seeded above from local provider files /
        # fast HTTP metadata only. Steam handles the actual content download.

        # Step 10: track in download manager
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Updating download tracker", "progress": 95
        })
        if hasattr(bridge._ui, 'download_manager') and bridge._ui.download_manager:
            try:
                dl_id = bridge._ui.download_manager.track_external(
                    app_id=app_id,
                    game_name=parsed.name if hasattr(parsed, 'name') else f"App {app_id}",
                )
                bridge._ui.download_manager.complete_external(dl_id, success=True)
            except Exception as e:
                logger.warning("download tracking failed: %s", e)

        # Step 11: done
        _emit_quick_progress(bridge, {
            "app_id": app_id,
            "status": "Added to library — Steam will download the files",
            "progress": 100
        })
        return True

    except Exception as e:
        logger.exception("Windows fastest download failed: %s", e)
        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": f"Error: {e}", "progress": 0
        })
        return False


def _bridge_run_linux_fastest(bridge, app_id, source='', request_update=False, branch='', file_type=''):
    """Fast add-to-library on Linux: prepare depots only, let Steam download.

    No game content chunks are fetched here.  The Lua, decryption keys and
    depot manifests are placed in Steam's caches and the ACF is marked
    Update Required so Steam pulls the actual game files natively.
    """
    # Refuse to run when SLSSteam is not initialized; the old code returned
    # silently and the UI rendered 100% complete despite no work happening.
    sls_man = getattr(bridge._ui, "sls_man", None)
    if sls_man is None:
        _emit_quick_progress(bridge, {
            "app_id": app_id,
            "status": "SLSSteam not initialized — cannot proceed",
            "progress": 0,
            "error": True,
        })
        return False

    try:
        from sff.manifest.depot_history import get_current_manifests_for_app
        from sff.core.structs import MainReturnCode

        _emit_quick_progress(bridge, {
            "app_id": app_id, "status": "Resolving depot manifests…", "progress": 8
        })
        # Current public manifests from cached/fast appinfo only. Do NOT call
        # get_depots_for_app() here: its historical mirror scrape can wait
        # ~10s on a failing GitHub tree and blocks every add.
        manifest_override = get_current_manifests_for_app(app_id, timeout=2.5)

        def _progress(status_text, pct):
            _emit_quick_progress(bridge, {
                "app_id": app_id,
                "status": status_text,
                "progress": pct,
            })

        from pathlib import Path as _Path
        lib_override = _Path(bridge._active_library) if bridge._active_library else bridge._steam_path
        result = bridge._ui.process_from_store(
            app_id=app_id,
            manifest_override=manifest_override,
            use_hubcap=bool(bridge._api_key),
            lib_path=lib_override,
            source=(source or None),
            branch=branch or None,
            file_type=file_type or None,
            progress_cb=_progress,
            depot_only=True,
        )

        if result is MainReturnCode.LOOP_NO_PROMPT:
            _emit_quick_progress(bridge, {
                "app_id": app_id,
                "status": "Could not add app to Steam library",
                "progress": 0,
                "error": True,
            })
            return False

        _emit_quick_progress(bridge, {
            "app_id": app_id,
            "status": "Added to library — Steam will download the files",
            "progress": 100,
        })
        return True

    except Exception as e:
        logger.exception("Linux fastest download failed: %s", e)
        _emit_quick_progress(bridge, {
            "app_id": app_id,
            "status": f"Error: {e}",
            "progress": 0,
            "error": True,
        })
        return False


def _bridge_run_linux_ddmod_fallback(bridge, app_id, manifest_override, lib_path):
    """After writing the ACF, kick off DDMod to actually download files."""
    try:
        from sff.downloads.depot_downloader import get_ddmod_dll, run_download
        from sff.downloads.dotnet_utils import ensure_dotnet_9, find_dotnet
        dotnet = find_dotnet()
        if dotnet is None:
            return False
        dll = get_ddmod_dll()
        if not dll.exists():
            return False

        depots = list(manifest_override.keys()) if manifest_override else []
        if not depots:
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": str(app_id), "status": "Downloading via DDMod", "progress": 55
        }))

        game_data = {
            "appid": str(app_id),
            "name": f"App {app_id}",
            "depots": {d: {} for d in depots},
            "manifests": manifest_override or {},
        }
        ok, _size = run_download(
            game_data, depots, lib_path, lib_path,
            print_fn=lambda msg: logger.debug("DDMod: %s", msg),
        )
        if ok:
            try:
                from sff.linux.slssteam import detect_steam_type, patch_slssteam_config
                patch_slssteam_config(detect_steam_type(), lambda _: None)
            except Exception:
                pass
            bridge.download_progress.emit(json.dumps({
                "app_id": str(app_id), "status": "Complete", "progress": 100
            }))
            return True
        return False
    except Exception:
        logger.exception("Linux DDMod fallback failed for app %s", app_id)
        return False


# ── DLC download ──────────────────────────────────────────────────────

_FALLBACK_DEPOT_KEYS_CACHE: dict[str, str] | None = None
_FALLBACK_DEPOT_KEYS_LOCK = threading.Lock()


def _load_fallback_depot_keys() -> dict[str, str]:
    """Load the bundled depot-key database once (cached in memory)."""
    global _FALLBACK_DEPOT_KEYS_CACHE
    with _FALLBACK_DEPOT_KEYS_LOCK:
        if _FALLBACK_DEPOT_KEYS_CACHE is not None:
            return _FALLBACK_DEPOT_KEYS_CACHE
        candidates = []
        try:
            from sff.lua.provider import provider_file_candidates
            candidates.extend(provider_file_candidates())
        except Exception:
            pass
        candidates.append(Path(__file__).parent.parent.parent / "lua" / "fallback_depotkeys.json")
        cached: dict[str, str] = {}
        for db in candidates:
            try:
                if not Path(db).exists():
                    continue
                raw = json.loads(Path(db).read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                for depot_id, entry in raw.items():
                    did = str(depot_id)
                    if not did.isdigit():
                        continue
                    if isinstance(entry, dict):
                        key = str(entry.get("key", "") or "")
                    else:
                        key = str(entry or "")
                    if key:
                        cached[did] = key
                if cached:
                    break
            except Exception as exc:
                logger.debug("fallback depot key db load failed: %s", exc)
        _FALLBACK_DEPOT_KEYS_CACHE = cached
        return cached


def _fast_dlc_depot_candidates(parent_appid, dlc_ids, lua_keys=None, include_keyless=False) -> dict[str, dict]:
    """Resolve DLC depots + keys + public manifest GIDs without Steam CM.

    Uses the fast HTTP/cache appinfo lookup (bounded timeout) for the parent
    and each missing DLC, and fills depot keys from the Lua and bundled key DB.
    """
    from concurrent.futures import ThreadPoolExecutor
    from sff.lua.metadata import fetch_app_info_fast

    parent_id = str(parent_appid)
    dlc_list = [str(x) for x in dlc_ids or [] if str(x).isdigit()]
    infos: dict[str, dict] = {}
    try:
        infos[parent_id] = fetch_app_info_fast(parent_id, timeout=2.5) or {}
    except Exception:
        infos[parent_id] = {}
    if dlc_list:
        try:
            with ThreadPoolExecutor(max_workers=min(6, len(dlc_list))) as pool:
                futures = {
                    pool.submit(fetch_app_info_fast, did, timeout=2.5): did
                    for did in dlc_list[:24]
                }
                for fut, did in futures.items():
                    try:
                        infos[did] = fut.result(timeout=2.7) or {}
                    except Exception:
                        infos[did] = {}
        except Exception:
            pass

    lua_keys = {str(k): str(v) for k, v in (lua_keys or {}).items() if str(v)}
    fallback = None
    out: dict[str, dict] = {}

    def _fallback_key(did):
        nonlocal fallback
        if fallback is None:
            fallback = _load_fallback_depot_keys()
        return fallback.get(did, "")

    def _add(depot_id, meta, owner_dlc):
        did = str(depot_id)
        if not did.isdigit() or did == parent_id or did in dlc_list:
            return
        if not isinstance(meta, dict):
            return
        key = lua_keys.get(did) or _fallback_key(did) or ""
        if not key and not include_keyless:
            return
        pub = (meta.get("manifests") or {}).get("public") or {}
        gid = str(pub.get("gid") or "") if isinstance(pub, dict) else ""
        try:
            size = int(pub.get("size") or 0) if isinstance(pub, dict) else 0
        except (TypeError, ValueError):
            size = 0
        dlc_appid = str(meta.get("dlcappid") or owner_dlc or "")
        prev = out.get(did) or {}
        out[did] = {
            "key": key,
            "manifest": gid or prev.get("manifest", ""),
            "size": size or prev.get("size", 0),
            "dlc_appid": dlc_appid or prev.get("dlc_appid", ""),
        }
        if prev.get("key") and not key:
            out[did]["key"] = prev["key"]

    parent_depots = (infos.get(parent_id) or {}).get("depots")
    if isinstance(parent_depots, dict):
        for did, meta in parent_depots.items():
            if not isinstance(meta, dict):
                continue
            dlcapp = str(meta.get("dlcappid") or "")
            if dlcapp in dlc_list:
                _add(did, meta, dlcapp)

    for dlc_id in dlc_list:
        dlc_depots = (infos.get(dlc_id) or {}).get("depots")
        if isinstance(dlc_depots, dict):
            for did, meta in dlc_depots.items():
                if isinstance(meta, dict):
                    _add(did, meta, dlc_id)
    return out


def _ensure_dlc_depot_manifests(steam_path, parent_appid, candidates) -> dict[str, dict]:
    """Fetch only the depot manifest files for DLC depots (no content)."""
    if not candidates:
        return candidates
    from types import SimpleNamespace
    from sff.manifest.downloader import ManifestDownloader

    downloader = ManifestDownloader(None, Path(steam_path))
    manifest_map: dict[str, str] = {}
    for did, info in candidates.items():
        gid = str(info.get("manifest") or "")
        if not gid:
            try:
                latest = downloader._find_latest_local_manifest_id(str(did))
            except Exception:
                latest = None
            if latest:
                gid = str(latest[0])
                info["manifest"] = gid
        if gid:
            manifest_map[str(did)] = gid
    if not manifest_map:
        return candidates
    fake_lua = SimpleNamespace(
        app_id=str(parent_appid),
        depots=[
            SimpleNamespace(
                depot_id=str(did),
                decryption_key=str(candidates[did].get("key") or ""),
            )
            for did in manifest_map
        ],
    )
    try:
        downloader.download_manifests_parallel(
            fake_lua, auto_manifest=False, manifest_override=manifest_map
        )
    except Exception as exc:
        logger.debug("DLC manifest download failed (non-fatal): %s", exc)
    return candidates


def _patch_parent_acf_pending_update(steam_path, parent_appid, candidates) -> bool:
    """Add DLC depots to the parent ACF and mark it update-required.

    Leaves the game files to Steam; only metadata/manifests are prepared.
    """
    if not candidates:
        return False
    acf_path = _find_app_manifest_acf(steam_path, parent_appid)
    if acf_path is None:
        return False
    try:
        from sff.core.storage.vdf import vdf_load, vdf_dump
        data = vdf_load(acf_path)
        state = data.get("AppState")
        if not isinstance(state, dict):
            return False
        installed = state.get("InstalledDepots")
        if not isinstance(installed, dict):
            installed = {}
            state["InstalledDepots"] = installed
        changed = False
        added_size = 0
        for did, info in candidates.items():
            gid = str(info.get("manifest") or "")
            if not gid:
                continue
            size = str(info.get("size") or 0)
            dlc_appid = str(info.get("dlc_appid") or "")
            entry = installed.get(str(did))
            if isinstance(entry, dict):
                if str(entry.get("manifest") or "") != gid:
                    entry["manifest"] = gid
                    changed = True
                if size and str(entry.get("size") or "0") in ("", "0"):
                    entry["size"] = size
                    changed = True
                if dlc_appid and not entry.get("dlcappid"):
                    entry["dlcappid"] = dlc_appid
                    changed = True
            else:
                installed[str(did)] = {
                    "manifest": gid,
                    "size": size,
                    "dlcappid": dlc_appid,
                }
                changed = True
            try:
                added_size += int(size)
            except (TypeError, ValueError):
                pass
        if not changed:
            return False
        try:
            flags = int(str(state.get("StateFlags", "0") or "0"))
        except (TypeError, ValueError):
            flags = 0
        # Preserve the installed bit for an existing game, add UpdateRequired.
        state["StateFlags"] = str((flags & 4) | 2)
        state["UpdateResult"] = "0"
        state["ScheduledAutoUpdate"] = "0"
        if added_size > 0:
            state["BytesToDownload"] = str(added_size)
        state["BytesDownloaded"] = "0"
        state.pop("MountedDepots", None)
        data["AppState"] = state
        try:
            os.chmod(acf_path, 0o644)
        except OSError:
            pass
        vdf_dump(acf_path, data)
        # Keep writable so Steam can finish the download and rewrite the ACF.
        try:
            os.chmod(acf_path, 0o644)
        except OSError:
            pass
        # Mirror manifests into the library's depotcache as well.
        lib_root = acf_path.parent.parent
        for did, info in candidates.items():
            gid = str(info.get("manifest") or "")
            if not gid:
                continue
            fname = f"{did}_{gid}.manifest"
            sources = [
                Path(steam_path) / "depotcache" / fname,
                Path(steam_path) / "config" / "depotcache" / fname,
            ]
            for src in sources:
                if not src.exists():
                    continue
                for dst_dir in (
                    lib_root / "steamapps" / "depotcache",
                    lib_root / "depotcache",
                ):
                    try:
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        dst = dst_dir / fname
                        if not dst.exists():
                            shutil.copy2(src, dst)
                    except Exception:
                        pass
                break
        logger.info(
            "Patched parent ACF %s for %d DLC depot(s) (pending Steam download)",
            acf_path.name, len(candidates),
        )
        return True
    except Exception as exc:
        logger.debug("Parent ACF DLC patch failed: %s", exc)
        return False


def _bridge_download_dlc_oureveryday(bridge, dlc_appid, parent_appid):
    """Fast DLC-only add: prepare the DLC's depot keys + manifests only.

    Steam downloads the actual DLC files itself.  No content chunks are
    fetched here.  Existing parent Lua lines are preserved; only missing key
    lines and the DLC appid are appended, then the parent ACF is marked
    Update Required with the DLC depots so Steam picks up the download.
    """
    if not dlc_appid or not dlc_appid.strip().isdigit():
        bridge._emit_task_result("download_dlc", False, f"Invalid DLC App ID: '{dlc_appid}'")
        return
    if not parent_appid or not parent_appid.strip().isdigit():
        bridge._emit_task_result("download_dlc", False, f"Invalid parent App ID: '{parent_appid}'")
        return

    def _do():
        import json as _json
        from pathlib import Path as _Path

        steam_path = bridge._steam_path
        if not steam_path:
            return (False, "Steam path not configured")
        steam = _Path(steam_path)

        def emit(status_text, pct):
            _emit_quick_progress(bridge, {
                "app_id": dlc_appid, "status": status_text, "progress": pct
            })

        emit("Resolving DLC depots…", 15)
        stplug = steam / "config" / "stplug-in"
        stplug.mkdir(parents=True, exist_ok=True)
        lua_path = stplug / f"{parent_appid}.lua"
        existing_text = ""
        if lua_path.exists():
            try:
                existing_text = lua_path.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                logger.warning("download_dlc_oureveryday: could not read parent lua: %s", exc)
        lua_keys = {}
        if existing_text:
            try:
                from sff.lua.manager import parse_lua_contents
                existing_parsed = parse_lua_contents(
                    existing_text, lua_path, app_id_hint=str(parent_appid)
                )
                if existing_parsed is not None:
                    lua_keys = {
                        str(dp.depot_id): str(dp.decryption_key)
                        for dp in (existing_parsed.depots or [])
                        if getattr(dp, "decryption_key", "")
                    }
            except Exception:
                pass

        candidates = _fast_dlc_depot_candidates(parent_appid, [dlc_appid], lua_keys=lua_keys)
        new_lines = []
        for depot_id, info in candidates.items():
            key = str(info.get("key") or "")
            if key:
                new_lines.append(f'addappid({depot_id}, 1, "{key}")')
        new_lines.append(f"addappid({dlc_appid})")

        emit("Updating parent Lua…", 45)
        if not existing_text:
            existing_text = f"addappid({parent_appid})\n"
        existing_lines = {ln.strip() for ln in existing_text.splitlines() if ln.strip()}
        extra = []
        for line in new_lines:
            if line not in existing_lines:
                extra.append(line)
                existing_lines.add(line)
        if extra:
            if not existing_text.endswith("\n"):
                existing_text += "\n"
            existing_text += "\n".join(extra) + "\n"
            try:
                lua_path.write_text(existing_text, encoding="utf-8")
            except Exception as exc:
                logger.exception("download_dlc_oureveryday: lua write failed: %s", exc)
                return (False, f"Failed to write parent Lua: {exc}")

        emit("Writing depot keys…", 60)
        try:
            from sff.lua.manager import parse_lua_contents
            from sff.lua.writer import ConfigVDFWriter
            parsed = parse_lua_contents(existing_text, lua_path, app_id_hint=str(parent_appid))
            if parsed is not None:
                ConfigVDFWriter(steam).add_decryption_keys_to_config(parsed)
        except Exception as exc:
            logger.debug("download_dlc_oureveryday: config key write failed: %s", exc)

        saved = 0
        if candidates:
            emit("Fetching DLC depot manifests…", 72)
            try:
                _ensure_dlc_depot_manifests(steam, parent_appid, candidates)
                saved = sum(1 for info in candidates.values() if info.get("manifest"))
                _patch_parent_acf_pending_update(steam, parent_appid, candidates)
            except Exception as exc:
                logger.debug("download_dlc_oureveryday: manifest/ACF prep failed: %s", exc)
        else:
            emit("DLC is appid-only; updating library…", 72)

        # Register DLC in SLSsteam on Linux so it shows in Steam properties.
        if sys.platform == "linux":
            try:
                from sff.linux.yaml_config import add_additional_app, add_dlc_data
                from sff.lua.installed import _slssteam_config_path
                cfg = _slssteam_config_path()
                if cfg:
                    add_additional_app(cfg, str(dlc_appid))
                    add_dlc_data(cfg, str(parent_appid), str(dlc_appid), "")
                if hasattr(bridge._ui, "sls_man") and bridge._ui.sls_man:
                    bridge._ui.sls_man.add_ids([int(dlc_appid)])
            except Exception as exc:
                logger.debug("download_dlc_oureveryday: SLSsteam registration failed: %s", exc)

        emit("Complete", 100)
        if candidates:
            msg = (
                f"DLC {dlc_appid} added to {parent_appid} "
                f"({len(candidates)} depot(s), {saved} manifest(s) prepared — "
                "Steam will download the files)"
            )
        else:
            state = "already present" if not extra else "appid line appended"
            msg = f"DLC {dlc_appid} added to {parent_appid}.lua ({state}; no separate depots)"
        return (True, msg)

    def _on_done(result):
        if isinstance(result, tuple):
            ok, msg = result
            bridge._emit_task_result(
                "download_dlc", ok, msg,
                dlc_app_id=dlc_appid, parent_app_id=parent_appid,
                no_progress=True,
            )
        else:
            bridge._emit_task_result(
                "download_dlc", False, "DLC add failed",
                dlc_app_id=dlc_appid, parent_app_id=parent_appid,
                no_progress=True,
            )

    bridge._run_async(_do, on_done=_on_done)


def _bridge_download_missing_dlc(bridge, parent_appid, source="auto", missing_ids_json=""):
    """Fast add of all missing DLC for an owned game.

    Prepares only the DLC app ids, depot keys and depot manifests, then marks
    the parent ACF update-required so Steam downloads the DLC content itself.
    No game files are downloaded here.  When the caller already knows the
    missing DLC list (store/library button) it is reused instead of forcing a
    fresh store lookup.
    """
    parent_appid = str(parent_appid or "").strip()
    if not parent_appid.isdigit():
        bridge._emit_task_result("download_dlc_batch", False, "Invalid App ID", app_id=parent_appid)
        return

    def _do():
        import json as _json
        import re as _re
        import shutil as _shutil
        import tempfile as _tempfile
        from pathlib import Path as _Path

        steam_path = bridge._steam_path
        if not steam_path:
            return (False, "Steam path not configured", 0)
        steam = _Path(steam_path)
        try:
            from sff.store_plugin import dlc_state
            from sff.lua.choices import download_lua_direct
            from sff.lua.manager import parse_lua_contents
            from sff.core.utils import sff_data_dir
        except Exception as exc:
            return (False, f"Internal error: {exc}", 0)

        def emit(status_text, pct):
            _emit_quick_progress(bridge, {
                "app_id": parent_appid,
                "status": status_text,
                "progress": pct,
            })

        def _keys_from_lua(text):
            keys = {}
            try:
                parsed = parse_lua_contents(text, lua_path, app_id_hint=parent_appid)
                if parsed is not None:
                    keys = {
                        str(dp.depot_id): str(dp.decryption_key)
                        for dp in (parsed.depots or [])
                        if getattr(dp, "decryption_key", "")
                    }
            except Exception:
                pass
            return keys

        emit("Checking missing DLC…", 5)
        pre_missing: list[str] = []
        if missing_ids_json:
            try:
                raw_missing = _json.loads(missing_ids_json)
                if isinstance(raw_missing, list):
                    pre_missing = [
                        str(x).strip() for x in raw_missing
                        if str(x).strip().isdigit()
                    ]
            except Exception:
                pre_missing = []
        status: dict = {}
        if pre_missing:
            missing = list(dict.fromkeys(pre_missing))
            try:
                status = dlc_state.get_dlc_status(
                    steam, parent_appid, data_dir=sff_data_dir(), force_store=False
                )
            except Exception:
                status = {"entries": [], "missing_ids": missing}
        else:
            status = dlc_state.get_dlc_status(
                steam, parent_appid, data_dir=sff_data_dir(), force_store=True
            )
            missing = [str(x) for x in (status.get("missing_ids") or []) if str(x).isdigit()]
        if not missing:
            emit("Complete", 100)
            return (True, "All DLC are already added", 0)

        stplug = steam / "config" / "stplug-in"
        stplug.mkdir(parents=True, exist_ok=True)
        lua_path = stplug / f"{parent_appid}.lua"
        existing_text = ""
        if lua_path.exists():
            try:
                existing_text = lua_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                existing_text = ""
        lua_keys = _keys_from_lua(existing_text) if existing_text else {}

        # See if local Lua + bundled key DB already cover the DLC depots.
        # Only hit the provider chain when a DLC depot still lacks a key.
        prelim_candidates: dict = {}
        try:
            prelim_candidates = _fast_dlc_depot_candidates(
                parent_appid, missing, lua_keys=lua_keys, include_keyless=True
            )
        except Exception:
            prelim_candidates = {}
        depots_without_key = [
            d for d, info in prelim_candidates.items() if not info.get("key")
        ]
        need_provider = (not prelim_candidates) or bool(depots_without_key)

        provider_text = ""
        if need_provider:
            emit("Fetching DLC Lua from providers…", 20)
            tmpdir = _Path(_tempfile.mkdtemp(prefix="steamidra_dlc_"))
            try:
                try:
                    provider_lua_path = download_lua_direct(
                        tmpdir,
                        parent_appid,
                        source or None,
                        steam_path=steam,
                        fallback=True,
                    )
                except Exception as exc:
                    logger.debug("download_missing_dlc: provider Lua fetch failed: %s", exc)
                    provider_lua_path = None
                if provider_lua_path and _Path(provider_lua_path).exists():
                    try:
                        provider_text = _Path(provider_lua_path).read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        provider_text = ""
            finally:
                try:
                    _shutil.rmtree(tmpdir, ignore_errors=True)
                except Exception:
                    pass
        else:
            emit("Using local DLC depot keys…", 20)

        emit("Merging DLC into parent Lua…", 45)
        lines = [ln for ln in existing_text.splitlines() if ln.strip()]
        if not lines:
            lines = [f"addappid({parent_appid})"]
        existing_norm = {ln.strip() for ln in lines if ln.strip()}
        line_re = _re.compile(r"^(addappid|addtoken|adddepot)\s*\(", _re.I)
        if provider_text:
            for raw in provider_text.splitlines():
                line = raw.strip()
                if not line or not line_re.match(line):
                    continue
                if line not in existing_norm:
                    lines.append(line)
                    existing_norm.add(line)
        # Guarantee every store-listed missing DLC app id is announced even
        # if the provider Lua omitted it.
        for did in missing:
            line = f"addappid({did})"
            if line not in existing_norm:
                lines.append(line)
                existing_norm.add(line)
        merged_text = "\n".join(lines).rstrip() + "\n"

        # Resolve DLC depots + keys using now-merged Lua keys + bundled DB.
        # Reuse the preliminary resolution when no provider Lua was needed
        # (it already has complete keys) to avoid a second appinfo pass.
        lua_keys = _keys_from_lua(merged_text)
        if not need_provider and prelim_candidates:
            dlc_candidates = prelim_candidates
        else:
            dlc_candidates = {}
            try:
                dlc_candidates = _fast_dlc_depot_candidates(
                    parent_appid, missing, lua_keys=lua_keys, include_keyless=False
                )
            except Exception as exc:
                logger.debug("download_missing_dlc: DLC depot resolve failed: %s", exc)
                dlc_candidates = {}
        # Append any depot key lines that came from the bundled key DB and
        # were not already present in the Lua.
        for did, info in dlc_candidates.items():
            key = str(info.get("key") or "")
            if not key:
                continue
            line = f'addappid({did}, 1, "{key}")'
            if line not in existing_norm:
                lines.append(line)
                existing_norm.add(line)
        merged_text = "\n".join(lines).rstrip() + "\n"
        try:
            lua_path.write_text(merged_text, encoding="utf-8")
        except Exception as exc:
            return (False, f"Failed to write parent Lua: {exc}", 0)
        try:
            from sff.lua.manager import strip_manifest_pins_from_lua as _strip_pins
            _strip_pins(lua_path)
        except Exception:
            pass

        # Write depot decryption keys (provider Lua + DLC depot keys).
        try:
            parsed = parse_lua_contents(merged_text, lua_path, app_id_hint=parent_appid)
            if parsed is not None:
                from sff.lua.writer import ConfigVDFWriter
                ConfigVDFWriter(steam).add_decryption_keys_to_config(parsed)
        except Exception as exc:
            logger.debug("download_missing_dlc: config.vdf key merge failed: %s", exc)

        # Prepare DLC depot manifests + update-pending parent ACF.  Steam
        # downloads the DLC files from the prepared depots.
        saved_manifests = 0
        if dlc_candidates:
            emit("Preparing DLC depot manifests…", 72)
            try:
                _ensure_dlc_depot_manifests(steam, parent_appid, dlc_candidates)
                saved_manifests = sum(
                    1 for info in dlc_candidates.values() if info.get("manifest")
                )
                _patch_parent_acf_pending_update(steam, parent_appid, dlc_candidates)
            except Exception as exc:
                logger.debug("download_missing_dlc: depot manifest prep failed: %s", exc)

        emit("Registering DLC with SLSsteam…", 85)
        try:
            if sys.platform.startswith("linux"):
                from sff.linux.yaml_config import add_additional_app, add_dlc_data
                from sff.lua.installed import _slssteam_config_path
                cfg = _slssteam_config_path()
                names = {
                    str(e.get("app_id")): str(e.get("name") or "")
                    for e in (status.get("entries") or [])
                }
                if cfg:
                    for did in missing:
                        try:
                            add_additional_app(cfg, did)
                        except Exception as exc:
                            logger.debug("download_missing_dlc: add_additional_app %s failed: %s", did, exc)
                        try:
                            name = names.get(did, "")
                            if name.lower().startswith("dlc "):
                                name = ""
                            add_dlc_data(cfg, parent_appid, did, name)
                        except Exception as exc:
                            logger.debug("download_missing_dlc: add_dlc_data %s failed: %s", did, exc)
                try:
                    if hasattr(bridge._ui, "sls_man") and bridge._ui.sls_man:
                        bridge._ui.sls_man.add_ids([int(x) for x in missing])
                except Exception:
                    pass
            elif sys.platform == "win32":
                try:
                    if hasattr(bridge._ui, "app_list_man") and bridge._ui.app_list_man:
                        bridge._ui.app_list_man.add_ids([int(x) for x in missing])
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("download_missing_dlc: SLSsteam registration failed: %s", exc)

        emit("Complete", 100)
        depot_note = (
            f", {saved_manifests} depot manifest(s) prepared — Steam downloads the files"
            if dlc_candidates else ""
        )
        return (
            True,
            f"Added {len(missing)} missing DLC via SteaMidra"
            + (" (from provider Lua)" if provider_text else " (from local depot data)")
            + depot_note,
            len(missing),
        )

    def _on_done(result):
        if isinstance(result, tuple) and len(result) >= 2:
            ok, msg = bool(result[0]), str(result[1])
        else:
            ok, msg = False, "DLC add failed"
        bridge._emit_task_result(
            "download_dlc_batch",
            ok,
            msg,
            app_id=parent_appid,
            no_progress=True,
        )

    bridge._run_async(_do, on_done=_on_done)


# ── Version download ──────────────────────────────────────────────────

def _bridge_download_game_version(bridge, app_id, manifest_override_json, source='oureveryday'):
    """Download specific version via process_from_store().
    Emits download_progress + task_finished signals."""
    if not app_id or not app_id.strip().isdigit():
        return
    def _do():
        try:
            manifest_override = json.loads(manifest_override_json)
        except (json.JSONDecodeError, TypeError):
            return False

        if not manifest_override:
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Starting version download", "progress": 10
        }))

        from pathlib import Path as _Path
        from sff.core.structs import LuaEndpoint
        lib_override = _Path(bridge._active_library) if bridge._active_library else bridge._steam_path
        src_map = {"hubcap": LuaEndpoint.HUBCAP, "ryuu": LuaEndpoint.RYUU, "oureveryday": LuaEndpoint.OUREVERYDAY, "depotbox": LuaEndpoint.DEPOTBOX}
        selected = src_map.get(source, LuaEndpoint.HUBCAP if bridge._api_key else LuaEndpoint.OUREVERYDAY)
        try:
            bridge._ui.process_from_store(
                app_id=app_id,
                manifest_override=manifest_override,
                use_hubcap=(selected == LuaEndpoint.HUBCAP),
                lib_path=lib_override,
                prune_unselected_depots=True,
            )
        except Exception:
            logger.exception("download_game_version: process_from_store failed for %s", app_id)
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Complete", "progress": 100
        }))
        return True

    def _on_done(result):
        success = result is True
        bridge._emit_task_result(
            "download_version",
            success,
            f"Version download {'completed' if success else 'failed'} for App {app_id}",
            app_id=app_id,
        )

    def _on_error(error_msg):
        bridge._emit_task_result(
            "download_version", False, error_msg, app_id=app_id
        )

    bridge._run_async(_do, on_done=_on_done, on_error=_on_error)


def _find_app_manifest_acf(steam_path, app_id):
    """Locate appmanifest_<app_id>.acf across all Steam libraries."""
    from sff.core.storage.vdf import get_steam_libs
    try:
        libs = list(get_steam_libs(steam_path))
    except Exception:
        libs = []
    libs.append(Path(steam_path))
    seen = set()
    for lib in libs:
        candidate = Path(lib) / "steamapps" / f"appmanifest_{app_id}.acf"
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            return candidate
    return None


def _sync_acf_downgrade(acf_path, build_id, pins):
    """Write the downgraded build ID + manifest IDs into an existing ACF.

    Only touches fields Steam itself manages:
      - buildid / TargetBuildID -> the downloaded build ID
      - InstalledDepots[depot].manifest -> pinned manifest IDs (depots
        already present in the ACF only; size and everything else kept)
    Never writes MountedDepots or AutoUpdateBehavior — LumaCore handles
    version pinning and Steam does not use those for this flow.
    """
    import os
    import stat
    from sff.core.storage.vdf import vdf_load, vdf_dump
    try:
        data = vdf_load(acf_path)
    except Exception as exc:
        logger.warning("downgrade: could not read acf %s: %s", acf_path, exc)
        return False
    state = data.get("AppState", {}) or {}
    state["buildid"] = str(build_id)
    state["TargetBuildID"] = str(build_id)
    installed = state.get("InstalledDepots", {}) or {}
    if isinstance(installed, dict):
        for depot_id, manifest_id in (pins or {}).items():
            entry = installed.get(str(depot_id))
            if isinstance(entry, dict):
                entry["manifest"] = str(manifest_id)
        state["InstalledDepots"] = installed
    data["AppState"] = state
    try:
        os.chmod(acf_path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    vdf_dump(acf_path, data)
    try:
        verify = vdf_load(acf_path)
        written = str((verify.get("AppState", {}) or {}).get("buildid", ""))
    except Exception:
        written = ""
    try:
        # Steam must stay able to write its own ACFs on Windows —
        # marking them read-only causes "Disk write failure" during
        # updates. Linux keeps the read-only attribute.
        if sys.platform != "win32":
            os.chmod(acf_path, 0o444)
    except OSError:
        pass
    if written != str(build_id):
        logger.warning("downgrade: acf buildid write did not stick for %s", acf_path)
        return False
    return True


def _stop_steam_for_write(steam_path):
    """Close Steam (Windows) so the ACF can be edited safely. Returns True
    if Steam was running and is now closed."""
    if sys.platform != "win32":
        return False
    try:
        import time as _time
        from sff.core.processes import SteamProcess, is_proc_running
        proc = SteamProcess(steam_path)
        if not is_proc_running(proc.exe_name):
            return False
        proc.kill()
        waited = 0.0
        while is_proc_running(proc.exe_name) and waited < 20:
            _time.sleep(0.5)
            waited += 0.5
        return not is_proc_running(proc.exe_name)
    except Exception as exc:
        logger.debug("downgrade: could not stop Steam: %s", exc)
        return False


def _start_steam_again(steam_path):
    """Relaunch Steam (Windows) after an ACF edit."""
    if sys.platform != "win32":
        return False
    try:
        from sff.core.processes import launch_steam_unelevated
        ok, msg = launch_steam_unelevated(Path(steam_path) / "steam.exe", steam_path)
        if not ok:
            logger.debug("downgrade: Steam relaunch failed: %s", msg)
        return bool(ok)
    except Exception as exc:
        logger.debug("downgrade: could not start Steam: %s", exc)
        return False


def _native_install_pinned(bridge, app_id, lua_path, manifest_override, skip_auto_update=False, buildid_override=None):
    from sff.lua.manager import parse_lua_contents, strip_manifest_pins_from_lua
    from sff.steam_tools_compat import install_lua_to_steam
    from sff.lua.writer import ACFWriter, ConfigVDFWriter

    steam_path = bridge._steam_path
    try:
        from sff.lua.metadata import lookup_game_name
        _gn = str(lookup_game_name(str(app_id)) or "")
    except Exception:
        _gn = ""
    from sff.core.storage.vdf import pick_steam_library as _pick_lib
    lib_override = _pick_lib(
        steam_path,
        app_id=app_id,
        game_name=_gn,
        active_library=bridge._active_library,
    )

    bridge.download_progress.emit(json.dumps({
        "app_id": app_id, "status": "Preparing Lua (no manifest pins)", "progress": 30
    }))
    try:
        strip_manifest_pins_from_lua(lua_path)
    except Exception:
        pass

    bridge.download_progress.emit(json.dumps({
        "app_id": app_id, "status": "Installing Lua to Steam", "progress": 50
    }))
    _auto_update_was_registered = _bridge_auto_update_was_registered(bridge, app_id)
    install_lua_to_steam(steam_path, app_id, lua_path)
    if not skip_auto_update:
        _bridge_apply_auto_update_default(bridge, app_id, _auto_update_was_registered)

    parsed = parse_lua_contents(
        lua_path.read_text(encoding="utf-8", errors="replace"), lua_path
    )
    if not parsed:
        bridge.download_progress.emit(json.dumps({
            "app_id": app_id,
            "status": "Lua parse failed after pinning. ACF was not created.",
            "progress": 0,
            "error": True,
        }))
        return False

    config_writer = ConfigVDFWriter(steam_path)
    config_writer.add_decryption_keys_to_config(parsed)
    if sys.platform == "linux":
        try:
            from sff.linux.slssteam import ensure_slssteam_registration
            ensure_slssteam_registration(steam_path, parsed, ui=bridge._ui)
        except Exception:
            pass

    bridge.download_progress.emit(json.dumps({
        "app_id": app_id, "status": "Writing ACF", "progress": 70
    }))
    buildid = str(buildid_override) if buildid_override else "0"
    if not buildid_override:
        try:
            from sff.network.steam_client import create_provider_for_current_thread
            app_data = create_provider_for_current_thread().get_single_app_info(int(app_id))
            bid = (
                app_data.get("depots", {})
                .get("branches", {})
                .get("public", {})
                .get("buildid")
            )
            if bid:
                buildid = str(bid)
        except Exception as exc:
            logger.debug("native install: buildid lookup failed for %s: %s", app_id, exc)
    acf_writer = ACFWriter(lib_override)
    acf_writer.write_acf(parsed, manifest_override=manifest_override, buildid=buildid)

    bridge.download_progress.emit(json.dumps({
        "app_id": app_id, "status": "Complete — Steam will download the game", "progress": 100
    }))
    return True


def _bridge_download_game_version_native(bridge, app_id, manifest_override_json, source='oureveryday'):
    """Download specific version via Steam Native flow.
    Downloads Lua, pins manifests with write_manifest_pins_to_lua,
    installs to Steam plugin folder, writes ACF. Steam downloads
    the actual content. Windows-only."""
    if sys.platform != "win32":
        logger.debug("download_game_version_native: skipped on Linux (Windows-only)")
        return
    if not app_id or not app_id.strip().isdigit():
        return
    def _do():
        try:
            manifest_override = json.loads(manifest_override_json)
        except (json.JSONDecodeError, TypeError):
            return False
        if not manifest_override:
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Starting Steam Native download", "progress": 5
        }))

        from sff.lua.choices import download_lua_direct
        from sff.core.structs import LuaEndpoint

        steam_path = bridge._steam_path

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Downloading Lua", "progress": 10
        }))

        saved_lua_root = Path.cwd() / "saved_lua"
        saved_lua_root.mkdir(exist_ok=True)
        src_map = {"hubcap": LuaEndpoint.HUBCAP, "ryuu": LuaEndpoint.RYUU, "oureveryday": LuaEndpoint.OUREVERYDAY, "depotbox": LuaEndpoint.DEPOTBOX}
        selected_source = src_map.get(source, LuaEndpoint.HUBCAP if bridge._api_key else LuaEndpoint.OUREVERYDAY)
        lua_path = download_lua_direct(
            dest=saved_lua_root, app_id=app_id,
            source=selected_source, steam_path=steam_path,
        )
        if not lua_path:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Lua download failed. Try a different source.",
                "progress": 0, "error": True,
            }))
            return False

        return _native_install_pinned(bridge, app_id, lua_path, manifest_override, skip_auto_update=True)

    def _on_done(result):
        success = result is True
        bridge._emit_task_result(
            "download_version_native",
            success,
            f"Steam Native download {'completed' if success else 'failed'} for App {app_id}",
            app_id=app_id,
        )

    def _on_error(error_msg):
        bridge._emit_task_result(
            "download_version_native", False, error_msg, app_id=app_id
        )

    bridge._run_async(_do, on_done=_on_done, on_error=_on_error)


def _bridge_download_older_version_auto(bridge, app_id, build_id):
    if sys.platform != "win32":
        bridge._emit_task_result("download_older_auto", False, "Downgrade is Windows-only.", app_id=app_id)
        return
    if not app_id or not app_id.strip().isdigit():
        bridge._emit_task_result("download_older_auto", False, f"Invalid App ID: '{app_id}'", app_id=app_id)
        return
    if not build_id or not str(build_id).strip().isdigit():
        bridge._emit_task_result("download_older_auto", False, f"Invalid Build ID: '{build_id}'", app_id=app_id)
        return

    def _do():
        import os
        from sff.lua.endpoints import fetch_build_details
        from sff.lua.manager import parse_lua_contents, strip_manifest_pins_from_lua
        from sff.manifest.downloader import ManifestDownloader
        from sff.lua.writer import ACFWriter, ConfigVDFWriter

        steam_path = bridge._steam_path
        if not steam_path:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Steam path not configured.", "progress": 0, "error": True,
            }))
            return False

        lua_path = Path(steam_path) / "config" / "stplug-in" / f"{app_id}.lua"
        if not lua_path.exists():
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "This game has no stplug-in Lua yet. Add the game first.",
                "progress": 0, "error": True,
            }))
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": f"Looking up build {build_id}", "progress": 10
        }))
        build_pins = fetch_build_details(build_id)
        if not build_pins:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Build not found. Check the Build ID.",
                "progress": 0, "error": True,
            }))
            return False

        parsed = parse_lua_contents(
            lua_path.read_text(encoding="utf-8", errors="replace"), lua_path
        )
        if not parsed:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Could not parse the game's Lua.",
                "progress": 0, "error": True,
            }))
            return False

        lua_depots = {str(pair.depot_id) for pair in parsed.depots}
        override = {depot: gid for depot, gid in build_pins.items() if depot in lua_depots}
        if not override:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "This build has no depots matching this game's Lua.",
                "progress": 0, "error": True,
            }))
            return False

        # Depots present in the Lua but absent from this build's response did
        # not exist in that version — drop their addappid/setManifestid lines.
        # A backup is kept next to the Lua in case anything needs restoring.
        to_delete = lua_depots - set(build_pins)
        if to_delete:
            from sff.lua.manager import remove_depots_from_lua
            try:
                import shutil as _shutil
                _shutil.copyfile(lua_path, Path(str(lua_path) + ".bak"))
            except Exception as exc:
                logger.debug("download_older_version_auto: lua backup failed: %s", exc)
            removed = remove_depots_from_lua(lua_path, to_delete)
            if removed:
                bridge.download_progress.emit(json.dumps({
                    "app_id": app_id,
                    "status": f"Removed {removed} line(s) for depots not in build {build_id}",
                    "progress": 25,
                }))
                parsed = parse_lua_contents(
                    lua_path.read_text(encoding="utf-8", errors="replace"), lua_path
                )
                if not parsed:
                    bridge.download_progress.emit(json.dumps({
                        "app_id": app_id, "status": "Could not parse the game's Lua after depot cleanup.",
                        "progress": 0, "error": True,
                    }))
                    return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": f"Downloading {len(override)} manifest(s)", "progress": 35
        }))
        try:
            downloader = ManifestDownloader(None, Path(steam_path))
            written = downloader.download_manifests(parsed, manifest_override=override)
        except Exception as exc:
            logger.exception("download_older_version_auto: manifest download failed: %s", exc)
            written = []
        if not written:
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Could not download any manifest for that build.",
                "progress": 0, "error": True,
            }))
            return False

        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Removing manifest pins", "progress": 75
        }))
        try:
            strip_manifest_pins_from_lua(lua_path)
        except Exception:
            pass

        try:
            config_writer = ConfigVDFWriter(steam_path)
            config_writer.add_decryption_keys_to_config(parsed)
            lib_override = Path(bridge._active_library) if bridge._active_library else Path(steam_path)
            acf_writer = ACFWriter(lib_override)
            acf_writer.write_acf(parsed, manifest_override=override, buildid=str(build_id))
        except Exception as exc:
            logger.debug("download_older_version_auto: acf/config write skipped: %s", exc)

        try:
            os.utime(lua_path, None)
        except Exception:
            pass

        # ── ACF sync: make Steam show + download the downgraded build ──
        # Steam only creates the ACF once the game is downloaded, and it
        # may hold the file during downloads — so when we cannot write
        # now, queue the edit and keep retrying until it sticks.
        from sff.game.acf_pending_queue import enqueue_acf_edit
        from sff.core.storage.vdf import vdf_load

        acf_path = _find_app_manifest_acf(steam_path, app_id)
        applied_now = False
        if acf_path is not None:
            try:
                _acf_data = vdf_load(acf_path)
                try:
                    _flags = int(str((_acf_data.get("AppState", {}) or {}).get("StateFlags", "0") or "0") or 0)
                except Exception:
                    _flags = 0
            except Exception:
                _flags = 0
            if _flags & 4:
                bridge.download_progress.emit(json.dumps({
                    "app_id": app_id, "status": "Updating Steam properties", "progress": 88
                }))
                _steam_was_running = _stop_steam_for_write(steam_path)
                applied_now = _sync_acf_downgrade(acf_path, str(build_id), override)
                if _steam_was_running:
                    bridge.download_progress.emit(json.dumps({
                        "app_id": app_id, "status": "Starting Steam back up", "progress": 95
                    }))
                    _start_steam_again(steam_path)

        if applied_now:
            status = f"Done — pinned build {build_id}, ACF updated, and reloaded live."
        else:
            enqueue_acf_edit(app_id, str(build_id), override)
            status = (
                f"Done — pinned build {build_id} and reloaded live. "
                "The ACF (build ID in Steam) will be updated automatically "
                "once the game is fully downloaded."
            )
        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": status, "progress": 100
        }))
        return True

    def _on_done(result):
        success = result is True
        bridge._emit_task_result(
            "download_older_auto",
            success,
            f"Build {build_id} {'applied and reloaded' if success else 'failed'} for App {app_id}",
            app_id=app_id,
        )

    def _on_error(error_msg):
        bridge._emit_task_result("download_older_auto", False, error_msg, app_id=app_id)

    bridge._run_async(_do, on_done=_on_done, on_error=_on_error)


# ── DDMod download ────────────────────────────────────────────────────

def _bridge_download_game_ddmod(bridge, app_id, source, lua_path, manifest_folder='', target_os='', branch='', file_type=''):
    """Download a game using DepotDownloaderMod.
    source: 'hubcap' | 'oureveryday' | 'ryuu' | 'local'
    lua_path: used when source == 'local'
    Emits download_progress + task_finished signals."""
    if not app_id or not app_id.strip().isdigit():
        bridge._emit_task_result("download_ddmod", False, f"Invalid App ID: '{app_id}'")
        return
    def _do():
        bridge.download_progress.emit(json.dumps({
            "app_id": app_id, "status": "Starting DDMod download", "progress": 0
        }))
        _bridge_unlock_steam_readonly(bridge)
        log_stream = None
        old_stdout = None
        old_stderr = None
        try:
            import io
            import sys
            from pathlib import Path as _Path
            from sff.lua.endpoints import get_hubcap, get_oureverday, get_ryuu, get_depotbox
            from sff.lua.manager import parse_lua_contents
            from sff.downloads.depot_downloader import run_download, filter_depots_by_os

            class LoggerStream(io.StringIO):
                def __init__(self, logger_func):
                    super().__init__()
                    self.logger_func = logger_func
                    self._line_buffer = ""
                def write(self, string):
                    self._line_buffer += string
                    if "\n" in self._line_buffer:
                        lines = self._line_buffer.split("\n")
                        self._line_buffer = lines.pop()
                        for line in lines:
                            if line.strip():
                                self.logger_func(line)
                    return len(string)
                def flush(self):
                    if self._line_buffer.strip():
                        self.logger_func(self._line_buffer)
                        self._line_buffer = ""

            log_stream = LoggerStream(logger.debug)
            old_stdout = sys.stdout
            old_stderr = sys.stderr
            sys.stdout = log_stream
            sys.stderr = log_stream

            steam_path = bridge._steam_path
            from sff.core.storage.vdf import pick_steam_library as _pick_lib
            dest = _pick_lib(
                steam_path,
                app_id=app_id,
                active_library=bridge._active_library,
            )
            if dest is None:
                return (False, "No Steam library selected. Please select a download location.")

            # Download the source lua into per-user saved_lua/, not
            # <steam>/config/. The final copy step below moves the
            # parsed lua into <steam>/config/stplug-in/. Writing to
            # <steam>/config/ directly left a stray
            # <steam>/config/<app_id>.lua that Remove from Library
            # never cleaned up.
            lua_dest = Path.cwd() / "saved_lua"
            try:
                lua_dest.mkdir(parents=True, exist_ok=True)
            except Exception:
                lua_dest = _Path(".")

            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Fetching Lua file...", "progress": 5
            }))

            if source == "local":
                lua_file = _Path(lua_path) if lua_path else None
                if not lua_file or not lua_file.exists():
                    return (False, f"Lua file not found: {lua_path}")
            elif source == "hubcap":
                lua_file = get_hubcap(lua_dest, app_id, depotcache=(steam_path / "depotcache") if steam_path else None, hubcap_key=bridge._api_key)
            elif source == "oureveryday":
                lua_file = get_oureverday(lua_dest, app_id)
            elif source == "ryuu":
                lua_file = get_ryuu(lua_dest, app_id, request_update=False, branch=branch, file_type=file_type, depotcache=(steam_path / "depotcache") if steam_path else None)
            elif source == "depotbox":
                lua_file = get_depotbox(lua_dest, app_id)
            else:
                return (False, f"Unknown source: {source}")

            if not lua_file or not lua_file.exists():
                return (False, f"Failed to obtain Lua file from source '{source}'")

            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Parsing Lua...", "progress": 15
            }))

            lua_install_file = lua_file
            lua_hint = lua_file.stem
            # Archives: extract lua text and seed depotcache with any embedded manifests
            if lua_file.suffix.lower() in ('.zip', '.rar', '.7z'):
                from sff.zip import read_lua_bundle_from_archive
                _dc = (steam_path / "depotcache") if steam_path else None
                lua_text, lua_hint = read_lua_bundle_from_archive(
                    lua_file, decode=True, depotcache=_dc
                )
                if not lua_text:
                    return (False, "Could not find .lua file inside archive")
                lua_install_file = lua_dest / f"{str(app_id)}.lua"
                lua_install_file.write_text(lua_text, encoding="utf-8")
            else:
                lua_text = lua_file.read_text(encoding="utf-8", errors="replace")
            parsed = parse_lua_contents(lua_text, lua_file, app_id_hint=lua_hint)
            if not parsed or not parsed.depots:
                return (False, "Failed to parse Lua — no depot info found")
            _eff_app_id = str(parsed.app_id or app_id)
            if lua_file.suffix.lower() in ('.zip', '.rar', '.7z') and _eff_app_id != str(app_id):
                lua_install_file = lua_dest / f"{_eff_app_id}.lua"
                lua_install_file.write_text(lua_text, encoding="utf-8")
            _app_info, _gn = _fast_import_metadata(_eff_app_id)
            try:
                from sff.core.storage.vdf import pick_steam_library as _pick_lib
                _picked = _pick_lib(steam_path, app_id=str(parsed.app_id or app_id), game_name=_gn, active_library=bridge._active_library)
                if _picked is not None:
                    dest = _picked
            except Exception:
                pass
            _auto_update_was_registered = _bridge_auto_update_was_registered(bridge, app_id)

            # ── Steam registration (LumaCore on Windows / SLSSteam on Linux) ──
            # Without these the library card shows "Buy" because Steam never
            # learns about the install. Mirror _run_windows_fastest on win32
            # and process_from_store on linux. LumaCore is Windows-only so
            # the stplug-in copy never runs on Linux (requirement 2.33).
            # Kill Steam before writing config files — Steam locks
            # config.vdf while running, which blocks depot key writes and
            # causes "Content Still Encrypted" on launch.
            # Local imports must apply live without bouncing Steam. Config.vdf
            # writes are atomic and SLSsteam/LumaCore watch their config dirs.
            if source != "local":
                try:
                    from sff.core.processes import SteamProcess, is_proc_running
                    _sp = SteamProcess(steam_path)
                    if is_proc_running(_sp.exe_name):
                        _sp.kill()
                        import time as _t3
                        _w = 0
                        while is_proc_running(_sp.exe_name) and _w < 20:
                            _t3.sleep(0.5); _w += 0.5
                except Exception:
                    pass

            if sys.platform == "win32":
                # Calls install_lua_to_steam, ConfigVDFWriter.add_decryption_keys_to_config,
                # set_stats_and_achievements, app_list_man.add_ids,
                # ACFWriter.write_acf(parsed), ACFWriter.patch_workshop_acf(parsed),
                # ensure_library_has_app(steam_path, dest, app_id).
                try:
                    from sff.steam_tools_compat import install_lua_to_steam
                    install_lua_to_steam(steam_path, app_id, lua_install_file)
                    _bridge_apply_auto_update_default(bridge, app_id, _auto_update_was_registered)
                except Exception as _ile:
                    logger.warning("install_lua_to_steam failed (non-fatal): %s", _ile)

                try:
                    from sff.lua.writer import ConfigVDFWriter
                    ConfigVDFWriter(steam_path).add_decryption_keys_to_config(parsed)
                except Exception as _kwe:
                    logger.warning("add_decryption_keys_to_config failed (non-fatal): %s", _kwe)

                try:
                    if hasattr(bridge._ui, 'app_list_man') and bridge._ui.app_list_man:
                        bridge._ui.app_list_man.add_ids(parsed)
                except Exception as _aie:
                    logger.warning("app_list_man.add_ids failed (non-fatal): %s", _aie)

                try:
                    from sff.lua.writer import ACFWriter
                    _acf = ACFWriter(dest)
                    _acf.write_acf(parsed)
                    if hasattr(_acf, 'patch_workshop_acf'):
                        _acf.patch_workshop_acf(parsed)
                except Exception as _we:
                    logger.warning("ACFWriter.write_acf / patch_workshop_acf failed (non-fatal): %s", _we)

                try:
                    from sff.core.storage.vdf import ensure_library_has_app
                    ensure_library_has_app(steam_path, dest, app_id)
                except Exception as _le:
                    logger.warning("ensure_library_has_app failed (non-fatal): %s", _le)

            elif sys.platform == "linux":
                # SLSSteam consumes ~/.config/SLSsteam/config.yaml.
                try:
                    from sff.linux.slssteam import ensure_slssteam_registration
                    if not ensure_slssteam_registration(steam_path, parsed, ui=bridge._ui):
                        logger.warning("SLSsteam registration failed for App %s", app_id)
                except Exception as _sle:
                    logger.warning("SLSsteam registration failed (non-fatal): %s", _sle)

                # Ensure PlayNotOwnedGames is enabled so SLSsteam grants
                # ownership and Steam shows "Play" instead of "Purchase".
                try:
                    from sff.linux.slssteam import detect_steam_type, patch_slssteam_config
                    patch_slssteam_config(detect_steam_type(), lambda _: None)
                except Exception as _pnog:
                    pass

                try:
                    from sff.lua.writer import ConfigVDFWriter as _CVF2
                    _CVF2(steam_path).add_decryption_keys_to_config(parsed)
                except Exception as _kwe2:
                    logger.warning("add_decryption_keys_to_config failed (non-fatal): %s", _kwe2)

                try:
                    from sff.core.storage.vdf import ensure_library_has_app
                    ensure_library_has_app(steam_path, dest, app_id)
                except Exception as _le:
                    logger.warning("ensure_library_has_app failed (non-fatal): %s", _le)

            if source == "local":
                if manifest_folder:
                    import shutil as _shutil
                    from sff.core.utils import manifests_staging_dir
                    _staging = manifests_staging_dir()
                    _depotcache = steam_path / "depotcache"
                    _depotcache.mkdir(parents=True, exist_ok=True)
                    for _mf in _Path(manifest_folder).glob("*.manifest"):
                        _staging.mkdir(parents=True, exist_ok=True)
                        _shutil.copy2(_mf, _staging / _mf.name)
                        _shutil.copy2(_mf, _depotcache / _mf.name)
                return (True, "Local Lua/manifests imported without MidraEveryDay/Hubcap/Ryuu or DDMod")

            # Confirm registration before the depot fetch fires.
            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Registered with Steam", "progress": 22
            }))

            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Resolving manifests...", "progress": 25
            }))

            # Build game_data for run_download
            depots_dict = {}
            manifests_dict = {}
            for d in parsed.depots:
                if d.decryption_key:
                    depots_dict[str(d.depot_id)] = {"key": d.decryption_key}

            _depot_ids_set = set(depots_dict.keys())

            # Step 1: scan ./manifests/ staging for pre-extracted manifest files
            _staging = _Path.cwd() / "manifests"
            if _staging.exists():
                for _mf in _staging.glob("*.manifest"):
                    _parts = _mf.stem.split("_", 1)
                    if len(_parts) == 2 and _parts[0] in _depot_ids_set:
                        if _parts[0] not in manifests_dict:
                            manifests_dict[_parts[0]] = _parts[1]

            # Step 2: scan user-provided manifest folder
            if manifest_folder:
                import shutil as _shutil
                _mf_path = _Path(manifest_folder)
                if _mf_path.exists():
                    _staging.mkdir(exist_ok=True)
                    for _mf in _mf_path.glob("*.manifest"):
                        _parts = _mf.stem.split("_", 1)
                        if len(_parts) == 2 and _parts[0] in _depot_ids_set:
                            manifests_dict[_parts[0]] = _parts[1]
                            _shutil.copy2(_mf, _staging / _mf.name)

            # Step 3: try Steam App Info for manifest IDs + game_name/installdir/buildid (non-fatal)
            game_name = ""
            installdir = ""
            buildid = "0"
            _provider = None
            _app_info = None
            if steam_path and depots_dict:
                try:
                    from sff.network.steam_client import create_provider_for_current_thread
                    from sff.manifest.downloader import ManifestDownloader
                    _provider = create_provider_for_current_thread()
                    _md = ManifestDownloader(provider=_provider, steam_path=steam_path)
                    _manifest_map = _md.get_manifest_ids(parsed, auto=True)
                    for _depot_id, _manifest_id in _manifest_map.items():
                        if _manifest_id and str(_depot_id) not in manifests_dict:
                            manifests_dict[str(_depot_id)] = str(_manifest_id)
                    # Also pull game_name, installdir, buildid from App Info
                    _eff_id = int(parsed.app_id or app_id)
                    _app_info = _provider.get_single_app_info(_eff_id)
                    if _app_info:
                        game_name = _app_info.get("common", {}).get("name", "")
                        installdir = _app_info.get("config", {}).get("installdir", "")
                        try:
                            buildid = str(
                                _app_info.get("depots", {})
                                .get("branches", {})
                                .get("public", {})
                                .get("buildid", "0")
                            )
                        except Exception:
                            buildid = "0"
                except Exception as _me:
                    logger.debug("Manifest auto-resolve (Steam provider) failed: %s", _me)

            # Fallback: parse game name from first short Lua comment line
            if not game_name:
                for _cl in lua_text.splitlines():
                    _cl = _cl.strip()
                    if _cl.startswith("--"):
                        _cand = re.sub(r'^--\s*', '', _cl).strip()
                        if _cand and ':' not in _cand and "'" not in _cand and 'http' not in _cand and 2 < len(_cand) < 60 and not _cand[0].isdigit():
                            game_name = _cand
                            break
            if not installdir:
                installdir = game_name or f"App_{parsed.app_id or app_id}"
            # Folder names with Windows illegal chars (colons in game
            # titles) break DDMod and Steam path handling. Clean them.
            _clean_installdir = str(installdir or "")
            for _bad in '<>:"/\\|?*':
                _clean_installdir = _clean_installdir.replace(_bad, " ")
            _clean_installdir = " ".join(_clean_installdir.split()).rstrip(" .")
            installdir = _clean_installdir or f"App_{parsed.app_id or app_id}"
            try:
                from sff.core.storage.vdf import resolve_existing_installdir as _resolve_installdir
                installdir = _resolve_installdir(dest, str(parsed.app_id or app_id), installdir or game_name)
            except Exception:
                pass

            # Step 4: gmrc -> ManifestHub -> GitHub for known manifest IDs
            if manifests_dict and steam_path:
                try:
                    import shutil as _step4_shutil
                    from sff.manifest.downloader import ManifestDownloader
                    _md2 = ManifestDownloader(provider=_provider, steam_path=steam_path, use_hubcap=False)
                    _staging.mkdir(exist_ok=True)
                    _dc2 = steam_path / "depotcache"
                    _dc2.mkdir(parents=True, exist_ok=True)
                    _eff_app_id = str(parsed.app_id or app_id)
                    _cdn2 = None
                    if _provider:
                        try:
                            _cdn2 = _md2.get_cdn_client()
                        except Exception as _ce:
                            logger.debug("CDN client init failed (non-fatal): %s", _ce)
                    for _depot_id, _manifest_id in list(manifests_dict.items()):
                        _dc_mf = _dc2 / f"{_depot_id}_{_manifest_id}.manifest"
                        _dest_mf = _staging / f"{_depot_id}_{_manifest_id}.manifest"
                        if _dc_mf.exists():
                            if not _dest_mf.exists():
                                _step4_shutil.copy2(_dc_mf, _dest_mf)
                            continue
                        if _dest_mf.exists():
                            _dc2.mkdir(parents=True, exist_ok=True)
                            _step4_shutil.copy2(_dest_mf, _dc_mf)
                            continue
                        print(f"Fetching manifest for depot {_depot_id} ({_manifest_id})...")
                        if _cdn2:
                            _data = _md2.download_single_manifest(_depot_id, _manifest_id, cdn_client=_cdn2, app_id=_eff_app_id)
                        else:
                            _data = _md2._try_manifesthub_combined(_depot_id, _manifest_id, _eff_app_id)
                        if _data:
                            _written = _md2._write_manifest_to_depotcache(_data, _depot_id, _manifest_id)
                            if _written and not _dest_mf.exists():
                                _step4_shutil.copy2(_written, _dest_mf)
                        else:
                            logger.debug("All sources failed for manifest depot %s", _depot_id)
                except Exception as _fe:
                    logger.debug("Manifest fetch failed (non-fatal): %s", _fe)

            game_data = {
                "appid": parsed.app_id or app_id,
                "game_name": game_name,
                "depots": depots_dict,
                "manifests": manifests_dict,
                "installdir": installdir,
                "buildid": buildid,
            }
            bridge._current_game_data = game_data

            selected_depots = list(depots_dict.keys())
            if not selected_depots:
                return (False, "No depots with decryption keys found in Lua")

            # If no manifests resolved for any selected depot, DDMod will
            # fall back to anonymous CDN fetch and 401. Give the user a
            # specific error instead of the generic "DepotDownloaderMod
            # reported failure" line.
            _depots_without_manifest = [
                d for d in selected_depots if str(d) not in manifests_dict
            ]
            if len(_depots_without_manifest) == len(selected_depots):
                return (
                    False,
                    "No manifest IDs available for any depot. "
                    "Drop a folder of .manifest files into the modal, "
                    "pick a manifest source (Hubcap/Ryuu/oureveryday), "
                    "or run Update All Games first.",
                )

            bridge.download_progress.emit(json.dumps({
                "app_id": app_id, "status": "Running DepotDownloaderMod...", "progress": 35
            }))

            _last_emit = [0.0]
            _PASS_PREFIXES = (
                "---", "[OK]", "[FAIL]",
                "Depot ", "Total ", "Error", "Skipping",
                "WARNING", "Network error", "[Pre-allocation", "[!",
            )

            # DDMod prints lines like "  12.34% Downloaded ..." through
            # the depot loop. Scrape those out and forward as a real
            # progress update to the JS download tracker so the bar
            # actually moves instead of sticking at 35% the whole
            # time. DDMod's own throttled output already caps at
            # ~5 lines/sec via depot_downloader's reader.
            # Map DDMod's 0-100 onto the 35-95 slice the UI uses
            # for "running download" so we don't snap back to 35
            # mid-flight or pre-empt the 95% "Updating tracker" stage.
            _DDMOD_FLOOR = 35.0
            _DDMOD_CEIL = 100.0
            _last_pct = [-1.0]

            def _print_fn(msg):
                import time as _t
                clean = _ANSI_RE.sub('', msg).strip()
                if not clean:
                    return
                now = _t.monotonic()

                pct_match = _DDMOD_PCT_RE.match(clean)
                if pct_match:
                    try:
                        raw = float(pct_match.group(1))
                    except ValueError:
                        raw = -1.0
                    if 0.0 <= raw <= 100.0:
                        mapped = _DDMOD_FLOOR + (raw / 100.0) * (_DDMOD_CEIL - _DDMOD_FLOOR)
                        mapped_int = int(mapped)
                        if mapped_int != int(_last_pct[0]):
                            _last_pct[0] = mapped
                            try:
                                bridge.download_progress.emit(json.dumps({
                                    "app_id": app_id,
                                    "status": f"Downloading depot files... {raw:.1f}%",
                                    "progress": mapped_int,
                                }))
                            except Exception:
                                pass

                if not clean.startswith(_PASS_PREFIXES) and now - _last_emit[0] < 0.2:
                    return
                _last_emit[0] = now
                print(clean)

            _target_os = (target_os or "").strip().lower()
            if _target_os not in ("windows", "linux", "macos", "all"):
                _target_os = "linux" if sys.platform.startswith("linux") else "windows"
            selected_depots = filter_depots_by_os(selected_depots, _app_info, print_fn=_print_fn, os_name=_target_os)
            for _sk in [k for k in list(depots_dict.keys()) if k not in selected_depots]:
                del depots_dict[_sk]

            ok, _size = run_download(game_data, selected_depots, dest, steam_path, print_fn=_print_fn, os_name=_target_os)

            # Write ACF so Steam recognises the install
            try:
                from sff.linux.acf_writer import create_acf
                create_acf(
                    game_data=game_data,
                    dest_path=dest,
                    selected_depots=selected_depots,
                    size_on_disk=_size,
                    print_fn=_print_fn,
                    steam_path=steam_path,
                )
            except Exception as _ae:
                logger.warning("ACF write failed (non-fatal): %s", _ae)

            # Move manifests to library depotcache so Steam can validate
            try:
                from sff.downloads.depot_downloader import move_manifests_to_depotcache
                move_manifests_to_depotcache(dest, manifests_dict, print_fn=_print_fn)
            except Exception as _me:
                logger.debug("Manifest move skipped: %s", _me)

            # Add to recent files
            try:
                from sff.recent_files import get_recent_files_manager
                get_recent_files_manager().add(lua_file)
            except Exception:
                pass

            if ok and _size > 0:
                return (True, "Download complete")
            if ok and _size <= 0:
                return (
                    False,
                    "DepotDownloaderMod exited without errors but wrote 0 bytes. "
                    "Manifest setup may be ready, but the game files were not downloaded.",
                )
            # Build a more specific failure message: did EVERY depot exit
            # non-zero, or just some? Did the install dir end up empty?
            _failed_dir = (
                dest / "steamapps" / "common" / installdir
                if installdir else None
            )
            if _failed_dir and not any(_failed_dir.glob("*")):
                return (
                    False,
                    "DepotDownloaderMod failed for every depot. "
                    "Common causes: anonymous CDN fetch fell through "
                    "(missing manifest pin), Steam blocked the depot, "
                    "or .NET 9 runtime failed to spawn. Check the "
                    "console output above for the per-depot exit code.",
                )
            return (
                False,
                "DepotDownloaderMod completed with errors. "
                "Some depots downloaded; check the console output for "
                "which depots exited non-zero before retrying.",
            )

        except Exception as e:
            logger.exception("download_game_ddmod failed: %s", e)
            return (False, str(e))
        finally:
            if log_stream is not None:
                log_stream.flush()
            if old_stdout is not None:
                sys.stdout = old_stdout
            if old_stderr is not None:
                sys.stderr = old_stderr

    def _on_done(result):
        if isinstance(result, tuple):
            ok, msg = result[0], result[1]
        else:
            ok, msg = False, "Download failed"
        if ok and source in ("hubcap", "ryuu"):
            QTimer.singleShot(1000, bridge._maybe_auto_contribute_provider)
        game_data = getattr(bridge, '_current_game_data', None)
        if isinstance(result, tuple) and result[0]:
            game_name = game_data.get("game_name", f"App {app_id}") if game_data else f"App {app_id}"
            _bridge_track_download(bridge, app_id, game_name, ok)
        bridge._emit_task_result("download_ddmod", ok, msg, app_id=app_id,
                               is_windows=sys.platform == "win32")

    bridge._run_async(_do, on_done=_on_done)


# ── Local Lua import (no providers) ───────────────────────────────────

def _bridge_import_local_lua(bridge, app_id, lua_path, manifest_folder=''):
    """Register a local Lua/archive without provider APIs or DDMod."""
    if not app_id or not app_id.strip().isdigit():
        bridge._emit_task_result("import_local_lua", False, f"Invalid App ID: '{app_id}'", app_id=app_id)
        return

    def _do():
        try:
            from pathlib import Path as _Path
            from sff.lua.manager import parse_lua_contents
            from sff.steam_tools_compat import install_lua_to_steam
            from sff.lua.writer import ACFWriter, ConfigVDFWriter
            from sff.core.storage.vdf import ensure_library_has_app

            steam_path = bridge._steam_path
            lua_file = _Path(lua_path) if lua_path else None
            if not steam_path:
                return (False, "No Steam path/library selected.")
            if not lua_file or not lua_file.exists():
                return (False, f"Lua file not found: {lua_path}")

            lua_install_file = lua_file
            if lua_file.suffix.lower() in (".zip", ".rar", ".7z"):
                from sff.zip import read_lua_bundle_from_archive
                lua_text, lua_hint = read_lua_bundle_from_archive(
                    lua_file, decode=True, depotcache=steam_path / "depotcache"
                )
                if not lua_text:
                    return (False, "Could not find .lua file inside archive")
            else:
                lua_text = lua_file.read_text(encoding="utf-8", errors="replace")
                lua_hint = lua_file.stem
            try:
                from sff.lua.manager import strip_manifest_pins_from_text
                lua_text, _pins_removed = strip_manifest_pins_from_text(lua_text)
            except Exception:
                pass
            parsed = parse_lua_contents(lua_text, lua_file, app_id_hint=lua_hint)
            if not parsed:
                return (False, "Failed to parse Lua")
            actual_app_id = str(parsed.app_id)
            try:
                from sff.lua.installed import saved_lua_dir as _saved_lua_dir
                saved_dir = _saved_lua_dir()
                saved_dir.mkdir(parents=True, exist_ok=True)
                lua_install_file = saved_dir / f"{actual_app_id}.lua"
                lua_install_file.write_text(lua_text, encoding="utf-8")
                if str(app_id) != actual_app_id:
                    try:
                        (saved_dir / f"{app_id}.lua").unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                pass
            app_info, _game_name = _fast_import_metadata(actual_app_id)
            from sff.core.storage.vdf import pick_steam_library as _pick_lib
            dest = _pick_lib(
                steam_path,
                app_id=actual_app_id,
                game_name=_game_name,
                active_library=bridge._active_library,
            )
            if dest is None:
                return (False, "No Steam library selected.")
            _auto_update_was_registered = _bridge_auto_update_was_registered(bridge, actual_app_id)

            if manifest_folder:
                import shutil as _shutil
                from sff.core.utils import manifests_staging_dir
                staging = manifests_staging_dir()
                depotcache = steam_path / "depotcache"
                depotcache.mkdir(parents=True, exist_ok=True)
                for mf in _Path(manifest_folder).glob("*.manifest"):
                    _shutil.copy2(mf, staging / mf.name)
                    _shutil.copy2(mf, depotcache / mf.name)

            install_lua_to_steam(steam_path, actual_app_id, lua_install_file)
            _bridge_apply_auto_update_default(bridge, actual_app_id, _auto_update_was_registered)
            ConfigVDFWriter(steam_path).add_decryption_keys_to_config(parsed)
            if hasattr(bridge._ui, "app_list_man") and bridge._ui.app_list_man:
                bridge._ui.app_list_man.add_ids(parsed)
            dl_result = None
            if sys.platform.startswith("linux"):
                _emit_quick_progress(bridge, {
                    "app_id": app_id,
                    "status": "Preparing depot manifests…",
                })
                try:
                    from sff.gui.bulk_import import prepare_lua_depots
                    dl_result = prepare_lua_depots(
                        parsed, dest, steam_path,
                        app_info=app_info, game_name=_game_name,
                        print_fn=lambda msg: logger.info("[depots] %s", str(msg).strip()),
                    )
                except Exception as exc:
                    logger.warning("local import depot prep failed: %s", exc)
                    dl_result = None
                if dl_result is not None and not dl_result.get("ok"):
                    return (False, "Could not resolve depot manifests (see log)")
            acf = ACFWriter(dest)
            acf_kwargs = {}
            if dl_result is not None:
                acf_kwargs = dict(
                    manifest_override=dl_result.get("manifests") or None,
                    buildid="0",
                    size_on_disk=0,
                    depot_sizes=dl_result.get("depot_sizes") or None,
                    state_flags="2",
                    pending_download=True,
                    game_name=dl_result.get("game_name") or _game_name or None,
                )
            acf.write_acf(parsed, **acf_kwargs)
            if hasattr(acf, "patch_workshop_acf"):
                acf.patch_workshop_acf(parsed)
            ensure_library_has_app(steam_path, dest, actual_app_id)
            if sys.platform.startswith("linux"):
                try:
                    from sff.linux.steam_compat import ensure_native_compat_tool
                    ensure_native_compat_tool(steam_path, actual_app_id, app_info=app_info)
                except Exception:
                    pass
            if sys.platform == "linux" and not (
                hasattr(bridge._ui, "app_list_man") and bridge._ui.app_list_man
            ):
                try:
                    from sff.linux.slssteam import (
                        ensure_slssteam_registration,
                        detect_steam_type,
                        patch_slssteam_config,
                    )
                    if not ensure_slssteam_registration(steam_path, parsed, ui=bridge._ui):
                        return (False, "SLSsteam config missing or registration failed")
                    try:
                        patch_slssteam_config(detect_steam_type(), lambda _: None)
                    except Exception:
                        pass
                except Exception as _sls_err:
                    return (False, f"SLSsteam registration failed: {_sls_err}")
            if dl_result is not None and not dl_result.get("ok"):
                return (False, "Could not resolve depot manifests (see log)")

            # Same 0 B safety net as the other local import path: if Steam
            # does not actually start downloading the pending depot update,
            # finish the download natively and write the installed ACF.
            _manifest_map = (dl_result or {}).get("manifests") or {}
            if _manifest_map and sys.platform.startswith("linux"):
                try:
                    from sff.core.storage.vdf import (
                        resolve_existing_installdir as _resolve_installdir,
                    )
                    from sff.downloads.post_add import (
                        wait_for_steam_download,
                        download_pending_depots,
                        finalize_downloaded_acf,
                    )
                    _install_dir = (
                        (dl_result or {}).get("installdir")
                        or _resolve_installdir(dest, actual_app_id, _game_name)
                    )
                    _emit_quick_progress(bridge, {
                        "app_id": app_id,
                        "status": "Waiting for Steam to start the download…",
                    })
                    _steam_downloaded = wait_for_steam_download(
                        steam_path, dest, actual_app_id, _install_dir
                    )
                    if not _steam_downloaded:
                        _emit_quick_progress(bridge, {
                            "app_id": app_id,
                            "status": "Steam did not start the download — downloading via SteaMidra…",
                        })
                        _depots_for_dl = {
                            str(dp.depot_id): str(dp.decryption_key)
                            for dp in (parsed.depots or [])
                            if getattr(dp, "decryption_key", "")
                            and str(dp.depot_id) in _manifest_map
                        }

                        def _fallback_progress(frac):
                            try:
                                pct = int(max(0.0, min(1.0, float(frac))) * 100)
                                _emit_quick_progress(bridge, {
                                    "app_id": app_id,
                                    "status": f"Downloading game files… {pct}%",
                                })
                            except Exception:
                                pass

                        _fallback_ok, _fallback_size = download_pending_depots(
                            actual_app_id,
                            _depots_for_dl,
                            _manifest_map,
                            dest,
                            steam_path,
                            _install_dir,
                            print_fn=lambda msg: logger.info("[depots] %s", str(msg).strip()),
                            progress_cb=_fallback_progress,
                        )
                        if _fallback_ok:
                            finalize_downloaded_acf(
                                acf,
                                parsed,
                                _manifest_map,
                                dest,
                                _fallback_size,
                                (dl_result or {}).get("game_name") or _game_name,
                                app_info=app_info,
                            )
                            return (True, "Download complete — ready to play")
                        try:
                            acf.write_acf(
                                parsed,
                                manifest_override=_manifest_map,
                                buildid="0",
                                size_on_disk=0,
                                depot_sizes=(dl_result or {}).get("depot_sizes") or None,
                                state_flags="2",
                                pending_download=True,
                                game_name=(dl_result or {}).get("game_name") or _game_name or None,
                            )
                        except Exception:
                            pass
                        return (False, "Could not download game files (see log)")
                except Exception as _fallback_exc:
                    logger.exception("import_local_lua download fallback failed: %s", _fallback_exc)
                    return (False, str(_fallback_exc))

            return (True, "Lua imported — depots ready, Steam will download the files")
        except Exception as exc:
            logger.exception("import_local_lua failed: %s", exc)
            return (False, str(exc))

    def _on_done(result):
        ok, msg = result if isinstance(result, tuple) else (False, "Import failed")
        bridge._emit_task_result(
            "import_local_lua", ok, msg, app_id=app_id, no_progress=True
        )

    bridge._run_async(_do, on_done=_on_done)


# ── Shared helpers (kept in web_bridge.py) ─────────────────────────────
# _run_async         — used by 51+ methods across ALL domains
# _emit_task_result  — used by every async method
# _maybe_auto_contribute_provider — used by __init__ (timer) + download methods
