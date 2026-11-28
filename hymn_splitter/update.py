from __future__ import annotations

import ctypes
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .service import current_version

REPOSITORY = "JJosephph/grace-hymn-splitter"
DEFAULT_UPDATE_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
UNINSTALL_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    r"\{B27C5B18-6E5F-4C35-9C4E-58F0E9B4D7A1}_is1"
)
VERSION_PATTERN = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"
DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
MAX_INSTALLER_SIZE = 512 * 1024 * 1024


@dataclass(frozen=True)
class Release:
    version: str
    name: str
    url: str
    size: int
    digest: str


class _ReleaseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if (
            target.scheme != "https"
            or target.hostname not in DOWNLOAD_HOSTS
            or target.netloc != target.hostname
        ):
            raise ValueError("更新下载地址无效。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={"Accept": accept, "User-Agent": "grace-hymn-splitter-updater"},
    )


def check_for_updates(timeout: int = 10) -> tuple[dict[str, Any], Release | None]:
    current = current_version()
    try:
        request = _request(DEFAULT_UPDATE_URL, "application/vnd.github+json")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read(1024 * 1024))
        tag = str(payload.get("tag_name", ""))
        if (
            not re.fullmatch(f"v{VERSION_PATTERN}", tag)
            or payload.get("draft")
            or payload.get("prerelease")
        ):
            raise ValueError("更新源没有返回正式版本。")
        latest = tag[1:]
        has_update = tuple(map(int, latest.split("."))) > tuple(map(int, current.split(".")))
        if not has_update:
            return {"ok": True, "current": current, "has_update": False}, None

        name = f"GraceHymnSplitter-{tag}-setup-win64.exe"
        url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"
        assets = {asset.get("name"): asset for asset in payload.get("assets", [])}
        installer = assets.get(name, {})
        size = installer.get("size")
        digest = str(installer.get("digest") or "")
        if (
            installer.get("browser_download_url") != url
            or not isinstance(size, int)
            or not 0 < size <= MAX_INSTALLER_SIZE
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or assets.get(f"{name}.sha256", {}).get("browser_download_url") != f"{url}.sha256"
        ):
            raise ValueError("正式发布的安装包或校验文件尚未就绪，请稍后重试。")
        release = Release(latest, name, url, size, digest.removeprefix("sha256:"))
        return {
            "ok": True,
            "current": current,
            "latest": latest,
            "has_update": True,
        }, release
    except (ValueError, OSError, AttributeError, TypeError, http.client.HTTPException) as error:
        return {"ok": False, "current": current, "error": f"检查更新失败：{error}"}, None


def installed_target() -> tuple[Path, str]:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise ValueError("请在 Windows 安装版中使用自动更新。")
    import winreg

    executable = Path(sys.executable).resolve()
    for hive, scope in ((winreg.HKEY_CURRENT_USER, "/CURRENTUSER"), (winreg.HKEY_LOCAL_MACHINE, "/ALLUSERS")):
        try:
            with winreg.OpenKey(hive, UNINSTALL_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                path, _ = winreg.QueryValueEx(key, "InstallLocation")
            if (Path(path) / "GraceHymnSplitter.exe").resolve() == executable:
                return executable.parent, scope
        except OSError:
            continue
    raise ValueError("找不到当前程序的安装记录，请先运行正式安装包。")


def download_installer(
    release: Release,
    directory: Path,
    progress: Callable[[int, int], None],
) -> Path:
    opener = urllib.request.build_opener(_ReleaseRedirects())
    with opener.open(_request(f"{release.url}.sha256", "application/octet-stream"), timeout=30) as response:
        checksum = response.read(512).decode("ascii").strip().split()
    if checksum != [release.digest, release.name]:
        raise ValueError("安装包校验文件与正式发布记录不匹配。")

    target = directory / release.name
    digest = hashlib.sha256()
    downloaded = 0
    with target.open("xb") as output:
        with opener.open(_request(release.url, "application/octet-stream"), timeout=30) as response:
            progress(0, release.size)
            while chunk := response.read(256 * 1024):
                downloaded += len(chunk)
                if downloaded > release.size:
                    raise ValueError("安装包大小与正式发布记录不匹配。")
                output.write(chunk)
                digest.update(chunk)
                progress(downloaded, release.size)
    if downloaded != release.size or digest.hexdigest() != release.digest:
        raise ValueError("安装包校验失败，请重新下载。")
    return target


def launch_installer(installer: Path, target: Path, scope: str) -> None:
    # The one-file bootloader owns the executable until its Python child exits.
    pid = os.getppid() if os.environ.get("_PYI_PARENT_PROCESS_LEVEL") == "1" else os.getpid()
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        subprocess.Popen(
            [
                str(installer),
                scope,
                f"/DIR={target}",
                f"/UPDATEPID={pid}",
                "/SILENT",
                "/NORESTART",
                "/NOCANCEL",
            ],
            cwd=tempfile.gettempdir(),
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
        )
    finally:
        if bundle_dir:
            ctypes.windll.kernel32.SetDllDirectoryW(bundle_dir)
