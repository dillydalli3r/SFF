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

"""GUI-side service for the Steam store-page 'Add Via SteaMidra' button.

Owns:
  * the background provider-quota refresh loop (Hubcap + Ryuu),
  * per-app download job state fed by WebBridge download signals,
  * RPC handling for the injected store-page content script,
  * the CEF injector lifecycle.

No API key ever leaves this process; provider status payloads are sanitised
by :mod:`sff.lua.provider_quota` before they reach the page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from sff.core.utils import sff_data_dir
from sff.lua import provider_quota
from sff.store_plugin import dlc_state
from sff.store_plugin.injector import CefInjector
from sff.store_plugin.library_state import check_library_state

logger = logging.getLogger(__name__)

_ALLOWED_SOURCES = {"auto", "hubcap", "ryuu", "oureveryday"}
_PROVIDER_PERIODIC_REFRESH = 30.0
_LIBRARY_CACHE_TTL = 20.0
_DLC_CACHE_TTL = 120.0


def _current_keys() -> tuple[str, str, str]:
    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings

        hubcap = (get_setting(Settings.HUBCAP_KEY) or "").strip()
        ryuu = (get_setting(Settings.RYUU_KEY) or "").strip()
        ryuu_api = (get_setting(Settings.RYUU_API_KEY) or "").strip()
        return hubcap, ryuu, ryuu_api
    except Exception:
        return "", "", ""


def _keys_fingerprint(keys: tuple[str, str, str]) -> str:
    h = hashlib.sha256()
    for part in keys:
        h.update(part.encode("utf-8", errors="ignore"))
        h.update(b"\0")
    return h.hexdigest()[:16]


class StorePluginService(QObject):
    """Runs in the GUI thread; RPC calls arrive from the CEF injector thread."""

    add_requested = pyqtSignal(str, str, str)
    dlc_add_requested = pyqtSignal(str, str, str)

    def __init__(
        self,
        *,
        ui: Any = None,
        steam_path: Path | str | None = None,
        bridge: Any = None,
        parent: QObject | None = None,
        start_injector: bool = True,
    ):
        super().__init__(parent)
        self._ui = ui
        self._steam_path = Path(steam_path) if steam_path else None
        self._bridge = bridge
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._library_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._dlc_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._dlc_batches: dict[str, dict[str, Any]] = {}
        self._dlc_parent_map: dict[str, str] = {}
        self._provider_status: dict[str, Any] = {"hubcap": None, "ryuu": None}
        self._provider_order: list[str] = ["hubcap", "ryuu", "oureveryday"]
        self._providers_loaded = False
        self._providers_refreshing = False
        self._provider_checked_at = 0.0
        self._refresh_force = True
        self._stop_evt = threading.Event()
        self._refresh_evt = threading.Event()
        self._provider_thread: threading.Thread | None = None

        self.add_requested.connect(self._handle_add_on_gui_thread)
        self.dlc_add_requested.connect(self._handle_dlc_add_on_gui_thread)

        if self._bridge is not None:
            try:
                self._bridge.download_progress.connect(self._on_download_progress)
                self._bridge.task_finished.connect(self._on_task_finished)
            except Exception as exc:
                logger.debug("Store plugin could not connect bridge signals: %s", exc)

        self._provider_thread = threading.Thread(
            target=self._provider_loop,
            name="steamidra-provider-quota",
            daemon=True,
        )
        self._provider_thread.start()

        self._injector: CefInjector | None = None
        if start_injector and self._steam_path is not None:
            self._injector = CefInjector(self._steam_path, self.handle_rpc)
            self._injector.start()

    # ── lifecycle ─────────────────────────────────────────────────────

    def shutdown(self) -> None:
        self._stop_evt.set()
        self._refresh_evt.set()
        if self._injector is not None:
            try:
                self._injector.stop()
            except Exception:
                pass
        if self._provider_thread and self._provider_thread.is_alive():
            self._provider_thread.join(timeout=1.5)

    def status_summary(self) -> dict[str, Any]:
        """Small diagnostic snapshot for the SteaMidra settings UI/log."""
        with self._lock:
            providers = {
                k: (dict(v) if isinstance(v, dict) else None)
                for k, v in self._provider_status.items()
            }
            order = list(self._provider_order)
        injector = self._injector.status() if self._injector is not None else None
        return {
            "providers": providers,
            "provider_order": order,
            "injector": injector,
            "steam_path": str(self._steam_path) if self._steam_path else "",
            "checked_at": self._provider_checked_at,
        }

    # ── provider quota worker ────────────────────────────────────────

    def refresh_quota(self) -> None:
        self._refresh_force = True
        self._refresh_evt.set()

    def _provider_loop(self) -> None:
        last_fp: str | None = None
        last_refresh = 0.0
        last_rev = -1
        while not self._stop_evt.is_set():
            try:
                keys = _current_keys()
                fp = _keys_fingerprint(keys)
                rev = provider_quota.get_revision()
                now = time.time()
                due = (
                    self._refresh_force
                    or not self._providers_loaded
                    or fp != last_fp
                    or rev != last_rev
                    or (now - last_refresh) >= _PROVIDER_PERIODIC_REFRESH
                )
                if due and not self._stop_evt.is_set():
                    with self._lock:
                        self._providers_refreshing = True
                    try:
                        status = provider_quota.get_provider_status(
                            force=True,
                            hubcap_key=keys[0],
                            ryuu_key=keys[1],
                            ryuu_api_key=keys[2],
                        )
                        order = provider_quota.resolve_provider_order(
                            "auto", status=status
                        )
                        with self._lock:
                            self._provider_status = {
                                "hubcap": status.get("hubcap"),
                                "ryuu": status.get("ryuu"),
                            }
                            self._provider_order = order
                            self._provider_checked_at = float(
                                status.get("checked_at") or time.time()
                            )
                            self._providers_loaded = True
                    except Exception as exc:
                        logger.debug("Provider quota refresh failed: %s", exc)
                    finally:
                        with self._lock:
                            self._providers_refreshing = False
                        self._refresh_force = False
                        last_fp = fp
                        last_rev = provider_quota.get_revision()
                        last_refresh = time.time()
            except Exception as exc:
                logger.debug("Provider worker error: %s", exc)
            self._refresh_evt.wait(2.0)
            self._refresh_evt.clear()

    # ── RPC from injected store page ─────────────────────────────────

    def _providers_snapshot(self) -> tuple[dict[str, Any], list[str], bool, float]:
        with self._lock:
            providers = {}
            for name in ("hubcap", "ryuu"):
                p = self._provider_status.get(name)
                providers[name] = dict(p) if isinstance(p, dict) else None
            order = list(self._provider_order)
            loading = (not self._providers_loaded) or self._providers_refreshing
            checked_at = self._provider_checked_at
        return providers, order, loading, checked_at

    def _job_snapshot(self, app_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(app_id))
            if not job:
                return None
            return {
                k: v
                for k, v in job.items()
                if not k.startswith("_")
            }

    def _library_snapshot(self, app_id: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cached = self._library_cache.get(app_id)
            if cached and now - cached[0] < _LIBRARY_CACHE_TTL:
                return dict(cached[1])
        state = check_library_state(
            self._steam_path, app_id, data_dir=sff_data_dir()
        )
        with self._lock:
            self._library_cache[app_id] = (now, dict(state))
        return state

    def _dlc_snapshot(self, app_id: str, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force:
            with self._lock:
                cached = self._dlc_cache.get(app_id)
                if cached and now - cached[0] < _DLC_CACHE_TTL:
                    return dict(cached[1])
        state = dlc_state.get_dlc_status(
            self._steam_path,
            app_id,
            data_dir=sff_data_dir(),
            force_store=force,
        )
        with self._lock:
            self._dlc_cache[app_id] = (now, dict(state))
        return state

    def handle_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        method = str(method or "")
        params = params if isinstance(params, dict) else {}

        if method == "status":
            return self._rpc_status(params)
        if method == "job":
            app_id = str(params.get("appid") or params.get("app_id") or "").strip()
            if not app_id.isdigit():
                return {"ok": False, "error": "Invalid App ID"}
            return {"ok": True, "appid": app_id, "job": self._job_snapshot(app_id)}
        if method == "add":
            return self._rpc_add(params)
        if method == "dlc_status":
            return self._rpc_dlc_status(params)
        if method == "add_dlc":
            return self._rpc_add_dlc(params)
        if method == "provider_status":
            if params.get("force"):
                self.refresh_quota()
            providers, order, loading, checked_at = self._providers_snapshot()
            return {
                "ok": True,
                "providers": providers,
                "provider_order": order,
                "providers_loading": loading,
                "checked_at": checked_at,
            }
        if method == "refresh_quota":
            self.refresh_quota()
            return {"ok": True}
        return {"ok": False, "error": f"Unknown method: {method}"}

    def _rpc_status(self, params: dict[str, Any]) -> dict[str, Any]:
        app_id = str(params.get("appid") or params.get("app_id") or "").strip()
        if not app_id.isdigit():
            return {"ok": False, "error": "Invalid App ID"}
        if params.get("force"):
            self.refresh_quota()

        library = self._library_snapshot(app_id)
        page_owned = bool(params.get("page_owned"))
        if page_owned and not library.get("in_library"):
            library = dict(library)
            library["in_library"] = True
            library["page_owned"] = True
            reasons = list(library.get("reasons") or [])
            if "steam_store_page" not in reasons:
                reasons.append("steam_store_page")
            library["reasons"] = reasons
        if library.get("in_library"):
            dlc = self._dlc_snapshot(app_id, force=bool(params.get("force")))
        else:
            dlc = {
                "ok": True,
                "appid": app_id,
                "total": 0,
                "dlc_ids": [],
                "missing_ids": [],
                "missing_count": 0,
                "added_count": 0,
                "entries": [],
                "deferred": True,
            }
        providers, order, loading, checked_at = self._providers_snapshot()
        job = self._job_snapshot(app_id)
        return {
            "ok": True,
            "appid": app_id,
            "in_library": bool(library.get("in_library")),
            "library": library,
            "dlc": dlc,
            "job": job,
            "providers": providers,
            "provider_order": order,
            "providers_loading": loading,
            "checked_at": checked_at,
        }

    def _rpc_dlc_status(self, params: dict[str, Any]) -> dict[str, Any]:
        app_id = str(params.get("appid") or params.get("app_id") or "").strip()
        if not app_id.isdigit():
            return {"ok": False, "error": "Invalid App ID"}
        if params.get("force"):
            self.refresh_quota()
        dlc = self._dlc_snapshot(app_id, force=bool(params.get("force")))
        providers, order, loading, checked_at = self._providers_snapshot()
        return {
            "ok": True,
            "appid": app_id,
            "dlc": dlc,
            "job": self._job_snapshot(app_id),
            "providers": providers,
            "provider_order": order,
            "providers_loading": loading,
            "checked_at": checked_at,
        }

    def _rpc_add_dlc(self, params: dict[str, Any]) -> dict[str, Any]:
        app_id = str(params.get("appid") or params.get("app_id") or "").strip()
        if not app_id.isdigit():
            return {"ok": False, "error": "Invalid App ID"}
        source = str(params.get("source") or "auto").strip().lower()
        if source not in _ALLOWED_SOURCES:
            source = "auto"
        dlc = self._dlc_snapshot(app_id, force=bool(params.get("force")))
        missing = list(dlc.get("missing_ids") or [])
        if not missing:
            return {
                "ok": True,
                "appid": app_id,
                "message": "All DLC are already added",
                "job": self._job_snapshot(app_id),
            }
        with self._lock:
            existing = self._jobs.get(app_id)
            if existing and existing.get("state") in ("queued", "running"):
                return {
                    "ok": True,
                    "appid": app_id,
                    "job": {k: v for k, v in existing.items() if not k.startswith("_")},
                    "already_running": True,
                }
            now = time.time()
            job = {
                "id": app_id,
                "appid": app_id,
                "state": "queued",
                "progress": 0,
                "message": f"Queued {len(missing)} DLC…",
                "source": source,
                "mode": "dlc",
                "kind": "dlc",
                "dlc_total": len(missing),
                "started_at": now,
                "updated_at": now,
                "success": None,
            }
            self._jobs[app_id] = job
            self._dlc_batches[app_id] = {
                "queue": missing,
                "current": None,
                "failed": [],
                "done": 0,
                "total": len(missing),
                "source": source,
            }
            snapshot = {k: v for k, v in job.items() if not k.startswith("_")}
        self.dlc_add_requested.emit(app_id, json.dumps(missing), source)
        return {"ok": True, "appid": app_id, "job": snapshot, "missing_ids": missing}

    def _rpc_add(self, params: dict[str, Any]) -> dict[str, Any]:
        app_id = str(params.get("appid") or params.get("app_id") or "").strip()
        if not app_id.isdigit():
            return {"ok": False, "error": "Invalid App ID"}
        source = str(params.get("source") or "auto").strip().lower()
        if source not in _ALLOWED_SOURCES:
            source = "auto"
        mode = str(params.get("mode") or "download_install").strip().lower()
        if mode not in ("download_install", "install", "download"):
            mode = "download_install"

        with self._lock:
            existing = self._jobs.get(app_id)
            if existing and existing.get("state") in ("queued", "running"):
                return {
                    "ok": True,
                    "appid": app_id,
                    "job": {
                        k: v for k, v in existing.items() if not k.startswith("_")
                    },
                    "already_running": True,
                }
            now = time.time()
            job = {
                "id": app_id,
                "appid": app_id,
                "state": "queued",
                "progress": 0,
                "message": "Queued…",
                "source": source,
                "mode": mode,
                "started_at": now,
                "updated_at": now,
                "success": None,
            }
            self._jobs[app_id] = job
            snapshot = {k: v for k, v in job.items() if not k.startswith("_")}

        self.add_requested.emit(app_id, source, mode)
        return {"ok": True, "appid": app_id, "job": snapshot}

    # ── download job lifecycle (GUI thread) ──────────────────────────

    @pyqtSlot(str, str, str)
    def _handle_add_on_gui_thread(self, app_id: str, source: str, mode: str) -> None:
        try:
            with self._lock:
                job = self._jobs.get(app_id)
                if job is not None:
                    job["state"] = "running"
                    job["message"] = "Preparing depots…"
                    job["updated_at"] = time.time()
            if self._bridge is not None and hasattr(
                self._bridge, "download_game_with_source"
            ):
                self._bridge.download_game_with_source(
                    app_id, source, "0", "", "", "", ""
                )
            else:
                raise RuntimeError("Download bridge is not available")
        except Exception as exc:
            logger.exception("Store plugin could not start add for %s: %s", app_id, exc)
            with self._lock:
                job = self._jobs.get(app_id) or {
                    "id": app_id,
                    "appid": app_id,
                    "source": source,
                    "mode": mode,
                    "started_at": time.time(),
                }
                job.update(
                    {
                        "state": "error",
                        "success": False,
                        "message": f"Could not start download: {exc}",
                        "updated_at": time.time(),
                    }
                )
                self._jobs[app_id] = job

    @pyqtSlot(str, str, str)
    def _handle_dlc_add_on_gui_thread(self, parent_id: str, dlc_ids_json: str, source: str) -> None:
        try:
            with self._lock:
                job = self._jobs.get(parent_id)
                if job is not None:
                    job["state"] = "running"
                    job["message"] = "Preparing DLC depots…"
                    job["updated_at"] = time.time()
            if self._bridge is not None and hasattr(
                self._bridge, "download_missing_dlc"
            ):
                try:
                    self._bridge.download_missing_dlc(
                        parent_id, source or "auto", dlc_ids_json or ""
                    )
                except TypeError:
                    self._bridge.download_missing_dlc(parent_id, source or "auto")
            else:
                raise RuntimeError("Missing-DLC bridge is not available")
        except Exception as exc:
            logger.exception("Store plugin could not start DLC add for %s: %s", parent_id, exc)
            with self._lock:
                job = self._jobs.get(parent_id) or {
                    "id": parent_id,
                    "appid": parent_id,
                    "source": source,
                    "mode": "dlc",
                    "kind": "dlc",
                    "started_at": time.time(),
                }
                job.update(
                    {
                        "state": "error",
                        "success": False,
                        "message": f"Could not start DLC add: {exc}",
                        "updated_at": time.time(),
                    }
                )
                self._jobs[parent_id] = job

    def _start_next_dlc(self, parent_id: str) -> None:
        while True:
            with self._lock:
                batch = self._dlc_batches.get(parent_id)
                job = self._jobs.get(parent_id)
                if not batch or not job:
                    return
                if not batch["queue"]:
                    failed = batch.get("failed") or []
                    if failed:
                        job.update(
                            {
                                "state": "error",
                                "success": False,
                                "message": f"{len(failed)} DLC failed to add: "
                                + ", ".join(str(x.get('id')) for x in failed[:5]),
                                "updated_at": time.time(),
                            }
                        )
                    else:
                        job.update(
                            {
                                "state": "done",
                                "success": True,
                                "progress": 100,
                                "message": "Missing DLC added to Steam library",
                                "updated_at": time.time(),
                            }
                        )
                    self._dlc_batches.pop(parent_id, None)
                    self._library_cache.pop(parent_id, None)
                    self._dlc_cache.pop(parent_id, None)
                    return
                dlc_id = str(batch["queue"].pop(0))
                batch["current"] = dlc_id
                self._dlc_parent_map[dlc_id] = parent_id
                done = int(batch.get("done") or 0)
                total = max(1, int(batch.get("total") or 1))
                base_pct = (done / total) * 100.0
                job["state"] = "running"
                job["success"] = None
                job["progress"] = base_pct
                job["message"] = f"Adding DLC {done + 1}/{total} ({dlc_id})…"
                job["updated_at"] = time.time()
            try:
                if self._bridge is None or not hasattr(
                    self._bridge, "download_dlc_oureveryday"
                ):
                    raise RuntimeError("DLC bridge is not available")
                self._bridge.download_dlc_oureveryday(dlc_id, parent_id)
                return
            except Exception as exc:
                with self._lock:
                    batch = self._dlc_batches.get(parent_id)
                    if batch:
                        batch["failed"].append({"id": dlc_id, "error": str(exc)})
                        batch["done"] = int(batch.get("done") or 0) + 1
                    self._dlc_parent_map.pop(dlc_id, None)
                continue

    def _ensure_job(self, app_id: str, *, source: str = "") -> dict[str, Any]:
        now = time.time()
        job = self._jobs.get(app_id)
        if job is None:
            job = {
                "id": app_id,
                "appid": app_id,
                "state": "running",
                "progress": 0,
                "message": "Starting…",
                "source": source,
                "mode": "download_install",
                "started_at": now,
                "updated_at": now,
                "success": None,
            }
            self._jobs[app_id] = job
        return job

    @pyqtSlot(str)
    def _on_download_progress(self, payload: str) -> None:
        try:
            data = json.loads(payload)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        app_id = str(data.get("app_id") or "").strip()
        if not app_id.isdigit():
            return
        status_text = str(data.get("status") or "").strip()
        progress = data.get("progress")
        if isinstance(progress, bool):
            progress = None
        if isinstance(progress, (int, float)):
            progress_val = max(0.0, min(100.0, float(progress)))
        else:
            progress_val = None
        is_error = bool(data.get("error")) or status_text.lower().startswith("error")

        # DLC sub-job progress events carry the DLC app id; map them back to
        # the parent game job and scale into its slice of the batch.
        with self._lock:
            dlc_parent = self._dlc_parent_map.get(app_id)
            if dlc_parent:
                batch = self._dlc_batches.get(dlc_parent)
                job = self._jobs.get(dlc_parent)
                if batch and job:
                    done = int(batch.get("done") or 0)
                    total = max(1, int(batch.get("total") or 1))
                    local_pct = progress_val if progress_val is not None else 0.0
                    job["progress"] = min(
                        99.0, ((done + (local_pct / 100.0)) / total) * 100.0
                    )
                    job["message"] = f"DLC {done + 1}/{total}: {status_text or 'Working…'}"
                    job["updated_at"] = time.time()
                    if is_error:
                        job["message"] = f"DLC {app_id}: {status_text or 'failed'}"
                return

        with self._lock:
            job = self._ensure_job(app_id)
            job["updated_at"] = time.time()
            if progress_val is not None and progress_val >= 0:
                job["progress"] = progress_val
            if status_text and not status_text.startswith("Error:"):
                job["message"] = status_text
            if is_error:
                job["state"] = "error"
                job["success"] = False
                job["message"] = status_text or job.get("message") or "Download failed"
            elif job.get("state") == "done":
                # A fresh external download started for the same app.
                job["state"] = "running"
                job["success"] = None
            elif job.get("state") == "error" and status_text and not is_error:
                job["state"] = "running"
                job["success"] = None
                job["message"] = status_text

    @pyqtSlot(str)
    def _on_task_finished(self, payload: str) -> None:
        try:
            data = json.loads(payload)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        task = str(data.get("task") or "")
        app_id = str(data.get("app_id") or data.get("dlc_app_id") or "").strip()
        if not app_id.isdigit():
            return
        success = bool(data.get("success"))
        message = str(data.get("message") or "").strip()
        if success and task in (
            "download_fastest",
            "download_ddmod",
            "download_version",
            "download_dlc",
            "download_dlc_batch",
            "download_older_auto",
            "import_local_lua",
        ):
            self.refresh_quota()

        if task == "download_dlc":
            dlc_id = str(data.get("dlc_app_id") or app_id).strip()
            parent_id = str(data.get("parent_app_id") or "").strip()
            with self._lock:
                if not parent_id:
                    parent_id = self._dlc_parent_map.get(dlc_id, "")
                batch = self._dlc_batches.get(parent_id)
                self._dlc_parent_map.pop(dlc_id, None)
                if batch:
                    batch["done"] = int(batch.get("done") or 0) + 1
                    batch["current"] = None
                    if not success:
                        batch["failed"].append({"id": dlc_id, "error": message})
                    job = self._jobs.get(parent_id)
                    if job:
                        job["updated_at"] = time.time()
                        job["message"] = (
                            f"Added DLC {dlc_id}" if success
                            else f"DLC {dlc_id} failed: {message or 'unknown error'}"
                        )
                if parent_id:
                    self._library_cache.pop(parent_id, None)
                    self._dlc_cache.pop(parent_id, None)
            if parent_id:
                self._start_next_dlc(parent_id)
            return

        if task not in (
            "download_fastest",
            "download_ddmod",
            "download_older_auto",
            "import_local_lua",
            "download_dlc_batch",
        ):
            return
        with self._lock:
            job = self._ensure_job(app_id)
            job["updated_at"] = time.time()
            if success:
                job["state"] = "done"
                job["success"] = True
                job["progress"] = 100
                job["message"] = message or "Added to Steam library"
            else:
                job["state"] = "error"
                job["success"] = False
                if message and (
                    "failed" in message.lower()
                    or not job.get("message")
                    or job.get("message") == "Starting download…"
                ):
                    job["message"] = message
            if task == "download_dlc_batch":
                self._dlc_batches.pop(app_id, None)
            # Force library re-check on the next page poll.
            self._library_cache.pop(app_id, None)
            self._dlc_cache.pop(app_id, None)
        if success:
            self.refresh_quota()
