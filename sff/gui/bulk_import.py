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

"""A12 Bulk Import Queue.

Wraps the existing per-platform single-file registration pipeline that the
classic `import_lua_file` / `import_manifest_file` flows already use. The
queue itself only adds three things: a thread-safe FIFO drain, a cancel
signal, and aggregate progress accounting. Every parser, writer, and
registration helper is borrowed from the existing modules verbatim so the
single-file paths and the Bulk Import Queue cannot drift.

The queue is invisible until the user engages a bulk surface (Folder Scan,
Drop Zone, Quick Start drop). Single-file imports never instantiate it.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional


logger = logging.getLogger(__name__)


# Manifest filenames look like "<depot_id>_<manifest_id>.manifest". The
# existing single-file manifest import path (sff/zip.py + ManifestDownloader)
# uses this exact regex when scanning depotcache.
_MANIFEST_NAME_RE = re.compile(r"^(?P<depot>\d+)_(?P<manifest>[0-9a-fA-F]+)\.manifest$")

_HASH_BUFFER_SIZE = 64 * 1024


# Skip-reason strings (must match the i18n keys added to webui_*.json).
SKIP_REASON_LUA_PARSE = "lua parse error"
SKIP_REASON_MANIFEST_INVALID = "manifest invalid"
SKIP_REASON_DUPLICATE = "duplicate of {other}"
SKIP_REASON_UNSUPPORTED = "unsupported file type"


@dataclass
class FileResult:
    """Outcome for one file in the batch."""

    path: Path
    app_id: Optional[str] = None
    game_name: str = ""
    ok: bool = False
    skipped: bool = False
    reason: str = ""
    failing_step: str = ""


@dataclass
class QueueItem:
    """One file enqueued for processing."""

    path: Path
    kind: str  # "lua" or "manifest"
    parsed_lua: object = None  # LuaParsedInfo when kind == "lua"
    manifest_depot_id: Optional[str] = None
    manifest_id: Optional[str] = None
    content_hash: Optional[str] = None


@dataclass
class BatchSummary:
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    results: list = field(default_factory=list)


def _hash_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(_HASH_BUFFER_SIZE), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as exc:
        logger.debug("hash failed for %s: %s", path, exc)
        return None


def validate_lua_file(path: Path, depotcache=None):
    """Reuse the existing single-file lua parser used by import_lua_file.

    Returns ``(parsed_lua_or_None, reason_or_None)``. Parsing goes through
    `sff.lua.manager.parse_lua_contents`, the same function `process_lua_full`
    and `process_lua_minimal` call on every single-file import today.
    """

    try:
        from sff.lua.manager import parse_lua_contents
    except Exception as exc:
        logger.exception("parse_lua_contents import failed: %s", exc)
        return None, str(exc)

    lua_hint = None
    try:
        if path.suffix.lower() in (".zip", ".rar", ".7z"):
            from sff.zip import read_lua_bundle_from_archive

            text, lua_hint = read_lua_bundle_from_archive(
                path, decode=True, depotcache=depotcache
            )
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return None, f"{SKIP_REASON_LUA_PARSE}: {exc}"

    if not text:
        return None, SKIP_REASON_LUA_PARSE

    parsed = parse_lua_contents(text, path, app_id_hint=lua_hint)
    if parsed is None:
        return None, SKIP_REASON_LUA_PARSE
    return parsed, None


def validate_manifest_file(path: Path):
    """Mirror the validation `import_manifest_file` uses on the single-file
    path: filename must match `<depot>_<manifest>.manifest` and the file
    must be non-empty. Returns `(is_valid, reason_or_None)`. On success the
    caller can read `_MANIFEST_NAME_RE.match(path.name)` to recover the
    depot/manifest pair.
    """

    if path.suffix.lower() != ".manifest":
        return False, SKIP_REASON_MANIFEST_INVALID
    m = _MANIFEST_NAME_RE.match(path.name)
    if not m:
        return False, SKIP_REASON_MANIFEST_INVALID
    try:
        if path.stat().st_size <= 0:
            return False, SKIP_REASON_MANIFEST_INVALID
    except Exception as exc:
        return False, f"{SKIP_REASON_MANIFEST_INVALID}: {exc}"
    return True, None


def dedupe_against_in_flight(
    files: Iterable[Path],
    seen_paths: set,
    seen_hashes: set,
):
    """Return ``(unique, duplicates)``. Duplicate detection runs on absolute
    path first (cheap) and content hash second. Both sets are mutated in
    place so a single batch can be deduped across multiple drops.
    """

    unique: list[Path] = []
    duplicates: list[tuple[Path, str]] = []
    for raw in files:
        try:
            path = Path(raw).resolve()
        except Exception:
            continue
        path_key = str(path)
        if path_key in seen_paths:
            duplicates.append((path, SKIP_REASON_DUPLICATE.format(other=path_key)))
            continue
        digest = _hash_file(path) if path.is_file() else None
        if digest and digest in seen_hashes:
            duplicates.append((path, SKIP_REASON_DUPLICATE.format(other=digest[:12])))
            continue
        seen_paths.add(path_key)
        if digest:
            seen_hashes.add(digest)
        unique.append(path)
    return unique, duplicates


def fetch_app_info_fast(app_id: str, timeout: float = 4.0) -> dict:
    """Fetch app metadata (name/depots/branches) with a short timeout.

    Uses persistent cache -> bundled local catalogue -> SteamCMD HTTP mirror.
    Never opens a Steam CM session (the old quick-provider fallback could
    stall an import for 35s per file before any files were written).
    """
    from sff.lua.metadata import fetch_app_info_fast as _fetch
    return _fetch(str(app_id), timeout=timeout)


def lookup_game_name_fast(app_id: str, app_info: dict | None = None) -> str:
    """Resolve a game name without blocking on Steam CM or prompting stdin."""
    from sff.lua.metadata import lookup_game_name
    name = lookup_game_name(str(app_id), app_info=app_info)
    return name or f"App {app_id}"


def download_lua_game_linux(parsed, lib_path, steam_path, *, app_info=None,
                            game_name=None, print_fn=None, progress_cb=None) -> dict:
    """Download Linux depots for a parsed local Lua/manifest bundle.

    Uses the bundled native CDN downloader (and DepotDownloaderMod fallback),
    selecting only depots matching the host OS. Returns the metadata needed to
    write a truthful ACF after download.
    """
    out = {
        "ok": False,
        "size_on_disk": 0,
        "selected_depots": [],
        "buildid": "0",
        "depot_sizes": {},
        "manifests": {},
        "installdir": "",
        "game_name": str(game_name or ""),
    }
    log = print_fn or (lambda *a, **k: None)
    try:
        from sff.downloads.depot_downloader import run_download, filter_depots_by_os
    except Exception as exc:
        logger.warning("Linux downloader unavailable: %s", exc)
        return out
    try:
        if parsed is None or not getattr(parsed, "depots", None):
            return out
        appid = str(parsed.app_id)
        if not app_info:
            app_info = fetch_app_info_fast(appid)
        name = str(game_name or (app_info.get("common", {}) or {}).get("name") or "")
        if not name:
            name = lookup_game_name_fast(appid, app_info)
        if not name:
            name = f"App {appid}"
        out["game_name"] = name

        keyed = {
            str(dp.depot_id): {"key": dp.decryption_key}
            for dp in parsed.depots
            if getattr(dp, "decryption_key", "")
        }
        if not keyed:
            return out
        depots_meta = app_info.get("depots", {}) if isinstance(app_info, dict) else {}
        if not isinstance(depots_meta, dict):
            depots_meta = {}
        keyed_ids = list(keyed.keys())
        depots_meta_for_os = (app_info.get("depots", {}) if isinstance(app_info, dict) else {})
        known_keyed = [
            d for d in keyed_ids
            if isinstance(depots_meta_for_os.get(d), dict)
        ]
        selected = filter_depots_by_os(
            keyed_ids, app_info or {}, print_fn=log, os_name="linux"
        )
        download_os = "all"
        # If the main app only ships Windows/macOS depots because it runs via
        # Proton, the strict Linux filter can leave only DLC/OST depots (or
        # nothing). Fall back to Windows depots (Proton) when no known Linux
        # depot survived instead of downloading the wrong files.
        if known_keyed and not any(d in known_keyed for d in selected):
            relaxed = filter_depots_by_os(
                keyed_ids, app_info or {}, print_fn=log, os_name="windows"
            )
            if any(d in known_keyed for d in relaxed):
                selected = relaxed
            else:
                selected = keyed_ids
        if not selected:
            selected = keyed_ids
        # Only install depots that belong to the main app when app metadata is
        # available. Keyless addappid packs often bundle separate DLC/OST app
        # depots; putting those in the main game's ACF makes Steam think the
        # install is outdated and delete those files on its next update pass.
        if known_keyed:
            selected = [d for d in selected if d in known_keyed]
        if not selected:
            selected = list(known_keyed) if known_keyed else keyed_ids

        # The native downloader installs every file in the selected OS
        # depot's manifest (including Linux Unity Managed/*.dll files).  The
        # download_os value is retained as metadata only.
        selected_known = [d for d in selected if d in known_keyed]
        selected_oslists = []
        for did in selected_known:
            meta = depots_meta.get(did, {})
            cfg = meta.get("config", {}) if isinstance(meta, dict) else {}
            oslist = str(cfg.get("oslist", "") or "").strip().lower() if isinstance(cfg, dict) else ""
            if oslist:
                selected_oslists.append(oslist)
        if any("linux" in x for x in selected_oslists):
            download_os = "linux"
        elif any("windows" in x for x in selected_oslists):
            download_os = "windows"
        elif selected_known:
            # Shared depot (no oslist) — don't strip platform binaries.
            download_os = "all"
        out["download_os"] = download_os
        out["selected_depots"] = selected

        manifests_all = dict(getattr(parsed, "manifest_overrides", {}) or {})
        staging = None
        try:
            from sff.core.utils import manifests_staging_dir
            staging = manifests_staging_dir()
        except Exception:
            staging = None

        # Discover manifests already present on disk: staging + every Steam
        # depotcache. This lets re-imports / post-update imports reuse cached
        # manifests instead of re-fetching them. Pick the newest file per depot.
        cache_dirs = []
        if staging is not None:
            cache_dirs.append(staging)
        try:
            cache_dirs.extend([
                Path(steam_path) / "depotcache",
                Path(steam_path) / "config" / "depotcache",
                Path(steam_path) / "steamapps" / "depotcache",
                Path(lib_path) / "depotcache",
                Path(lib_path) / "steamapps" / "depotcache",
            ])
            from sff.core.storage.vdf import get_steam_libs
            for _lib in get_steam_libs(steam_path):
                cache_dirs.append(Path(_lib) / "depotcache")
                cache_dirs.append(Path(_lib) / "steamapps" / "depotcache")
        except Exception:
            pass
        newest: dict[str, tuple[float, str]] = {}
        for cdir in cache_dirs:
            try:
                if not cdir.is_dir():
                    continue
                for f in cdir.glob("*.manifest"):
                    parts = f.stem.split("_", 1)
                    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                        continue
                    try:
                        mt = f.stat().st_mtime
                    except OSError:
                        mt = 0.0
                    prev = newest.get(parts[0])
                    if prev is None or mt >= prev[0]:
                        newest[parts[0]] = (mt, parts[1])
            except OSError:
                continue
        for did, (_mt, gid) in newest.items():
            manifests_all.setdefault(did, gid)
        manifests_selected = {d: manifests_all[d] for d in selected if d in manifests_all}
        out["manifests"] = manifests_selected

        # Only report the latest build ID when the manifests we actually
        # installed match Steam's latest public manifests. For older pinned
        # manifests keep buildid 0 so Steam detects the update and downloads it
        # (instead of falsely thinking the install is already up to date).
        buildid = "0"
        try:
            b = ((depots_meta.get("branches") or {}).get("public") or {}).get("buildid")
            if b:
                buildid = str(b)
        except Exception:
            pass
        if buildid != "0" and selected_known:
            for did in selected_known:
                try:
                    meta = depots_meta.get(did, {}) or {}
                    pub = ((meta.get("manifests") or {}).get("public") or {})
                    pub_gid = str(pub.get("gid") or "") if isinstance(pub, dict) else str(pub or "")
                    used_gid = str(manifests_all.get(did) or "")
                    if pub_gid and used_gid and used_gid != pub_gid:
                        buildid = "0"
                        break
                except Exception:
                    continue
        out["buildid"] = buildid

        from sff.core.storage.vdf import resolve_existing_installdir
        installdir = resolve_existing_installdir(lib_path, appid, name)
        out["installdir"] = installdir

        for did in selected:
            try:
                meta = depots_meta.get(did, {}) or {}
                pub = ((meta.get("manifests") or {}).get("public") or {})
                sz = pub.get("size") if isinstance(pub, dict) else None
            except Exception:
                sz = None
            if str(sz).isdigit():
                out["depot_sizes"][did] = int(sz)

        game_data = {
            "appid": appid,
            "game_name": name,
            "installdir": installdir,
            "buildid": buildid,
            "depots": keyed,
            "manifests": manifests_selected,
        }
        ok, size_on_disk = run_download(
            game_data, selected, lib_path, steam_path,
            print_fn=log, os_name=download_os,
            progress_cb=progress_cb,
        )
        out["ok"] = bool(ok)
        out["size_on_disk"] = int(size_on_disk or 0)

        # Ensure manifests exist in all depotcache locations Steam/SLSsteam read.
        if manifests_selected:
            try:
                import shutil as _shutil
                src_dir = Path(steam_path) / "depotcache"
                dirs = [
                    Path(steam_path) / "depotcache",
                    Path(lib_path) / "depotcache",
                    Path(steam_path) / "steamapps" / "depotcache",
                    Path(steam_path) / "config" / "depotcache",
                ]
                for did, mid in manifests_selected.items():
                    fname = f"{did}_{mid}.manifest"
                    candidates = [src_dir / fname]
                    if staging is not None:
                        candidates.insert(0, staging / fname)
                    for dst_dir in dirs:
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        if (dst_dir / fname).exists():
                            continue
                        for src in candidates:
                            try:
                                if src.exists():
                                    _shutil.copy2(src, dst_dir / fname)
                                    break
                            except Exception:
                                pass
            except Exception:
                pass
        return out
    except Exception as exc:
        logger.exception("download_lua_game_linux failed: %s", exc)
        return out


class BulkImportQueue:
    """Sequential drain over a thread-safe FIFO of validated files.

    Per-file work delegates to `_process_lua_item` / `_process_manifest_item`
    which only call existing helpers (`install_lua_to_steam`,
    `add_decryption_keys_to_config`, `set_stats_and_achievements`,
    `app_list_man.add_ids` / `sls_man.add_ids`, `ACFWriter.write_acf`,
    `ACFWriter.patch_workshop_acf`, `ensure_library_has_app`). The queue
    never re-implements parsing or registration.
    """

    def __init__(
        self,
        ui,
        steam_path: Optional[Path],
        active_library: Optional[Path],
        progress_cb: Callable[[dict], None],
    ):
        self._ui = ui
        self._steam_path = Path(steam_path) if steam_path else None
        self._active_library = Path(active_library) if active_library else None
        self._progress_cb = progress_cb

        self._lock = threading.Lock()
        self._drain_lock = threading.Lock()
        self._queue: deque[QueueItem] = deque()
        self._cancel = threading.Event()
        self._draining = False
        self._processed = 0
        self._total = 0
        self._results: list[FileResult] = []
        self._seen_paths: set[str] = set()
        self._seen_hashes: set[str] = set()
        # Track which appids have a companion .lua in this batch so a
        # bare .manifest file can decide whether to skip the lua-specific
        # steps.
        self._lua_appids_in_batch: set[str] = set()

    # ── Enqueue API ──────────────────────────────────────────────

    def enqueue_files(self, paths: Iterable[Path]) -> list[FileResult]:
        """Validate each file, dedupe against the in-flight set, and add
        passing entries to the FIFO. Returns the results recorded for
        skipped/invalid entries so the caller can render them.
        """

        # A new drop/folder batch after a completed auto-drain starts fresh:
        # old seen path/hash sets used to make re-importing the same file
        # report "duplicate" forever and kept old results in the summary.
        with self._lock:
            if not self._draining and not self._queue and self._processed > 0:
                self._queue.clear()
                self._processed = 0
                self._total = 0
                self._results = []
                self._seen_paths = set()
                self._seen_hashes = set()
                self._lua_appids_in_batch = set()
                self._cancel.clear()

        skipped_records: list[FileResult] = []
        unique, duplicates = dedupe_against_in_flight(
            paths, self._seen_paths, self._seen_hashes
        )
        for dup_path, reason in duplicates:
            skipped_records.append(FileResult(path=dup_path, skipped=True, reason=reason))

        depotcache = (self._steam_path / "depotcache") if self._steam_path else None
        for path in unique:
            ext = path.suffix.lower()
            if ext in (".lua", ".zip", ".rar", ".7z"):
                parsed, reason = validate_lua_file(path, depotcache=depotcache)
                if parsed is None:
                    skipped_records.append(
                        FileResult(path=path, skipped=True, reason=reason or SKIP_REASON_LUA_PARSE)
                    )
                    continue
                item = QueueItem(
                    path=path,
                    kind="lua",
                    parsed_lua=parsed,
                    content_hash=_hash_file(path),
                )
                with self._lock:
                    self._queue.append(item)
                    self._total += 1
                    self._lua_appids_in_batch.add(str(parsed.app_id))
            elif ext == ".manifest":
                ok, reason = validate_manifest_file(path)
                if not ok:
                    skipped_records.append(
                        FileResult(path=path, skipped=True, reason=reason or SKIP_REASON_MANIFEST_INVALID)
                    )
                    continue
                m = _MANIFEST_NAME_RE.match(path.name)
                item = QueueItem(
                    path=path,
                    kind="manifest",
                    manifest_depot_id=m.group("depot") if m else None,
                    manifest_id=m.group("manifest") if m else None,
                    content_hash=_hash_file(path),
                )
                with self._lock:
                    self._queue.append(item)
                    self._total += 1
            else:
                skipped_records.append(
                    FileResult(path=path, skipped=True, reason=SKIP_REASON_UNSUPPORTED)
                )

        with self._lock:
            self._results.extend(skipped_records)
        return skipped_records

    # ── Cancel ───────────────────────────────────────────────────

    def cancel(self) -> None:
        self._cancel.set()
        with self._lock:
            self._queue.clear()

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    # ── Drain ────────────────────────────────────────────────────

    def is_draining(self) -> bool:
        with self._lock:
            return bool(self._draining)

    def drain(self) -> BatchSummary:
        """Process every queued file sequentially.

        Serialized with ``_drain_lock`` so two overlapping drop/scan workers
        no longer hit the old "re-entered; ignoring" path and silently drop
        files. If another drain is in progress the second caller waits, then
        drains any files that were queued after it finished.
        """
        with self._drain_lock:
            with self._lock:
                self._draining = True
            try:
                while True:
                    with self._lock:
                        if self._cancel.is_set() or not self._queue:
                            break
                        item = self._queue.popleft()
                    self._dispatch_one(item)
            finally:
                with self._lock:
                    self._draining = False
                    summary = self._summary_locked()
            return summary

    # ── Per-file dispatch ────────────────────────────────────────

    def _dispatch_one(self, item: QueueItem) -> None:
        try:
            if item.kind == "lua":
                result = self._process_lua_item(item)
            elif item.kind == "manifest":
                result = self._process_manifest_item(item)
            else:
                result = FileResult(
                    path=item.path,
                    skipped=True,
                    reason=SKIP_REASON_UNSUPPORTED,
                )
        except Exception as exc:
            logger.exception("Bulk dispatch failed for %s: %s", item.path, exc)
            result = FileResult(
                path=item.path,
                ok=False,
                reason=str(exc),
                failing_step="dispatch",
            )

        with self._lock:
            self._results.append(result)
            self._processed += 1
            processed = self._processed
            total = self._total
        self._emit_progress(item, "done", processed, total, result=result)

    def _process_lua_item(self, item: QueueItem) -> FileResult:
        parsed = item.parsed_lua
        app_id = str(parsed.app_id) if parsed is not None else ""
        steam_path = self._steam_path
        if steam_path is None:
            return FileResult(
                path=item.path,
                app_id=app_id,
                ok=False,
                reason="No Steam library selected",
                failing_step="library",
            )

        game_name = ""
        app_info = {}
        try:
            app_info = fetch_app_info_fast(app_id) or {}
            game_name = str((app_info.get("common", {}) or {}).get("name") or "")
            if not game_name:
                game_name = lookup_game_name_fast(app_id, app_info)
        except Exception:
            game_name = f"App {app_id}"

        from sff.core.storage.vdf import ensure_library_has_app, pick_steam_library
        lib_path = pick_steam_library(
            steam_path,
            app_id=app_id,
            game_name=game_name,
            active_library=self._active_library,
        )
        if lib_path is None:
            return FileResult(
                path=item.path,
                app_id=app_id,
                ok=False,
                reason="No Steam library selected",
                failing_step="library",
            )

        result = FileResult(path=item.path, app_id=app_id, game_name=game_name, ok=True)

        # All registration helpers are imported from the existing modules
        # so the single-file path and the bulk path stay byte-identical.
        from sff.lua.writer import ACFWriter, ConfigVDFWriter

        # Write the canonical .lua first (never copy a .zip/.rar archive into
        # stplug-in as <appid>.lua — the old Windows path did that and Steam
        # got binary garbage instead of Lua).
        try:
            from sff.lua.installed import saved_lua_dir
            saved_root = saved_lua_dir()
        except Exception:
            saved_root = Path.cwd() / "saved_lua"
        saved_root.mkdir(parents=True, exist_ok=True)
        contents = getattr(parsed, "contents", "") or ""
        saved_lua_file = saved_root / f"{app_id}.lua"
        if not contents:
            return FileResult(
                path=item.path,
                app_id=app_id,
                game_name=game_name,
                ok=False,
                reason="Lua contents were empty after parsing",
                failing_step="saved_lua",
            )
        saved_lua_file.write_text(contents, encoding="utf-8")

        if sys.platform == "win32":
            from sff.steam_tools_compat import install_lua_to_steam
            from sff.registry_access import set_stats_and_achievements

            self._emit_progress(item, "Installing Lua to Steam")
            try:
                install_lua_to_steam(steam_path, app_id, saved_lua_file)
            except Exception as exc:
                logger.warning("install_lua_to_steam failed: %s", exc)
                result.ok = False
                result.failing_step = "install_lua_to_steam"
                result.reason = str(exc)
                return result

            self._emit_progress(item, "Adding decryption keys")
            try:
                ConfigVDFWriter(steam_path).add_decryption_keys_to_config(parsed)
            except Exception as exc:
                logger.warning("add_decryption_keys_to_config failed: %s", exc)
                result.ok = False
                result.failing_step = "add_decryption_keys_to_config"
                result.reason = str(exc)
                return result

            self._emit_progress(item, "Registering app ID with LumaCore")
            app_list_man = getattr(self._ui, "app_list_man", None)
            if app_list_man is not None:
                try:
                    app_list_man.add_ids(parsed)
                except Exception as exc:
                    logger.warning("app_list_man.add_ids failed: %s", exc)
                    result.ok = False
                    result.failing_step = "app_list_man.add_ids"
                    result.reason = str(exc)
                    return result
        else:
            # Linux: write depot keys now; SLSsteam registration happens last
            # (after the game files and ACF exist) so a running Steam client
            # hot-adds the game as already installed instead of showing
            # Install and wiping the ACF with a 0-depot update.
            self._emit_progress(item, "Adding decryption keys")
            try:
                ConfigVDFWriter(steam_path).add_decryption_keys_to_config(parsed)
            except Exception as exc:
                logger.warning("add_decryption_keys_to_config failed: %s", exc)
                result.ok = False
                result.failing_step = "add_decryption_keys_to_config"
                result.reason = str(exc)
                return result

        try:
            from sff.recent_files import get_recent_files_manager
            get_recent_files_manager().add(item.path)
        except Exception:
            pass

        # Linux: fetch the actual game depots through the native CDN
        # downloader / DDMod so a local-Lua import is really installed, not
        # just a library entry with no files.
        dl_result = None
        if sys.platform.startswith("linux"):
            self._emit_progress(item, "Downloading game files")
            try:
                dl_result = download_lua_game_linux(
                    parsed, lib_path, steam_path,
                    app_info=app_info,
                    game_name=game_name,
                    print_fn=lambda msg: logger.info("[download] %s", str(msg).strip()),
                )
            except Exception as exc:
                logger.warning("Linux download failed for %s: %s", app_id, exc)
                dl_result = None

        # Shared ACF + library entry steps run on every platform.
        self._emit_progress(item, "Writing ACF")
        acf = ACFWriter(lib_path)
        acf_kwargs = {}
        if dl_result is not None:
            acf_kwargs = dict(
                manifest_override=dl_result.get("manifests") or None,
                buildid=dl_result.get("buildid") or "0",
                size_on_disk=dl_result.get("size_on_disk") or 0,
                depot_sizes=dl_result.get("depot_sizes") or None,
                state_flags="4" if dl_result.get("ok") else "2",
                game_name=dl_result.get("game_name") or game_name or None,
            )
        try:
            acf.write_acf(parsed, **acf_kwargs)
        except Exception as exc:
            logger.warning("ACFWriter.write_acf failed: %s", exc)
            result.ok = False
            result.failing_step = "ACFWriter.write_acf"
            result.reason = str(exc)
            return result

        self._emit_progress(item, "Patching workshop ACF")
        try:
            acf.patch_workshop_acf(parsed)
        except Exception as exc:
            logger.warning("ACFWriter.patch_workshop_acf failed: %s", exc)

        self._emit_progress(item, "Registering library entry")
        try:
            ensure_library_has_app(steam_path, lib_path, app_id)
        except Exception as exc:
            logger.warning("ensure_library_has_app failed: %s", exc)
            result.ok = False
            result.failing_step = "ensure_library_has_app"
            result.reason = str(exc)
            return result

        if sys.platform.startswith("linux"):
            try:
                from sff.linux.steam_compat import ensure_native_compat_tool
                ensure_native_compat_tool(steam_path, app_id, app_info=app_info)
            except Exception:
                pass
            self._emit_progress(item, "Registering app ID with SLSsteam")
            try:
                from sff.linux.slssteam import ensure_slssteam_registration
                ok_sls = ensure_slssteam_registration(steam_path, parsed, ui=self._ui)
                if not ok_sls:
                    result.ok = False
                    result.failing_step = "slssteam_registration"
                    result.reason = "SLSsteam config not found or registration failed"
                    return result
            except Exception as exc:
                logger.warning("SLSsteam registration failed: %s", exc)
                result.ok = False
                result.failing_step = "slssteam_registration"
                result.reason = str(exc)
                return result

        if dl_result is not None and not dl_result.get("ok"):
            result.ok = False
            result.failing_step = "download"
            result.reason = "Game files failed to download (see log for details)"
            return result

        return result

    def _process_manifest_item(self, item: QueueItem) -> FileResult:
        """Manifest-only file: the design says skip the lua/decryption/stats
        steps and run only the three ACF + library-entry steps. We still
        copy the manifest into Steam's depotcache so the depot fetch can
        find it later.
        """

        from sff.lua.writer import ACFWriter
        from sff.core.storage.vdf import ensure_library_has_app
        from sff.core.structs import DepotKeyPair, LuaParsedInfo

        steam_path = self._steam_path
        if steam_path is None:
            return FileResult(
                path=item.path,
                ok=False,
                reason="No Steam library selected",
                failing_step="library",
            )
        from sff.core.storage.vdf import pick_steam_library
        lib_path = pick_steam_library(
            steam_path,
            active_library=self._active_library,
        )

        depot_id = item.manifest_depot_id or ""
        manifest_id = item.manifest_id or ""

        # Step 1: copy the manifest file into Steam's depotcache so Steam
        # does not have to download it again.
        self._emit_progress(item, "Staging manifest in depotcache")
        depotcache = steam_path / "depotcache"
        try:
            depotcache.mkdir(parents=True, exist_ok=True)
            dest = depotcache / item.path.name
            if dest.resolve() != item.path.resolve():
                import shutil as _shutil

                _shutil.copy2(item.path, dest)
        except Exception as exc:
            logger.warning("manifest copy to depotcache failed: %s", exc)

        # Build a minimal LuaParsedInfo so the ACF writer has something to
        # consume. The depot id doubles as the app id when no companion
        # .lua is present in the batch — Steam's appmanifest_<id>.acf
        # naming uses the appid, so we use the depot id as a best-effort
        # placeholder. If a user wants strict appid handling they should
        # drop the matching .lua as well.
        app_id = depot_id
        parsed = LuaParsedInfo(
            path=item.path,
            contents="",
            app_id=app_id,
            depots=[DepotKeyPair(depot_id=depot_id, decryption_key="")],
            manifest_overrides={depot_id: manifest_id} if depot_id and manifest_id else {},
        )

        result = FileResult(path=item.path, app_id=app_id, ok=True)

        # If a companion .lua for this appid is in the same batch the lua
        # path will run the full pipeline. Skip the manifest-only writes
        # so we do not stomp the lua-driven ACF.
        if app_id and app_id in self._lua_appids_in_batch:
            result.reason = f"covered by companion lua for app {app_id}"
            return result

        self._emit_progress(item, "Writing ACF")
        acf = ACFWriter(lib_path)
        try:
            acf.write_acf(parsed)
        except Exception as exc:
            logger.warning("ACFWriter.write_acf failed: %s", exc)
            result.ok = False
            result.failing_step = "ACFWriter.write_acf"
            result.reason = str(exc)
            return result

        self._emit_progress(item, "Patching workshop ACF")
        try:
            acf.patch_workshop_acf(parsed)
        except Exception as exc:
            logger.warning("ACFWriter.patch_workshop_acf failed: %s", exc)

        self._emit_progress(item, "Registering library entry")
        try:
            ensure_library_has_app(steam_path, lib_path, app_id)
        except Exception as exc:
            logger.warning("ensure_library_has_app failed: %s", exc)
            result.ok = False
            result.failing_step = "ensure_library_has_app"
            result.reason = str(exc)
            return result

        return result

    # ── Progress + summary helpers ───────────────────────────────

    def _emit_progress(
        self,
        item: QueueItem,
        step: str,
        processed: Optional[int] = None,
        total: Optional[int] = None,
        result: Optional[FileResult] = None,
    ) -> None:
        if self._progress_cb is None:
            return
        with self._lock:
            if processed is None:
                processed = self._processed
            if total is None:
                total = self._total
        payload = {
            "task": "bulk_import",
            "file": str(item.path),
            "kind": item.kind,
            "status": step,
            "processed": processed,
            "total": total,
            "progress": int(round(100 * processed / total)) if total else 0,
        }
        if item.kind == "lua" and item.parsed_lua is not None:
            payload["app_id"] = str(item.parsed_lua.app_id)
        elif item.manifest_depot_id:
            payload["app_id"] = item.manifest_depot_id
        if result is not None:
            payload["ok"] = bool(result.ok)
            if result.game_name:
                payload["game_name"] = result.game_name
            if result.reason:
                payload["reason"] = result.reason
            if result.failing_step:
                payload["failing_step"] = result.failing_step
        try:
            self._progress_cb(payload)
        except Exception as exc:
            logger.debug("bulk progress callback failed: %s", exc)

    def _summary_locked(self) -> BatchSummary:
        succeeded = sum(1 for r in self._results if r.ok and not r.skipped)
        failed = sum(1 for r in self._results if not r.ok and not r.skipped)
        skipped = sum(1 for r in self._results if r.skipped)
        return BatchSummary(
            total=self._total,
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            results=list(self._results),
        )

    def summary(self) -> BatchSummary:
        with self._lock:
            return self._summary_locked()

    # ── Folder scan helper ───────────────────────────────────────

    @staticmethod
    def collect_from_folder(folder: Path) -> list[Path]:
        """Walk `folder` recursively and collect every `.lua`, `.zip`, and
        `.manifest` file. Validation runs later via `enqueue_files`.
        """

        if folder is None or not folder.exists() or not folder.is_dir():
            return []
        collected: list[Path] = []
        try:
            for p in folder.rglob("*"):
                if not p.is_file():
                    continue
                ext = p.suffix.lower()
                if ext in (".lua", ".zip", ".rar", ".7z", ".manifest"):
                    collected.append(p)
        except Exception as exc:
            logger.warning("folder scan failed for %s: %s", folder, exc)
        return collected
