"""Record local code evidence for the Antivirus Flux 2.0.0.1 release."""

import argparse
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile

from .project import ROOT

APP_REPOSITORY = Path("E:/code/overseas-lx-xpx-sweep2")
FIRST_COMMIT = "ea3e2ba7"
RELEASE_COMMIT = "5bc19cf5"
NOTIFICATION_CHANGE = "431ea5ed"
NOTIFICATION_REVERT = "6d2207a6"
LOADING_REVERT = "e42df18c"
DATA_DIRECTORY = ROOT / "data/antivirus_flux/2026-10-12"
SOURCE_PREFIX = "app/src/main/java/com/example/test/cl/"
SOURCE_FILES = [
    "common/AdEntra2.kt", "tzl_new/NoticeImpl.kt", "tzl_new/NotifyCZScheHelper.kt",
    "common/Dot/DotUtil.kt", "contsant/EventKey.kt", "contsant/Scene.kt",
    "ui/splash/SplashActivity.kt", "ui/splash/GoActivity.kt",
    "ui/splash/WelcomeModel.kt", "ui/splash/GoModel.kt",
]


def git(repository, *args):
    return subprocess.run(["git", *args], cwd=repository, check=True,
                          capture_output=True, encoding="utf-8").stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=APP_REPOSITORY)
    parser.add_argument("--directory", type=Path, default=DATA_DIRECTORY)
    args = parser.parse_args()
    repo, base = args.repo, args.directory
    commits = {key: git(repo, "rev-parse", ref).strip() for key, ref in {
        "baseline": FIRST_COMMIT + "^", "first": FIRST_COMMIT,
        "release": RELEASE_COMMIT, "notification_change": NOTIFICATION_CHANGE,
        "notification_revert": NOTIFICATION_REVERT, "loading_revert": LOADING_REVERT,
        "pending_head": "HEAD",
    }.items()}
    for earlier, later in [("baseline", "release"), ("release", "notification_revert"),
                           ("notification_revert", "pending_head")]:
        git(repo, "merge-base", "--is-ancestor", commits[earlier], commits[later])
    base.mkdir(parents=True, exist_ok=True)
    captured = {}
    for version, revision in [("2.0.0.0_baseline", commits["baseline"]),
                              ("2.0.0.1", commits["release"]),
                              ("2.0.0.2_pending", commits["pending_head"])]:
        captured[version] = {}
        for relative in SOURCE_FILES:
            content = git(repo, "show", revision + ":" + SOURCE_PREFIX + relative)
            target = base / "app_source" / version / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            captured[version][relative] = {
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "snapshot": str(target),
            }
    before, released, pending = [captured[key] for key in captured]
    unchanged = {relative: before[relative]["sha256"] == released[relative]["sha256"]
                 for relative in SOURCE_FILES}
    restored = {relative: before[relative]["sha256"] == pending[relative]["sha256"]
                for relative in ["common/AdEntra2.kt", "ui/splash/GoActivity.kt",
                                 "ui/splash/SplashActivity.kt"]}
    dependency_pattern = r"com\.lx\.lib\.antiflux:(lib(?:Ad|Nty)[^:'\"]*):([^'\"]+)"
    dependencies = {
        name: dict(re.findall(dependency_pattern, git(repo, "show", sha + ":app/build.gradle")))
        for name, sha in [("baseline", commits["baseline"]), ("release", commits["release"])]
    }
    sdk_version = dependencies["release"]["libNty-specialUse"]
    sdk_cache = (Path.home() / ".gradle/caches/modules-2/files-2.1/com.lx.lib.antiflux"
                 / "libNty-specialUse" / sdk_version)
    jar = next(sdk_cache.rglob("*-sources.jar"))
    entries = [
        "com/lx/lib/api/AntifluxNtySdk.kt",
        "medinsil/fernes/hosuscl/Disuge.kt",
        "medinsil/fernes/hosuscl/invrumen/mf/Attement.kt",
        "medinsil/fernes/hosuscl/invrumen/mf/EnsileActivity.kt",
        "medinsil/fernes/hosuscl/invrumen/mf/VanishtivityService.kt",
    ]
    with ZipFile(jar) as source:
        for entry in entries:
            target = base / "sdk_source" / entry
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read(entry))
    for name, revisions, paths in [
        ("release_changes.patch", [commits["baseline"], commits["release"]],
         ["app/src", "app/build.gradle"]),
        ("pending_fixes.patch", [commits["release"], commits["pending_head"]],
         [SOURCE_PREFIX]),
    ]:
        (base / name).write_text(git(repo, "diff", *revisions, "--", *paths), encoding="utf-8")
    evidence = {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "repository": str(repo), "branch": git(repo, "branch", "--show-current").strip(),
        "commits": commits, "source_files": captured,
        "unchanged_in_release": unchanged, "restored_to_baseline": restored,
        "dependencies": dependencies, "sdk_sources_jar": str(jar),
        "sdk_sources_sha256": hashlib.sha256(jar.read_bytes()).hexdigest(),
        "release_commits": git(repo, "log", "--reverse", "--format=%H %cs %s",
                               commits["baseline"] + ".." + commits["release"]).splitlines(),
        "pending_runtime_files": git(repo, "diff", "--name-only", commits["release"],
                                     commits["pending_head"], "--", "app/src").splitlines(),
        "released_runtime_files": git(repo, "diff", "--name-only", commits["baseline"],
                                      commits["release"], "--", "app/src").splitlines(),
        "release_status": "2.0.0.2 has not been released, as confirmed by the user",
    }
    (base / "release_evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Code snapshots saved; notification tracking unchanged:", unchanged["tzl_new/NoticeImpl.kt"])
    print("SDK dependencies unchanged:", dependencies["baseline"] == dependencies["release"])
    print("All three affected files restored to baseline:", all(restored.values()))


if __name__ == "__main__":
    main()
