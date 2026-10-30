"""Offline diagnostics executed inside the shipped executable. Device tests are opt-in."""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QTimer, qVersion
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QDialog

from . import operations
from .bundle_runtime import read_manifest, runtime_root, verify_files
from .services import AppContext, Device, Devices, Execution, Preferences, Task, Tools, parse_devices


KNOWN_LIMITATIONS = [
    "Existing device-performance independent window cannot open; unchanged in this packaging release.",
    "Existing app-performance independent window uses device metrics; unchanged in this packaging release.",
    "A clean offline Windows 10/11 machine has not been tested on this development computer.",
]


def wait_for(app, predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.025)
    raise TimeoutError(f"Diagnostic condition was not met within {timeout} seconds")


def stop_context(context):
    context.screens.close()
    context.metric_windows.close()
    context.sessions.close()
    context.metrics.close()
    for timer in (context.devices.timer, context.devices.refresh_timer, context.tasks.timer):
        timer.stop()


class Report:
    def __init__(self, path):
        self.path = path
        self.started = time.monotonic()
        self.data = {"status": "running", "frozen": bool(getattr(sys, "frozen", False)),
                     "executable": sys.executable, "qt": qVersion(),
                     "known_limitations": KNOWN_LIMITATIONS, "checks": []}
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["elapsed_seconds"] = round(time.monotonic() - self.started, 2)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def check(self, name, operation):
        self.data["current_check"] = name
        self.save()
        started = time.monotonic()
        try:
            detail = operation()
            result = {"name": name, "status": "passed", "detail": detail}
        except Exception:
            result = {"name": name, "status": "failed", "error": traceback.format_exc()}
        result["seconds"] = round(time.monotonic() - started, 2)
        self.data["checks"].append(result)
        self.save()
        return result["status"] == "passed"

    def finish(self):
        passed = all(item["status"] == "passed" for item in self.data["checks"])
        self.data["status"] = "passed" if passed else "failed"
        self.data.pop("current_check", None)
        self.save()
        return 0 if passed else 1


def check_runtime(context):
    manifest = read_manifest()
    if not manifest:
        raise RuntimeError("This diagnostic requires a prepared executable runtime.")
    runtime = runtime_root()
    for name, component in manifest["components"].items():
        if not verify_files(runtime, component["files"]):
            raise RuntimeError(f"Bundled component checksum failed: {name}")
    tools = context.tools.snapshot()
    Tools.require(tools, *Tools.KEYS)
    for name, value in tools.items():
        expected_root = context.preferences.root / "runtime" if name == "adb" else runtime
        if not Path(value).is_relative_to(expected_root):
            raise RuntimeError(f"Dependency resolved outside the bundle/cache: {name} = {value}")
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        if not (runtime.parent / name).is_file():
            raise RuntimeError("Missing app-local MSVC runtime: " + name)
    return {"versions": {key: item["version"] for key, item in manifest["components"].items()},
            "paths": tools, "manifest_files_verified": sum(len(c["files"]) for c in manifest["components"].values())}


def check_tools(execution, tools):
    commands = {
        "adb": [tools["adb"], "version"],
        "java": [tools["java"], "-version"],
        "keytool": [tools["keytool"], "-J-Dfile.encoding=UTF-8", "-help"],
        "apktool": [tools["java"], "-jar", tools["apktool"], "--version"],
        "apksigner": [tools["java"], "-jar", Path(tools["build_tools"]) / "lib/apksigner.jar", "version"],
        "scrcpy": [tools["scrcpy"], "--version"],
    }
    return {name: execution.run(command, timeout=45)[1][:1600] for name, command in commands.items()}


def png_bytes():
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(0xff246fa8)
    data = QByteArray()
    stream = QBuffer(data)
    stream.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(stream, "PNG"):
        raise RuntimeError("PNG image encoder unavailable")
    return bytes(data)


def check_gui(app, context, root):
    from .app import MainWindow
    from .screen_control import ScreenWindow
    from .screen_page import ScreenPage
    from .widgets import Page

    window = None
    with patch.object(Devices, "refresh"):
        try:
            window = MainWindow(context)
            window.show()
            loaded = []
            for size in ((1180, 780), (800, 600)):
                window.resize(*size)
                for key in window.registry.entries:
                    window.show_page(key)
                    app.processEvents()
                    scroll, page = window.pages[key]
                    if not isinstance(page, Page):
                        raise RuntimeError(f"Page failed to load: {key}: {getattr(page, 'text', lambda: '')()}")
                    if page.width() > scroll.viewport().width():
                        raise RuntimeError(f"Page overflows horizontally: {key}, {size}")
                    if key not in loaded:
                        loaded.append(key)
            images = root / "layouts"
            images.mkdir(exist_ok=True)
            for key in ("install", "screen", "settings"):
                window.show_page(key)
                app.processEvents()
                if not window.grab().save(str(images / (key + ".png"))):
                    raise RuntimeError("Could not save diagnostic layout")
            settings = window.pages["settings"][1]
            if not settings.licenses_button.isEnabled():
                raise RuntimeError("Bundled third-party license viewer is unavailable")

            def close_license_dialog():
                modal = QApplication.activeModalWidget()
                if isinstance(modal, QDialog):
                    modal.reject()
            QTimer.singleShot(200, close_license_dialog)
            settings.show_licenses()

            # Collectors stay stopped: this synthetic device never reaches real ADB.
            context.devices.items = [Device("diagnostic-device", "device")]
            expected = root / "截图 保存" / "screenshots"
            before = context.preferences.screenshot_directory
            stored = str(context.preferences.get(Preferences.SCREENSHOT_DIRECTORY)).strip()
            if stored and before != expected:
                raise RuntimeError("Screenshot configuration did not survive the previous diagnostic run")
            screen_page = window.pages["screen"][1]
            screen_page.screenshot_directory.edit.setText(str(expected))
            screen_page.save_directory_button.click()
            if Preferences(context.preferences.root).screenshot_directory != expected:
                raise RuntimeError("Screenshot configuration did not persist")
            with patch.object(ScreenWindow, "start"):
                screen = context.screens.open("diagnostic-device")
            payload = png_bytes()
            with patch.object(screen, "run_command", side_effect=lambda args, callback: callback(payload)):
                screen.screenshot()
            if not list(expected.glob("diagnostic-device-*.png")):
                raise RuntimeError("Screenshot was not saved to the configured Unicode path")
            screen.close()
            if ScreenPage(context).screenshot_directory.text() != str(expected):
                raise RuntimeError("Reloaded page lost the screenshot configuration")
            return {"pages": loaded, "sizes": [[1180, 780], [800, 600]],
                    "screenshot_directory": str(expected), "previous_setting_reused": bool(stored),
                    "layout_images": str(images)}
        finally:
            if window:
                window.close()
                app.processEvents()
            context.devices.items = []
            context.selected_serial = ""


def check_build(execution, tools, root):
    fixture = Path(__file__).parent / "selftest_fixture"
    if not fixture.is_dir():
        fixture = Path(__file__).parent / "tests/fixtures/sample"
    with tempfile.TemporaryDirectory(prefix="build 中文 ", dir=root) as folder:
        work = Path(folder)
        source = work / "source"
        shutil.copytree(fixture, source)
        apk = work / "base.apk"
        execution.run([tools["java"], "-jar", tools["apktool"], "b", ".", "-o", "../base.apk",
                       "-p", "../fixture-framework"], cwd=source)
        package = work / "fixture.xapk"
        with zipfile.ZipFile(package, "w") as archive:
            archive.write(apk, "base.apk")
            archive.writestr("manifest.json", json.dumps({
                "package_name": "com.example.toolboxfixture", "name": "Toolbox Fixture",
                "version_name": "1.0", "version_code": "1", "split_apks": [{"id": "base", "file": "base.apk"}]}))
        analysis = operations.analyze(execution, package, work / "workspace", tools).value
        if not analysis.supported or not analysis.provider_found:
            raise RuntimeError("Synthetic GPCheck package was not analyzed correctly")
        result = operations.build(execution, analysis, tools, work / "key.jks", "test", "test-password").value
        if not result.patched_xapk.is_file() or not result.certificate_sha256 or not result.dex_hashes:
            raise RuntimeError("Synthetic GPCheck build/sign/verify did not produce its outputs")
        if not all(entry["unchanged"] for entry in result.dex_hashes.values()):
            raise RuntimeError("DEX preservation check failed")
        if "com.pairip.licensecheck.LicenseContentProvider" in result.manifest_after.read_text(encoding="utf-8"):
            raise RuntimeError("Synthetic manifest patch failed")
        if "test-password" in execution.log_path.read_text(encoding="utf-8"):
            raise RuntimeError("Signing password was not redacted")
        return {"synthetic_package": analysis.package_name, "certificate_sha256": result.certificate_sha256,
                "dex_preserved": True, "installed_on_device": False}


def check_simulated_operations(execution, tools, root):
    calls = []

    def fake_adb(command, **kwargs):
        command = [str(arg) for arg in command]
        calls.append(command)
        if command[1:] == ["devices"]:
            return 0, "List of devices attached\ndiagnostic-device\tdevice\nphysical-B\tdevice\n"
        if command[1:4] == ["-s", "diagnostic-device", "install-multiple"]:
            return 0, "Success"
        if command[1:] == ["-s", "emulator-5554", "emu", "kill"]:
            return 0, "OK"
        raise RuntimeError(f"Unexpected simulated ADB command: {command}")

    package = root / "simulated.xapk"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("base.apk", b"synthetic")
        archive.writestr("split_config.apk", b"synthetic")
    with patch.object(execution, "run", side_effect=fake_adb):
        install = operations.install_packages(execution, [package], "diagnostic-device", tools)
        if install.status != "success":
            raise RuntimeError("Simulated scoped split-package installation failed")
        close = operations.close_devices(execution, ["emulator-5554", "physical-B"], tools)
        if [item["status"] for item in close.items] != ["success", "failed"]:
            raise RuntimeError("Simulated emulator shutdown did not protect the physical device")
    return {"commands_simulated": len(calls), "real_device_commands": 0}


def check_device(app, context, execution, tools, serial):
    from .device_observer import collect
    from .metrics import collect_metrics
    from . import screen_control

    devices = parse_devices(execution.run([tools["adb"], "devices", "-l"], timeout=15)[1])
    if not any(device.serial == serial and device.state == "device" for device in devices):
        raise RuntimeError("Requested device is not connected and authorized: " + serial)
    context.devices.items = devices
    details = collect(tools["adb"], serial, "details", threading.Event())
    foreground = collect(tools["adb"], serial, "foreground", threading.Event())
    initial, state = collect_metrics(tools["adb"], serial, "device_metrics")
    time.sleep(0.2)
    metrics, _ = collect_metrics(tools["adb"], serial, "device_metrics", state)
    context.metrics.store.add(metrics)
    if not context.metrics.store.recent(serial):
        raise RuntimeError("Metric history did not persist")
    package = dict(foreground.rows).get("前台包名", "")
    app_metrics = None
    if re.fullmatch(r"[A-Za-z0-9_.]+", package):
        app_metrics, _ = collect_metrics(tools["adb"], serial, "app_metrics", package)
    original_arguments = screen_control.scrcpy_arguments
    folder = context.preferences.screenshot_directory
    before = set(folder.glob("*.png"))
    screen = None
    # Disable scrcpy input throughout this diagnostic; never send toolbar/key actions.
    with patch.object(screen_control, "scrcpy_arguments", side_effect=lambda s, q: original_arguments(s, q) + ["--no-control"]):
        try:
            screen = context.screens.open(serial)
            wait_for(app, lambda: bool(screen.hwnd), timeout=35)
            screen.screenshot()
            wait_for(app, lambda: bool(set(folder.glob("*.png")) - before), timeout=12)
            images = set(folder.glob("*.png")) - before
            if any(QImage(str(path)).isNull() for path in images):
                raise RuntimeError("Invalid device screenshot")
            return {"serial": serial, "details": dict(details.rows), "foreground": dict(foreground.rows),
                    "device_metrics": dict(metrics.values),
                    "app_metrics": dict(app_metrics.values) if app_metrics else {},
                    "screen_embedded": True, "screen_input_disabled": True,
                    "screenshots": [str(path) for path in images], "screen_log": screen.logs.toPlainText()[-2500:]}
        except Exception as exc:
            log = screen.logs.toPlainText() if screen else ""
            raise RuntimeError(f"{exc}\n{log}") from exc
        finally:
            if screen:
                screen.close()
                app.processEvents()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--device", action="append", default=[], help="Opt-in read-only mirroring/screenshot test for this serial")
    args = parser.parse_args(argv)
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    root = Preferences().root / "diagnostics/selftest-data"
    root.mkdir(parents=True, exist_ok=True)
    report = Report(args.report or root.parent / "self-test.json")
    context = AppContext(root / "preferences")
    # Nothing on the GUI side is allowed to query a real device automatically.
    for timer in (context.devices.timer, context.devices.refresh_timer, context.tasks.timer,
                  context.sessions.timer, context.metrics.timer):
        timer.stop()
    execution = Execution(Task("Executable self-test", "diagnostics", None), queue.Queue(),
                          context.preferences.logs / f"self-test-{os.getpid()}.log")
    try:
        if report.check("bundled_runtime_checksums_and_paths", lambda: check_runtime(context)):
            tools = context.tools.snapshot()
            report.check("bundled_executables", lambda: check_tools(execution, tools))
            report.check("gui_pages_and_screenshot_preferences", lambda: check_gui(app, context, root))
            report.check("synthetic_gpcheck_build_sign_verify", lambda: check_build(execution, tools, root))
            report.check("simulated_install_and_emulator_shutdown", lambda: check_simulated_operations(execution, tools, root))
            # check_gui closes its managers; read-only live checks get a fresh context.
            stop_context(context)
            context = AppContext(root / "preferences")
            for timer in (context.devices.timer, context.devices.refresh_timer, context.tasks.timer,
                          context.sessions.timer, context.metrics.timer):
                timer.stop()
            for serial in dict.fromkeys(args.device):
                report.check("read_only_device:" + serial, lambda serial=serial: check_device(app, context, execution, tools, serial))
        return report.finish()
    finally:
        stop_context(context)
        app.processEvents()


if __name__ == "__main__":
    raise SystemExit(main())
