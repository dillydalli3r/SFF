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

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import httpx
import json

from sff.network.http_utils import get_request
from sff.core.strings import VERSION

logger = logging.getLogger(__name__)

# Hardcoded to ensure updates always fetch from https://github.com/Midrags/SFF/releases


def _parse_version(tag):
    # Strip leading 'v' if present (e.g. v4.5.0)
    s = tag.strip().lstrip("vV")
    parts = re.split(r"[.\-]", s)
    out = []
    for p in parts:
        try:
            out.append(int(p))
        except ValueError:
            break
    return tuple(out)


def is_newer_version(remote_tag, current):
    r = _parse_version(remote_tag)
    c = _parse_version(current)
    # Pad with zeros so (4, 5) compares equal to (4, 5, 0)
    n = max(len(r), len(c))
    r = r + (0,) * (n - len(r))
    c = c + (0,) * (n - len(c))
    return r > c


class Updater:

    _LATEST_URL = "https://api.github.com/repos/dillydalli3r/SFF/releases/latest"
    _RELEASES_URL = "https://api.github.com/repos/dillydalli3r/SFF/releases"
    _HEADERS = {"Accept": "application/vnd.github.v3+json", "User-Agent": "SteaMidra-Updater"}

    @staticmethod
    def _get_json(url):
        try:
            return asyncio.run(
                get_request(
                    url,
                    "json",
                    timeout=10,
                    headers=Updater._HEADERS,
                )
            )
        except Exception as exc:
            logger.debug("updater: GitHub request failed for %s: %s", url, exc)
            return None

    @staticmethod
    def get_latest_stable():
        resp = Updater._get_json(Updater._LATEST_URL)
        if isinstance(resp, dict):
            return resp
        # Fallback: /releases/latest can 404 if latest is draft; fetch list and take first non-draft
        list_resp = Updater._get_json(Updater._RELEASES_URL)
        if not isinstance(list_resp, list):
            return None
        for release in list_resp:
            if not isinstance(release, dict):
                continue
            if release.get("draft") is True or release.get("prerelease") is True:
                continue
            return release
        return None

    @staticmethod
    def get_latest_prerelease():
        url = Updater._RELEASES_URL
        while True:
            resp = httpx.get(url, headers=Updater._HEADERS, timeout=30.0)
            releases = json.loads(resp.text)
            for release in releases:
                tag = release.get("tag_name")
                if tag and is_newer_version(tag, VERSION) and release.get("prerelease") is True:
                    return release
            if "next" in resp.links:
                url = resp.links["next"]["url"]
            else:
                break
        return None

    @staticmethod
    def update_available():
        release = Updater.get_latest_stable()
        if not release:
            return False, None
        remote_tag = release.get("tag_name") or ""
        if not is_newer_version(remote_tag, VERSION):
            return False, release
        return True, release

    @staticmethod
    def fetch_release_notes(version):
        # Hits the GitHub release-by-tag endpoint for the rendered Markdown
        # body. Used by the A9 startup self-update dialog. Never raises;
        # any HTTP/JSON failure must come back as "" so startup keeps moving.
        if not version:
            return ""
        url = f"https://api.github.com/repos/dillydalli3r/SFF/releases/tags/{version}"
        resp = Updater._get_json(url)
        if not isinstance(resp, dict):
            return ""
        body = resp.get("body")
        return body if isinstance(body, str) else ""


# Module-level convenience for the A9 startup hook.
def fetch_release_notes(version):
    return Updater.fetch_release_notes(version)


def select_update_asset(release, os_type=None):
    """Pick the best release asset for this platform/build.

    Returns ``(download_url, asset_name)`` or ``(None, None)``.
    """
    if not isinstance(release, dict):
        return None, None
    assets = release.get("assets") or []
    platform = str(os_type or sys.platform or "").lower()
    usable = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name and url:
            usable.append((name, url))

    if platform.startswith("win"):
        for name, url in usable:
            low = name.lower()
            if "windows" in low and low.endswith(".zip"):
                return url, name
        return None, None

    if platform.startswith("linux"):
        # A running AppImage can atomically replace itself on disk; prefer
        # that over extracting the installer zip when it is writable.
        appimage = os.environ.get("APPIMAGE", "")
        if appimage:
            try:
                app_dir = Path(appimage).resolve().parent
                writable = os.access(str(app_dir), os.W_OK)
            except Exception:
                writable = False
            if writable:
                for name, url in usable:
                    if name.lower().endswith(".appimage"):
                        return url, name
        for name, url in usable:
            low = name.lower()
            if "linux" in low and low.endswith(".zip"):
                return url, name
        for name, url in usable:
            if name.lower().endswith(".appimage"):
                return url, name
        return None, None

    return None, None


def _emit_update_progress(progress_cb, status, progress=None, message=""):
    if progress_cb is None:
        return
    payload = {"task": "app_update", "status": status, "message": message}
    if progress is not None:
        payload["progress"] = progress
    try:
        progress_cb(payload)
    except Exception:
        pass


def _download_update_file(url, dest, progress_cb=None):
    """Download *url* to *dest* with progress updates. Returns (ok, error)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with httpx.stream(
            "GET",
            url,
            follow_redirects=True,
            timeout=httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=30.0),
            headers={"User-Agent": "SteaMidra-Updater"},
        ) as resp:
            resp.raise_for_status()
            try:
                total = int(resp.headers.get("Content-Length", "0") or 0)
            except (TypeError, ValueError):
                total = 0
            got = 0
            last_emit = 0.0
            _emit_update_progress(progress_cb, "downloading", 0, "Downloading update…")
            with dest.open("wb") as f:
                for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    f.write(chunk)
                    got += len(chunk)
                    if total > 0:
                        pct = int(min(99, got * 100 / total))
                        now = time.monotonic()
                        if now - last_emit >= 0.2:
                            _emit_update_progress(
                                progress_cb, "downloading", pct,
                                f"Downloading update… {pct}%",
                            )
                            last_emit = now
            _emit_update_progress(progress_cb, "downloading", 100, "Downloading update… 100%")
        if dest.stat().st_size <= 0:
            return False, "Downloaded update file is empty"
        return True, ""
    except Exception as exc:
        logger.warning("update download failed: %s", exc)
        return False, f"Download failed: {exc}"


def _extract_update_zip(zip_path, dest_dir, progress_cb=None):
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        _emit_update_progress(progress_cb, "installing", None, "Extracting update…")
        with zipfile.ZipFile(zip_path) as zf:
            from sff.zip import safe_extract_zip
            safe_extract_zip(zf, dest)
        entries = list(dest.iterdir())
        if len(entries) == 1 and entries[0].is_dir():
            inner = entries[0]
            for entry in list(inner.iterdir()):
                target = dest / entry.name
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        target.unlink(missing_ok=True)
                shutil.move(str(entry), str(target))
            try:
                inner.rmdir()
            except OSError:
                pass
        return True, ""
    except Exception as exc:
        logger.warning("update extraction failed: %s", exc)
        return False, f"Could not extract update package: {exc}"


def _clean_env_for_child():
    env = os.environ.copy()
    for key in (
        "LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONHOME", "PYTHONPATH",
        "QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "APPIMAGE", "APPDIR",
        "OWD", "ARGV0", "APPIMAGE_UUID",
    ):
        env.pop(key, None)
    return env


def _apply_windows_update(asset_path, workdir, progress_cb=None):
    app_dir = Path(sys.executable).resolve().parent
    exe_name = Path(sys.executable).name
    extracted = workdir / "tmp_update"
    ok, err = _extract_update_zip(asset_path, extracted, progress_cb)
    if not ok:
        return {"ok": False, "message": err}
    if not any(p.is_file() and p.suffix.lower() == ".exe" for p in extracted.iterdir()):
        return {"ok": False, "message": "Update package did not contain an executable"}
    convert = subprocess.list2cmdline
    internal_dir = str(app_dir / "_internal")
    updater_bat = app_dir / "tmp_updater.bat"
    try:
        updater_bat.write_text(
            "@echo off\n"
            "timeout /t 2 /nobreak >nul\n"
            f"taskkill /F /PID {os.getpid()} >nul 2>&1\n"
            "rmdir /s /q " + convert([internal_dir]) + " >nul 2>&1\n"
            "robocopy " + convert([str(extracted), str(app_dir)]) + " /E /IS /IT >nul 2>&1\n"
            "if %errorlevel% GEQ 8 (\n"
            "  echo Robocopy error! Update may be incomplete. Check your SteaMidra folder.\n"
            "  pause\n"
            "  goto :end\n"
            ")\n"
            "rmdir /s /q " + convert([str(workdir)]) + " >nul 2>&1\n"
            "start \"\" " + convert([str(app_dir / exe_name)]) + "\n"
            ":end\n"
            "(goto) 2>nul & del \"%~f0\"\n",
            encoding="utf-8",
        )
        _emit_update_progress(progress_cb, "installing", None, "Installing update…")
        _BREAKAWAY = 0x01000000
        subprocess.Popen(
            ["cmd", "/c", str(updater_bat)],
            creationflags=subprocess.DETACHED_PROCESS | _BREAKAWAY,
            cwd=str(app_dir),
        )
    except Exception as exc:
        return {"ok": False, "message": f"Could not start updater: {exc}"}
    return {
        "ok": True,
        "restarting": True,
        "message": "Update will apply and SteaMidra will restart.",
    }


def _apply_linux_appimage_update(appimage_path, asset_path, progress_cb=None):
    target = Path(appimage_path)
    try:
        target = target.resolve()
    except Exception:
        target = Path(os.path.abspath(str(target)))
    new_path = target.with_name(f".{target.name}.update-{os.getpid()}")
    try:
        shutil.copyfile(asset_path, new_path)
        new_path.chmod(0o755)
    except Exception as exc:
        try:
            new_path.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": False, "message": f"Could not stage new AppImage: {exc}"}
    try:
        fd, script_name = tempfile.mkstemp(prefix="steamidra_update_", suffix=".sh")
        os.close(fd)
        script = Path(script_name)
        script.write_text(
            "#!/bin/sh\n"
            "sleep 1\n"
            "mv -f " + shlex_quote(str(new_path)) + " " + shlex_quote(str(target)) + " || exit 1\n"
            "chmod +x " + shlex_quote(str(target)) + " 2>/dev/null || true\n"
            "rm -f \"$0\"\n"
            + shlex_quote(str(target)) + " >/dev/null 2>&1 &\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        _emit_update_progress(progress_cb, "installing", None, "Installing update…")
        subprocess.Popen(
            ["/bin/sh", str(script)],
            cwd=str(target.parent),
            env=_clean_env_for_child(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        try:
            new_path.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": False, "message": f"Could not start update helper: {exc}"}
    return {
        "ok": True,
        "restarting": True,
        "message": "Update will apply and SteaMidra will restart.",
    }


def shlex_quote(value):
    import shlex
    return shlex.quote(str(value))


def _apply_linux_installer_update(asset_path, workdir, progress_cb=None):
    extracted = workdir / "tmp_update"
    ok, err = _extract_update_zip(asset_path, extracted, progress_cb)
    if not ok:
        return {"ok": False, "message": err}
    script_candidates = list(extracted.rglob("steamidra_install.sh"))
    if not script_candidates:
        return {"ok": False, "message": "steamidra_install.sh missing from update package"}
    install_script = script_candidates[0]
    install_root = install_script.parent
    try:
        install_script.chmod(0o755)
        fd, runner_name = tempfile.mkstemp(prefix="steamidra_installer_", suffix=".sh")
        os.close(fd)
        runner = Path(runner_name)
        log_path = workdir / "install.log"
        runner.write_text(
            "#!/bin/sh\n"
            "sleep 1\n"
            "cd " + shlex_quote(str(install_root)) + " || exit 1\n"
            "if bash " + shlex_quote(str(install_script)) + " >" + shlex_quote(str(log_path)) + " 2>&1; then\n"
            "  rm -rf " + shlex_quote(str(workdir)) + " 2>/dev/null || true\n"
            "  rm -f \"$0\"\n"
            "  APP=\"$HOME/.local/share/SteaMidra/SteaMidra.AppImage\"\n"
            "  if [ -f \"$APP\" ]; then chmod +x \"$APP\" 2>/dev/null || true; \"$APP\" >/dev/null 2>&1 & fi\n"
            "else\n"
            "  if command -v notify-send >/dev/null 2>&1; then "
            "notify-send -u critical 'SteaMidra Update Failed' " + shlex_quote("See " + str(log_path)) + " 2>/dev/null; fi\n"
            "  rm -f \"$0\"\n"
            "fi\n",
            encoding="utf-8",
        )
        runner.chmod(0o700)
        _emit_update_progress(progress_cb, "installing", None, "Installing update…")
        subprocess.Popen(
            ["/bin/sh", str(runner)],
            cwd=str(install_root),
            env=_clean_env_for_child(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return {"ok": False, "message": f"Could not start Linux installer: {exc}"}
    return {
        "ok": True,
        "restarting": True,
        "message": "Update installer launched. SteaMidra will close and restart.",
    }


def apply_update(release, progress_cb=None, *, os_type=None):
    """Download and stage a release update for this platform.

    Returns a dict ``{ok, message, restarting?, manual?, release_url?}``.
    The caller should exit the process promptly when ``restarting`` is true so
    the detached updater can replace files cleanly.
    """
    if not isinstance(release, dict):
        return {"ok": False, "message": "No release information available"}
    release_url = str(release.get("html_url") or "https://github.com/dillydalli3r/SFF/releases/latest")
    if not getattr(sys, "frozen", False):
        return {
            "ok": False,
            "manual": True,
            "release_url": release_url,
            "message": (
                "Automatic updates are only available for packaged builds. "
                "Download the latest release from GitHub."
            ),
        }
    url, asset_name = select_update_asset(release, os_type=os_type)
    if not url:
        return {
            "ok": False,
            "manual": True,
            "release_url": release_url,
            "message": "No update package is available for this platform. Download it from the release page.",
        }
    platform = str(os_type or sys.platform or "").lower()
    workdir = Path(tempfile.mkdtemp(prefix="steamidra_update_"))

    def _done(result, keep_workdir=False):
        if not keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        return result

    try:
        if platform.startswith("linux"):
            appimage = os.environ.get("APPIMAGE", "")
            if appimage and asset_name.lower().endswith(".appimage"):
                dest = workdir / asset_name
                ok, err = _download_update_file(url, dest, progress_cb)
                if not ok:
                    return _done({"ok": False, "message": err})
                result = _apply_linux_appimage_update(appimage, dest, progress_cb)
                return _done(result)
            dest = workdir / (asset_name or "update.zip")
            ok, err = _download_update_file(url, dest, progress_cb)
            if not ok:
                return _done({"ok": False, "message": err})
            result = _apply_linux_installer_update(dest, workdir, progress_cb)
            return _done(result, keep_workdir=bool(result.get("restarting")))

        if platform.startswith("win"):
            dest = workdir / (asset_name or "update.zip")
            ok, err = _download_update_file(url, dest, progress_cb)
            if not ok:
                return _done({"ok": False, "message": err})
            result = _apply_windows_update(dest, workdir, progress_cb)
            return _done(result, keep_workdir=bool(result.get("restarting")))

        return _done({
            "ok": False,
            "manual": True,
            "release_url": release_url,
            "message": "Automatic updates are not supported on this platform.",
        })
    except Exception as exc:
        logger.exception("apply_update failed: %s", exc)
        return _done({"ok": False, "message": f"Update failed: {exc}"})
