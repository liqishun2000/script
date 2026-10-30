"""Launch the real EXE with an isolated profile and only Windows on PATH."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from ctypes import wintypes


def isolated_environment(profile: Path, scale="1"):
    environment = os.environ.copy()
    for name in list(environment):
        if name.upper().startswith(("PYTHON", "PYSIDE", "QT_", "QML", "JAVA", "JDK", "ANDROID_", "APKTOOL", "VIRTUAL_ENV", "_PYI")):
            environment.pop(name)
    windows = Path(environment.get("SYSTEMROOT", r"C:\Windows"))
    environment.update({
        "PATH": os.pathsep.join(str(path) for path in (windows / "System32", windows, windows / "System32/Wbem")),
        "LOCALAPPDATA": str(profile), "QT_SCALE_FACTOR": scale, "PYINSTALLER_RESET_ENVIRONMENT": "1",
        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "NO_PROXY": "localhost,127.0.0.1",
    })
    return environment


def normal_startup(executable: Path, output: Path):
    """Check the ordinary GUI entry and concurrent cache publication, without input."""
    environment = isolated_environment(output / "normal profile")
    processes = []
    owned = set()
    windows = []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def find_windows():
        found = []

        @callback_type
        def visit(hwnd, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in owned and user32.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, len(title))
                if title.value:
                    found.append((int(hwnd), pid.value, title.value))
            return True
        user32.EnumWindows(visit, 0)
        return found

    powershell = Path(environment.get("SYSTEMROOT", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    query = "Get-CimInstance Win32_Process -Filter \"Name = 'AndroidToolbox.exe'\" | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress"
    started = time.monotonic()
    try:
        for _ in range(2):
            processes.append(subprocess.Popen([str(executable)], cwd=executable.parent, env=environment,
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        owned.update(process.pid for process in processes)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            snapshot = subprocess.run([str(powershell), "-NoProfile", "-Command", query], capture_output=True,
                                      text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            entries = json.loads(snapshot.stdout or "[]")
            entries = entries if isinstance(entries, list) else [entries]
            for _ in range(3):
                owned.update(item["ProcessId"] for item in entries if item["ParentProcessId"] in owned)
            windows = find_windows()
            main_windows = [item for item in windows if item[2] == "Android 工具箱"]
            if len(main_windows) == 2:
                time.sleep(1)
                for hwnd, _, _ in main_windows:
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)
                codes = [process.wait(timeout=20) for process in processes]
                if codes != [0, 0]:
                    raise RuntimeError(f"Normal GUI exit codes: {codes}")
                profile = output / "normal profile/AndroidToolbox"
                caches = list((profile / "runtime").glob("*/platform-tools/adb.exe"))
                if len(caches) != 1:
                    raise RuntimeError(f"Concurrent launches did not share one ADB cache: {caches}")
                if (profile / "logs/startup-error.log").exists():
                    raise RuntimeError("Normal startup created an error log")
                return {"status": "passed", "instances": 2, "exit_codes": codes,
                        "shared_adb_cache": str(caches[0]), "seconds": round(time.monotonic() - started, 2)}
            if any(process.poll() is not None for process in processes):
                raise RuntimeError("Normal GUI exited before displaying both windows")
            time.sleep(0.25)
        raise TimeoutError(f"Normal GUI startup timeout; owned windows: {windows}")
    finally:
        for hwnd, _, _ in find_windows():
            user32.PostMessageW(hwnd, 0x0010, 0, 0)
        # Only our GUI executables may be terminated on failure; never touch ADB.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        if any(process.poll() is None for process in processes):
            for pid in owned:
                handle = kernel.OpenProcess(1, False, pid)
                if handle:
                    kernel.TerminateProcess(handle, 1)
                    kernel.CloseHandle(handle)


def main():
    # PowerShell's legacy pipe encoding cannot represent diagnostic replacement characters.
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=Path(__file__).parents[2] / "dist/AndroidToolbox.exe")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--device", action="append", default=[])
    parser.add_argument("--startup-only", action="store_true", help="Only check ordinary GUI startup and concurrent launches")
    args = parser.parse_args()
    executable = args.exe.resolve(strict=True)
    output = (args.output or executable.parent / "verification" / datetime.now().strftime("%Y%m%d-%H%M%S")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    launch = output / "中文 路径" / "AndroidToolbox.exe"
    launch.parent.mkdir(exist_ok=True)
    shutil.copy2(executable, launch)
    profile = output / "isolated user"
    with executable.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if args.startup_only:
        result = normal_startup(launch, output)
        (output / "normal-startup.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    summary = {"executable": str(executable), "size_bytes": executable.stat().st_size,
               "sha256": digest,
               "validation": "local isolated environment; clean offline Windows verification remains pending", "runs": []}
    for number, scale in enumerate(("1", "2"), 1):
        report_path = output / f"self-test-{number}.json"
        command = [str(launch), "--self-test", "--report", str(report_path)]
        for serial in args.device if number == 1 else []:
            command += ["--device", serial]
        print(f"Starting packaged test {number}: scale={scale}, clean PATH, profile={profile}", flush=True)
        started = time.monotonic()
        result = subprocess.run(command, cwd=launch.parent, env=isolated_environment(profile, scale),
                                capture_output=True, timeout=900)
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
        run = {"scale": scale, "returncode": result.returncode, "status": report.get("status", "no report"),
               "seconds": round(time.monotonic() - started, 2), "report": str(report_path)}
        summary["runs"].append(run)
        print(json.dumps(run, ensure_ascii=False), flush=True)
        if result.returncode or report.get("status") != "passed":
            for check in report.get("checks", []):
                if check["status"] != "passed":
                    print(check, flush=True)
            (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            raise RuntimeError(f"Packaged test failed: {report_path}")
        if number == 2:
            gui = next(check for check in report["checks"] if check["name"] == "gui_pages_and_screenshot_preferences")
            if not gui["detail"]["previous_setting_reused"]:
                raise RuntimeError("Second EXE launch lost the persisted screenshot setting")
    summary["normal_startup"] = normal_startup(launch, output)
    summary["status"] = "passed"
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"PASS packaged EXE. Evidence: {output}", flush=True)


if __name__ == "__main__":
    main()
