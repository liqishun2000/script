"""Reconciled Rhythm notification splash entries, with offline code/SDK evidence."""

import argparse
import bisect
import csv
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

import requests
from bs4 import BeautifulSoup

from .capture import aggregate_filters, validate_records
from .collection import IncompleteCollection, Page, collect, verify_inputs, write_json
from .music_user import (APP_ID, APP_NAME, DEFAULT_DOC, PACKAGE, PRODUCT_ID, UTC_OFFSET,
                         clock_text, git_read, read_music_catalog, safe_params, sha256)
from .platform import CredentialsRequired, PlatformClient, PlatformError
from .project import ROOT
from .splash_capture import event_groups
from .splash_sources import excerpt
from .storage import day_bounds, iter_records, parse_time

DEFAULT_CODE = Path("E:/code/overseas-lx-stream")
TZ = timezone(timedelta(hours=UTC_OFFSET))
SCENES = {"1": "普通启动", "2": "后台回切", "4": "消息通知", "5": "常驻通知", "6": "媒体通知"}
COHORTS = {"0": "新用户", "1": "老用户"}
EVENT_IDS = (100101, 100103, 100104, 100107, 100112, 100116, 100120, 100206,
             100210, 100214, 100301, 100302, 100304, 100305, 101301, 101302,
             101701, 101703, 40101, 40102, 40201, 40202, 40300, 40301, 40302,
             40303, 40402, 40404)
CAUSES = {
    "shown": "已关联曝光", "ambiguous": "时钟或入口关联不确定", "environment": "SDK环境拦截",
    "guard": "SDK其他展示前拦截", "show_failure": "SDK展示失败", "dispatched": "已调用展示但无曝光",
    "page_left": "填充时页面已离开", "network": "无填充且有网络错误",
    "no_fill": "无填充且有其他请求错误", "timeout": "等待结束仍无可用填充证据",
    "filled": "存在填充但未派发展示", "unknown": "流程未结束或证据不足",
}
PREFIX = "app/src/main/java/com/vibestream/music/"
ANDROID_FILES = [PREFIX + p for p in (
    "ui/launch/StartupScreenActivity.kt", "ui/launch/ReturnScreenActivity.kt",
    "ui/launch/ForegroundReturnMonitor.kt", "ui/common/BaseActivity.kt",
    "ads/AdGateway.kt", "ads/SplashAdPolicy.kt", "ads/LaunchAdScenes.kt",
    "notification/NotificationGateway.kt")] + ["app/src/main/AndroidManifest.xml"]
SDK_FILES = {
    "libBase": ["com/terhy/player/kb/Positnland.kt", "com/terhy/player/kb/Commcker.kt"],
    "libAd-default-topon": ["com/lx/lib/api/RhytAdSdk.kt", "com/terhy/player/kb/Inhacute.kt",
        "com/terhy/player/Occuetch.kt", "com/terhy/player/kb/Viscoation.kt",
        "com/terhy/player/kb/traproast/Removecement.kt", "com/terhy/player/kb/traproast/Grievepart.kt",
        "com/terhy/player/kb/traproast/Camprest.kt", "com/terhy/player/kb/hypothapable/Affoetin.kt"],
    "libNty-specialUse": ["com/lx/lib/api/RhytNtySource.kt", "com/terhy/player/kb/CombusallureActivity.kt"],
}


def date_defaults(date=None, compare_date=None, trend_days=5):
    primary = Date.fromisoformat(date) if date else datetime.now(TZ).date() - timedelta(days=1)
    compare = Date.fromisoformat(compare_date) if compare_date else primary - timedelta(days=1)
    if not 1 <= trend_days <= 31 or compare >= primary:
        raise ValueError("Use 1..31 trend days and a comparison date earlier than the primary date.")
    if primary >= datetime.now(TZ).date():
        raise ValueError("The primary date must be a completed UTC-8 reporting day.")
    return primary.isoformat(), compare.isoformat(), (primary - timedelta(days=trend_days - 1)).isoformat()


def scope(date, compare_date, trend_start, version):
    return {"contract": "rhythm-notification-splash-v1", "product_id": PRODUCT_ID,
        "app_id": APP_ID, "package": PACKAGE, "utc_offset": UTC_OFFSET,
        "package_policy": "capture all selector packages; analyze the exact released package separately",
        "date": date, "compare_date": compare_date, "trend_start": trend_start,
        "version": version, "event_ids": list(EVENT_IDS), "cohorts": ["0", "1"]}


def grouped_counts(payload, dimensions):
    rows = event_groups(payload, dimensions)
    return {(str(r["eventId"]), str(r.get("appVersionName") or ""), str(r["userType"])):
            int(r["eventCount"]) for r in rows}


def query_day(client, date, version=None, attempts=3, *, event_ids=EVENT_IDS):
    """The log endpoint is limit-only; verify every event/version/server cohort."""
    aq = aggregate_filters(client, date, PRODUCT_ID, event_ids, version)
    aq["group"] += ["user_type"]
    for attempt in range(attempts):
        before = client.query("events", aq)
        expected = grouped_counts(before, aq["group"])
        cohorts = {k[2] for k in expected}
        if not cohorts <= set(COHORTS):
            raise IncompleteCollection("An unknown server cohort was returned.")
        cohort_proofs = {}
        for cohort in sorted(cohorts):
            cq = dict(aq, userTypes=[cohort])
            cp = client.query("events", cq)
            if grouped_counts(cp, cq["group"]) != {k: v for k, v in expected.items() if k[2] == cohort}:
                raise IncompleteCollection("The server cohort filter disagrees with its event grouping.")
            cohort_proofs[cohort] = {"query": cq, "response": cp}
        envelopes, queries = [], []
        for ver, cohort in sorted({(k[1], k[2]) for k in expected}):
            wanted = Counter({(eid, v): n for (eid, v, u), n in expected.items() if (v, u) == (ver, cohort)})
            partitions = [wanted] if sum(wanted.values()) <= 100_000 else [Counter({k: n}) for k, n in wanted.items()]
            for part in partitions:
                count = sum(part.values())
                if count > 500_000:
                    raise IncompleteCollection("Split an event/version/cohort exceeding the verified log limit.")
                q = client.filters(date, PRODUCT_ID, ver)
                q.update(eventIds=sorted({int(k[0]) for k in part}), userTypes=[cohort],
                         limit=str(max(1000, count + 1)))
                payload = client.query("logs", q)
                if payload.get("success") is False:
                    raise PlatformError("The log query was rejected.")
                records = payload["aaData"]
                queries.append(q)
                # Do not use raw userType/days fields or response totals as proof.
                for record in records:
                    if not record.get("appPackageName") or not record.get("userPseudoId"):
                        raise IncompleteCollection("Unexpected package or missing analysis identity.")
                try:
                    validate_records(records, part, APP_ID, date, UTC_OFFSET)
                except IncompleteCollection:
                    break
                envelopes.extend({"cohort": cohort, "record": r} for r in records)
            else:
                continue
            break
        after = client.query("events", aq)
        current = grouped_counts(after, aq["group"])
        actual = Counter((str(e["record"]["eventId"]), str(e["record"]["appVersionName"]), e["cohort"])
                         for e in envelopes)
        if expected == current == actual:
            return envelopes, {"query": aq, "before": before, "after": after,
                "cohort_proofs": cohort_proofs, "log_queries": queries, "attempts": attempt + 1,
                "completion_basis": "Exact event/version/server-cohort counts before and after capture."}
    raise IncompleteCollection("Logs were truncated or aggregates changed; a complete capture could not be established.")


def freeze_source(repo, ref, directory):
    commit = git_read(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    files, facts, sdk = {}, [], []

    def save(relative, raw):
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        files[relative] = sha256(target)
        return raw.decode("utf-8", "replace")

    needles = ("override fun onPause", "fun finishAd", "fun handleProgressAction", "fun beginLaunch",
        "SPLASH_DURATION_MS =", "showOpenInterstitial(sceneId, this)", "fun canUse", "startScene(",
        "fun internilling", "fun lunion", 'errorType = "5"', "fun isPageLiving", "!this.isPageLiving()",
        "fun dullough", "fun genent", "fun Ecolrnal", "fun Dredgevasion", "fun fascirtake",
        "fun Subsurer", "fun forSource", "fun select(")
    for path in ANDROID_FILES:
        content = git_read(repo, "show", f"{commit}:{path}")
        saved = "android/" + path
        save(saved, content.encode("utf-8"))
        facts += excerpt(saved, content, needles, radius=9)
    build = git_read(repo, "show", f"{commit}:app/build.gradle.kts")
    coordinates = re.findall(r'implementation\("(com\.lx\.lib\.rhyt:[^"\s]+)"\)', build)
    for coordinate in coordinates:
        group, artifact, version = coordinate.split(":")
        if artifact not in SDK_FILES:
            continue
        cache = Path.home() / ".gradle/caches/modules-2/files-2.1" / group / artifact / version
        archive = next(cache.glob(f"*/{artifact}-{version}-sources.jar"), None)
        if archive is None:
            raise ValueError(f"Missing exact cached SDK sources: {artifact}:{version}")
        sdk.append({"coordinate": coordinate, "archive_sha256": sha256(archive)})
        with ZipFile(archive) as z:
            for name in SDK_FILES[artifact]:
                relative = f"sdk/{artifact}/{name}"
                content = save(relative, z.read(name))
                facts += excerpt(relative, content, needles, radius=9)
    if {s["coordinate"].split(":")[1] for s in sdk} != set(SDK_FILES):
        raise ValueError("The Android reference did not resolve all required exact SDK artifacts.")
    history = []
    for candidate in ("480ce903", "6484824"):
        baseline = git_read(repo, "rev-parse", f"{candidate}^{{commit}}").strip()
        diff = git_read(repo, "diff", baseline, commit, "--", *ANDROID_FILES)
        relative = f"history/{baseline[:12]}-to-reference.diff"
        save(relative, diff.encode("utf-8"))
        history.append({"commit": baseline, "diff": relative,
            "release_mapping_verified": False, "description": "Historical source candidate, not proof of an online build."})
    return {"root": str(repo.resolve()), "commit": commit, "requested_ref": ref,
        "release_mapping_verified": False, "files": files, "facts": facts, "sdk": sdk,
        "historical_candidates": history,
        "limitation": "尚无线上构建与Git提交的可靠对应证据；历史与当前源码用于解释候选路径。"}


def capture_snapshot(client, root, requested, catalog, code_dir, code_ref):
    page = client.login()
    soup = BeautifulSoup(page.text, "html.parser")
    clean = lambda value: "".join(c for c in value if unicodedata.category(c) != "Cf").strip()
    products = [o["value"] for o in soup.select("#appId option[value]") if clean(o.get_text()) == APP_NAME]
    zone = re.search(r'var\s+timeZone\s*=\s*"(-?\d+)"', page.text)
    if products != [PRODUCT_ID] or not zone or int(zone.group(1)) != UTC_OFFSET:
        raise IncompleteCollection("The authenticated product or timezone could not be verified.")
    stamp = datetime.now(timezone.utc)
    directory = root / stamp.strftime("capture-%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True)
    source = freeze_source(code_dir, code_ref, directory / "source")
    write_json(directory / "source_evidence.json", source)
    write_json(directory / "event_catalog.json", catalog)
    start = min(requested["trend_start"], requested["compare_date"])
    q = aggregate_filters(client, start, PRODUCT_ID, EVENT_IDS, requested["version"])
    q.update(endDate=requested["date"].replace("-", ""))
    q["group"] += ["user_type"]
    events = client.query("events", q)
    event_groups(events, q["group"])
    scene_q = aggregate_filters(client, start, PRODUCT_ID, [40300, 40301, 40303], requested["version"])
    scene_q.update(endDate=q["endDate"], eventParam="scene")
    scene_q["group"] += ["user_type", "scene"]
    scene_payload = client.query("events", scene_q)
    event_groups(scene_payload, scene_q["group"])
    aggregates = {"events_trend": {"query": q, "response": events},
                  "scene_trend": {"query": scene_q, "response": scene_payload}}
    segment_q = dict(scene_q, startDate=requested["date"].replace("-", ""),
                     group=scene_q["group"] + ["country", "source"])
    segments = client.query("events", segment_q)
    event_groups(segments, segment_q["group"])
    aggregates["country_source"] = {"query": segment_q, "response": segments}
    if Date.fromisoformat(requested["date"]) + timedelta(days=1) == datetime.now(TZ).date():
        partial_q = dict(scene_q, startDate=datetime.now(TZ).strftime("%Y%m%d"),
                         endDate=datetime.now(TZ).strftime("%Y%m%d"))
        partial = client.query("events", partial_q)
        event_groups(partial, partial_q["group"])
        aggregates["partial_day"] = {"query": partial_q, "response": partial}
    write_json(directory / "aggregates.json", aggregates)
    days = {}
    dates = {requested["compare_date"]}
    current = Date.fromisoformat(requested["trend_start"])
    while current <= Date.fromisoformat(requested["date"]):
        dates.add(current.isoformat())
        current += timedelta(days=1)
    for date in sorted(dates):
        records, proof = query_day(client, date, requested["version"])
        destination = directory / "logs" / date
        manifest = collect(lambda cursor, size: Page(records, total=len(records), exhausted=True,
            exhaustion_evidence=proof["completion_basis"]), destination, dict(requested, raw_date=date))
        days[date] = {"directory": f"logs/{date}", "records": manifest["records"], "proof": proof}
        print(f"{date}: {len(records):,} reconciled records", flush=True)
    write_json(directory / "reconciliation.json", days)
    # Cross-check the independently captured scene aggregate, including missing scenes.
    raw_scene = Counter()
    for date, value in days.items():
        paths, _ = verify_inputs(directory / value["directory"])
        for path in paths:
            for _, envelope in iter_records(path):
                r, cohort = envelope["record"], envelope["cohort"]
                if str(r["eventId"]) in {"40300", "40301", "40303"}:
                    params = parse_params(r)
                    raw_scene[(date.replace("-", ""), str(r["eventId"]), str(r["appVersionName"]),
                               cohort, str(params.get("scene") or ""))] += 1
    reported = Counter({(str(r["eventDate"]), str(r["eventId"]), str(r["appVersionName"]),
                          str(r["userType"]), str(r.get("params") or "")): int(r["eventCount"])
                        for r in scene_payload["aaData"] if r.get("eventId") is not None
                        and str(r["eventDate"]) in {d.replace("-", "") for d in days}})
    if raw_scene != reported:
        raise IncompleteCollection("Scene trend and independently captured raw counts disagree; recapture a fresh snapshot.")
    ended = datetime.now(timezone.utc)
    auxiliary = ["source_evidence.json", "event_catalog.json", "aggregates.json", "reconciliation.json"]
    info = {"scope": requested, "started_at_utc": stamp.isoformat(), "captured_at_utc": ended.isoformat(),
        "day_closed_at_capture": ended.timestamp() >= day_bounds(requested["date"], UTC_OFFSET)[1],
        "manifest_hashes": {d["directory"] + "/manifest.json": sha256(directory / d["directory"] / "manifest.json") for d in days.values()},
        "auxiliary_hashes": {p: sha256(directory / p) for p in auxiliary}}
    write_json(directory / "capture_info.json", info)
    write_json(root / "latest.json", {"snapshot": directory.name, "sha256": sha256(directory / "capture_info.json")})
    return directory


def checked_child(root, relative):
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise IncompleteCollection("A snapshot path escapes its directory.")
    return path


def load_snapshot(root, requested):
    pointer = json.loads((root / "latest.json").read_text(encoding="utf-8"))
    if Path(pointer["snapshot"]).name != pointer["snapshot"] or not pointer["snapshot"].startswith("capture-"):
        raise IncompleteCollection("Invalid snapshot pointer.")
    directory = checked_child(root, pointer["snapshot"])
    if sha256(directory / "capture_info.json") != pointer["sha256"]:
        raise IncompleteCollection("Snapshot metadata checksum mismatch.")
    info = json.loads((directory / "capture_info.json").read_text(encoding="utf-8"))
    if info["scope"] != requested:
        raise IncompleteCollection("The offline snapshot has another date/version/scope.")
    for name, digest in info["auxiliary_hashes"].items():
        if sha256(checked_child(directory, name)) != digest:
            raise IncompleteCollection("An aggregate, catalog or source evidence file changed.")
    if not isinstance(info.get("manifest_hashes"), dict):
        raise IncompleteCollection("The snapshot is missing raw manifest checksums.")
    for name, digest in info["manifest_hashes"].items():
        if sha256(checked_child(directory, name)) != digest:
            raise IncompleteCollection("A raw log manifest changed.")
    source = json.loads((directory / "source_evidence.json").read_text(encoding="utf-8"))
    for name, digest in source["files"].items():
        if sha256(checked_child(directory / "source", name)) != digest:
            raise IncompleteCollection("A frozen code/SDK input changed.")
    days = json.loads((directory / "reconciliation.json").read_text(encoding="utf-8"))
    records = []
    for date, value in sorted(days.items()):
        paths, manifest = verify_inputs(checked_child(directory, value["directory"]))
        if not manifest["complete"] or manifest["scope"] != dict(requested, raw_date=date):
            raise IncompleteCollection("A raw log capture is incomplete or has another scope.")
        day_records = []
        for path in paths:
            for line, envelope in iter_records(path):
                day_records.append(envelope)
                records.append((f"{value['directory']}/{path.name}:{line}", date, envelope))
        proof = value["proof"]
        expected = grouped_counts(proof["after"], proof["query"]["group"])
        actual = Counter((str(e["record"]["eventId"]), str(e["record"]["appVersionName"]), e["cohort"]) for e in day_records)
        if actual != expected or expected != grouped_counts(proof["before"], proof["query"]["group"]):
            raise IncompleteCollection("Offline logs do not reconcile with both independent aggregates.")
        plain_expected = Counter()
        for (eid, version, _), number in expected.items():
            plain_expected[(eid, version)] += number
        validate_records([e["record"] for e in day_records], plain_expected, APP_ID, date, UTC_OFFSET)
    aggregates = json.loads((directory / "aggregates.json").read_text(encoding="utf-8"))
    catalog = json.loads((directory / "event_catalog.json").read_text(encoding="utf-8"))
    return records, info, aggregates, catalog, source, directory


def parse_params(record):
    value = record.get("params") or {}
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def normalize_rows(records):
    rows = []
    for index, (origin, date, envelope) in enumerate(records):
        r, cohort = envelope["record"], envelope["cohort"]
        if str(r.get("appId")) != APP_ID or not r.get("appPackageName") or cohort not in COHORTS:
            raise IncompleteCollection("An input row belongs to another product/cohort.")
        server = parse_time(r.get("eventTime"), UTC_OFFSET)
        client = parse_time(r.get("clientTime"), UTC_OFFSET)
        if server is None or not r.get("userPseudoId"):
            raise IncompleteCollection("A row lacks server time or a user identity.")
        clock_ok = client is not None and abs(server - client) <= 86400
        p = parse_params(r)
        raw = r.get("params")
        invalid_params = bool(raw and not p and raw not in ("{}", {}))
        rows.append({"index": index, "origin": origin, "date": date,
            "user": str(r["userPseudoId"]), "user_tag": hashlib.sha256(str(r["userPseudoId"]).encode()).hexdigest()[:12],
            "package": str(r["appPackageName"]),
            "version": str(r.get("appVersionName") or ""), "cohort": cohort,
            "country": str(r.get("country") or "未知"), "os": str(r.get("osVersionName") or "未知"),
            "event_id": str(r["eventId"]), "params": p, "scene": str(p.get("scene") or ""),
            "unit": str(r.get("unitId") or p.get("unit_id") or ""),
            "ad_type": str(p.get("ad_type") or r.get("adType") or ""),
            "ts": client if clock_ok else server, "server_ts": server, "client_ts": client,
            "clock_ok": clock_ok, "invalid_params": invalid_params})
    rows.sort(key=lambda r: (r["ts"], r["server_ts"], r["index"]))
    return rows


def classify_attempt(attempt):
    """Exclusive primary reason; retain overlapping evidence in separate columns."""
    if attempt["ambiguous"]:
        return "ambiguous"
    if attempt["impressions"]:
        return "shown"
    if "5" in attempt["guard_codes"]:
        return "environment"
    if attempt["guard_codes"]:
        return "guard"
    if attempt["show_failures"]:
        return "show_failure"
    if attempt["show_calls"]:
        return "dispatched"
    if attempt["late_fill_markers"]:
        return "page_left"
    if not attempt["candidate_fills"]:
        if attempt["network_errors"]:
            return "network"
        if attempt["request_errors"]:
            return "no_fill"
        if attempt["external_ends"] and attempt["loading_seconds"] is not None and attempt["loading_seconds"] >= 24.5:
            return "timeout"
    else:
        return "filled"
    return "unknown"


def build_attempts(rows):
    by_user = defaultdict(list)
    for row in rows:
        by_user[(row["user"], row["version"], row["package"])].append(row)
    attempts, links, matched = [], [], set()
    observation_end = day_bounds(max(r["date"] for r in rows), UTC_OFFSET)[1] if rows else 0
    for rs in by_user.values():
        times = [r["ts"] for r in rs]
        openings = [r for r in rs if r["event_id"] == "40300" and r["scene"] in SCENES]
        anchors = []
        for i, start in enumerate(openings):
            marker_id = "100301" if start["scene"] == "2" else "100101"
            lower = max(start["ts"] - 60, openings[i - 1]["ts"] if i else float("-inf"))
            markers = [r for r in rs[bisect.bisect_left(times, lower):bisect.bisect_right(times, start["ts"])]
                       if r["event_id"] == marker_id and r["ts"] <= start["ts"]]
            anchors.append(markers[-1] if markers else start)
        for i, start in enumerate(openings):
            scene, ts, anchor = start["scene"], start["ts"], anchors[i]
            end = anchors[i + 1]["ts"] if i + 1 < len(openings) else ts + max(0, observation_end - start["server_ts"])
            tied_start = (i > 0 and openings[i - 1]["ts"] == ts) or (i + 1 < len(openings) and openings[i + 1]["ts"] == ts)
            window = rs[bisect.bisect_left(times, anchor["ts"]):bisect.bisect_left(times, end)]
            same = [r for r in window if r["scene"] == scene]
            imp = [r for r in same if r["event_id"] == "40301" and r["ts"] >= ts]
            calls = [r for r in same if r["event_id"] == "101301" and r["ts"] >= ts]
            guards = [r for r in same if r["event_id"] == "40404" and r["ts"] >= ts]
            load_id = "100302" if scene == "2" else "100103"
            loads = [r for r in window if r["event_id"] == load_id and r["ts"] >= ts]
            external_types = {"4": {"2", "3"}, "5": {"1"}, "6": {"5"}}
            routes = [r for r in window if r["event_id"] == "100107" and r["ts"] >= ts
                      and str(r["params"].get("type")) in external_types.get(scene, set())]
            fill = [r for r in window if r["event_id"] == "40201" and r["ad_type"] in {"1", "5"}
                    and r["scene"] in {scene, "50"}]
            errors = [r for r in window if r["event_id"] in {"40102", "40202"} and r["ad_type"] in {"1", "5"}
                      and r["scene"] in {scene, "50"}]
            late = [r for r in same if r["event_id"] == "100116"]
            failures = [r for r in same if r["event_id"] == "40302"]
            unscoped = [r for r in window if r["event_id"] == "40302" and not r["scene"]]
            critical = [start, anchor] + imp + calls + guards + loads + routes + late + fill + errors + failures
            ambiguous = tied_start or end <= ts or any(not r["clock_ok"] or r["invalid_params"] for r in critical)
            uid = start["user_tag"]
            aid = f"{start['date']}-{uid}-{start['version']}-{start['index']}"
            codes = sorted({str(r["params"].get("type2") or r["params"].get("error_code") or "unknown") for r in guards})
            network = [r for r in errors if str(r["params"].get("error_code")) == "9990" or
                       any(s in str(r["params"].get("error_msg") or "").lower() for s in ("network", "resolve host", "internet"))]
            loading_seconds = round(loads[0]["ts"] - ts, 3) if loads else None
            click_ids = {"4": {"100206", "100210"}, "5": {"100214"}}
            clicks = [r for r in rs[bisect.bisect_left(times, anchor["ts"] - 10):bisect.bisect_right(times, ts)]
                      if r["event_id"] in click_ids.get(scene, set())]
            attempt = {"attempt_id": aid, "date": start["date"], "version": start["version"],
                "cohort": start["cohort"], "scene": scene, "scene_name": SCENES[scene],
                "user_tag": uid, "country": start["country"], "os": start["os"],
                "started_at": clock_text(ts), "server_started_at": clock_text(start["server_ts"]),
                "trigger_origin": start["origin"], "startup_marker_observed": anchor is not start,
                "impressions": len(imp), "same_day_impressions": sum(r["date"] == start["date"] for r in imp),
                "show_calls": len(calls), "show_failures": len(failures), "unscoped_show_failures": len(unscoped),
                "candidate_fills": len(fill), "request_errors": len(errors), "network_errors": len(network),
                "late_fill_markers": len(late), "external_ends": len(routes), "loading_seconds": loading_seconds,
                "guard_codes": codes, "error_codes": dict(Counter(str(r["params"].get("error_code") or "unknown") for r in errors)),
                "first_fill_seconds": round(fill[0]["ts"] - ts, 3) if fill else None,
                "first_show_seconds": round(imp[0]["ts"] - ts, 3) if imp else None,
                "latest_late_fill_seconds": round(late[-1]["ts"] - ts, 3) if late else None,
                "notification_type": str(clicks[-1]["params"].get("type") or "") if clicks else "",
                "notification_event": clicks[-1]["event_id"] if clicks else "",
                "observation_remaining_seconds": round(max(0, observation_end - start["server_ts"]), 3),
                "right_censored": i + 1 == len(openings) and not (imp or guards or routes) and end - ts < 25,
                "interrupted_by_next_opening": i + 1 < len(openings) and not (imp or guards or routes),
                "ambiguous": ambiguous, "multiple_impressions": len(imp) > 1,
                "association": "candidate_user_version_scene_between_opening_entries; no verified instance ID"}
            attempt["cause"] = classify_attempt(attempt)
            attempt["cause_name"] = CAUSES[attempt["cause"]]
            attempts.append(attempt)
            if not ambiguous:
                matched.update(r["index"] for r in imp)
            # Bounded evidence excerpts are readable; the lossless capture remains authoritative.
            relevant = {"100101", "100103", "100107", "100112", "100116", "100206", "100210", "100214",
                        "100301", "100302", "101301", "40300", "40301", "40302", "40404", "40201", "40202", "101703"}
            evidence = [r for r in window if r["event_id"] in relevant and r["ts"] <= ts + 60]
            evidence += [r for r in late + imp + guards if r not in evidence]
            evidence += [r for r in clicks if r not in evidence]
            for r in sorted(evidence, key=lambda r: (r["ts"], r["index"])):
                links.append({"attempt_id": aid, "date": start["date"], "scene": scene, "user_tag": uid,
                    "client_time": clock_text(r["client_ts"]), "server_time": clock_text(r["server_ts"]),
                    "seconds_from_trigger": round(r["ts"] - ts, 3), "event_id": r["event_id"],
                    "event_scene": r["scene"], "ad_type": r["ad_type"], "clock_ok": r["clock_ok"],
                    "params": json.dumps(safe_params(r["params"]), ensure_ascii=False), "origin": r["origin"]})
    orphan = [r for r in rows if r["event_id"] == "40301" and r["scene"] in SCENES and r["index"] not in matched]
    return sorted(attempts, key=lambda a: (a["date"], a["started_at"], a["attempt_id"])), links, orphan


def rate(a, b):
    return round(a / b * 100, 4) if b else None


def raw_groups(rows, dimensions):
    groups = defaultdict(list)
    for row in rows:
        if row["scene"] in SCENES and row["event_id"] in {"40300", "40301", "40303"}:
            groups[tuple(row[d] for d in dimensions)].append(row)
    result = []
    for key, rs in sorted(groups.items()):
        count = Counter(r["event_id"] for r in rs)
        result.append(dict(zip(dimensions, key)) | {"triggers": count["40300"], "impressions": count["40301"],
            "show_rate_percent": rate(count["40301"], count["40300"]),
            "trigger_users": len({r["user"] for r in rs if r["event_id"] == "40300"}),
            "impression_users": len({r["user"] for r in rs if r["event_id"] == "40301"}),
            "revenue_events": count["40303"]})
    return result


def aggregate_table(payload, dimensions):
    fields = {"date": "eventDate", "version": "appVersionName", "cohort": "userType",
              "scene": "params", "country": "country", "source": "source"}
    groups = defaultdict(Counter)
    users = defaultdict(dict)
    for row in payload["aaData"]:
        if row.get("eventId") is None or str(row.get("params")) not in SCENES:
            continue
        key = tuple(str(row.get(fields[d]) or "") if d != "cohort" else str(row.get(fields[d])) for d in dimensions)
        groups[key][str(row["eventId"])] += int(row["eventCount"])
        users[key][str(row["eventId"])] = row.get("userCount", 0)
    return [dict(zip(dimensions, k)) | {"triggers": c["40300"], "impressions": c["40301"],
        "show_rate_percent": rate(c["40301"], c["40300"]),
        "trigger_users": users[k].get("40300", 0), "impression_users": users[k].get("40301", 0)}
        for k, c in sorted(groups.items())]


def summarize_attempts(attempts, dimensions):
    groups = defaultdict(list)
    for attempt in attempts:
        groups[tuple(attempt[d] for d in dimensions)].append(attempt)
    result = []
    for key, aa in sorted(groups.items()):
        valid = [a for a in aa if not a["ambiguous"]]
        causes = Counter(a["cause"] for a in aa)
        lost_users = Counter(a["user_tag"] for a in valid if not a["impressions"])
        result.append(dict(zip(dimensions, key)) | {"entries": len(aa), "users": len({a['user_tag'] for a in aa}),
            "reliable_entries": len(valid), "shown_entries": sum(bool(a["impressions"]) for a in valid),
            "entry_success_percent": rate(sum(bool(a["impressions"]) for a in valid), len(valid)),
            "impression_events": sum(a["impressions"] for a in valid),
            "unshown_entries": sum(not a["impressions"] for a in valid),
            "unshown_users": len(lost_users), "largest_user_loss_count": max(lost_users.values(), default=0),
            "called_entries": sum(bool(a["show_calls"]) for a in valid),
            "environment_evidence": sum("5" in a["guard_codes"] for a in valid),
            "late_fill_evidence": sum(bool(a["late_fill_markers"]) for a in valid),
            "network_evidence": sum(bool(a["network_errors"]) for a in valid),
            "multiple_impression_entries": sum(a["multiple_impressions"] for a in valid),
            **{f"cause_{c}": causes[c] for c in CAUSES}})
    return result


def csv_output(path, rows, columns=None):
    columns = columns or list(rows[0] if rows else {"no_rows": None})
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            values = {}
            for k in columns:
                value = row.get(k)
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                values[k] = value
            writer.writerow(values)


def md_table(rows, columns):
    def clean(value):
        return str(value if value is not None else "/").replace("|", "\\|").replace("\n", " ")
    return "\n".join(["| " + " | ".join(name for _, name in columns) + " |",
        "|" + "---|" * len(columns)] + ["| " + " | ".join(clean(row.get(k)) for k, _ in columns) + " |" for row in rows])


def percentage(value):
    return f"{value:.2f}%" if value is not None else "/"


def render_report(summary, quality, source, snapshot, catalog):
    requested = quality["scope"]
    date, version = requested["date"], summary["primary_version"]
    primary = [r for r in summary["scene_rates"] if r["date"] == date and r["version"] == version]
    notice = [a for a in summary["attempts"] if a["date"] == date and a["version"] == version and a["scene"] in {"4", "5"}]
    valid = [a for a in notice if not a["ambiguous"]]
    lost = [a for a in valid if not a["impressions"]]
    causes = Counter(a["cause"] for a in lost)
    lines = [f"# {APP_NAME} 通知开屏展示率分析", "",
        f"主日期：{date}（UTC-8 完整自然日）；比较日期：{requested['compare_date']}；主版本：{version}。",
        f"快照截至：{quality['captured_at_utc']}。共 {len(quality['raw_dates'])} 个完整日期、{quality['raw_records']:,} 条选定事件，逐事件、版本、服务端新老用户分组核对。",
        f"**正式包名限定为 `{PACKAGE}`**，纳入 {quality['analyzed_records']:,} 条；同产品选择器中其他包名的 {quality['excluded_package_records']:,} 条单列保存，不参与下列线上统计。",
        "", "## 结论", "",
        "场景4为消息通知，场景5为常驻通知。事件展示率采用 **40301 / 40300**；与填充利用率、独立用户覆盖率分开计算。", "",
        md_table([{"scene": r["scene"] + " " + SCENES[r["scene"]], "triggers": r["triggers"],
            "impressions": r["impressions"], "rate": percentage(r["show_rate_percent"]),
            "users": r["trigger_users"]} for r in primary],
            [("scene", "场景"), ("triggers", "进入事件"), ("impressions", "曝光事件"), ("rate", "事件展示率"), ("users", "进入用户数")]), "",
        f"通知场景共 {len(notice)} 次进入，{len(valid)} 次可进行时间线候选关联；其中 {len(lost)} 次未关联曝光，"
        f"另有 {len(notice) - len(valid)} 次因时钟或入口歧义无法可靠归因。"
        "下文原因数量按入口计算，不能解释为相同数量的流失用户。", "",
        f"未曝光入口中，{sum('5' in a['guard_codes'] for a in lost)} 次有 SDK 环境拦截，"
        f"{sum(bool(a['late_fill_markers']) for a in lost)} 次出现填充时页面已离开的100116，"
        f"{sum(bool(a['network_errors']) for a in lost)} 次有设备网络错误，"
        f"{sum(bool(a['show_calls']) for a in lost)} 次已调用展示但没有关联到曝光。这些证据可能重叠。", "",
        "**数据支持多个原因共同影响，不能把全部损失归为广告SDK展示失败，也不能仅凭低展示率认定某次发版造成回归。**", "",
        "## 原因贡献与对应措施", "",
        "以下主原因互斥：时钟/关联异常 → 已曝光 → 环境拦截 → 其他拦截 → 有场景的展示失败 → 已派发展示 → 页面离开后填充 → 网络/其他请求错误 → 等待结束 → 有填充未派发 → 未知。"
        "网络错误只有在该窗口没有候选填充时才作为主原因；100116证明填充时页面已失效，不能单独证明是主动退出、崩溃还是代码跳转。", "",
        md_table([{"reason": CAUSES[c], "count": causes[c], "share": percentage(rate(causes[c], len(lost)))}
                  for c in CAUSES if causes[c]], [("reason", "未曝光入口主原因"), ("count", "次数"), ("share", "占未曝光入口")]), "",
        "代码存在与环境拦截相符的风险路径：StartupScreenActivity.onPause 只解绑通知服务；"
        "应用层展示分发检查页面是否销毁/结束，没有检查 RESUMED、屏幕和解锁状态；"
        "展示完成回调忽略Boolean结果，随后 finishAd 直接将进度设为100并进入首页。"
        "SDK在环境不满足时会立即返回失败，因此一次临时拦截可能消耗本次开屏机会。"
        "这是静态代码解释；现有事件不能确定具体是后台、锁屏还是屏幕关闭，也未进行真机复现。", "",
        "建议优先让展示决策等待宿主恢复且屏幕解锁，对暂时性环境拦截保留剩余等待机会，达到原有截止时间后再继续。"
        "成功展示、广告关闭和失败回调应明确区分，避免重复展示、重复跳转或无限重试；继续保留 SDK 环境检查。", "",
        "网络错误与无填充应分别处理：先按国家、系统和用户复核集中程度，核查投放质量及广告源可用性。"
        "已填充但页面离开的记录还需区分加载等待、用户退出和提前导航；缺少生命周期事件时，不把修复潜在收益直接等同全部100116数量。", "",
        "## 事件次数与入口成功比例", "",
        md_table([{"scene": r["scene"], "entries": r["entries"], "shown": r["shown_entries"],
            "rate": percentage(r["entry_success_percent"]), "multi": r["multiple_impression_entries"],
            "lost_users": r["unshown_users"], "top": r["largest_user_loss_count"]}
            for r in summary["attempt_groups"] if r["date"] == date and r["version"] == version and r["scene"] in {"4", "5"}],
            [("scene", "场景"), ("entries", "原始进入次数"), ("shown", "可关联已曝光入口"), ("rate", "入口成功比例"),
             ("multi", "多条曝光入口"), ("lost_users", "未曝光涉及用户"), ("top", "单用户最多未曝光次数")]), "",
        "同一入口多条曝光原样保留；缺少广告实例ID时，不能判定是SDK重传还是多次实际展示。"
        "入口成功比例只使用无时钟/入口歧义的样本，因此与平台事件展示率可能不同。", "",
        "## 人群、版本和时间对照", "",
        md_table([dict(r, cohort=COHORTS[r["cohort"]], rate=percentage(r["show_rate_percent"]))
            for r in summary["cohort_rates"] if r["date"] == date and r["version"] == version and r["scene"] in {"4", "5"}],
            [("scene", "场景"), ("cohort", "人群"), ("triggers", "进入"), ("impressions", "曝光"), ("rate", "展示率"), ("trigger_users", "进入用户")]), "",
        "新老用户标签取自已验证的服务端筛选；原始日志中的userType/days不用于分类。"
        "此前日期样本和当前买量人群可能不同，小样本100%不代表版本更好。其他线上版本单列在scene_rates.csv和trend.csv。", "",
        f"前一日正式包同版本的场景4/5合计 "
        f"{sum(r['triggers'] for r in summary['scene_rates'] if r['date'] == requested['compare_date'] and r['version'] == version and r['scene'] in {'4', '5'})} 次进入。"
        "若产品选择器显示历史100%，需先核对是否属于测试包，不能直接当成线上回归基线。", "",
        md_table([dict(r, rate=percentage(r["show_rate_percent"])) for r in summary["trend"]
            if r["version"] == version and r["scene"] in {"4", "5"}],
            [("date", "日期"), ("cohort", "用户类型0新1老"), ("scene", "场景"), ("triggers", "进入"), ("impressions", "曝光"), ("rate", "展示率")]), "",
        "国家与系统交叉分组见country_os.csv；按用户重复进入的贡献见users.csv。"
        "source_country.csv来自平台产品选择器的来源聚合，含测试包，不能据此给正式包具体用户分配买量渠道。各组只呈现观察差异，不作因果归因。", "",
        md_table([dict(r, rate=percentage(r["show_rate_percent"])) for r in sorted(
            [r for r in summary["country_rates"] if r["date"] == date and r["version"] == version and r["scene"] in {"4", "5"}],
            key=lambda r: (-r["triggers"], r["scene"], r["country"]))[:10]],
            [("country", "国家"), ("scene", "场景"), ("triggers", "进入"), ("impressions", "曝光"),
             ("rate", "展示率"), ("trigger_users", "进入用户")]), "",
        "## 正式包与测试包核对", "",
        md_table([dict(r, rate=percentage(r["show_rate_percent"])) for r in summary["package_rates"]
            if r["date"] in {date, requested['compare_date']} and r["scene"] in {"4", "5"}],
            [("date", "日期"), ("package", "日志包名"), ("version", "版本"), ("cohort", "用户类型0新1老"), ("scene", "场景"),
             ("triggers", "进入"), ("impressions", "曝光"), ("rate", "展示率")]), "",
        "平台按产品和版本筛选仍会混入其他包名；因此正式包原始事件统计可能与平台产品汇总不同。"
        "package_rates.csv保留拆分结果，platform_trend.csv保留原产品汇总；原始数据完整性仍以全产品逐组对账证明。", "",
        "## 可复核样例", ""]
    representatives = []
    for cause in CAUSES:
        candidates = [a for a in lost if a["cause"] == cause]
        if candidates:
            representatives.append(candidates[0])
    lines += [md_table([{"id": a["attempt_id"], "reason": a["cause_name"], "time": a["started_at"],
        "load": a["loading_seconds"], "fill": a["first_fill_seconds"], "guard": ",".join(a["guard_codes"])} for a in representatives],
        [("id", "脱敏入口ID"), ("reason", "主原因"), ("time", "进入时间UTC-8"), ("load", "加载结束秒"), ("fill", "首次候选填充秒"), ("guard", "拦截码")]), "",
        "按入口ID筛选timelines.csv可查看相对秒数、双时间、参数和原始压缩文件行号；attempts.csv保留全部入口。", "",
        "## 代码和文档依据", "",
        f"参考仓库：`{source['root']}`；提交：`{source['commit']}`。{source['limitation']}", "",
        "历史候选提交的差异保存在快照source/history中。宣传页属于开屏之后的路径；"
        "静态差异不能替代线上构建映射或同人群版本对照。", ""]
    chosen = []
    for name, needle, suffix in (
        ("暂停时只解绑通知服务", "override fun onPause", "StartupScreenActivity.kt"),
        ("完成回调没有使用成功结果", "showOpenInterstitial(sceneId, this)", "StartupScreenActivity.kt"),
        ("完成后直接进入首页", "fun finishAd", "StartupScreenActivity.kt"),
        ("SDK屏幕/前台/锁屏检查", "fun internilling", "Positnland.kt"),
        ("SDK环境拦截type2=5", 'errorType = "5"', "Removecement.kt"),
        ("页面存活只检查销毁和结束", "fun isPageLiving", "Viscoation.kt"),
        ("场景禁用开关会直接跳过", "fun lunion", "Commcker.kt")):
        f = next((f for f in source["facts"] if f["needle"] == needle and f["file"].endswith(suffix)), None)
        if f:
            target = (snapshot / "source" / f["file"]).resolve().as_posix()
            chosen.append({"fact": name, "source": f"[{suffix}:{f['line']}](<{target}:{f['line']}>)"})
    lines += [md_table(chosen, [("fact", "已读源码事实"), ("source", "冻结源码位置")]), "",
        f"文档：`{catalog['source']}`，SHA256 `{catalog['sha256']}`。"
        "使用“新行为打点”“新广告场景”和通用广告事件。文档最长20秒，当前参考代码25秒，报告按实际日志时长判断；不把100103当成广告关闭或用户退出。", "",
        "## 完整性及限制", "",
        f"逐事件/版本/服务端人群对账通过；原始记录 {quality['raw_records']:,} 条、正式包 {quality['analyzed_records']:,} 条；"
        f"客户端时钟缺失或相差超过24小时 {quality['bad_clock_rows']} 条；"
        f"无效参数 {quality['invalid_params_rows']} 条；尚未关联的开屏曝光 {quality['orphan_open_impressions']} 条。", "",
        f"40302中有 {quality['show_failures_without_scene']} 条缺少scene；这些记录不会被当作场景4/5明确展示失败，"
        "也不能以场景汇总没有40302推断没有失败。guard=5在本次SDK源码中表示屏幕、前台或锁屏环境不满足，不是网络失败。", "",
        "广告回调按同用户、版本、场景、相邻开屏入口之间进行候选关联，没有稳定广告实例ID。"
        "预加载场景50的填充只是可用库存候选，不保证符合本次开屏选择策略。60秒只限制时间线展示长度，不限制曝光关联时长；延迟回调保留原始证据。"
        "原始记录不自动去重，曝光和入口跨日时单独保留服务器归属日期，时钟或同毫秒入口歧义归入未知。", "",
        "场景4/5在应用层没有经过业务插页AdFrequencyGate，不把150秒业务插页冷却直接当成这两个场景的解释。"
        "not_show_ads_scene能够提前跳过，但现有事件没有其逐次配置值，不能据静态代码认定线上已禁用。", "",
        "若继续补充诊断，优先记录开屏实例ID、前后台/解锁状态、剩余等待时间、展示选择分支及失败原因，"
        "再用相同人群分批验证建议，观察入口成功比例、用户等待及重复展示。", ""]
    if summary["partial_day"]:
        lines += ["今天的未完整日期仅存为partial_day.csv，不混入完整日对照。", ""]
    return "\n".join(lines)


def analyze_snapshot(root, output, requested):
    records, info, aggregates, catalog, source, snapshot = load_snapshot(root, requested)
    all_rows = normalize_rows(records)
    rows = [r for r in all_rows if r["package"] == PACKAGE]
    attempts, links, orphan = build_attempts(rows)
    scenes = raw_groups(rows, ["date", "version", "scene"])
    cohorts = raw_groups(rows, ["date", "version", "cohort", "scene"])
    country_os = raw_groups(rows, ["date", "version", "cohort", "country", "os", "scene"])
    countries = raw_groups(rows, ["date", "version", "country", "scene"])
    attempt_groups = summarize_attempts(attempts, ["date", "version", "scene"])
    users = summarize_attempts(attempts, ["date", "version", "scene", "user_tag", "country", "os"])
    versions = Counter()
    for r in scenes:
        if r["date"] == requested["date"] and r["scene"] in {"4", "5"}:
            versions[r["version"]] += r["triggers"]
    if not versions:
        versions.update({r["version"]: r["triggers"] for r in scenes if r["date"] == requested["date"]})
    primary_version = max(versions, key=versions.get) if versions else requested["version"] or "无数据"
    trend = raw_groups(rows, ["date", "version", "cohort", "scene"])
    platform_trend = aggregate_table(aggregates["scene_trend"]["response"], ["date", "version", "cohort", "scene"])
    packages = raw_groups(all_rows, ["date", "package", "version", "cohort", "scene"])
    sources = aggregate_table(aggregates["country_source"]["response"], ["date", "version", "cohort", "scene", "country", "source"])
    partial = aggregate_table(aggregates["partial_day"]["response"], ["date", "version", "cohort", "scene"]) if "partial_day" in aggregates else []
    cause_rows = []
    for g in attempt_groups:
        for cause, label in CAUSES.items():
            if g[f"cause_{cause}"]:
                cause_rows.append({k: g[k] for k in ("date", "version", "scene")} |
                    {"cause": cause, "cause_name": label, "entries": g[f"cause_{cause}"],
                     "share_of_entries_percent": rate(g[f"cause_{cause}"], g["entries"])})
    fingerprint = Counter((r["date"], r["user_tag"], r["version"], r["event_id"], r["ts"],
        json.dumps(r["params"], sort_keys=True, ensure_ascii=False)) for r in rows
        if r["event_id"] in {"40300", "40301", "100107"})
    quality = {"scope": requested, "snapshot": str(snapshot), "captured_at_utc": info["captured_at_utc"],
        "day_closed_at_capture": info["day_closed_at_capture"], "snapshot_complete": True,
        "raw_records": len(all_rows), "raw_users": len({r['user_tag'] for r in all_rows}),
        "raw_dates": sorted({r["date"] for r in all_rows}), "analyzed_records": len(rows),
        "excluded_package_records": len(all_rows) - len(rows),
        "package_record_counts": dict(Counter(r["package"] for r in all_rows)),
        "source_commit": source["commit"], "source_release_mapping_verified": False,
        "bad_clock_rows": sum(not r["clock_ok"] for r in rows),
        "invalid_params_rows": sum(r["invalid_params"] for r in rows),
        "show_failures_without_scene": sum(r["event_id"] == "40302" and not r["scene"] for r in rows),
        "orphan_open_impressions": len(orphan), "ambiguous_entries": sum(a["ambiguous"] for a in attempts),
        "censored_entries": sum(a["right_censored"] for a in attempts),
        "cross_day_associated_impressions": sum(a["impressions"] - a["same_day_impressions"] for a in attempts),
        "suspected_duplicate_groups": sum(n > 1 for n in fingerprint.values()),
        "auxiliary_hashes": info["auxiliary_hashes"], "automatic_deduplication": False,
        "association_contract": "Candidate user/version/scene between adjacent opening anchors; ambiguous clocks remain unknown.",
        "orphan_impressions": [{"origin": r["origin"], "date": r["date"], "version": r["version"],
            "scene": r["scene"], "user_tag": r["user_tag"]} for r in orphan]}
    summary = {"primary_version": primary_version, "scene_rates": scenes, "cohort_rates": cohorts,
        "attempt_groups": attempt_groups, "attempts": attempts, "causes": cause_rows,
        "trend": trend, "package_rates": packages, "country_rates": countries,
        "partial_day": partial, "classification_precedence": list(CAUSES)}
    output.mkdir(parents=True, exist_ok=True)
    for name, table in (("attempts", attempts), ("timelines", links), ("scene_rates", scenes),
        ("cohorts", cohorts), ("country_os", country_os), ("countries", countries), ("users", users), ("causes", cause_rows),
        ("trend", trend), ("source_country", sources), ("partial_day", partial),
        ("platform_trend", platform_trend), ("package_rates", packages)):
        csv_output(output / f"{name}.csv", table)
    for name, value in (("summary", summary), ("quality", quality), ("event_catalog", catalog), ("source_evidence", source)):
        write_json(output / f"{name}.json", value)
    (output / "report.md").write_text(render_report(summary, quality, source, snapshot, catalog), encoding="utf-8")
    return summary, quality


def main(argv=None):
    parser = argparse.ArgumentParser(description="Rhythm Music Player notification splash diagnosis (UTC-8).")
    parser.add_argument("--date", help="Completed platform date; default: latest completed UTC-8 day")
    parser.add_argument("--compare-date", help="Default: the previous day")
    parser.add_argument("--trend-days", type=int, default=5)
    parser.add_argument("--version", help="Default: all observed versions, reported separately")
    parser.add_argument("--code-dir", type=Path, default=DEFAULT_CODE)
    parser.add_argument("--code-ref", default="HEAD", help="Read committed Git source; offline mode uses the frozen source")
    parser.add_argument("--event-doc", type=Path, default=DEFAULT_DOC)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--offline", action="store_true", help="Validate and reuse the saved snapshot without a network request")
    args = parser.parse_args(argv)
    try:
        date, compare, start = date_defaults(args.date, args.compare_date, args.trend_days)
        if args.version and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", args.version):
            raise ValueError("Invalid version filter.")
        requested = scope(date, compare, start, args.version)
        suffix = args.version or "all_versions"
        root = args.data_dir or ROOT / "data/rhythm_music_player/splash" / date / suffix
        output = args.output or ROOT / "output/rhythm_music_player/splash" / date / suffix
        if not args.offline:
            client = PlatformClient()
            try:
                capture_snapshot(client, root, requested, read_music_catalog(args.event_doc), args.code_dir, args.code_ref)
            finally:
                client.close()
        summary, quality = analyze_snapshot(root, output, requested)
        print(json.dumps({"report": str(output / "report.md"), "records": quality["raw_records"],
            "primary_version": summary["primary_version"], "complete": quality["snapshot_complete"],
            "notification_entries": sum(a["scene"] in {"4", "5"} and a["date"] == date for a in summary["attempts"])}, ensure_ascii=False))
        return 0
    except CredentialsRequired:
        print("Set USERNAME and PASSWORD in the ignored data_analysis/config_local.py.", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"Platform network error ({type(exc).__name__}).", file=sys.stderr)
        return 3
    except (PlatformError, IncompleteCollection, ValueError, OSError, KeyError) as exc:
        print(f"Music splash analysis failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
