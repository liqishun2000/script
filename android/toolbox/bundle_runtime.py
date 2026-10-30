"""Locate bundled resources and keep a running ADB outside onefile's temp folder."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath


class BundleError(RuntimeError):
    pass


def runtime_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "runtime"


def read_manifest(runtime: Path | None = None) -> dict:
    path = (runtime or runtime_root()) / "manifest.json"
    if not path.is_file():
        if getattr(sys, "frozen", False):
            raise BundleError("内置工具清单缺失，请重新下载完整的 AndroidToolbox.exe。")
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest["format"] != 1 or not isinstance(manifest["components"], dict):
            raise ValueError("Unsupported runtime manifest")
        return manifest
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BundleError(f"无法读取内置工具清单：{path} · {exc}") from exc


def checked_path(root: Path, relative: str) -> Path:
    parts = PurePosixPath(relative)
    if parts.is_absolute() or ".." in parts.parts or "\\" in relative or ":" in relative:
        raise BundleError("内置工具清单包含无效路径。")
    target = root.joinpath(*parts.parts).resolve()
    if not target.is_relative_to(root.resolve()):
        raise BundleError("内置工具清单路径超出运行目录。")
    return target


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_files(root: Path, files: list[dict]) -> bool:
    for entry in files:
        path = checked_path(root, entry["path"])
        try:
            if path.stat().st_size != entry["size"] or file_digest(path) != entry["sha256"]:
                return False
        except OSError:
            return False
    return True


def cached_adb(runtime: Path, user_root: Path, component: dict) -> Path:
    """Publish a verified copy atomically. Never stop a shared ADB server."""
    fingerprint = component["fingerprint"]
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        raise BundleError("内置 ADB 版本标识无效。")
    files = component["files"]
    if not files or any(not f["path"].startswith("platform-tools/") for f in files):
        raise BundleError("内置 ADB 文件清单无效。")
    cache = user_root / "runtime"
    target = cache / fingerprint[:24]
    try:
        if target.exists():
            if not verify_files(target, files):
                raise BundleError(f"ADB 缓存文件损坏，请关闭使用该缓存的程序后删除此目录并重试：{target}")
            return target / "platform-tools" / "adb.exe"
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".adb-", dir=cache) as temporary:
            staging = Path(temporary) / "ready"
            shutil.copytree(runtime / "platform-tools", staging / "platform-tools")
            if not verify_files(staging, files):
                raise BundleError("内置 ADB 文件校验失败，请重新下载完整的 EXE。")
            try:
                os.rename(staging, target)
            except OSError:
                # Another simultaneous launch may have published this exact version.
                if not target.is_dir() or not verify_files(target, files):
                    raise
        return target / "platform-tools" / "adb.exe"
    except OSError as exc:
        raise BundleError(f"无法准备内置 ADB，请确认用户目录可写：{cache} · {exc}") from exc


def bundled_tools(user_root: Path) -> dict[str, Path]:
    runtime = runtime_root()
    result = {
        "adb": runtime / "platform-tools" / "adb.exe",
        "java": runtime / "jdk" / "bin" / "java.exe",
        "keytool": runtime / "jdk" / "bin" / "keytool.exe",
        "apktool": runtime / "apktool" / "apktool.jar",
        "build_tools": runtime / "build-tools",
        "scrcpy": runtime / "scrcpy" / "scrcpy.exe",
    }
    manifest = read_manifest(runtime)
    if manifest:
        try:
            result["adb"] = cached_adb(runtime, user_root, manifest["components"]["platform-tools"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BundleError(f"内置 ADB 清单无效：{exc}") from exc
    return result
