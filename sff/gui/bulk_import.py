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

    try:
        from sff.lua.manager import strip_manifest_pins_from_text
        text, _removed = strip_manifest_pins_from_text(text)
    except Exception:
        pass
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
    hash_cache: Optional[dict] = None,
):
    """Return ``(unique, duplicates)``. Duplicate detection runs on absolute
    path first (cheap) and content hash second. Both sets are mutated in
    place so a single batch can be deduped across multiple drops.
    ``hash_cache`` can be shared with the caller so large archives are not
    hashed twice (once for dedupe and once when the queue item is built).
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
        digest = None
        if path.is_file():
            if hash_cache is not None and path_key in hash_cache:
                digest = hash_cache[path_key]
            else:
                digest = _hash_file(path)
                if hash_cache is not None and digest:
                    hash_cache[path_key] = digest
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


def lookup_game_name_fast(app_id: str, app_info: dict | None = None, timeout: float = 2.0) -> str:
    """Resolve a game name without blocking on Steam CM or prompting stdin."""
    from sff.lua.metadata import lookup_game_name
    name = lookup_game_name(str(app_id), app_info=app_info, timeout=timeout)
    return name or f"App {app_id}"


def resolve_import_metadata(app_id: str) -> tuple[dict, str]:
    """Bounded metadata + display name for one import."""
    app_id = str(app_id)
    info = fetch_app_info_fast(app_id, timeout=2.5) or {}
    name = str((info.get("common") or {}).get("name") or "").strip()
    if not name:
        try:
            from sff.lua.metadata import cached_game_name
            name = cached_game_name(app_id)
        except Exception:
            name = ""
    if not name and info:
        name = lookup_game_name_fast(app_id, info, timeout=2.0)
    return info, (name or f"App {app_id}")


def prepare_lua_depots(parsed, lib_path, steam_path, *, app_info=None,
                       game_name=None, print_fn=None, progress_cb=None) -> dict:
    """Prepare a local Lua import without downloading game content.

    Resolves only the selected depots' manifest GIDs and fetches the tiny
    `.manifest` files into Steam's depotcache.  The ACF is later written in
    update-required state so Steam verifies/downloads the actual game files.
    """
    out = {
        "ok": False,
        "size_on_disk": 0,
        "total_size": 0,
        "selected_depots": [],
        "buildid": "0",
        "depot_sizes": {},
        "manifests": {},
        "installdir": "",
        "game_name": str(game_name or ""),
    }
    log = print_fn or (lambda *a, **k: None)
    try:
        if parsed is None or not getattr(parsed, "depots", None):
            return out
        appid = str(parsed.app_id)
        if not app_info:
            app_info = fetch_app_info_fast(appid, timeout=2.5)
        app_info = app_info if isinstance(app_info, dict) else {}
        name = str(game_name or (app_info.get("common", {}) or {}).get("name") or "")
        if not name:
            try:
                from sff.lua.metadata import cached_game_name
                name = cached_game_name(appid)
            except Exception:
                name = ""
        if not name and app_info:
            name = lookup_game_name_fast(appid, app_info, timeout=2.0)
        if not name:
            name = f"App {appid}"
        out["game_name"] = name

        keyed = {
            str(dp.depot_id): {"key": dp.decryption_key}
            for dp in parsed.depots
            if getattr(dp, "decryption_key", "")
        }
        depots_meta = app_info.get("depots", {}) if isinstance(app_info, dict) else {}
        if not isinstance(depots_meta, dict):
            depots_meta = {}
        from sff.core.storage.vdf import resolve_existing_installdir
        out["installdir"] = resolve_existing_installdir(lib_path, appid, name)
        if not keyed:
            # Appid-only Lua (DLC/soundtrack): nothing to prepare besides the Lua.
            out["ok"] = True
            return out

        from sff.downloads.depot_downloader import filter_depots_by_os
        keyed_ids = list(keyed.keys())
        known_keyed = [
            d for d in keyed_ids
            if isinstance(depots_meta.get(d), dict)
        ]
        target_os = "linux" if sys.platform.startswith("linux") else "windows"
        selected = filter_depots_by_os(
            keyed_ids, app_info or {}, print_fn=log, os_name=target_os
        )
        # Proton fallback on Linux: use Windows depots when no native Linux
        # depot exists for this game.
        if target_os == "linux" and known_keyed and not any(
            d in known_keyed for d in selected
        ):
            relaxed = filter_depots_by_os(
                keyed_ids, app_info or {}, print_fn=log, os_name="windows"
            )
            if any(d in known_keyed for d in relaxed):
                selected = relaxed
            else:
                selected = list(known_keyed)
        if not selected:
            selected = keyed_ids
        if known_keyed:
            narrowed = [d for d in selected if d in known_keyed]
            selected = narrowed or list(known_keyed)
        out["selected_depots"] = selected

        # Never use setManifestid pins from the Lua: prefer locally cached
        # manifests and then current public manifests from cached/HTTP appinfo.
        manifests_all: dict[str, str] = {}
        staging = None
        try:
            from sff.core.utils import manifests_staging_dir
            staging = manifests_staging_dir()
        except Exception:
            staging = None
        raw_cache_dirs: list[Path] = []
        if staging is not None:
            raw_cache_dirs.append(staging)
        try:
            raw_cache_dirs.extend([
                Path(steam_path) / "depotcache",
                Path(steam_path) / "config" / "depotcache",
                Path(steam_path) / "steamapps" / "depotcache",
                Path(lib_path) / "depotcache",
                Path(lib_path) / "steamapps" / "depotcache",
            ])
            from sff.core.storage.vdf import get_steam_libs
            for _lib in get_steam_libs(steam_path):
                raw_cache_dirs.append(Path(_lib) / "depotcache")
                raw_cache_dirs.append(Path(_lib) / "steamapps" / "depotcache")
        except Exception:
            pass
        cache_dirs: list[Path] = []
        seen_cache_dirs: set[str] = set()
        for cdir in raw_cache_dirs:
            try:
                key = str(cdir.resolve()) if cdir.exists() else str(cdir)
            except Exception:
                key = str(cdir)
            if key in seen_cache_dirs:
                continue
            seen_cache_dirs.add(key)
            cache_dirs.append(cdir)

        # Only look up manifests for the selected depots instead of walking
        # every installed game's manifest cache on each import.
        for did in selected:
            best: tuple[float, str] | None = None
            for cdir in cache_dirs:
                try:
                    if not cdir.is_dir():
                        continue
                    for f in cdir.glob(f"{did}_*.manifest"):
                        parts = f.stem.split("_", 1)
                        if len(parts) != 2 or parts[0] != did or not parts[1].isdigit():
                            continue
                        try:
                            mt = f.stat().st_mtime
                        except OSError:
                            mt = 0.0
                        if best is None or mt >= best[0]:
                            best = (mt, parts[1])
                except OSError:
                    continue
            if best is not None:
                manifests_all[did] = best[1]

        # Fill missing manifest GIDs from the appinfo already fetched first,
        # then fall back to fast cached/HTTP appinfo (no Steam CM, no history).
        missing_ids = [d for d in selected if not str(manifests_all.get(d) or "").isdigit()]
        if missing_ids and depots_meta:
            for did in list(missing_ids):
                meta = depots_meta.get(did)
                if not isinstance(meta, dict):
                    continue
                pub = (meta.get("manifests") or {}).get("public")
                gid = str(pub.get("gid") or "") if isinstance(pub, dict) else ""
                if gid.isdigit():
                    manifests_all[did] = gid
                    missing_ids.remove(did)
        if missing_ids:
            try:
                from sff.manifest.depot_history import get_current_manifests_for_app
                current = get_current_manifests_for_app(appid, timeout=2.5) or {}
                for did in missing_ids:
                    if str(current.get(did) or "").isdigit():
                        manifests_all[did] = str(current[did])
            except Exception as exc:
                logger.debug("prepare_lua_depots: fast manifest lookup failed: %s", exc)

        manifests_selected = {
            d: str(manifests_all[d]) for d in selected
            if str(manifests_all.get(d) or "").isdigit()
        }
        out["manifests"] = manifests_selected

        # Fetch only the manifest files (no content download).
        if manifests_selected:
            try:
                from types import SimpleNamespace
                from sff.manifest.downloader import ManifestDownloader
                downloader = ManifestDownloader(None, Path(steam_path))
                fake_lua = SimpleNamespace(
                    app_id=appid,
                    depots=[
                        SimpleNamespace(
                            depot_id=d,
                            decryption_key=str(keyed.get(d, {}).get("key") or ""),
                        )
                        for d in manifests_selected
                    ],
                )
                downloader.download_manifests_parallel(
                    fake_lua, auto_manifest=False, manifest_override=manifests_selected
                )
            except Exception as exc:
                logger.debug("prepare_lua_depots: manifest fetch failed: %s", exc)

        buildid = "0"
        try:
            b = ((depots_meta.get("branches") or {}).get("public") or {}).get("buildid")
            if b:
                buildid = str(b)
        except Exception:
            pass
        out["buildid"] = buildid

        for did in selected:
            try:
                meta = depots_meta.get(did, {}) or {}
                pub = ((meta.get("manifests") or {}).get("public") or {})
                sz = pub.get("size") if isinstance(pub, dict) else None
            except Exception:
                sz = None
            if str(sz).isdigit():
                out["depot_sizes"][did] = int(sz)
        out["total_size"] = sum(out["depot_sizes"].values())
        out["size_on_disk"] = 0

        # Mirror manifest files into every depotcache location Steam reads.
        if manifests_selected:
            try:
                import shutil as _shutil
                from sff.steam_tools_compat import sync_manifest_to_config_depotcache
                steam_root = Path(steam_path)
                lib_root = Path(lib_path)
                dest_dirs = [
                    steam_root / "depotcache",
                    steam_root / "config" / "depotcache",
                    steam_root / "steamapps" / "depotcache",
                    lib_root / "depotcache",
                    lib_root / "steamapps" / "depotcache",
                ]
                for did, mid in manifests_selected.items():
                    fname = f"{did}_{mid}.manifest"
                    candidates = [cdir / fname for cdir in cache_dirs]
                    for dst_dir in dest_dirs:
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        dst = dst_dir / fname
                        if dst.exists():
                            continue
                        for src in candidates:
                            try:
                                if src.exists():
                                    _shutil.copy2(src, dst)
                                    break
                            except Exception:
                                pass
                    root_mf = steam_root / "depotcache" / fname
                    if root_mf.exists():
                        sync_manifest_to_config_depotcache(steam_root, root_mf)
            except Exception as exc:
                logger.debug("prepare_lua_depots: manifest sync failed: %s", exc)

        out["ok"] = bool(manifests_selected)
        return out
    except Exception as exc:
        logger.exception("prepare_lua_depots failed: %s", exc)
        return out


def download_lua_game_linux(parsed, lib_path, steam_path, *, app_info=None,
                            game_name=None, print_fn=None, progress_cb=None) -> dict:
    """Backward-compatible alias for the depot-only local import prep."""
    return prepare_lua_depots(
        parsed, lib_path, steam_path,
        app_info=app_info, game_name=game_name, print_fn=print_fn,
    )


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
        self._depot_to_appid: dict[str, str] = {}
        self._metadata_cache: dict[str, tuple[dict, str]] = {}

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
                self._depot_to_appid = {}
                self._metadata_cache = {}
                self._cancel.clear()

        skipped_records: list[FileResult] = []
        hash_cache: dict[str, str] = {}
        unique, duplicates = dedupe_against_in_flight(
            paths, self._seen_paths, self._seen_hashes, hash_cache=hash_cache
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
                    content_hash=hash_cache.get(str(path)) or _hash_file(path),
                )
                with self._lock:
                    self._queue.append(item)
                    self._total += 1
                    parsed_appid = str(parsed.app_id)
                    self._lua_appids_in_batch.add(parsed_appid)
                    for _dp in (parsed.depots or []):
                        _did = str(getattr(_dp, "depot_id", "") or "")
                        if _did.isdigit():
                            self._depot_to_appid.setdefault(_did, parsed_appid)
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
                    content_hash=hash_cache.get(str(path)) or _hash_file(path),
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

    def _prefetch_metadata(self, items: list[QueueItem]) -> None:
        """Resolve appinfo/names for queued Lua items concurrently."""
        app_ids = []
        with self._lock:
            for item in items:
                if item.kind != "lua" or item.parsed_lua is None:
                    continue
                aid = str(item.parsed_lua.app_id)
                if aid and aid not in self._metadata_cache and aid not in app_ids:
                    app_ids.append(aid)
        if len(app_ids) <= 1 or self._cancel.is_set():
            return
        try:
            from concurrent.futures import ThreadPoolExecutor
            workers = min(6, len(app_ids))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(resolve_import_metadata, app_ids))
            with self._lock:
                for aid, meta in zip(app_ids, results):
                    self._metadata_cache[aid] = meta
        except Exception as exc:
            logger.debug("bulk metadata prefetch failed: %s", exc)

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
                pending = list(self._queue)
            try:
                self._prefetch_metadata(pending)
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
            with self._lock:
                cached_meta = self._metadata_cache.get(app_id)
            if cached_meta is None:
                cached_meta = resolve_import_metadata(app_id)
                with self._lock:
                    self._metadata_cache[app_id] = cached_meta
            app_info, game_name = cached_meta
            if not isinstance(app_info, dict):
                app_info = {}
        except Exception:
            app_info = {}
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

        # Linux: prepare only depot manifests/keys. Steam downloads the game
        # files itself after the update-required ACF is written.
        dl_result = None
        if sys.platform.startswith("linux"):
            self._emit_progress(item, "Preparing depot manifests")
            try:
                dl_result = prepare_lua_depots(
                    parsed, lib_path, steam_path,
                    app_info=app_info,
                    game_name=game_name,
                    print_fn=lambda msg: logger.info("[depots] %s", str(msg).strip()),
                )
            except Exception as exc:
                logger.warning("Linux depot prep failed for %s: %s", app_id, exc)
                dl_result = None
            if dl_result is not None and not dl_result.get("ok"):
                result.ok = False
                result.failing_step = "depots"
                result.reason = "Could not resolve depot manifests (see log for details)"
                return result

        # Shared ACF + library entry steps run on every platform.
        self._emit_progress(item, "Writing ACF")
        acf = ACFWriter(lib_path)
        acf_kwargs = {}
        if dl_result is not None:
            acf_kwargs = dict(
                manifest_override=dl_result.get("manifests") or None,
                buildid="0",
                size_on_disk=0,
                depot_sizes=dl_result.get("depot_sizes") or None,
                state_flags="2",
                pending_download=True,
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
            result.failing_step = "depots"
            result.reason = "Could not resolve depot manifests (see log for details)"
            return result

        # Steam may report the pending add as fully installed at 0 B without
        # downloading anything (common for SLSsteam AdditionalApps).  If no
        # real download starts, fetch the prepared depots natively.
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
                    or _resolve_installdir(lib_path, app_id, game_name)
                )
                self._emit_progress(item, "Waiting for Steam to start the download")
                _steam_downloaded = wait_for_steam_download(
                    steam_path, lib_path, app_id, _install_dir
                )
                if not _steam_downloaded:
                    self._emit_progress(
                        item, "Steam did not start the download — downloading via SteaMidra"
                    )
                    _depots_for_dl = {
                        str(dp.depot_id): str(dp.decryption_key)
                        for dp in (parsed.depots or [])
                        if getattr(dp, "decryption_key", "")
                        and str(dp.depot_id) in _manifest_map
                    }

                    def _fallback_progress(frac):
                        try:
                            pct = int(max(0.0, min(1.0, float(frac))) * 100)
                            self._emit_progress(item, f"Downloading game files {pct}%")
                        except Exception:
                            pass

                    _fallback_ok, _fallback_size = download_pending_depots(
                        app_id,
                        _depots_for_dl,
                        _manifest_map,
                        lib_path,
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
                            lib_path,
                            _fallback_size,
                            (dl_result or {}).get("game_name") or game_name,
                            app_info=app_info,
                        )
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
                                game_name=(dl_result or {}).get("game_name") or game_name or None,
                            )
                        except Exception:
                            pass
                        result.ok = False
                        result.failing_step = "download"
                        result.reason = "Could not download game files (see log for details)"
                        return result
            except Exception as _fallback_exc:
                logger.exception("bulk import download fallback failed: %s", _fallback_exc)
                result.ok = False
                result.failing_step = "download"
                result.reason = str(_fallback_exc)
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

        # If the matching .lua (same app or any depots) is in the same batch
        # the lua path runs the full pipeline. Skip the manifest-only writes
        # so we do not stomp the lua-driven ACF.
        with self._lock:
            companion_app = self._depot_to_appid.get(str(depot_id)) or (
                app_id if app_id in self._lua_appids_in_batch else ""
            )
        if companion_app:
            result.reason = f"covered by companion lua for app {companion_app}"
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
            "no_progress": True,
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
