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

"""Provider key validation, quota lookup, and fallback ordering.

Both Hubcap Manifest and Ryuu's Manifests expose account/quota info that is
needed before a store-page button decides which provider tier to use:

* Hubcap: ``GET /api/v1/user/stats`` with ``Authorization: Bearer <key>``.
  Returns ``daily_usage`` / ``daily_limit`` (and role/custom limit fields)
  plus ``can_make_requests``.
* Ryuu: ``POST /api/verify_auth_key`` with ``{"auth_key": <key>}`` reports
  the account tier (``premium`` / ``reseller`` / free), then
  ``GET /api/download_count/<user_id>`` reports today's ``count`` and
  ``reset_in_seconds``. Free accounts have a 50/day limit; premium removes
  the limit. If the API response includes an explicit limit we honour it.

The functions here never log or return raw API keys.  A tiny TTL cache keeps
the store-page status cheap while the user opens several app pages.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote as _urlquote

import httpx

from sff.network import ryuu_http as _ryuu_http

logger = logging.getLogger(__name__)

HUBCAP_BASE = "https://hubcapmanifest.com/api/v1"
RYUU_BASE = "https://generator.ryuu.lol"
RYUU_FREE_DAILY_LIMIT = 50

_STATUS_TTL = 45.0
_NETWORK_TIMEOUT = 12.0

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {
    "fingerprint": None,
    "revision": -1,
    "ts": 0.0,
    "hubcap": None,
    "ryuu": None,
}
_revision = 0


def get_revision() -> int:
    return _revision


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _first_int(data: Any, keys: tuple[str, ...]) -> int | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = _as_int(data.get(key))
        if value is not None:
            return value
    return None


def _next_utc_midnight(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).date()
    midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=timezone.utc)
    return midnight.isoformat().replace("+00:00", "Z")


def _resets_from_seconds(data: Any, now: datetime | None = None) -> str | None:
    seconds = _first_int(
        data,
        ("reset_in_seconds", "resets_in_seconds", "reset_in", "resets_in"),
    )
    if seconds is None or seconds < 0:
        return None
    now = now or datetime.now(timezone.utc)
    return (now + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _blank_status(provider: str, code: str, message: str = "") -> dict[str, Any]:
    return {
        "provider": provider,
        "ok": False,
        "configured": False,
        "key_valid": False,
        "code": code,
        "message": message,
        "tier": "",
        "username": "",
        "daily_usage": None,
        "daily_limit": None,
        "remaining": None,
        "can_make_requests": False,
        "resets_at": None,
        "expires_at": None,
        "checked_at": time.time(),
    }


def _http_error_status(
    provider: str,
    code: str,
    message: str,
    *,
    configured: bool = True,
    key_valid: bool = False,
    tier: str = "",
    username: str = "",
    expires_at: str | None = None,
) -> dict[str, Any]:
    status = _blank_status(provider, code, message)
    status.update(
        {
            "configured": configured,
            "key_valid": key_valid,
            "tier": tier,
            "username": username,
            "expires_at": expires_at,
        }
    )
    return status


def get_hubcap_status(
    api_key: str | None = None,
    *,
    timeout: float = _NETWORK_TIMEOUT,
) -> dict[str, Any]:
    """Fetch Hubcap account stats and compute remaining daily downloads."""
    key = (api_key or "").strip()
    if not key:
        return _blank_status(
            "hubcap", "no_key", "No Hubcap API key configured"
        )

    headers = {"Authorization": f"Bearer {key}"}
    try:
        resp = httpx.get(
            f"{HUBCAP_BASE}/user/stats",
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
    except httpx.TimeoutException:
        return _http_error_status(
            "hubcap", "network_error", "Hubcap API timed out"
        )
    except httpx.RequestError as exc:
        logger.debug("Hubcap stats request failed: %s", exc)
        return _http_error_status(
            "hubcap", "network_error", "Cannot reach Hubcap API"
        )

    if resp.status_code in (401, 403):
        return _http_error_status(
            "hubcap",
            "invalid_key",
            "Hubcap API key is invalid or expired",
        )
    if resp.status_code == 429:
        detail = ""
        try:
            detail = str(resp.json().get("detail") or resp.json().get("error") or "")
        except Exception:
            pass
        return _http_error_status(
            "hubcap",
            "rate_limited",
            detail or "Hubcap is rate-limiting requests",
        )
    if resp.status_code != 200:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                detail = str(body.get("detail") or body.get("message") or "")
        except Exception:
            detail = ""
        return _http_error_status(
            "hubcap",
            f"http_{resp.status_code}",
            detail or f"Hubcap returned HTTP {resp.status_code}",
        )

    try:
        data = resp.json()
    except Exception:
        return _http_error_status(
            "hubcap", "bad_response", "Hubcap returned an invalid stats response"
        )
    if not isinstance(data, dict):
        return _http_error_status(
            "hubcap", "bad_response", "Hubcap returned an unexpected stats response"
        )

    usage = _as_int(data.get("daily_usage"))
    role_limit = _as_int(data.get("role_daily_limit"))
    custom_limit = _as_int(data.get("custom_api_limit"))
    using_custom = bool(data.get("using_custom_api_limit"))
    reported_limit = _as_int(data.get("daily_limit"))

    # Effective daily limit: a custom API limit overrides the role default;
    # otherwise prefer the server-computed daily_limit and fall back to the
    # role limit for older responses.
    limit = None
    if using_custom and custom_limit is not None:
        limit = custom_limit
    elif reported_limit is not None:
        limit = reported_limit
    elif role_limit is not None:
        limit = role_limit

    remaining: int | None = None
    if usage is not None and limit is not None:
        remaining = max(limit - usage, 0)

    can_make = data.get("can_make_requests")
    if isinstance(can_make, bool):
        can_request = can_make
        if remaining is not None:
            can_request = can_request and remaining > 0
    else:
        can_request = remaining is None or remaining > 0

    tier = "custom" if using_custom else "standard"
    if using_custom and custom_limit is None:
        tier = "custom"

    username = str(data.get("username") or "")
    expires_at = data.get("api_key_expires_at")
    if expires_at is not None:
        expires_at = str(expires_at)

    status = _blank_status("hubcap", "quota_loaded")
    status.update(
        {
            "ok": True,
            "configured": True,
            "key_valid": True,
            "tier": tier,
            "username": username,
            "daily_usage": usage,
            "daily_limit": limit,
            "remaining": remaining,
            "can_make_requests": can_request,
            "resets_at": _next_utc_midnight(),
            "expires_at": expires_at,
            "daily_usage_count": _as_int(data.get("api_key_usage_count")),
            "role_daily_limit": role_limit,
            "custom_api_limit": custom_limit,
            "using_custom_api_limit": using_custom,
            "message": (
                f"{remaining}/{limit} left today"
                if remaining is not None and limit is not None
                else "Hubcap key valid"
            ),
        }
    )
    return status


def verify_ryuu_key(
    api_key: str | None = None,
    *,
    timeout: float = _NETWORK_TIMEOUT,
) -> dict[str, Any]:
    """Validate a Ryuu auth key and return account tier metadata."""
    key = (api_key or "").strip()
    if not key:
        return _blank_status("ryuu", "no_key", "No Ryuu API key configured")

    try:
        resp = _ryuu_http.post(
            f"{RYUU_BASE}/api/verify_auth_key",
            json_body={"auth_key": key},
            headers={"User-Agent": "SteaMidra"},
            timeout=timeout,
            follow_redirects=True,
        )
    except httpx.TimeoutException:
        return _http_error_status("ryuu", "network_error", "Ryuu API timed out")
    except httpx.RequestError as exc:
        logger.debug("Ryuu verify request failed: %s", exc)
        return _http_error_status("ryuu", "network_error", "Cannot reach Ryuu API")

    final_url = str(getattr(resp, "url", "") or "").lower()
    if resp.status_code in (401, 403) or "/login" in final_url:
        return _http_error_status(
            "ryuu", "invalid_key", "Ryuu auth key is invalid"
        )
    if resp.status_code == 429:
        return _http_error_status(
            "ryuu", "rate_limited", "Ryuu is rate-limiting requests"
        )
    if resp.status_code != 200:
        return _http_error_status(
            "ryuu",
            f"http_{resp.status_code}",
            f"Ryuu verify returned HTTP {resp.status_code}",
        )

    try:
        data = resp.json()
    except Exception:
        return _http_error_status(
            "ryuu", "bad_response", "Ryuu returned an invalid verify response"
        )
    if not isinstance(data, dict):
        return _http_error_status(
            "ryuu", "bad_response", "Ryuu returned an unexpected verify response"
        )

    if data.get("success") is False or data.get("valid") is False:
        return _http_error_status(
            "ryuu", "invalid_key", "Ryuu auth key is invalid"
        )
    if data.get("ok") is False and not data.get("username") and not data.get("premium"):
        return _http_error_status(
            "ryuu", "invalid_key", "Ryuu auth key is invalid"
        )

    premium = bool(data.get("premium"))
    reseller = bool(data.get("reseller"))
    role = str(data.get("role") or "").lower()
    if not reseller and role in ("reseller", "seller"):
        reseller = True
    if premium:
        tier = "premium"
    elif reseller:
        tier = "reseller"
    else:
        tier = "free"

    username = str(data.get("username") or data.get("name") or "")
    user_id = _extract_ryuu_user_id(data)
    has_positive = bool(
        username
        or premium
        or reseller
        or user_id
        or data.get("success") is True
        or data.get("valid") is True
    )
    if not has_positive:
        return _http_error_status(
            "ryuu", "invalid_key", "Ryuu auth key is invalid"
        )
    explicit_limit = _first_int(
        data,
        (
            "daily_limit",
            "usage_limit",
            "download_limit",
            "max_downloads",
            "max_daily",
            "limit",
            "quota",
            "total_limit",
        ),
    )
    explicit_remaining = _first_int(
        data,
        ("downloads_remaining", "remaining", "remaining_downloads", "left"),
    )
    explicit_usage = _first_int(
        data, ("daily_usage", "downloads_today", "usage", "used")
    )

    # Premium removes the daily limit entirely. Some API responses still
    # echo a numeric default limit, so ignore limit fields for premium keys.
    if tier == "premium":
        explicit_limit = None
        explicit_remaining = None

    status = _blank_status("ryuu", "key_valid")
    status.update(
        {
            "ok": True,
            "configured": True,
            "key_valid": True,
            "tier": tier,
            "username": username,
            "user_id": user_id,
            "premium": premium,
            "reseller": reseller,
            "daily_usage": explicit_usage,
            "daily_limit": explicit_limit,
            "remaining": explicit_remaining,
            "can_make_requests": True,
            "message": (
                "Ryuu Premium — unlimited downloads"
                if tier == "premium"
                else f"Ryuu {tier} key valid"
            ),
        }
    )
    return status


def _extract_ryuu_user_id(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    candidates: list[Any] = [
        data.get("user_id"),
        data.get("userId"),
        data.get("id"),
        data.get("discord_id"),
        data.get("discordId"),
    ]
    for nested_key in ("user", "account", "data"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            candidates.extend(
                [
                    nested.get("user_id"),
                    nested.get("userId"),
                    nested.get("id"),
                    nested.get("discord_id"),
                ]
            )
    for candidate in candidates:
        if candidate is None:
            continue
        text = str(candidate).strip()
        if text:
            return text
    return None


def get_ryuu_quota(
    api_key: str | None = None,
    *,
    timeout: float = _NETWORK_TIMEOUT,
    verified: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a Ryuu key and fetch today's download usage/remaining quota."""
    status = dict(verified) if verified else verify_ryuu_key(api_key, timeout=timeout)
    if not status.get("ok"):
        return status

    tier = status.get("tier") or "free"
    if tier == "premium":
        # Premium accounts are unlimited; do not report a finite daily quota.
        status.update(
            {
                "daily_usage": None,
                "daily_limit": None,
                "remaining": None,
                "can_make_requests": True,
                "resets_at": None,
                "quota_loaded": True,
                "checked_at": time.time(),
                "message": "Ryuu Premium — unlimited downloads",
            }
        )
        return status

    limit = _as_int(status.get("daily_limit"))
    if limit is None and tier == "free":
        limit = RYUU_FREE_DAILY_LIMIT

    user_id = status.get("user_id")
    usage = _as_int(status.get("daily_usage"))
    remaining = _as_int(status.get("remaining"))
    resets_at = None

    if user_id:
        try:
            resp = _ryuu_http.get(
                f"{RYUU_BASE}/api/download_count/{_urlquote(str(user_id), safe='')}",
                headers={"User-Agent": "SteaMidra"},
                timeout=timeout,
                follow_redirects=True,
            )
        except Exception as exc:
            logger.debug("Ryuu download_count request failed: %s", exc)
            resp = None

        if resp is not None and resp.status_code == 200:
            try:
                count_data = resp.json()
            except Exception:
                count_data = None
            if isinstance(count_data, dict):
                count_usage = _first_int(
                    count_data,
                    ("count", "daily_usage", "usage", "used", "downloads_today"),
                )
                if count_usage is not None:
                    usage = count_usage
                count_limit = _first_int(
                    count_data,
                    (
                        "daily_limit",
                        "limit",
                        "usage_limit",
                        "download_limit",
                        "max_daily",
                        "quota",
                    ),
                )
                if count_limit is not None:
                    limit = count_limit
                direct_remaining = _first_int(
                    count_data,
                    ("downloads_remaining", "remaining", "left"),
                )
                if direct_remaining is not None:
                    remaining = direct_remaining
                resets_at = _resets_from_seconds(count_data)
                # Some deployments report the tier/max along with the count.
                if not status.get("user_id") and user_id:
                    status["user_id"] = user_id
        elif resp is not None and resp.status_code == 429:
            status.update(
                {
                    "ok": False,
                    "code": "rate_limited",
                    "message": "Ryuu is rate-limiting requests",
                    "can_make_requests": False,
                }
            )
            status["checked_at"] = time.time()
            return status

    if remaining is None and usage is not None and limit is not None:
        remaining = max(limit - usage, 0)
    if limit is None and tier == "free":
        limit = RYUU_FREE_DAILY_LIMIT
        if usage is not None:
            remaining = max(limit - usage, 0)

    # Premium removes the daily limit. Reseller/free limits are honoured when
    # the API reports one; otherwise only the known free cap is enforced.
    if remaining is not None:
        can_request = remaining > 0
    else:
        can_request = True
    if resets_at is None:
        resets_at = _next_utc_midnight()

    if remaining is not None and limit is not None:
        message = f"{remaining}/{limit} left today"
    elif usage is not None:
        message = f"{usage} downloaded today ({tier})"
    elif tier == "premium":
        message = "Ryuu Premium (no daily limit)"
    elif tier == "reseller":
        message = "Ryuu Reseller key valid"
    else:
        message = "Ryuu key valid"

    status.update(
        {
            "ok": True,
            "configured": True,
            "key_valid": True,
            "tier": tier,
            "daily_usage": usage,
            "daily_limit": limit,
            "remaining": remaining,
            "can_make_requests": can_request,
            "resets_at": resets_at,
            "checked_at": time.time(),
            "quota_loaded": usage is not None or limit is not None or tier != "free",
            "message": message,
        }
    )
    return status


def _keys_fingerprint(hubcap_key: str, ryuu_key: str, ryuu_api_key: str) -> str:
    # Hash so raw keys are never stored in cache metadata or logs.
    import hashlib

    h = hashlib.sha256()
    for part in (hubcap_key or "", ryuu_key or "", ryuu_api_key or ""):
        h.update(part.encode("utf-8", errors="ignore"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def _settings_keys() -> tuple[str, str, str]:
    try:
        from sff.core.storage.settings import get_setting
        from sff.core.structs import Settings

        hubcap = (get_setting(Settings.HUBCAP_KEY) or "").strip()
        ryuu = (get_setting(Settings.RYUU_KEY) or "").strip()
        ryuu_api = (get_setting(Settings.RYUU_API_KEY) or "").strip()
        return hubcap, ryuu, ryuu_api
    except Exception:
        return "", "", ""


def _select_ryuu_status(
    premium_key: str, reseller_key: str, *, timeout: float
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Verify every configured Ryuu key and pick the best usable one.

    Returns ``(primary_status, all_statuses)``.  ``all_statuses`` carries
    metadata only (never raw keys) for diagnostics and fallback decisions.
    """
    entries: list[tuple[str, dict[str, Any]]] = []
    if premium_key:
        entries.append(
            ("premium", get_ryuu_quota(premium_key, timeout=timeout))
        )
    if reseller_key and reseller_key != premium_key:
        entries.append(("key", get_ryuu_quota(reseller_key, timeout=timeout)))

    if not entries:
        return (
            _blank_status("ryuu", "no_key", "No Ryuu API key configured"),
            [],
        )

    rank = {"premium": 3, "reseller": 2, "free": 1, "": 0}
    scored = []
    for slot, status in entries:
        status = dict(status)
        status["slot"] = slot
        usable = bool(status.get("ok") and status.get("can_make_requests"))
        remaining = status.get("remaining")
        scored.append(
            (
                1 if usable else 0,
                rank.get(str(status.get("tier") or ""), 0),
                10**9 if remaining is None else remaining,
                status,
            )
        )
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    primary = dict(scored[0][3])
    # Preserve the most useful error if no key worked.
    if not primary.get("ok") or not primary.get("can_make_requests"):
        for _u, _r, _rem, candidate in scored:
            if candidate.get("ok") and candidate.get("can_make_requests"):
                primary = dict(candidate)
                break
    safe_entries = []
    for _slot, status in entries:
        safe = dict(status)
        safe.pop("raw_key", None)
        safe_entries.append(safe)
    primary["keys"] = [
        {
            "slot": s.get("slot", ""),
            "ok": s.get("ok"),
            "key_valid": s.get("key_valid"),
            "tier": s.get("tier", ""),
            "daily_usage": s.get("daily_usage"),
            "daily_limit": s.get("daily_limit"),
            "remaining": s.get("remaining"),
            "can_make_requests": s.get("can_make_requests"),
            "message": s.get("message", ""),
        }
        for s in safe_entries
    ]
    return primary, safe_entries


def get_provider_status(
    *,
    force: bool = False,
    hubcap_key: str | None = None,
    ryuu_key: str | None = None,
    ryuu_api_key: str | None = None,
    timeout: float = _NETWORK_TIMEOUT,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Return cached Hubcap + Ryuu quota statuses.

    If keys are not passed explicitly they are read from SteaMidra settings.
    Changing either key invalidates the cache automatically.
    """
    explicit_keys = (
        hubcap_key is not None or ryuu_key is not None or ryuu_api_key is not None
    )
    if explicit_keys:
        hk = (hubcap_key or "").strip()
        rk = (ryuu_key or "").strip()
        ra = (ryuu_api_key or "").strip()
    else:
        hk, rk, ra = _settings_keys()
    fingerprint = _keys_fingerprint(hk, rk, ra)

    now = time.time()
    if not force:
        with _cache_lock:
            same_keys = (
                _cache["fingerprint"] == fingerprint
                and _cache["hubcap"] is not None
                and _cache["ryuu"] is not None
            )
            fresh = (
                same_keys
                and _cache["revision"] == _revision
                and now - float(_cache["ts"]) < _STATUS_TTL
            )
            # Provider ordering for a download/add only needs availability;
            # after an import bumps the quota revision, don't block the next
            # add on another synchronous quota round trip while the
            # background service worker refreshes it.
            usable_stale = (
                allow_stale
                and same_keys
                and (now - float(_cache["ts"])) < 600.0
            )
            if fresh or usable_stale:
                return {
                    "hubcap": dict(_cache["hubcap"]),
                    "ryuu": dict(_cache["ryuu"]),
                    "cached": True,
                    "stale": bool(usable_stale and not fresh),
                    "checked_at": _cache["ts"],
                }

    hubcap_status = get_hubcap_status(hk, timeout=timeout) if hk else _blank_status(
        "hubcap", "no_key", "No Hubcap API key configured"
    )
    ryuu_status, ryuu_entries = _select_ryuu_status(ra, rk, timeout=timeout)
    hubcap_status["checked_at"] = time.time()
    ryuu_status["checked_at"] = time.time()
    check_ts = time.time()

    with _cache_lock:
        _cache.update(
            {
                "fingerprint": fingerprint,
                "revision": _revision,
                "ts": check_ts,
                "hubcap": dict(hubcap_status),
                "ryuu": dict(ryuu_status),
            }
        )

    return {
        "hubcap": hubcap_status,
        "ryuu": ryuu_status,
        "cached": False,
        "checked_at": check_ts,
    }


def invalidate_cache() -> None:
    global _revision
    with _cache_lock:
        _revision += 1
        _cache["ts"] = 0.0
        _cache["revision"] = -1


def provider_available(status: dict[str, Any] | None) -> bool:
    """Whether a provider status is usable right now.

    Network errors / unknown states are treated as unavailable so an auto
    fallback does not stall on a dead upstream.  Explicit provider requests
    can still attempt the provider directly.
    """
    if not status:
        return False
    if status.get("provider") == "oureveryday":
        return True
    return bool(
        status.get("ok")
        and status.get("key_valid", True)
        and status.get("can_make_requests")
    )


def resolve_provider_order(
    preferred: str | None = None,
    *,
    force: bool = False,
    include_free: bool = True,
    status: dict[str, Any] | None = None,
) -> list[str]:
    """Return provider names in fallback order.

    Tiers:
      1. The explicitly preferred provider (``hubcap`` or ``ryuu``) when set
         and currently usable.
      2. The other keyed provider (Hubcap <-> Ryuu) when usable.
      3. ``oureveryday`` as the keyless fallback tier.

    Unusable providers (missing/invalid keys, exhausted quota, unreachable)
    are skipped so the next tier is actually used.
    """
    pref = (preferred or "auto").strip().lower()
    if pref in ("", "default", "fastest"):
        pref = "auto"
    if pref not in ("auto", "hubcap", "ryuu", "oureveryday", "depotbox", "local"):
        pref = "auto"

    if status is None:
        status = get_provider_status(force=force, allow_stale=not force)
    hubcap = status.get("hubcap") or {}
    ryuu = status.get("ryuu") or {}

    available = {
        "hubcap": provider_available(hubcap),
        "ryuu": provider_available(ryuu),
        "oureveryday": True,
    }

    if pref == "auto":
        # Ryuu Premium is unlimited, so prefer it first when available;
        # otherwise use Hubcap before the other Ryuu tier.
        ryuu_premium = bool(
            ryuu.get("ok")
            and ryuu.get("tier") == "premium"
            and ryuu.get("can_make_requests")
        )
        candidates = ["ryuu", "hubcap"] if ryuu_premium else ["hubcap", "ryuu"]
    elif pref in ("hubcap", "ryuu"):
        candidates = [pref, "ryuu" if pref == "hubcap" else "hubcap"]
    else:
        candidates = [pref]
        if pref not in ("hubcap", "ryuu"):
            candidates.extend(["hubcap", "ryuu"])

    order: list[str] = []
    for name in candidates:
        if name not in order and available.get(name, False):
            order.append(name)
    if include_free and pref != "local" and "oureveryday" not in order:
        order.append("oureveryday")
    if not order and include_free:
        order.append("oureveryday")
    return order


def format_status_summary(status: dict[str, Any]) -> str:
    """Short human-readable status label for UI display."""
    name = str(status.get("provider") or "").title()
    if not status.get("configured"):
        return f"{name}: no key"
    if not status.get("ok"):
        return f"{name}: {status.get('message') or status.get('code') or 'unavailable'}"
    remaining = status.get("remaining")
    limit = status.get("daily_limit")
    if remaining is not None and limit is not None:
        return f"{name}: {remaining}/{limit} left"
    if status.get("tier"):
        return f"{name}: {status.get('tier')}"
    return f"{name}: ready"
