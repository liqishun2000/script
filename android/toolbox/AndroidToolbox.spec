# Build through android/build_toolbox_exe.ps1 (runtime validation and staging first).
import os
from pathlib import Path

import PySide6
from PyInstaller.utils.hooks import collect_submodules

toolbox = Path(SPECPATH)
repo = toolbox.parents[1]
staging = Path(os.environ.get("ANDROID_TOOLBOX_RUNTIME", repo / "android/build/toolbox-runtime"))
if not (staging / "runtime/manifest.json").is_file():
    raise SystemExit("Run android/build_toolbox_exe.ps1 to prepare the runtime first.")

# Page factories use importlib. Collect future registered pages automatically too.
hidden = collect_submodules(
    "android.toolbox",
    filter=lambda name: not any(part in name.split(".") for part in
                               ("tests", "build_support", "download_runtime")),
)
msvc = [(str(path), ".") for path in Path(PySide6.__file__).parent.glob("*.dll")
        if path.name.lower().startswith(("msvcp", "vcruntime", "concrt", "vcomp"))]

analysis = Analysis(
    [str(repo / "android/android_toolbox.py")],
    pathex=[str(repo)],
    binaries=msvc,
    # Third-party executables are data: preserve their directory layout and DLLs.
    datas=[(str(staging / "runtime"), "runtime"),
           (str(toolbox / "tests/fixtures/sample"), "android/toolbox/selftest_fixture")],
    hiddenimports=hidden,
    excludes=["tkinter", "tkinterdnd2", "matplotlib", "numpy", "pandas", "pytest"],
    noarchive=False,
)
archive = PYZ(analysis.pure)
exe = EXE(
    archive, analysis.scripts, analysis.binaries, analysis.datas, [],
    name="AndroidToolbox", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False, disable_windowed_traceback=False,
    uac_admin=False,
)
