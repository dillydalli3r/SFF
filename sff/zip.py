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

from io import BytesIO
import zipfile
from pathlib import Path

from colorama import Fore, Style
from typing import Literal, Union, overload


@overload
def read_lua_from_zip(path): ...


@overload
def read_lua_from_zip(
    path: Union[Path, BytesIO], decode: Literal[True]
): ...


@overload
def read_lua_from_zip(
    path: Union[Path, BytesIO], decode: Literal[False]
): ...


def _decode_lua_bytes(data: bytes) -> str:
    """Decode Lua files the same way SteamTools/LumaCore tolerate them.

    Real-world Lua packs are not always strict UTF-8 (Windows-1252 comments,
    UTF-8 BOM, old ANSI exports). A strict decode used to make an otherwise
    valid archive look like it had no Lua at all.
    """
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, AttributeError):
            continue
    return data.decode("utf-8", errors="replace")


def _archive_member_basename(name: str) -> str:
    # Archives created on Windows can contain backslash separators. On Linux
    # Path("folder\\123.lua").name would keep the whole string.
    return str(name).replace("\\", "/").rsplit("/", 1)[-1]


def _pick_lua_member(candidates: list[tuple[str, bytes]], archive_path) -> tuple[str, bytes] | None:
    """Pick the main .lua member when an archive contains more than one.

    Prefer a member whose filename starts with the archive's numeric App ID
    (3948120.zip -> 3948120.lua), then the first numeric .lua, then the first
    .lua member. This keeps packs that bundle a DLC/helper lua usable.
    """
    if not candidates:
        return None
    archive_stem = ""
    try:
        archive_stem = Path(str(archive_path)).stem if isinstance(archive_path, (str, Path)) else ""
    except Exception:
        archive_stem = ""
    import re
    m = re.match(r"^(\d+)", archive_stem or "")
    archive_hint = m.group(1) if m else ""
    if archive_hint:
        for name, data in candidates:
            base = _archive_member_basename(name)
            if Path(base).stem == archive_hint:
                return name, data
        for name, data in candidates:
            base = _archive_member_basename(name)
            if base.startswith(archive_hint):
                return name, data
    for name, data in candidates:
        base = _archive_member_basename(name)
        if Path(base).stem.isdigit():
            return name, data
    return candidates[0]


def read_lua_bundle_from_archive(
    path: Union[Path, BytesIO],
    decode = True,
    depotcache = None,
):
    """Read a Lua file from a ZIP/RAR/7z archive.

    Returns ``(lua_contents, lua_member_name)``. ``lua_member_name`` is the
    member basename (e.g. ``3948120.lua``) so callers can feed the App ID hint
    to the Lua parser even when the archive was renamed or staged under a
    temporary filename. Also extracts any .manifest files found in the ZIP
    into depotcache (when provided) and the canonical staging dir.

    Having manifests in depotcache before Steam starts the download is the
    key fix for the 'no internet connection' error during downloads.
    """
    lua_candidates: list[tuple[str, bytes]] = []
    seen_manifests: set[str] = set()

    def _handle_member(name, data):
        lower = str(name).lower()
        if lower.endswith(".lua"):
            filename = _archive_member_basename(name)
            print(f".lua found in archive: {name}")
            lua_candidates.append((filename, data))
        elif lower.endswith(".manifest"):
            filename = _archive_member_basename(name)
            if filename in seen_manifests:
                return
            seen_manifests.add(filename)
            from sff.core.utils import manifests_staging_dir
            manifests_dir = manifests_staging_dir()
            (manifests_dir / filename).write_bytes(data)
            if depotcache is not None:
                depotcache.mkdir(parents=True, exist_ok=True)
                dest = depotcache / filename
                already = dest.exists()
                dest.write_bytes(data)
                print(
                    Fore.GREEN
                    + f"  Manifest {'refreshed in' if already else 'seeded to'} depotcache: {filename}"
                    + Style.RESET_ALL
                )
            else:
                print(f"Manifest found in archive: {filename}")

    try:
        suffix = Path(path).suffix.lower() if isinstance(path, (str, Path)) else ".zip"
        if suffix == ".7z":
            import py7zr
            with py7zr.SevenZipFile(path, mode="r") as archive:
                for name, bio in archive.readall().items():
                    if str(name).lower().endswith((".lua", ".manifest")):
                        _handle_member(name, bio.read())
        elif suffix == ".rar":
            import rarfile
            with rarfile.RarFile(str(path), "r") as archive:
                for name in archive.namelist():
                    if name.lower().endswith((".lua", ".manifest")):
                        _handle_member(name, archive.read(name))
        else:
            with zipfile.ZipFile(path) as f:
                for file in f.filelist:
                    if file.filename.lower().endswith((".lua", ".manifest")):
                        _handle_member(file.filename, f.read(file))
        picked = _pick_lua_member(lua_candidates, path)
        if picked is None:
            print(Fore.RED + "Could not find the lua in the archive" + Style.RESET_ALL)
            return None, None
        lua_name, lua_data = picked
    except Exception as exc:
        print(Fore.RED + f"Could not read archive: {exc}" + Style.RESET_ALL)
        return None, None
    lua_contents = _decode_lua_bytes(lua_data) if decode and lua_data else lua_data
    return lua_contents, lua_name


def read_lua_from_zip(
    path: Union[Path, BytesIO],
    decode = True,
    depotcache = None,
):
    lua_contents, _lua_name = read_lua_bundle_from_archive(
        path, decode=decode, depotcache=depotcache
    )
    return lua_contents


def extract_manifests_from_zip_bytes(
    data = None,
    depotcache: Path = None,
    staging: Path = None,
):
    # Extract all .manifest files from ZIP bytes directly into depotcache.
    # This is the core function that ensures manifests land in the right place
    # before Steam starts a download, so they're already available locally.
    written = []
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            for info in zf.filelist:
                if not info.filename.lower().endswith(".manifest"):
                    continue
                filename = _archive_member_basename(info.filename)
                mf_data = zf.read(info)
                # Always write to depotcache — fresh data wins over stale
                depotcache.mkdir(parents=True, exist_ok=True)
                dest = depotcache / filename
                dest.write_bytes(mf_data)
                written.append(filename)
                # Also stage in ./manifests/ for backward compat
                if staging is not None:
                    staging.mkdir(exist_ok=True)
                    (staging / filename).write_bytes(mf_data)
    except zipfile.BadZipFile:
        pass
    return written


def read_file_from_zip_bytes(filename, bytes):
    try:
        with zipfile.ZipFile(BytesIO(bytes)) as f:
            return BytesIO(f.read(filename))
    except zipfile.BadZipFile:
        return


def read_nth_file_from_zip_bytes(nth, bytes):
    try:
        with zipfile.ZipFile(BytesIO(bytes)) as f:
            return BytesIO(f.read(f.filelist[nth].filename))
    except zipfile.BadZipFile:
        return


def zip_folder(folder_path, output_path):
    tmp = BytesIO()
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as zipf:
        for file in folder_path.rglob('*'):
            if file.is_file():
                zipf.write(file, arcname=file.relative_to(folder_path))
    tmp.seek(0)
    with output_path.open("wb") as f:
        f.write(tmp.read())


def sanitize_archive_member(name):
    # Archive members sometimes use Windows separators. On Linux a
    # backslash is a legal filename char, so extracting verbatim creates
    # flat files named ""Folder\file.dll"" instead of a real folder tree.
    # Normalize to forward slashes, drop empty and dot parts, refuse .. .
    if not name:
        return None
    cleaned = str(name).replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return None
    return "/".join(parts) if parts else None


def safe_extract_zip(zf, dest_dir, pwd=None):
    # zf: zipfile.ZipFile. Writes every member through sanitize_archive_member.
    import shutil
    dest = Path(dest_dir)
    for member in zf.infolist():
        rel = sanitize_archive_member(member.filename)
        if not rel:
            continue
        target = dest / rel
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zf.open(member, pwd=pwd) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
        except RuntimeError:
            raise


def safe_extract_rar(rf, dest_dir):
    # rf: rarfile.RarFile. Writes every member through sanitize_archive_member.
    dest = Path(dest_dir)
    for member in rf.infolist():
        rel = sanitize_archive_member(member.filename)
        if not rel:
            continue
        target = dest / rel
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(rf.read(member))


def safe_extract_7z(archive, dest_dir):
    # archive: py7zr.SevenZipFile. Writes every member through sanitize_archive_member.
    dest = Path(dest_dir)
    for name, bio in archive.readall().items():
        rel = sanitize_archive_member(name)
        if not rel:
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bio.read())
