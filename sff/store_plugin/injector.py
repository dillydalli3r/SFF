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

"""Inject the SteaMidra store-page button into Steam's embedded CEF browser.

Steam opens a Chrome DevTools Protocol endpoint on 127.0.0.1:8080 when the
``.cef-enable-remote-debugging`` marker file exists in the Steam root (Steam
must be restarted once after the marker is first created).  We attach a small
stdio-free CDP client to every ``store.steampowered.com`` target, evaluate the
content script, and relay its queued RPC requests back to the SteaMidra
backend.  The content script never talks to a network port and never sees API
keys; everything goes through the injected CDP RPC channel.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from sff.store_plugin.cdp_ws import CdpClient, CdpError
from sff.store_plugin.library_page_js import LIBRARY_PAGE_JS
from sff.store_plugin.store_page_js import STORE_PAGE_JS

logger = logging.getLogger(__name__)

CEF_DEBUG_URL = "http://127.0.0.1:8080/json"
CEF_DEBUG_PORT = 8080
MARKER_NAME = ".cef-enable-remote-debugging"
_TICK_SECONDS = 0.25
_TAB_REFRESH_TICKS = 4  # ~1s


class CefInjector:
    def __init__(
        self,
        steam_path: Path | str | None,
        rpc_handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        *,
        stop_event: threading.Event | None = None,
    ):
        self.steam_path = Path(steam_path) if steam_path else None
        self._rpc_handler = rpc_handler
        self._stop = stop_event or threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._clients: dict[str, CdpClient] = {}
        self._responses: "queue.Queue[tuple[str, str, dict[str, Any]]]" = queue.Queue()
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="steamidra-store-rpc"
        )
        self._marker_required = False
        self._marker_created = False
        self._cdp_available = False
        self._last_error = ""
        self._injected_targets: set[str] = set()
        self._last_inject_log: dict[str, float] = {}

    # ── public API ────────────────────────────────────────────────────

    def ensure_marker(self) -> bool:
        """Create the Steam CEF remote debugging marker if missing."""
        if self.steam_path is None:
            return False
        marker = self.steam_path / MARKER_NAME
        if marker.exists():
            self._marker_required = True
            return False
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            self._marker_required = True
            self._marker_created = True
            logger.info(
                "Enabled Steam store-page integration marker at %s — "
                "restart Steam once if the store button does not appear.",
                marker,
            )
            return True
        except Exception as exc:
            logger.debug("Could not create CEF marker %s: %s", marker, exc)
            self._marker_required = False
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.ensure_marker()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="steamidra-store-injector", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            with self._state_lock:
                clients = list(self._clients.values())
                self._clients.clear()
            for client in clients:
                try:
                    client.close()
                except Exception:
                    pass
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "marker_required": self._marker_required,
                "marker_created": self._marker_created,
                "cdp_available": self._cdp_available,
                "injected_targets": len(self._injected_targets),
                "last_error": self._last_error,
            }

    # ── main loop ─────────────────────────────────────────────────────

    def _run(self) -> None:
        tick = 0
        tabs: list[dict[str, Any]] = []
        try:
            while not self._stop.is_set():
                try:
                    if tick % _TAB_REFRESH_TICKS == 0:
                        tabs = self._refresh_targets()
                    self._drain_rpc_responses()
                    for tab in tabs:
                        if self._stop.is_set():
                            break
                        self._pump_tab(tab)
                    tick += 1
                except Exception as exc:
                    logger.debug("CEF injector cycle failed: %s", exc)
                    self._last_error = str(exc)
                    time.sleep(0.5)
                self._stop.wait(_TICK_SECONDS)
        finally:
            self._close_clients()

    def _refresh_targets(self) -> list[dict[str, Any]]:
        try:
            resp = httpx.get(CEF_DEBUG_URL, timeout=1.5)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            raw = resp.json()
        except Exception as exc:
            self._last_error = f"CEF endpoint unavailable: {exc}"
            with self._state_lock:
                self._cdp_available = False
            self._drop_stale_clients(set())
            return []

        tabs: list[dict[str, Any]] = []
        if isinstance(raw, dict):
            raw = raw.get("data") or []
        if not isinstance(raw, list):
            raw = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            ws_url = str(item.get("webSocketDebuggerUrl") or "")
            tab_id = str(item.get("id") or ws_url)
            if not ws_url or not tab_id:
                continue
            url_low = url.lower()
            kind = ""
            if "store.steampowered.com" in url_low:
                kind = "store"
            elif (
                (
                    title.strip() == "Steam"
                    and (
                        "about:blank?createflags=" in url_low
                        or "steamloopback.host/index.html" in url_low
                    )
                )
                or (
                    "steamloopback.host/index.html" in url_low
                    and title.strip().lower() != "sharedjscontext"
                )
            ):
                kind = "library"
            if not kind:
                continue
            tabs.append(
                {"id": tab_id, "url": url, "ws": ws_url, "kind": kind, "title": title}
            )

        self._last_error = ""
        with self._state_lock:
            self._cdp_available = True
        self._drop_stale_clients({t["id"] for t in tabs})
        return tabs

    def _drop_stale_clients(self, live_ids: set[str]) -> None:
        with self._state_lock:
            stale = [tid for tid in self._clients if tid not in live_ids]
            for tid in stale:
                client = self._clients.pop(tid, None)
                self._injected_targets.discard(tid)
                self._last_inject_log.pop(tid, None)
                if client:
                    try:
                        client.close()
                    except Exception:
                        pass

    def _close_clients(self) -> None:
        with self._state_lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._injected_targets.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def _get_client(self, tab: dict[str, Any]) -> CdpClient | None:
        tab_id = tab["id"]
        with self._state_lock:
            client = self._clients.get(tab_id)
        if client is not None:
            return client
        try:
            client = CdpClient(tab["ws"], timeout=4.0)
        except Exception as exc:
            self._last_error = f"CDP connect failed: {exc}"
            return None
        with self._state_lock:
            old = self._clients.get(tab_id)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            self._clients[tab_id] = client
        return client

    def _evict_client(self, tab_id: str) -> None:
        with self._state_lock:
            client = self._clients.pop(tab_id, None)
            self._injected_targets.discard(tab_id)
            self._last_inject_log.pop(tab_id, None)
        if client:
            try:
                client.close()
            except Exception:
                pass

    def _pump_tab(self, tab: dict[str, Any]) -> None:
        tab_id = tab["id"]
        kind = tab.get("kind") or "store"
        ready_key = "__steamidraLibReady" if kind == "library" else "__steamidraReady"
        script = LIBRARY_PAGE_JS if kind == "library" else STORE_PAGE_JS
        client = self._get_client(tab)
        if client is None:
            return
        try:
            result = client.evaluate(
                "(function(){"
                f"if(window.{ready_key}!==true)return JSON.stringify({{ready:false}});"
                "var o=window.__steamidraOutbox||{};"
                "window.__steamidraOutbox={};"
                "return JSON.stringify({ready:true,outbox:o});"
                "})()",
                timeout=3.0,
            )
        except Exception as exc:
            logger.debug("CDP evaluate failed for %s: %s", tab_id, exc)
            self._evict_client(tab_id)
            return

        try:
            parsed = json.loads(result) if isinstance(result, str) else {}
        except Exception:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        if not parsed.get("ready"):
            # Inject the content script into the current document.  It is
            # idempotent and also installs itself after SPA navigations.
            try:
                client.evaluate(script, timeout=5.0)
                with self._state_lock:
                    newly = tab_id not in self._injected_targets
                    self._injected_targets.add(tab_id)
                if newly:
                    now = time.time()
                    last = self._last_inject_log.get(tab_id, 0.0)
                    if now - last > 60:
                        logger.debug(
                            "SteaMidra %s script injected into %s",
                            kind,
                            tab.get("url", ""),
                        )
                        self._last_inject_log[tab_id] = now
            except Exception as exc:
                logger.debug("CDP inject failed for %s: %s", tab_id, exc)
                self._evict_client(tab_id)
            return
        with self._state_lock:
            self._injected_targets.add(tab_id)

        outbox = parsed.get("outbox")
        if not isinstance(outbox, dict) or not outbox:
            return
        for _key, request in outbox.items():
            if not isinstance(request, dict):
                continue
            req_id = str(request.get("id") or "")
            method = str(request.get("method") or "")
            params = request.get("params")
            if not isinstance(params, dict):
                params = {}
            if not req_id or not method:
                continue
            self._dispatch_rpc(tab_id, req_id, method, params)

    def _dispatch_rpc(self, tab_id: str, req_id: str, method: str, params: dict[str, Any]) -> None:
        executor = self._executor
        if executor is None:
            return

        def _work():
            try:
                response = self._rpc_handler(method, params)
                if not isinstance(response, dict):
                    response = {"ok": False, "error": "invalid backend response"}
            except Exception as exc:
                logger.debug("Store RPC %s failed: %s", method, exc)
                response = {"ok": False, "error": str(exc)}
            self._responses.put((tab_id, req_id, response))

        try:
            executor.submit(_work)
        except RuntimeError:
            # Executor shut down during app exit.
            pass

    def _drain_rpc_responses(self) -> None:
        batches: dict[str, dict[str, Any]] = {}
        while True:
            try:
                tab_id, req_id, response = self._responses.get_nowait()
            except queue.Empty:
                break
            batches.setdefault(tab_id, {})[req_id] = response
        if not batches:
            return
        for tab_id, responses in batches.items():
            with self._state_lock:
                client = self._clients.get(tab_id)
            if client is None:
                continue
            try:
                payload = json.dumps(responses, ensure_ascii=False)
            except Exception:
                payload = json.dumps({
                    k: {"ok": False, "error": "response serialization failed"}
                    for k in responses
                })
            # Guard against closing script tags just in case a message ever
            # contains markup from a provider error body.
            payload = payload.replace("</", "<\\/")
            expr = f"window.__steamidraReceive && window.__steamidraReceive({payload});"
            try:
                client.evaluate(expr, timeout=3.0)
            except Exception:
                self._evict_client(tab_id)
