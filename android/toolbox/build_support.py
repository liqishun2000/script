"""Build-time only: validate and stage the pinned, offline Windows runtime."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from ..removeGpCheck.gpcheck_core import discover_toolchain
from .bundle_runtime import file_digest


TOOLBOX = Path(__file__).resolve().parent
BUILD_ROOT = TOOLBOX.parent / "build"
VERSIONS = {
    "platform-tools": "35.0.2",
    "scrcpy": "4.1",
    "jdk": "17.0.13.11.1",
    "apktool": "3.0.2",
    "build-tools": "37.0.0",
}
APKTOOL_SHA256 = "eee4669a704a14e0623407e6701b0b91887e61e1e4049cb7a82833e14ae8b5fd"
SOURCES = {
    "platform-tools": "https://developer.android.com/tools/releases/platform-tools",
    "scrcpy": "https://github.com/Genymobile/scrcpy/releases/tag/v4.1",
    "jdk": "https://github.com/corretto/corretto-17/releases/tag/17.0.13.11.1",
    "apktool": "https://github.com/iBotPeaches/Apktool/releases/tag/v3.0.2",
    "build-tools": "https://developer.android.com/tools/releases/build-tools",
    "python": "https://www.python.org/downloads/",
    "qt": "https://code.qt.io/cgit/pyside/pyside-setup.git/",
    "pyinstaller": "https://github.com/pyinstaller/pyinstaller",
}


def require(path: Path, directory=False) -> Path:
    path = path.resolve()
    if not (path.is_dir() if directory else path.is_file()):
        raise RuntimeError(f"Missing {'directory' if directory else 'file'}: {path}")
    return path


def run(command: list) -> str:
    result = subprocess.run([str(arg) for arg in command], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError(f"Tool validation failed: {command[0]}\n{result.stdout}\n{result.stderr}")
    return result.stdout + result.stderr


def expect(text: str, version: str, label: str):
    if not re.search(r"(?<![\d.])" + re.escape(version) + r"(?![\d.])", text):
        raise RuntimeError(f"{label} must be version {version}. Detected:\n{text[:1200]}")


def copy_file(source: Path, destination: Path):
    require(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def copy_package_licenses(package: str, destination: Path):
    distribution = importlib.metadata.distribution(package)
    found = False
    for entry in distribution.files or ():
        relative = str(entry).replace("\\", "/")
        if ".dist-info/licenses/" in relative:
            tail = relative.split(".dist-info/licenses/", 1)[1]
            copy_file(Path(distribution.locate_file(entry)), destination / package / tail)
            found = True
    if not found:
        raise RuntimeError(f"No license notices found for {package}")


def validate_native_tools(platform_tools: Path, scrcpy: Path, java_home: Path, build_tools: Path):
    import pefile

    for binary in (platform_tools / "adb.exe", scrcpy / "scrcpy.exe",
                   java_home / "bin/java.exe", java_home / "bin/keytool.exe",
                   build_tools / "zipalign.exe"):
        with pefile.PE(str(binary), fast_load=True) as executable:
            # Google's Windows SDK helpers can be 32-bit. They run through the
            # standard Windows x64 WoW64 support; matching DLLs stay local.
            sdk_helper = binary in (platform_tools / "adb.exe", build_tools / "zipalign.exe")
            allowed = {0x14c, 0x8664} if sdk_helper else {0x8664}
            if executable.FILE_HEADER.Machine not in allowed:
                raise RuntimeError(f"Expected Windows x64 binary: {binary}")


def prepare(args) -> Path:
    if sys.platform != "win32" or platform.machine().upper() not in {"AMD64", "X86_64"}:
        raise RuntimeError("Build on Windows x64 using 64-bit Python.")
    chain = discover_toolchain(TOOLBOX.parent / "removeGpCheck")
    platform_tools = require(Path(args.platform_tools) if args.platform_tools else chain.adb.parent, True)
    scrcpy = require(Path(args.scrcpy) if args.scrcpy else TOOLBOX / "runtime/scrcpy", True)
    java_home = require(Path(args.java_home or os.environ.get("JAVA_HOME", ""))
                        if args.java_home or os.environ.get("JAVA_HOME") else chain.java.parent.parent, True)
    apktool = require(Path(args.apktool) if args.apktool else chain.apktool_jar)
    build_tools = require(Path(args.build_tools) if args.build_tools else chain.build_tools, True)
    for name in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll", "libwinpthread-1.dll", "NOTICE.txt"):
        require(platform_tools / name)
    for name in ("scrcpy.exe", "scrcpy-server", "SDL3.dll", "avcodec-62.dll", "avformat-62.dll",
                 "avutil-60.dll", "swresample-6.dll", "libusb-1.0.dll", "LICENSE.txt"):
        require(scrcpy / name)
    for name in ("bin/java.exe", "bin/keytool.exe", "bin/server/jvm.dll", "lib/modules", "release", "LICENSE"):
        require(java_home / name)
    require(build_tools / "zipalign.exe")
    require(build_tools / "lib/apksigner.jar")
    expect(run([platform_tools / "adb.exe", "version"]), VERSIONS["platform-tools"], "ADB")
    expect(run([scrcpy / "scrcpy.exe", "--version"]), VERSIONS["scrcpy"], "scrcpy")
    expect((java_home / "release").read_text(encoding="utf-8"), VERSIONS["jdk"], "Corretto JDK")
    expect(run([java_home / "bin/java.exe", "-version"]), "17.0.13", "Java")
    expect(run([java_home / "bin/java.exe", "-jar", apktool, "--version"]), VERSIONS["apktool"], "Apktool")
    expect((build_tools / "source.properties").read_text(encoding="utf-8"), VERSIONS["build-tools"], "Build Tools")
    run([java_home / "bin/java.exe", "-jar", build_tools / "lib/apksigner.jar", "version"])
    if file_digest(apktool) != APKTOOL_SHA256:
        raise RuntimeError("Apktool SHA256 does not match the pinned 3.0.2 JAR.")
    validate_native_tools(platform_tools, scrcpy, java_home, build_tools)

    # Staging is restricted to this project's ignored build directory.
    destination = Path(args.staging).resolve()
    build_root = BUILD_ROOT.resolve()
    if not destination.is_relative_to(build_root) or destination == build_root:
        raise RuntimeError(f"Staging must be a subdirectory of {build_root}")
    build_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="toolbox-stage-", dir=build_root) as temporary:
        prepared = Path(temporary) / "bundle"
        runtime = prepared / "runtime"
        for name in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll", "libwinpthread-1.dll", "NOTICE.txt", "source.properties"):
            copy_file(platform_tools / name, runtime / "platform-tools" / name)
        shutil.copytree(scrcpy, runtime / "scrcpy")
        shutil.copytree(java_home, runtime / "jdk")
        copy_file(apktool, runtime / "apktool/apktool.jar")
        for name in ("zipalign.exe", "lib/apksigner.jar", "libwinpthread-1.dll", "NOTICE.txt", "source.properties"):
            copy_file(build_tools / name, runtime / "build-tools" / name)
        # Include any adjacent native DLLs used by these executables without a host VC install.
        import pefile
        queue = list((runtime / "build-tools").glob("*.exe"))
        seen = set()
        while queue:
            binary = queue.pop()
            if binary.name.lower() in seen:
                continue
            seen.add(binary.name.lower())
            with pefile.PE(str(binary)) as image:
                for dependency in getattr(image, "DIRECTORY_ENTRY_IMPORT", ()):
                    name = dependency.dll.decode("ascii")
                    source = next((base / name for base in (build_tools, java_home / "bin")
                                   if (base / name).is_file()), None)
                    if source and not (runtime / "build-tools" / name).exists():
                        copy_file(source, runtime / "build-tools" / name)
                        queue.append(runtime / "build-tools" / name)

        licenses = runtime / "licenses"
        copy_file(Path(sys.base_prefix) / "LICENSE.txt", licenses / "python/LICENSE.txt")
        for package in ("PySide6", "PySide6_Essentials", "PySide6_Addons", "shiboken6", "pyinstaller"):
            copy_package_licenses(package, licenses)
        shutil.copytree(TOOLBOX / "licenses", licenses / "qt-open-source")
        with zipfile.ZipFile(apktool) as archive:
            for name in ("LICENSE", "META-INF/LICENSE", "META-INF/LICENSE.txt", "META-INF/NOTICE.txt"):
                if name in archive.namelist():
                    target = runtime / "apktool" / name.replace("/", "_")
                    target.write_bytes(archive.read(name))

        versions = {**VERSIONS, "python": platform.python_version(),
                    "qt": importlib.metadata.version("PySide6"),
                    "pyinstaller": importlib.metadata.version("pyinstaller")}
        notices = ["Android Toolbox - bundled third-party components", "",
                   "The original licenses and notices are included next to each component or under runtime/licenses.",
                   "Qt/PySide6 source and build information: https://code.qt.io/cgit/pyside/pyside-setup.git/",
                   "Qt open-source license information: https://www.qt.io/licensing/open-source-lgpl-obligations",
                   "Corretto source: https://github.com/corretto/corretto-17/tree/17.0.13.11.1",
                   "ADB/Android tool sources: https://android.googlesource.com/", ""]
        notices.extend(f"{name} {version}\n{SOURCES[name]}\n" for name, version in versions.items())
        (licenses / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(notices), encoding="utf-8")
        manifest = {"format": 1, "platform": "windows-x64",
                    "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "components": {}}
        for name, version in versions.items():
            directories = [runtime / name] if name in VERSIONS else []
            if name == "python":
                directories.append(licenses / "python")
            elif name == "qt":
                directories += [licenses / package for package in ("PySide6", "PySide6_Essentials", "PySide6_Addons", "shiboken6", "qt-open-source")]
            elif name == "pyinstaller":
                directories += [licenses / "pyinstaller"]
            files = [{"path": path.relative_to(runtime).as_posix(), "size": path.stat().st_size,
                      "sha256": file_digest(path)} for folder in directories
                     for path in sorted(folder.rglob("*")) if path.is_file()]
            fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            license_paths = [entry["path"] for entry in files
                             if any(token in entry["path"].lower() for token in ("license", "notice", "/legal/", "copying", "assembly_exception"))]
            manifest["components"][name] = {"version": version, "source": SOURCES[name],
                                               "fingerprint": fingerprint, "files": files, "licenses": license_paths}
        manifest["notices"] = "licenses/THIRD_PARTY_NOTICES.txt"
        (runtime / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if destination.exists():
            # Both resolved endpoints are checked above and are inside android/build.
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(prepared, destination)
    print(f"Prepared runtime: {destination}")
    print("Pinned components: " + ", ".join(f"{key} {value}" for key, value in versions.items()))
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staging", default=str(BUILD_ROOT / "toolbox-runtime"))
    for key in ("platform-tools", "scrcpy", "java-home", "apktool", "build-tools"):
        parser.add_argument("--" + key, default="")
    args = parser.parse_args()
    try:
        prepare(args)
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
