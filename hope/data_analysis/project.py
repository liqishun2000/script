"""The initial product profile and verifiable source references."""

import hashlib
import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_DATE = "2026-09-14"
DEFAULT_APP_ID = "1549182774"
DEFAULT_PACKAGE = "com.burn.glow.workout.beauty"
DEFAULT_CODE_DIR = Path("E:/code/overseas-lx-femfit2")
DEFAULT_EVENT_DOC = Path("E:/tem/健身广告场景和行为打点.xlsx")
BASELINE_COMMIT = "cb5d21e10a09105edbf8499912f43e3f4e9fa2ce"

AD_EVENTS = {"40101", "40102", "40201", "40202", "40300", "40301", "40302", "40303",
             "40401", "40402", "40404", "40405", "40406", "40501", "40502", "40503",
             "40504", "40505", "40506", "40600", "40609", "60601", "101801", "101802", "101803"}
FAILURE_EVENTS = {"40102", "40202", "40302", "40404", "40406", "60601", "101801", "101802", "101803"}
OPEN_SCENES = {"1", "2", "4", "5"}
INTERSTITIAL_SCENES = {"7", "9", "10", "12", "13", "16", "17", "18", "19", "20", "21", "24"}


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")
    return result.stdout.strip() if result.returncode == 0 else "unavailable"


def collect_source_evidence(code_dir):
    root = Path(code_dir)
    facts = []
    app_ads = "app/src/main/kotlin/com/example/femfit/ads/"
    specs = [
        ("preload", "启动预加载开屏、开屏插页和普通插页；回切不预加载普通插页", app_ads + "SdkAdsProvider.kt", "if (placement != AdPlacement.APP_RESUME)"),
        ("preload_detail", "进入训练详情页还会请求普通插页预加载", "feature/plan/src/main/kotlin/com/example/femfit/feature/plan/DayDetailScreen.kt", "interstitialGate.preload"),
        ("wait", "普通插页等待窗口为10秒，检查时要求宿主处于前台", app_ads + "InterstitialWait.kt", "val deadline = clock() + 10_000"),
        ("app_attribution", "App层归因拦截发生在SDK展示调用之前", app_ads + "SdkAdsProvider.kt", "if (checkAttribution && !areYouOk())"),
        ("app_cooldown", "App层冷却检查发生在SDK展示调用之前", app_ads + "SdkAdsProvider.kt", "!isDue(placement)"),
        ("mutex", "开屏展示或普通插页并发状态可提前结束普通插页流程", app_ads + "SdkAdsProvider.kt", "if (openShowing.get() || !interstitialShowing.compareAndSet"),
        ("no_event_show", "加载时已上报触发事件的路径使用无触发事件展示接口", app_ads + "SdkAdsProvider.kt", "GlowAdSdk.showIntersWithoutEvent"),
        ("cooldown_after_callback", "App层在SDK完成回调返回后写入展示冷却时间", app_ads + "SdkAdsProvider.kt", "if (shown) markShown(placement)"),
        ("debug_only", "App层广告调试日志仅在DEBUG构建输出", app_ads + "SdkAdsProvider.kt", "if (BuildConfig.DEBUG) Log.d"),
        ("open_duration", "线上开屏进度窗口为25秒", "core/ads/src/main/kotlin/com/example/femfit/core/ads/OpenAdTiming.kt", "const val DURATION_MS = 25_000L"),
    ]
    for key, description, relative, needle in specs:
        path = root / relative
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        line = next((n for n, text in enumerate(lines, 1) if needle in text), None)
        facts.append({"key": key, "description": description, "file": str(path), "line": line, "verified": line is not None})
    gradle = root / "app/build.gradle"
    match = re.search(r"com\.lx\.lib\.glow:libAd-default-admob:([^'\"]+)", gradle.read_text(encoding="utf-8")) if gradle.exists() else None
    sdk_version = match.group(1) if match else None
    sdk_hash = None
    if sdk_version:
        cache = Path.home() / ".gradle/caches/modules-2/files-2.1/com.lx.lib.glow/libAd-default-admob" / sdk_version
        archive = next(cache.rglob("*-sources.jar"), None) if cache.exists() else None
        if archive:
            sdk_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
            with zipfile.ZipFile(archive) as source:
                sdk_specs = [
                    ("sdk_open_priority", "SDK在特定配置下优先检查开屏，进度达到95%才检查插页候选", "com/burn/Advisaesolve/conlty/Rotateitable.kt", "if (progress >= 95)"),
                    ("sdk_trigger_fields", "SDK触发点仅显式传入广告类型和场景，关联不能依赖广告位ID必有", "com/burn/Advisaesolve/Frightstible.kt", "fun Quartzeather(scene: String, ad_x_type: String)"),
                    ("sdk_trigger_load", "带事件加载在发起加载前上报一次场景触发", "com/burn/Advisaesolve/conlty/Rotateitable.kt", "Frightstible.Quartzeather(scene_number, Statiodull.interstitial)"),
                    ("sdk_no_trigger", "无事件展示接口关闭needEvent，即40300触发事件，不等于关闭曝光打点", "com/lx/lib/api/GlowAdSdk.kt", "Rotateitable.Zonegant(scene_number, context, chkU, false"),
                ]
                for key, description, name, needle in sdk_specs:
                    lines = source.read(name).decode("utf-8").splitlines() if name in source.namelist() else []
                    line = next((n for n, text in enumerate(lines, 1) if needle in text), None)
                    facts.append({"key": key, "description": description, "file": f"{archive}!/{name}", "line": line, "verified": line is not None})
    commit = _git(root, "rev-parse", "HEAD")
    return {"root": str(root), "commit": commit, "branch": _git(root, "branch", "--show-current"),
            "expected_commit": BASELINE_COMMIT, "baseline_matches": commit == BASELINE_COMMIT,
            "worktree_status": _git(root, "status", "--short"), "sdk_version": sdk_version,
            "sdk_source_sha256": sdk_hash, "facts": facts}
