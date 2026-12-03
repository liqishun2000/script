"""Freeze released code / SDK evidence without switching the Android worktree."""

import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import requests

from .collection import write_json
from .splash_capture import PROFILES

DEFAULT_REPO = Path("E:/code/overseas-lx-xpx-sweep2")


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            encoding="utf-8", check=True)
    return result.stdout


def excerpt(name, content, needles, radius=6):
    lines = content.splitlines()
    found = []
    for needle in needles:
        matches = [i for i, line in enumerate(lines) if needle in line]
        for i in matches[:8]:
            found.append({"file": name, "needle": needle, "line": i + 1,
                          "text": "\n".join(f"{j + 1}: {lines[j]}" for j in
                                            range(max(0, i - radius), min(len(lines), i + radius + 1)))})
    return found


def sdk_archive(profile, directory, artifact="libAd-default-topon"):
    filename = f"{artifact}-{profile['sdk_version']}-sources.jar"
    target = directory / filename
    if target.exists():
        with ZipFile(target):
            pass
        return target
    cache = Path.home() / ".gradle/caches/modules-2/files-2.1" / profile["sdk_group"]
    cache = cache / artifact / profile["sdk_version"]
    candidate = next(cache.glob(f"*/{filename}"), None)
    if candidate:
        shutil.copyfile(candidate, target)
    else:
        # Repository SDK source downloads never use the data-platform session.
        url = ("http://nexus.hopenebula.com:8081/repository/hopemobi_android_group/"
               + profile["sdk_group"].replace(".", "/") + "/" + artifact + "/"
               + profile["sdk_version"] + "/" + filename)
        response = requests.get(url, timeout=(15, 90))
        response.raise_for_status()
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(response.content)
        with ZipFile(temporary):
            pass
        temporary.replace(target)
    return target


def freeze_sources(base, repo=DEFAULT_REPO):
    directory = Path(base) / "source"
    directory.mkdir(parents=True, exist_ok=True)
    sdk_dir = Path(base) / "sdk"
    sdk_dir.mkdir(parents=True, exist_ok=True)
    result = {"repository": str(repo), "branch_at_capture": git(repo, "branch", "--show-current").strip(),
              "head_at_capture": git(repo, "rev-parse", "HEAD").strip(),
              "worktree_status": git(repo, "status", "--short").strip(), "profiles": {}}
    for product, profile in PROFILES.items():
        prefix, release = profile["prefix"], profile["release"]
        files = [f"{prefix}/ui/splash/{n}.kt" for n in
                 ("SplashActivity", "GoActivity", "WelcomeModel", "GoModel")]
        files += [f"{prefix}/contsant/Scene.kt", f"{prefix}/contsant/EventKey.kt"]
        if product == "deep":
            files += [f"{prefix}/ui/splash/SplashAdPolicy.kt",
                      "app/src/main/resconfigs/kb/1010839970/java/com/example/test/cl/common/AdEntra2.kt"]
            dependencies = "app/src/main/resconfigs/kb/1010839970/dependencies.gradle"
        else:
            files += [f"{prefix}/common/AdEntra2.kt"]
            dependencies = "app/build.gradle"
        code_dir = directory / product
        code_dir.mkdir(exist_ok=True)
        evidence, hashes = [], []
        for relative in files:
            content = git(repo, "show", f"{release}:{relative}")
            target = code_dir / Path(relative).name
            target.write_text(content, encoding="utf-8")
            hashes.append({"repository_path": relative, "saved_file": str(target.relative_to(Path(base))),
                           "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
            evidence += excerpt(relative, content, (
                "MIN_AD_SHOW_PROGRESS", "LATE_PHASE_START_PROGRESS", "onlyOpenInt", "hasOpenInt(",
                "hasSplash(", "it <= 50", "it > 50", "it >= 9", "DURATION", "count = 200",
                "startScene(", "prepareAdShow", "markAdStep", "showIntersWithoutEvent",
                "100101", "100103", "100112", "100214", "100301", "100302",
                "postResidentNotice", "onlyAlertOnce",
            ))
        content = git(repo, "show", f"{release}:{dependencies}")
        # Freeze only artifact coordinates, never signing / repository auth configuration.
        dependency_lines = [line.strip() for line in content.splitlines()
                            if profile["sdk_group"] + ":" in line]
        sdk = sdk_archive(profile, sdk_dir)
        nty_version = re.search(re.escape(profile["sdk_group"]) + r":libNty-specialUse:([^\"']+)", content)
        if not nty_version:
            raise ValueError("The released notification SDK coordinate is missing.")
        nty = sdk_archive(dict(profile, sdk_version=nty_version.group(1)), sdk_dir, "libNty-specialUse")
        nty_evidence = []
        with ZipFile(nty) as archive:
            for name in archive.namelist():
                if name.endswith((".kt", ".java")):
                    nty_evidence += excerpt(name, archive.read(name).decode("utf-8", "replace"),
                                            ("fun postResidentNotice", "setOnlyAlertOnce", "onlyAlertOnce: Boolean"), radius=8)
        sdk_evidence = []
        with ZipFile(sdk) as archive:
            for name in archive.namelist():
                if not name.endswith((".kt", ".java")):
                    continue
                content = archive.read(name).decode("utf-8", "replace")
                sdk_evidence += excerpt(name, content, (
                    "fun hasSplash", "fun hasOpenInt", "fun hasOpen", "fun startScene",
                    "fun showOpenWithOpenIntPriority", "fun whispeealing", "fun decacies",
                    "fun Comprnvest", "fun Consview", "fun stereo", "value.toFloat() / 1000",
                    "value.toFloat() / 1000000", "valueMicros", "40300",
                    "fun Humidoster", "fun Radiubrate", "fun Signidance", "fun Addivity",
                ), radius=8)
        diff_paths = git(repo, "diff", "--name-only", release, profile["branch_snapshot"],
                         "--", "app/src/main/java", "app/src/main/resconfigs").splitlines()
        relevant_diff = git(repo, "diff", release, profile["branch_snapshot"], "--",
                           f"{prefix}/ui/splash", f"{prefix}/common/AdEntra2.kt")
        (code_dir / "branch_after_release.diff").write_text(relevant_diff, encoding="utf-8")
        result["profiles"][product] = {"profile": profile, "source_hashes": hashes,
                                       "sdk_source_sha256": hashlib.sha256(sdk.read_bytes()).hexdigest(),
                                       "sdk_file": str(sdk.relative_to(Path(base))),
                                       "nty_source_sha256": hashlib.sha256(nty.read_bytes()).hexdigest(),
                                       "nty_file": str(nty.relative_to(Path(base))),
                                       "nty_version": nty_version.group(1), "nty_evidence": nty_evidence,
                                       "dependency_coordinates": dependency_lines,
                                       "code_evidence": evidence, "sdk_evidence": sdk_evidence,
                                       "branch_changes_after_release": diff_paths}
    write_json(directory / "evidence.json", result)
    return result
