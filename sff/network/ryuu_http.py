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

"""Ryuu HTTP helper with DNS-over-HTTPS fallback.

Some ISPs/resolvers hand out a stale A record for ``generator.ryuu.lol``
(the domain sits behind Cloudflare).  A normal httpx call then fails with
ConnectError even though the service is healthy.  We try the system resolver
first, and on a connection failure resolve the host through Cloudflare/Google
DoH and retry with a certificate-verified pinned connection (proper SNI for
the original hostname).
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import ssl
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

RYUU_HOST = "generator.ryuu.lol"
_DOH_CACHE_TTL_MIN = 60.0
_DOH_CACHE_TTL_DEFAULT = 300.0

_doh_lock = threading.Lock()
_doh_cache: dict[str, tuple[list[str], float]] = {}


class PinnedResponse:
    """Small httpx.Response-compatible object for pinned requests."""

    def __init__(self, status_code: int, content: bytes, headers: dict[str, str], url: str):
        self.status_code = status_code
        self.content = content
        self.headers = headers
        self.url = url

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


def _make_ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when available (PyInstaller/AppImage builds
    don't always see the host's default CA path)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, ip: str, *, timeout: float):
        super().__init__(host, port, timeout=timeout, context=_make_ssl_context())
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection(
            (self._ip, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _doh_query(host: str) -> list[str]:
    endpoints = (
        (
            "https://cloudflare-dns.com/dns-query",
            {"name": host, "type": "A"},
            {"accept": "application/dns-json"},
        ),
        (
            "https://dns.google/resolve",
            {"name": host, "type": "A"},
            {"accept": "application/dns-json"},
        ),
    )
    for url, params, headers in endpoints:
        try:
            resp = httpx.get(
                url,
                params=params,
                headers=headers,
                timeout=4.0,
                follow_redirects=True,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception as exc:
            logger.debug("DoH lookup for %s failed via %s: %s", host, url, exc)
            continue
        answers = data.get("Answer") if isinstance(data, dict) else None
        if not isinstance(answers, list):
            continue
        ips: list[str] = []
        ttl = _DOH_CACHE_TTL_DEFAULT
        for ans in answers:
            if not isinstance(ans, dict):
                continue
            if ans.get("type") not in (1, "1"):
                continue
            ip = str(ans.get("data") or "").strip()
            if not ip or ip in ips:
                continue
            try:
                socket.inet_aton(ip)
            except OSError:
                continue
            ips.append(ip)
            try:
                ttl_val = float(ans.get("TTL") or _DOH_CACHE_TTL_DEFAULT)
                ttl = max(_DOH_CACHE_TTL_MIN, min(600.0, ttl_val))
            except Exception:
                pass
        if ips:
            return ips[:4], ttl
    return [], _DOH_CACHE_TTL_DEFAULT


def resolve_doh(host: str, *, force: bool = False) -> list[str]:
    now = time.time()
    if not force:
        with _doh_lock:
            entry = _doh_cache.get(host)
            if entry and entry[1] > now:
                return list(entry[0])
    ips, ttl = _doh_query(host)
    if ips:
        with _doh_lock:
            _doh_cache[host] = (list(ips), now + ttl)
    return ips


def _encode_request(
    method: str,
    url: str,
    headers: dict[str, str] | None,
    params: dict[str, Any] | None,
    json_body: Any,
) -> tuple[str, bytes | None, dict[str, str]]:
    parts = urlsplit(url)
    query = parts.query
    if params:
        extra = urlencode(params, doseq=True)
        query = f"{query}&{extra}" if query else extra
    path = parts.path or "/"
    if query:
        path = f"{path}?{query}"
    hdrs = {str(k): str(v) for k, v in (headers or {}).items()}
    body: bytes | None = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    return path, body, hdrs


def _pinned_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: float = 12.0,
    follow_redirects: bool = True,
    max_redirects: int = 5,
) -> PinnedResponse:
    current_url = url
    current_method = method.upper()
    current_body_json = json_body
    current_params = params
    for _hop in range(max_redirects + 1):
        parts = urlsplit(current_url)
        host = parts.hostname or ""
        if not host:
            raise httpx.ConnectError("invalid URL host")
        scheme = parts.scheme or "https"
        port = parts.port or (443 if scheme == "https" else 80)
        path, body, hdrs = _encode_request(
            current_method, current_url, headers, current_params, current_body_json
        )
        current_params = None
        # Redirected requests keep method semantics handled below; body/headers
        # are preserved only for methods that still carry one.
        if host == RYUU_HOST:
            ips = resolve_doh(host)
            if not ips:
                raise httpx.ConnectError(f"could not resolve {host} via DoH")
            last_exc: Exception | None = None
            resp = None
            for ip in ips:
                try:
                    if scheme != "https":
                        conn = http.client.HTTPConnection(host, port, timeout=timeout)
                    else:
                        conn = _PinnedHTTPSConnection(host, port, ip, timeout=timeout)
                    try:
                        conn.request(current_method, path, body=body, headers=hdrs)
                        raw = conn.getresponse()
                        content = raw.read()
                        resp = PinnedResponse(
                            raw.status,
                            content,
                            {k.lower(): v for k, v in raw.getheaders()},
                            current_url,
                        )
                    finally:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    break
                except Exception as exc:
                    last_exc = exc
                    continue
            if resp is None:
                raise httpx.ConnectError(str(last_exc or "pinned connection failed"))
        else:
            resp = httpx.request(
                current_method,
                current_url,
                headers=headers,
                params=current_params,
                json=current_body_json,
                timeout=timeout,
                follow_redirects=False,
            )
        if not follow_redirects or resp.status_code not in (301, 302, 303, 307, 308):
            return resp
        location = resp.headers.get("location") or resp.headers.get("Location")
        if not location:
            return resp
        next_parts = urlsplit(location)
        if not next_parts.scheme:
            base = urlsplit(current_url)
            location = urlunsplit(
                (base.scheme, base.netloc, next_parts.path, next_parts.query, "")
            )
        current_url = location
        if resp.status_code == 303 or (
            resp.status_code in (301, 302) and current_method == "POST"
        ):
            current_method = "GET"
            current_body_json = None
    return resp  # type: ignore[possibly-undefined]


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: float = 12.0,
    follow_redirects: bool = True,
):
    """Perform an HTTP request, falling back to DoH-pinned transport on
    connection failures (stale local DNS / blocked A record)."""
    try:
        return httpx.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=timeout,
            follow_redirects=follow_redirects,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        host = urlsplit(url).hostname or ""
        if not host:
            raise
        logger.debug("Normal request to %s failed (%s); retrying via DoH", host, exc)
        return _pinned_request(
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            timeout=timeout,
            follow_redirects=follow_redirects,
        )


def get(url: str, **kwargs: Any):
    return request("GET", url, **kwargs)


def post(url: str, **kwargs: Any):
    return request("POST", url, **kwargs)
