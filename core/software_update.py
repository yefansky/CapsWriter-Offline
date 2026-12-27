# coding: utf-8
"""Release 元数据和软件更新检查。

这里仅负责检查与描述最新 Release。实际下载、校验和安装由发行包中的
CapsWriter-Update.exe 独立执行，避免正在运行的管理器覆盖自身文件。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from core.runtime_settings import ROOT_DIR


DEFAULT_REPOSITORY = "yefansky/CapsWriter-Offline"
INSTALLER_ASSET = "CapsWriter-Offline-Setup.exe"
CHECKSUM_ASSET = "SHA256SUMS.txt"


class UpdateCheckError(RuntimeError):
    """无法查询 GitHub Release。"""


@dataclass(frozen=True)
class ReleaseInfo:
    repository: str
    tag: str
    source: str

    @property
    def update_enabled(self) -> bool:
        return self.source == "release" and bool(self.tag)


@dataclass(frozen=True)
class UpdateCandidate:
    tag: str
    name: str
    installer_url: str
    checksum_url: str
    release_url: str


def load_release_info(root: Path = ROOT_DIR) -> ReleaseInfo:
    """读取打包时写入的版本信息；源码目录明确不参与自动覆盖更新。"""
    manifest = root / "release.json"
    if not manifest.is_file():
        return ReleaseInfo(DEFAULT_REPOSITORY, "", "source")
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ReleaseInfo(DEFAULT_REPOSITORY, "", "source")
    repository = str(raw.get("repository") or DEFAULT_REPOSITORY).strip()
    tag = str(raw.get("tag") or "").strip()
    if "/" not in repository or not tag:
        return ReleaseInfo(DEFAULT_REPOSITORY, "", "source")
    return ReleaseInfo(repository, tag, "release")


def is_installed(root: Path = ROOT_DIR) -> bool:
    """安装包会写入标记；绿色包不自动改写原目录。"""
    return (root / "installation.json").is_file()


def _latest_tag(info: ReleaseInfo, timeout: int) -> str:
    """从 GitHub 网页跳转读取最新正式版标签。

    匿名 GitHub REST API 按出口 IP 限 60 次/小时，多个软件共用同一出口时
    会同时返回 403。网页端的 releases/latest 跳转不占该配额；资产名是发布
    契约，下载后仍由更新助手按 SHA-256 校验。
    """
    endpoint = f"https://github.com/{info.repository}/releases/latest"
    request = Request(
        endpoint,
        headers={"User-Agent": "CapsWriter-Offline-Updater/1.0"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            final_url = response.geturl()
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise UpdateCheckError(f"无法检查更新：{exc}") from exc

    path = final_url.split("?", 1)[0].rstrip("/")
    marker = "/releases/tag/"
    if marker not in path:
        raise UpdateCheckError("最新 Release 跳转地址无效")
    tag = path.split(marker, 1)[1]
    if not tag or "/" in tag:
        raise UpdateCheckError("最新 Release 未提供有效版本标签")
    return tag


def check_for_update(info: ReleaseInfo, timeout: int = 12) -> UpdateCandidate | None:
    """查询最新稳定版；相同 tag 即表示当前已是最新。"""
    if not info.update_enabled:
        return None
    tag = _latest_tag(info, timeout)
    if tag == info.tag:
        return None
    download_base = f"https://github.com/{info.repository}/releases/download/{tag}"
    return UpdateCandidate(
        tag=tag,
        name=tag,
        installer_url=f"{download_base}/{INSTALLER_ASSET}",
        checksum_url=f"{download_base}/{CHECKSUM_ASSET}",
        release_url=f"https://github.com/{info.repository}/releases/tag/{tag}",
    )
