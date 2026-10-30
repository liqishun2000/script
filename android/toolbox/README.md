# Android Toolbox

Windows desktop application using PySide6. The existing standalone tools remain available.

## Run

From the repository root:

```powershell
python -m pip install -r android/toolbox/requirements.txt
python -m android.toolbox
```

Alternatively, run `android/start_toolbox.bat` or `python android/android_toolbox.py`.

The source version uses installed Android/Java tools. Settings displays the resolved dependencies
and accepts explicit overrides. The packaged `AndroidToolbox.exe` includes its own offline runtime;
the source tree does not contain the runtime binaries.

## Windows EXE

Copy `android/dist/AndroidToolbox.exe` to a Windows 10 (1809 or later) / Windows 11 x64 computer and
double-click it. Python, Qt, Java, Android SDK, ADB and scrcpy do not need to be installed. No runtime
dependencies are downloaded on the target computer. The single EXE extracts its resources on startup,
so the first launch takes longer and requires writable temporary and local application-data directories.
Physical devices still need USB debugging, device-side authorization and, where required, a USB driver.
An emulator must already exist on the computer to use emulator management.

Settings, screenshots, signing keys and history stay in `%LOCALAPPDATA%/AndroidToolbox` (or their
configured output locations). Replacing the EXE preserves this data. Bundled ADB is copied into a
verified, versioned cache under the user data directory so its server can outlive the EXE's temporary
extraction directory. Launches reuse the same cache; exiting does not kill a shared ADB server.
Settings > **第三方许可** displays the included component versions, sources and license notices.

As agreed for this packaging release, the existing independent performance-window issues remain:
the device window cannot open, and the app window incorrectly uses device metrics. These are separate
from packaging. Clean offline Windows verification remains pending; local isolated tests are reported
separately and are not evidence of a clean-machine test.

### Rebuild

Build on Windows x64 with 64-bit Python (the delivered build uses Python 3.14.2):

```powershell
python -m pip install -r android/toolbox/requirements-build.txt
python -m android.toolbox.download_runtime
powershell -NoProfile -ExecutionPolicy Bypass -File android/build_toolbox_exe.ps1
```

The script uses discovered tools by default and accepts `-Python`, `-PlatformTools`, `-Scrcpy`,
`-JavaHome`, `-Apktool` and `-BuildTools` paths for other build machines. `-Scrcpy` is the complete
extracted directory, not just its EXE. It validates pinned versions before creating ignored build
artifacts; it does not install dependencies or download toolchains automatically.

| Component | Pinned version |
| --- | --- |
| PySide6 / Qt | 6.11.2 |
| PyInstaller | 6.22.2 |
| Android platform-tools | 35.0.2 |
| scrcpy | 4.1 |
| Amazon Corretto JDK | 17.0.13.11.1 |
| Apktool | 3.0.2 |
| Android Build Tools | 37.0.0 (zipalign, apksigner and required DLLs) |

The build includes the complete scrcpy/JDK directories and license notices. Dynamic toolbox pages
are collected automatically; build helpers, tests and unrelated repository modules are excluded.
Only the synthetic APK fixture is included for offline diagnostics. Deliverables are
`AndroidToolbox.exe`, its `.sha256` checksum, and `AndroidToolbox.runtime.json` with versions and
per-file hashes. The target computer only needs the EXE.

### Verify the executable

Run diagnostics inside the executable without installing apps, sending device input or closing emulators:

```powershell
Start-Process -FilePath .\android\dist\AndroidToolbox.exe -ArgumentList '--self-test --report C:\Temp\toolbox-report.json' -Wait
```

Use `--device SERIAL` (repeatable) to opt into read-only device information, performance reads,
screen mirroring with input disabled, and screenshots. This starts the normal temporary scrcpy server
on the authorized device. It never installs the synthetic APK or changes the foreground app.
Diagnostics have their own profile under `AndroidToolbox/diagnostics/selftest-data` and do not change
the regular application's settings. The JSON report contains checks, errors, paths and exit status.

The build-side launcher copies the EXE to a Chinese path with spaces, strips developer environment
variables, leaves only Windows directories on PATH, blocks normal HTTP proxy access, and launches it
at 100% and 200% scale. The second run verifies persisted screenshot settings:

```powershell
python -m android.toolbox.tests.bundle_smoke
# Optional read-only device checks:
python -m android.toolbox.tests.bundle_smoke --device YOUR_SERIAL
```

It also opens two ordinary GUI instances concurrently, verifies that they share one complete ADB
cache, and closes only those instances. APK builds use relative native-tool arguments to support
Chinese workspace paths, without changing the computer's locale or creating virtual drives.

Reports and layout images are saved under `android/dist/verification/`. These local tests are not an
offline-network isolation boundary. Final clean-system acceptance is to copy only the EXE onto a clean
offline Windows 10/11 x64 computer and repeat the same diagnostics and authorized device checks.

## Features

- APK/XAPK/APKS/APKM batch installation, split APKs and OBB transfer; individual results and failed-item retry.
- GPCheck analysis, original-package installation with the Play Store installer, supported Manifest patches,
  signing and launch verification. Unsupported patterns remain unsupported. Signature conflicts never
  automatically uninstall an existing application. Cleaner permissions are optional and disabled by default.
- SDK emulator shutdown, with disappearance verification. Physical devices are excluded.
- Shared device selection, background FIFO tasks, step-boundary cancellation, bounded log rendering,
  log export, task history and settings. A queued task captures its device, inputs and tools at submission.

On the install page, click a row to select one package, use Ctrl for multiple packages or Shift for a
range, then click **安装选中项（N）**. **安装全部（N）** submits every file in the list.
The file count shows the total and selected counts. **重试失败项** retries all failed files in the list,
regardless of the current selection. Installation actions stay disabled while the submitted job is pending.

In **设备详情** and **当前界面**, the **概览** tab supports dragging to select text, double-clicking a
word, Ctrl+A, Ctrl+C and the standard right-click copy menu. **复制全部** copies all currently displayed
overview fields. While text is selected or a selection/copy-menu gesture is in progress, overview display
updates pause so copying is not interrupted. Sampling continues; clearing the selection displays the latest
result. Switching devices or disconnecting clears the overview and any pending result.

Task cancellation stops subsequent steps. The current command finishes or times out (10 minutes by
default; device queries and emulator shutdown use shorter limits). Completed changes are not rolled back.
Interrupted jobs are recorded after restart but never automatically replayed. A failed or cancelled GPCheck
build may leave evidence and partial output; analyze again to create a fresh workspace before rebuilding.

Preferences, the latest 100 completed task records and their logs live in `%LOCALAPPDATA%/AndroidToolbox`.
Pending tasks are retained regardless of that limit. Workspaces and signing files are kept separately and
are not deleted when task history is cleared. Passwords stay in memory; command logging redacts signing
password arguments. The default lab signature uses alias `android-lab` and password `android` and creates
a per-user key on the first build. Configure a separate key and password when a different signature is needed.

## Extension Contract

1. Add a module with a page class accepting `AppContext`. `widgets.Page` provides inline status/error handling.
2. Register one `ToolSpec` in `registry.builtins()`: stable ID, title, category, standard Qt icon, importable
   `module:PageClass`, and dependencies. The window loads and caches pages lazily; module IDs must be unique.
3. Use `context.tools.snapshot()` and `context.target()` in the UI thread before submitting an operation.
   Copy all UI input into local immutable values. Workers must not read or modify widgets or preferences.
4. Submit with `context.tasks.submit(title, module_id, operation, target)`. The callable takes `Execution`
   and returns `Outcome(status, items, output, value)` or `None`. Status is `success`, `partial` or `failed`;
   each item has `name`, `status`, `detail`. `value` is an in-memory domain result; it is never persisted.
5. Use `Execution.run()` for child processes, `log()` for output, `checkpoint()` between local stages,
   and `item()` for incremental results. Do not catch `Cancelled` as an ordinary item failure.
6. Handle `context.tasks.finished` by task ID on the UI thread. Keep core logic free of GUI dependencies.
   Device commands must always include the captured serial; device discovery itself is unscoped.

New modules do not edit other pages or implement their own device polling, worker threads or log panes.
The registration test adds a sample module to the existing window without changing it.

## Device Observations

Device details and current Activity/Window follow the selected device. Visible pages refresh every
30 seconds and 2 seconds respectively; automatic refresh can be paused. Raw command output and
copyable snapshots are available. Foreground transitions retain the latest 100 observations in memory.
Activity owner and focused window are separate: keyboards and dialogs may hold window focus.
Missing vendor fields remain unavailable rather than becoming zero. Successive dumps are not atomic.

`AppContext.selection_changed` announces actual selection changes. Live modules use
`context.sessions.subscribe(owner, serial, kind)` and `unsubscribe(owner)` instead of the finite task
queue. Consumers share one collector per device and observation kind. Results are delivered on the
Qt thread; generations discard results after unsubscribe or disconnect. Pages release subscriptions
when hidden; reconnecting the same device resumes active subscriptions. Each command has an 8-second
timeout and cancellation is checked between commands. Shutdown prevents further commands; an in-flight
read may finish within that timeout. No packages are installed and no device settings are changed.

Performance history and Perfetto analysis remain subsequent batches.

## Performance Monitoring

设备监测和 App 监测使用独立采样器，每个设备与目标只保留一个采样任务，不进入安装任务队列。
设备指标包括 CPU 总使用率、内存、电量和温度服务状态；App 指标包括 PID、CPU、TOTAL PSS、Native
PSS 和 Graphics PSS。采样结果只在 Qt 线程更新，设备切换或断线不会把旧结果写入新目标。
当前版本先提供实时窗口，历史持久化、曲线、帧耗时、网络和 Perfetto 追踪放在下一批。

## Screen Control

The Screen Control page opens one independent window per selected device. Windows remain bound
to their original serial. Mouse gestures and keyboard/clipboard input use the official scrcpy engine;
the toolbar provides Back, Home, Recents, Power, volume, screenshots, fullscreen, quality and reconnect.
Choose or enter an absolute path for the shared screenshot directory on the Screen Control page and
click 保存目录. Changes apply to the next capture in every open screen window. 恢复默认 restores the
`screenshots` folder under the configured output directory. PNG screenshots are saved directly in the
selected directory, which is created on capture if needed.
Changing quality reconnects that window. Disconnecting pauses it; reconnecting the same serial resumes.

Windows 10/11 x64 is currently supported. Prepare the pinned runtime once:

```powershell
python -m android.toolbox.download_runtime
```

The helper downloads the official [scrcpy 4.1 Windows archive](https://github.com/Genymobile/scrcpy/releases/tag/v4.1)
and verifies SHA-256 `5b12172b3264b2889f4583ee64752ce832e29bc8b1089dca81093459697165db`.
The complete extracted directory, including DLLs, server and license, is kept in `runtime/scrcpy/`
(ignored by Git). Alternatively configure an existing `scrcpy.exe` in Settings, keeping its companion
files beside it. GUI startup does not download dependencies. The EXE build includes this entire directory
and all required third-party license notices; this helper prepares the build/development input.

Native HWND lookup is restricted to the owned scrcpy PID. Qt embeds the window only after the first
texture is ready. Software rendering is used because the tested GPU backends could clip after native
reparenting/resizing. This favors reliable embedded resizing and may cost more CPU. Native child clicks
restore keyboard focus across the Qt/SDL threads. A window's exit closes its own process; it never kills
the ADB server or another scrcpy session.
Device input uses bounded QProcess commands outside the install queue and captures the original serial.
Normal Ctrl+V uses scrcpy clipboard synchronization; device IME/app restrictions still apply.

Optional live smoke test (changes the device's foreground UI, opens Recents/Home and notification shade):

```powershell
python -m android.toolbox.tests.screen_smoke --serial YOUR_SERIAL
```

Add `--settings-input` to open Settings search and verify Chinese clipboard paste via native mouse and
keyboard events. This optional check requires Settings with a Search accessibility label in Chinese or
English. Screenshots are local under `%TEMP%/toolbox-screen-visual`; they may contain device screen data.
The test restores the host clipboard and removes its device-side UI hierarchy dump.
Repeat with `QT_SCALE_FACTOR=2` for scaled layouts. Native desktop captures and pixel variation checks
are used because Qt widget-only captures omit the external GPU surface.

## Bundled Runtime Layout

Resource lookup priority is explicit setting, bundled runtime, then host discovery. Frozen-resource paths
use `sys._MEIPASS`; mutable data uses the user data directory, never the extraction directory.

```text
runtime/
  scrcpy/scrcpy.exe             # Include server, DLLs and license from the verified archive.
  platform-tools/adb.exe        # Include matching platform-tools DLLs.
  jdk/bin/java.exe              # Include the complete compatible JDK runtime.
  jdk/bin/keytool.exe
  apktool/apktool.jar
  build-tools/zipalign.exe      # Include matching DLLs and remaining required tools.
  build-tools/lib/apksigner.jar
```

The Windows EXE contains Python, Qt, these dependencies and required runtime libraries and notices.
The runtime manifest records component versions and hashes. Validate on a clean offline machine after
packaging. USB drivers and device-side USB debugging authorization remain prerequisites for phones.

## Verification

```powershell
python -m unittest discover -s android/toolbox/tests -v
```

From `android/removeGpCheck`:

```powershell
python -m unittest discover -s tests -v
```

Tests cover scoped ADB calls, batch failures, shutdown confirmation, command timeout, cancellation,
queue ordering, history recovery, snapshot isolation, navigation state, small windows and module registration.
GUI tests mock device discovery and do not install packages or close real devices.

Optional real build/signing test, using only the synthetic fixture in this test directory:

```powershell
$env:TOOLBOX_INTEGRATION = "1"
python -m unittest discover -s android/toolbox/tests -p test_integration.py -v
```

Native screenshot checks (repeat at `1`, `1.25`, `1.5`, `2`):

```powershell
$env:QT_SCALE_FACTOR = "1.5"
python -m android.toolbox.tests.visual_smoke
```
