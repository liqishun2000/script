"""Diagnose Swift splash / resume entries and duplicate 40300 reporting.

python -m hope.data_analysis.swift_splash
python -m hope.data_analysis.swift_splash --offline
"""

import argparse
import bisect
import hashlib
import inspect
import itertools
import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

import pandas as pd

from .analysis import _table, spreadsheet_cell
from .capture import aggregate_filters
from .collection import IncompleteCollection, write_json
from .platform import PlatformClient
from .project import ROOT
from .splash_capture import (DEFAULT_DATA as REFERENCE_DATA, EVENT_IDS, PROFILES as REFERENCES,
                             capture_day, capture_partition, event_groups, expected_groups, save_query)
from .splash_compare import (build_index, percentiles, raw_tables,
                            ratio, reconcile_event_partitions, write_excel, COLUMNS)
from .splash_sources import DEFAULT_REPO, excerpt, git, sdk_archive
from .storage import day_bounds

PROFILE = {
    "name": "Antivirus Swift", "product_id": 857, "app_id": 1596503093,
    "version": "1.7.0.0", "branch": "master_ad_antivirus_swift",
    "release": "9e060ba333f130267b4eb4782a562fe9dbedc5ce",
    "prefix": "app/src/main/java/com/astxz/erxzu",
    "sdk_group": "com.lx.lib.antivirusswift",
    "sdk_version": "V1.3.6_master_clean_admob-24.6.0__tp-thinkup-6.5.16-202607141004",
}
DEFAULT_DATA = ROOT / "data/swift_splash/2026-10-13"
DEFAULT_OUTPUT = ROOT / "output/swift_splash/2026-10-13"
SCENES = {"1": "正常启动", "2": "后台回切", "4": "普通通知", "5": "常驻通知"}
COHORTS = {"0": "新用户", "1": "老用户"}
KEYS = ["product", "date", "cohort", "scene"]
ANCHOR_CONTRACT = "animation-entry-v1-60s-first-scene-15s-sdk-extra-500ms"
SDK_STAGE_IDS = (40404, 101301)


def selected_dates(dates=None, end_date=None):
    if dates:
        return tuple(sorted({Date.fromisoformat(d).isoformat() for d in dates}))
    end = Date.fromisoformat(end_date) if end_date else (
        datetime.now(timezone(timedelta(hours=-8))).date() - timedelta(days=1))
    return ((end - timedelta(days=1)).isoformat(), end.isoformat())


def capture_aggregates(base, dates):
    directory = Path(base) / "aggregates"
    directory.mkdir(parents=True, exist_ok=True)
    start = (Date.fromisoformat(dates[-1]) - timedelta(days=6)).isoformat()
    c = PlatformClient()
    try:
        c.login()
        for suffix, events, scene in (
            ("events_trend", EVENT_IDS, False),
            ("scene_trend", [40300, 40301, 40303], True),
        ):
            q = aggregate_filters(c, start, PROFILE["product_id"], events)
            q.update(endDate=dates[-1].replace("-", ""))
            q["group"] += ["user_type"]
            if scene:
                q.update(eventParam="scene")
                q["group"] += ["scene"]
            rows = save_query(c, directory, f"swift_{suffix}.json", "events", q)
            event_groups(rows, q["group"])
        ov = {"productIds": [PROFILE["product_id"]], "startDate": start.replace("-", ""),
              "endDate": dates[-1].replace("-", ""), "group": ["event_date", "app_version_name"]}
        ov.update({k: [] for k in ("oss", "countries", "versions", "brands", "devices", "userIds",
                                  "adSources", "adAccounts", "adCampaigns", "adGroups", "channels")})
        save_query(c, directory, "swift_overview_trend.json", "overview", ov)
        for date in dates:
            q = aggregate_filters(c, date, PROFILE["product_id"], EVENT_IDS, PROFILE["version"])
            q["group"] += ["user_type", "country", "source"]
            event_groups(save_query(c, directory, f"swift_{date}_country_source.json", "events", q), q["group"])
            q = aggregate_filters(c, date, PROFILE["product_id"], [40300, 40301, 40303], PROFILE["version"])
            q.update(eventParam="scene")
            q["group"] += ["user_type", "country", "source", "scene"]
            event_groups(save_query(c, directory, f"swift_{date}_scene_country_source.json", "events", q), q["group"])
            # Supply diagnostics are aggregate observations, not request-instance matches.
            q = aggregate_filters(c, date, PROFILE["product_id"], [40101, 40201, 40202], PROFILE["version"])
            q.update(adTypes=["1", "5"])
            q["group"] += ["user_type", "ad_type"]
            event_groups(save_query(c, directory, f"swift_{date}_supply_counts.json", "events", q), q["group"])
        print("Swift trend, acquisition and supply aggregates saved", flush=True)
    finally:
        c.close()


def freeze_source(base, repo):
    base, repo = Path(base), Path(repo)
    destination = base / "source"
    destination.mkdir(parents=True, exist_ok=True)
    result_path = destination / "evidence.json"
    if result_path.exists():
        return verify_source(base)
    code = destination / "swift"
    code.mkdir(exist_ok=True)
    sdk_dir = base / "sdk"
    sdk_dir.mkdir(exist_ok=True)
    files = [f"{PROFILE['prefix']}/{p}" for p in (
        "ui/splash/GoSwiftActivity.kt", "ui/splash/SplashSwiftActivity.kt",
        "ui/splash/GoModel.kt", "ui/splash/WelcomeModel.kt",
        "common/AdEntra2.kt", "contsant/EventKey.kt", "contsant/Scene.kt")]
    evidence, hashes = [], []
    for relative in files:
        content = git(repo, "show", f"{PROFILE['release']}:{relative}")
        path = code / Path(relative).name
        path.write_text(content, encoding="utf-8")
        hashes.append({"file": str(path.relative_to(base)), "repository_path": relative,
                       "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        evidence += excerpt(relative, content, (
            "fun showIntersWithoutEvent", "AntivirusswiftAdSdk.showInters(",
            "startScene(", "MIN_AD_SHOW_PROGRESS", "progress <= 50", "progress > 50",
            "hasSplash(", "showIntersWithoutEvent(", "shouldSkipAppLaunch",
            "PROGRESS_ANIMATION_DURATION_MS", "DURATION_MILLIS", "100301", "100302"))
    archive = sdk_archive(PROFILE, sdk_dir)
    hashes.append({"file": str(archive.relative_to(base)),
                   "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()})
    sdk_evidence = []
    with ZipFile(archive) as z:
        for name in z.namelist():
            if not name.endswith((".kt", ".java")):
                continue
            content = z.read(name).decode("utf-8", "replace")
            sdk_evidence += excerpt(name, content, (
                "fun showInters(", "fun showIntersWithoutEvent(", "fun roaeer(",
                "if (needEvent)", "fun Poscal(", "fun hasSplash", "fun eccentltreat(",
                "fun Intion(", "fun Allerrow(", "fun Arrangnitary(", "fun Channetation(",
                "fun identutile(", "valueMicros", "value.toFloat() / 1000"), radius=9)
    source = {"profile": PROFILE, "repo": str(repo), "branch_at_capture": git(repo, "branch", "--show-current").strip(),
              "head_at_capture": git(repo, "rev-parse", "HEAD").strip(), "files": hashes,
              "code_evidence": evidence, "sdk_evidence": sdk_evidence,
              "notes": "Release source pinned by commit; Jenkins substitutes package/version config. Platform confirms app identity."}
    write_json(result_path, source)
    return source


def extend_source(base):
    """Freeze the base SDK needed to resolve 40404 / 101301 and guard reasons."""
    base = Path(base)
    source = verify_source(base)
    version = "V1.3.6_master_clean_admob-24.6.0__tp-thinkup-6.5.16-202607141002"
    archive = sdk_archive(dict(PROFILE, sdk_version=version), base / "sdk", "libBase")
    relative = str(archive.relative_to(base))
    if not any(r["file"] == relative for r in source["files"]):
        source["files"].append({"file": relative, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()})
    source["sdk_stage_events"] = {"40404": "show guard rejected: type2=3 cache,4 page,5 environment,6 already showing",
                                  "101301": "SDK dispatched ad show"}
    source["sdk_guard_evidence"] = []
    for path in (archive, next((base / "sdk").glob("libAd-*-sources.jar"))):
        with ZipFile(path) as z:
            for name in z.namelist():
                if not name.endswith((".kt", ".java")):
                    continue
                content = z.read(name).decode("utf-8", "replace")
                source["sdk_guard_evidence"] += excerpt(name, content, (
                    "fun Flancy(", "fun perimencrete(", "fun issueefeat(", "fun isPageLiving(",
                    "fun Groalate(", "fun allowogous(", "fun belieftitute(", "show stop,loaded:"), radius=10)
    write_json(base / "source/evidence.json", source)


def capture_sdk_stages(base, dates):
    c = PlatformClient()
    try:
        c.login()
        for date in dates:
            root = Path(base) / "sdk_stages" / date
            root.mkdir(parents=True, exist_ok=True)
            q = aggregate_filters(c, date, PROFILE["product_id"], SDK_STAGE_IDS, PROFILE["version"])
            q.update(adTypes=["1", "5"])
            q["group"] += ["user_type", "ad_type"]
            rows = event_groups(save_query(c, root, "event_counts.json", "events", q), q["group"])
            expected = expected_groups(rows)
            for cohort in ("0", "1"):
                cq = dict(q, userTypes=[cohort])
                cr = event_groups(save_query(c, root, f"cohort_{cohort}.json", "events", cq), cq["group"])
                if expected_groups(cr) != {k: v for k, v in expected.items() if k[1] == cohort}:
                    raise IncompleteCollection("SDK-stage cohort filters disagree with the aggregate.")
            parts = []
            for key, number in sorted(expected.items()):
                name = f"e{key[0]}_u{key[1]}_a{key[2]}"
                capture_partition(c, root / "logs" / name, key, PROFILE, date, number)
                parts.append({"path": "logs/" + name, "event_id": key[0], "user_type": key[1],
                              "ad_type": key[2], "records": number})
            write_json(root / "capture_manifest.json", {"complete": True, "profile": PROFILE,
                "date": date, "utc_offset": -8, "records": sum(p["records"] for p in parts), "partitions": parts})
            print(f"SDK stages {date}: {sum(expected.values()):,} records", flush=True)
    finally:
        c.close()


def verify_source(base):
    base = Path(base)
    source = json.loads((base / "source/evidence.json").read_text(encoding="utf-8"))
    if source["profile"] != PROFILE:
        raise IncompleteCollection("The source evidence describes another Swift release.")
    for record in source["files"]:
        path = (base / record["file"]).resolve()
        if not path.is_relative_to(base.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]:
            raise IncompleteCollection("A frozen Swift release or SDK source changed.")
    return source


def capture(base, dates, repo):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    last_complete = datetime.now(timezone(timedelta(hours=-8))).date() - timedelta(days=1)
    if any(Date.fromisoformat(d) > last_complete for d in dates):
        raise ValueError("The requested UTC-8 day is not complete yet.")
    scope = {"profile": PROFILE, "dates": list(dates), "utc_offset": -8,
             "event_ids": list(EVENT_IDS), "anchor_contract": ANCHOR_CONTRACT}
    scope_path = base / "scope.json"
    if scope_path.exists() and json.loads(scope_path.read_text(encoding="utf-8")) != scope:
        raise IncompleteCollection("The saved capture has another scope; choose a new --data directory.")
    write_json(scope_path, scope)
    freeze_source(base, repo)
    extend_source(base)
    capture_aggregates(base, dates)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(capture_day, "swift", d, base, PROFILE) for d in dates]
        for future in futures:
            future.result()
    capture_sdk_stages(base, dates)


def ensure_references(reference, dates, repo):
    """Reuse historical snapshots; append missing dates without replacing any."""
    from .splash_sources import freeze_sources
    reference = Path(reference)
    if not (reference / "source/evidence.json").exists():
        reference.mkdir(parents=True, exist_ok=True)
        freeze_sources(reference, repo)
    for product, profile in REFERENCES.items():
        for date in dates:
            manifest = reference / product / date / "capture_manifest.json"
            if not manifest.exists() or not json.loads(manifest.read_text(encoding="utf-8")).get("complete"):
                capture_day(product, date, reference, profile)
    needed = [(p, v, d) for p, v in REFERENCES.items() for d in dates
              if any(not (reference / "aggregates" / f"{p}_{d}_{suffix}.json").exists()
                     for suffix in ("country_source", "scene_country_source"))]
    if not needed:
        return
    c = PlatformClient()
    try:
        c.login()
        directory = reference / "aggregates"
        directory.mkdir(exist_ok=True)
        for product, profile, date in needed:
            q = aggregate_filters(c, date, profile["product_id"], EVENT_IDS, profile["version"])
            q["group"] += ["user_type", "country", "source"]
            event_groups(save_query(c, directory, f"{product}_{date}_country_source.json", "events", q), q["group"])
            q = aggregate_filters(c, date, profile["product_id"], [40300, 40301, 40303], profile["version"])
            q.update(eventParam="scene")
            q["group"] += ["user_type", "country", "source", "scene"]
            event_groups(save_query(c, directory, f"{product}_{date}_scene_country_source.json", "events", q), q["group"])
    finally:
        c.close()


def animation_flows(rows, day_end, max_window=60, scene_window=15):
    """One observed animation entry, not one 40300. No ad-instance IDs exist.

    Keep every raw record, including identical callbacks with platform id=0.
    All animations delimit windows, so repeated SDK 40300 cannot split a flow.
    """
    ordered = sorted(rows, key=lambda r: (r["event_ts"],
                     0 if r["event_id"] in (100101, 100301) else 1, r["row_no"]))
    markers = [i for i, r in enumerate(ordered) if r["event_id"] in (100101, 100301)]
    times = [r["event_ts"] for r in ordered]
    output = []
    for number, index in enumerate(markers):
        marker = ordered[index]
        start = marker["event_ts"]
        next_index = markers[number + 1] if number + 1 < len(markers) else len(ordered)
        next_time = times[next_index] if next_index < len(ordered) else math.inf
        stop = min(next_index, bisect.bisect_right(times, start + max_window))
        group = ordered[index + 1:stop]
        expected_scenes = {"2"} if marker["event_id"] == 100301 else {"1", "4", "5"}
        entries = [r for r in group if r["event_id"] == 40300 and r["ad_type"] == "1"
                   and r["scene"] in expected_scenes and r["event_ts"] <= start + scene_window]
        entry = entries[0] if entries else None
        scene = entry["scene"] if entry else ("2" if marker["event_id"] == 100301 else "unknown")
        same_scene = [r for r in group if r["scene"] == scene and r["ad_type"] in {"1", "5"}]
        scene_entries = [r for r in same_scene if r["event_id"] == 40300]
        extras = [r for r in scene_entries if entry is None or r["row_no"] != entry["row_no"]]
        decision_id = 100302 if marker["event_id"] == 100301 else 100103
        decisions = [r for r in group if r["event_id"] == decision_id]
        decision = decisions[0] if decisions else None
        # This signature is corroborated by the released wrapper + SDK source.
        # It is not a blanket de-duplication of events a few seconds apart.
        sdk_extras = [r for r in extras if r["clock_ok"] and entry and entry["clock_ok"]
                      and r["event_ts"] > entry["event_ts"] and any(
                          d["clock_ok"] and 0 <= r["event_ts"] - d["event_ts"] <= .5 for d in decisions)]
        same_time_extras = [r for r in extras if entry and r["event_ts"] == entry["event_ts"]]
        shows = [r for r in same_scene if r["event_id"] == 40301
                 and (entry is None or r["event_ts"] >= entry["event_ts"])]
        paid = [r for r in same_scene if r["event_id"] == 40303
                and (entry is None or r["event_ts"] >= entry["event_ts"])]
        first = shows[0] if shows else None
        guards = [r for r in same_scene if r["event_id"] == 40404
                  and (entry is None or r["event_ts"] >= entry["event_ts"])]
        dispatches = [r for r in same_scene if r["event_id"] == 101301
                      and (entry is None or r["event_ts"] >= entry["event_ts"])]
        ambiguous = next_time == start or (number > 0 and times[markers[number - 1]] == start)
        censored = marker["server_ts"] + max_window > day_end
        clock_ok = bool(marker["clock_ok"] and entry and entry["clock_ok"])
        valid = bool(entry and scene in SCENES and clock_ok and not ambiguous and not censored)
        reliable = bool(valid and first and first["clock_ok"])
        delay = first["event_ts"] - start if reliable else None
        decision_delay = (decision["event_ts"] - start if decision and clock_ok and decision["clock_ok"] else None)
        interrupted = next_time < start + max_window
        if not valid:
            outcome = "insufficient_observation"
        elif shows:
            outcome = "exposed"
        elif guards:
            outcome = "no_show_sdk_guard"
        elif dispatches:
            outcome = "no_show_after_ad_dispatch"
        elif sdk_extras:
            outcome = "no_show_after_sdk_call"
        elif decision_delay is not None and decision_delay >= 22:
            outcome = "no_show_late_decision"
        elif decision_delay is not None:
            outcome = "no_show_early_decision"
        elif interrupted:
            outcome = "no_show_no_decision_next_entry"
        else:
            outcome = "no_show_no_decision_unknown"
        output.append({
            "user_id": marker["user_id"], "cohort": marker["cohort"], "scene": scene,
            "marker_row_no": marker["row_no"], "marker_id": marker["event_id"],
            "entry_row_no": entry["row_no"] if entry else None, "event_ts": start,
            "country": (entry or marker)["country"], "os": (entry or marker)["os"],
            "entry_observed": bool(entry), "entry_clock_ok": clock_ok,
            "valid": valid, "ambiguous": bool(ambiguous), "censored": bool(censored),
            "interrupted": bool(interrupted), "shows": len(shows),
            "raw_40300": len(scene_entries), "extra_40300": len(extras),
            "sdk_duplicate_candidates": len(sdk_extras), "same_time_extra_40300": len(same_time_extras),
            "unexplained_extra_40300": len(extras) - len(sdk_extras) - len(same_time_extras),
            "decision_seen": bool(decisions), "decision_delay_s": decision_delay,
            "first_show_delay_s": delay, "first_format": first["ad_type"] if first else "",
            "first_show_within_5s": bool(delay is not None and delay <= 5),
            "first_show_within_12_5s": bool(delay is not None and delay <= 12.5),
            "first_show_after_22_5s": bool(delay is not None and delay >= 22.5),
            "income_usd": sum(r["revenue_usd"] or 0 for r in paid),
            "unscened_fail_candidates": sum(r["event_id"] == 40302 and not r["scene"]
                                            and r["ad_type"] in {"1", "5"} for r in group),
            "outcome": outcome,
            "sdk_guard_events": len(guards), "sdk_dispatch_events": len(dispatches),
            **{f"guard_code_{code}": sum(r["error"] == code for r in guards) for code in ("3", "4", "5", "6")},
        })
    return output


def collect_flows(db, product, date, stage_path=None):
    db.row_factory = sqlite3.Row
    query = """SELECT * FROM events WHERE scene IN ('1','2','4','5')
               OR event_id IN (100101,100103,100301,100302,40302)"""
    if stage_path:
        db.execute("ATTACH DATABASE ? AS sdk_stage", (str(stage_path),))
        query += (" UNION ALL SELECT row_no+1000000000 AS row_no," + ",".join(COLUMNS)
                  + " FROM sdk_stage.events WHERE scene IN ('1','2','4','5')")
    query += " ORDER BY cohort,user_id,event_ts,row_no"
    result = []
    for _, rows in itertools.groupby(db.execute(query), lambda r: (r["cohort"], r["user_id"])):
        for flow in animation_flows([dict(r) for r in rows], day_bounds(date, -8)[1]):
            flow.update(product=product, date=date)
            result.append(flow)
    db.row_factory = None
    if stage_path:
        db.execute("DETACH DATABASE sdk_stage")
    return pd.DataFrame(result)


def cached_flows(db, base, product, date, inputs, stage_path=None):
    cache = Path(base) / "flow_cache"
    cache.mkdir(exist_ok=True)
    path = cache / f"{product}_{date}.jsonl.gz"
    meta_path = cache / f"{product}_{date}.json"
    identity = hashlib.sha256(json.dumps({"pages": inputs, "contract": ANCHOR_CONTRACT,
        "algorithm": inspect.getsource(animation_flows)}, sort_keys=True).encode()).hexdigest()
    if meta_path.exists() and path.exists():
        saved = json.loads(meta_path.read_text(encoding="utf-8"))
        if saved["input_hash"] == identity and hashlib.sha256(path.read_bytes()).hexdigest() == saved["sha256"]:
            return pd.read_json(path, lines=True, compression="gzip", convert_dates=False,
                dtype={"user_id": str, "cohort": str, "scene": str, "country": str, "os": str})
    result = collect_flows(db, product, date, stage_path)
    result.to_json(path, orient="records", lines=True, compression="gzip", force_ascii=False, double_precision=15)
    write_json(meta_path, {"input_hash": identity, "rows": len(result),
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return result


def summarize_flows(frame, grouping=KEYS):
    output = []
    for key, group in frame.groupby(grouping, dropna=False):
        row = dict(zip(grouping, key if isinstance(key, tuple) else (key,)))
        valid = group[group["valid"]]
        exposed = valid[valid["shows"] > 0]
        row.update(
            marker_entries=len(group), marker_users=group["user_id"].nunique(),
            entries_with_scene=int(group["entry_observed"].sum()),
            valid_entries=len(valid), valid_users=valid["user_id"].nunique(),
            exposed_valid_entries=len(exposed), exposed_valid_users=exposed["user_id"].nunique(),
            no_show_valid_entries=len(valid) - len(exposed),
            flow_success_pct=ratio(len(exposed) * 100, len(valid)),
            valid_user_exposure_pct=ratio(exposed["user_id"].nunique() * 100, valid["user_id"].nunique()),
            observed_show_events=int(group["shows"].sum()),
            observed_exposed_entries=int(group["shows"].gt(0).sum()),
            raw_40300_in_windows=int(group["raw_40300"].sum()),
            extra_40300_in_windows=int(group["extra_40300"].sum()),
            sdk_duplicate_candidates=int(group["sdk_duplicate_candidates"].sum()),
            same_time_extra_40300=int(group["same_time_extra_40300"].sum()),
            unexplained_extra_40300=int(group["unexplained_extra_40300"].sum()),
            **percentiles(valid["first_show_delay_s"].dropna().tolist()),
            latency_candidates=int(valid["first_show_delay_s"].notna().sum()),
            by_5s_pct=ratio(valid["first_show_within_5s"].sum() * 100, len(valid)),
            by_12_5s_pct=ratio(valid["first_show_within_12_5s"].sum() * 100, len(valid)),
            after_22_5s_pct=ratio(valid["first_show_after_22_5s"].sum() * 100, len(valid)),
            censored_entries=int(group["censored"].sum()), ambiguous_entries=int(group["ambiguous"].sum()),
            missing_scene_entries=int((~group["entry_observed"]).sum()),
            bad_clock_entries=int((~group["entry_clock_ok"]).sum()),
            interrupted_entries=int(group["interrupted"].sum()),
            multiple_show_entries=int(group["shows"].gt(1).sum()),
            unscened_fail_candidates=int(group["unscened_fail_candidates"].sum()),
            sdk_guard_events=int(group["sdk_guard_events"].sum()),
            sdk_dispatch_events=int(group["sdk_dispatch_events"].sum()),
            **{f"guard_code_{code}": int(group[f"guard_code_{code}"].sum()) for code in ("3", "4", "5", "6")},
        )
        for category in ("no_show_sdk_guard", "no_show_after_ad_dispatch", "no_show_after_sdk_call", "no_show_late_decision", "no_show_early_decision",
                         "no_show_no_decision_next_entry", "no_show_no_decision_unknown", "insufficient_observation"):
            row[category] = int(group["outcome"].eq(category).sum())
        output.append(row)
    return pd.DataFrame(output)


def expected_events(base, product, dates):
    output = []
    for date in dates:
        value = json.loads((Path(base) / product / date / "event_counts.json").read_text(encoding="utf-8"))
        rows = event_groups(value["response"], ["event_date", "event_id", "app_version_name", "user_type", "ad_type"])
        for r in rows:
            output.append({"product": product, "date": date, "cohort": str(r["userType"]),
                           "event_id": r["eventId"], "ad_type": str(r["adType"]),
                           "events": r["eventCount"], "users": r["userCount"]})
    return pd.DataFrame(output)


def aggregate_rows(base, filename, dimensions):
    value = json.loads((Path(base) / "aggregates" / filename).read_text(encoding="utf-8"))
    return event_groups(value["response"], dimensions)


def acquisition_tables(base, reference, dates):
    raw, proxy = [], []
    for product, root in (("swift", base), ("deep", reference), ("pure", reference)):
        for date in dates:
            scenes = aggregate_rows(root, f"{product}_{date}_scene_country_source.json",
                                    ["event_date", "event_id", "app_version_name", "user_type", "country", "source", "scene"])
            markers = aggregate_rows(root, f"{product}_{date}_country_source.json",
                                     ["event_date", "event_id", "app_version_name", "user_type", "country", "source"])
            cells = {}
            for r in scenes:
                scene = str(r.get("params") or "")
                if scene not in SCENES:
                    continue
                key = (str(r["userType"]), scene, r.get("country") or "", r.get("source") or "")
                cell = cells.setdefault(key, {"product": product, "date": date, "cohort": key[0], "scene": key[1],
                    "country": key[2], "source": key[3], "triggers": 0, "entry_users": 0,
                    "shows": 0, "exposed_users": 0, "income_events": 0, "income_usd": 0})
                if r["eventId"] == 40300:
                    cell.update(triggers=r["eventCount"], entry_users=r["userCount"])
                elif r["eventId"] == 40301:
                    cell.update(shows=r["eventCount"], exposed_users=r["userCount"])
                elif r["eventId"] == 40303:
                    cell.update(income_events=r["eventCount"], income_usd=float(r.get("ecpm") or 0) / 1000)
            raw.extend(cells.values())
            marker_cells = {}
            for r in markers:
                if r["eventId"] != 100301:
                    continue
                key = (str(r["userType"]), "2", r.get("country") or "", r.get("source") or "")
                marker_cells[key] = (r["eventCount"], r["userCount"])
            for key in set(marker_cells) | {k for k in cells if k[1] == "2"}:
                row = dict(cells.get(key) or {"product": product, "date": date, "cohort": key[0],
                    "scene": "2", "country": key[2], "source": key[3], "triggers": 0,
                    "entry_users": 0, "shows": 0, "exposed_users": 0, "income_events": 0, "income_usd": 0})
                row["marker_entries"], row["marker_users"] = marker_cells.get(key, (0, 0))
                row["marker_exposure_ratio_pct"] = ratio(row["shows"] * 100, row["marker_entries"])
                proxy.append(row)
    return pd.DataFrame(raw), pd.DataFrame(proxy)


def match_country(flows, dimensions=("country",), minimum_users=30):
    cells = summarize_flows(flows[flows["scene"].isin(SCENES)], KEYS + list(dimensions))
    keys = ["date", "cohort", "scene"] + list(dimensions)
    joined_all, output = [], []
    left = cells[cells["product"].eq("swift")].drop(columns="product")
    for reference in REFERENCES:
        right = cells[cells["product"].eq(reference)].drop(columns="product")
        joined = left.merge(right, on=keys, how="outer", suffixes=("_swift", "_reference"))
        eligible = (joined["valid_users_swift"].ge(minimum_users) & joined["valid_users_reference"].ge(minimum_users))
        for dimension in dimensions:
            eligible &= joined[dimension].ne("")
        joined["eligible"] = eligible
        joined["reference"] = reference
        joined_all.append(joined)
        for key, group in joined.groupby(["date", "cohort", "scene"]):
            usable = group[group["eligible"]]
            row = dict(zip(["date", "cohort", "scene"], key))
            covered = usable["valid_entries_swift"].sum()
            total = group["valid_entries_swift"].sum()
            row.update(reference=reference, cells=len(usable), swift_covered_entries=int(covered),
                       swift_coverage_pct=ratio(covered * 100, total),
                       enough_coverage=bool(total and covered / total >= .5))
            weights = usable["valid_entries_swift"] / covered if covered else None
            for side in ("swift", "reference"):
                row[f"flow_success_pct_{side}"] = float((usable[f"flow_success_pct_{side}"] * weights).sum()) if covered else None
            output.append(row)
    return pd.DataFrame(output), pd.concat(joined_all, ignore_index=True)


def match_sources(proxy, minimum_users=30):
    keys = ["date", "cohort", "country", "source"]
    left = proxy[proxy["product"].eq("swift")].drop(columns=["product", "scene"])
    output, joined_all = [], []
    for reference in REFERENCES:
        right = proxy[proxy["product"].eq(reference)].drop(columns=["product", "scene"])
        joined = left.merge(right, on=keys, how="outer", suffixes=("_swift", "_reference"))
        joined["eligible"] = (joined["marker_users_swift"].ge(minimum_users)
                              & joined["marker_users_reference"].ge(minimum_users)
                              & joined["country"].ne("") & joined["source"].ne(""))
        joined["reference"] = reference
        joined_all.append(joined)
        for key, group in joined.groupby(["date", "cohort"]):
            usable = group[group["eligible"]]
            covered, total = usable["marker_entries_swift"].sum(), group["marker_entries_swift"].sum()
            weights = usable["marker_entries_swift"] / covered if covered else None
            row = {"date": key[0], "cohort": key[1], "scene": "2", "reference": reference,
                   "cells": len(usable), "swift_covered_entries": int(covered),
                   "swift_coverage_pct": ratio(covered * 100, total),
                   "enough_coverage": bool(total and covered / total >= .5),
                   "metric": "40301_scene2/100301: aggregate proxy, not binary entry success"}
            for side in ("swift", "reference"):
                row[f"marker_exposure_ratio_pct_{side}"] = float((usable[f"marker_exposure_ratio_pct_{side}"] * weights).sum()) if covered else None
            output.append(row)
    return pd.DataFrame(output), pd.concat(joined_all, ignore_index=True)


def reconcile_scenes(raw, cells, large_callbacks):
    amounts = ["triggers", "shows", "income_events", "income_usd"]
    current = cells.groupby(KEYS, as_index=False)[amounts].sum()
    joined = raw.merge(current, on=KEYS, suffixes=("_raw", "_aggregate"), how="outer")
    joined = joined.merge(large_callbacks, on=KEYS, how="left")
    joined["large_callback_usd"] = joined["large_callback_usd"].fillna(0)
    joined["large_callbacks"] = joined["large_callbacks"].fillna(0).astype(int)
    joined["count_match"] = True
    for name in ("triggers", "shows", "income_events"):
        joined["count_match"] &= joined[f"{name}_raw"].eq(joined[f"{name}_aggregate"])
    joined["income_difference_usd"] = joined["income_usd_raw"] - joined["income_usd_aggregate"]
    joined["income_match"] = joined["income_difference_usd"].abs().lt(.00001)
    # This is a numeric explanation, NOT an assertion of the platform's cutoff
    # policy. Preserve both amounts and never silently adjust reported income.
    joined["difference_equals_large_callbacks"] = (
        (joined["income_difference_usd"] - joined["large_callback_usd"]).abs().lt(.00001))
    joined["valid"] = joined["count_match"] & joined["income_match"]
    if not joined["count_match"].all():
        raise IncompleteCollection("Scene event counts disagree with the acquisition aggregates.")
    if not (joined["income_match"] | joined["difference_equals_large_callbacks"]).all():
        raise IncompleteCollection("An unexplained scene-income mismatch needs investigation.")
    return joined


def trend_tables(base):
    markers = aggregate_rows(base, "swift_events_trend.json", ["event_date", "event_id", "app_version_name", "user_type"])
    scenes = aggregate_rows(base, "swift_scene_trend.json", ["event_date", "event_id", "app_version_name", "user_type", "scene"])
    cells = {}
    for r in scenes:
        scene = str(r.get("params") or "")
        if scene not in SCENES:
            continue
        key = (str(r["eventDate"]), r["appVersionName"], str(r["userType"]), scene)
        cell = cells.setdefault(key, {"date": key[0], "version": key[1], "cohort": key[2], "scene": scene,
            "main_version": key[1] == PROFILE["version"], "triggers": 0, "shows": 0, "income_usd": 0})
        if r["eventId"] == 40300:
            cell["triggers"] = r["eventCount"]
        elif r["eventId"] == 40301:
            cell["shows"] = r["eventCount"]
        elif r["eventId"] == 40303:
            cell["income_usd"] = float(r.get("ecpm") or 0) / 1000
    counts = {(str(r["eventDate"]), r["appVersionName"], str(r["userType"])): r["eventCount"]
              for r in markers if r["eventId"] == 100301}
    output = []
    for key, row in cells.items():
        row["raw_event_ratio_pct"] = ratio(row["shows"] * 100, row["triggers"])
        row["marker_entries"] = counts.get(key[:3]) if key[3] == "2" else None
        row["marker_exposure_ratio_pct"] = ratio(row["shows"] * 100, row["marker_entries"])
        output.append(row)
    overview = json.loads((Path(base) / "aggregates/swift_overview_trend.json").read_text(encoding="utf-8"))["response"]["aaData"]
    return pd.DataFrame(output), pd.DataFrame([{k: r.get(k) for k in (
        "eventDate", "appVersionName", "dau", "dnu", "adShow", "nuAdShow", "revenue", "nuERevenue")}
        for r in overview if r.get("eventDate") and r.get("appVersionName")])


def verify_reference_source(reference):
    reference = Path(reference)
    source = json.loads((reference / "source/evidence.json").read_text(encoding="utf-8"))
    for product, profile in REFERENCES.items():
        evidence = source["profiles"][product]
        if evidence["profile"] != profile:
            raise IncompleteCollection("The reference source describes another release.")
        files = [(r["saved_file"], r["sha256"]) for r in evidence["source_hashes"]]
        files += [(evidence["sdk_file"], evidence["sdk_source_sha256"])]
        if evidence.get("nty_file"):
            files += [(evidence["nty_file"], evidence["nty_source_sha256"])]
        for filename, digest in files:
            path = (reference / filename).resolve()
            if not path.is_relative_to(reference.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise IncompleteCollection("A frozen reference release or SDK changed.")


def analyze(base, output, reference, dates):
    base, output, reference = Path(base), Path(output), Path(reference)
    scope = json.loads((base / "scope.json").read_text(encoding="utf-8"))
    if scope["profile"] != PROFILE or scope["dates"] != list(dates) or scope["anchor_contract"] != ANCHOR_CONTRACT:
        raise IncompleteCollection("The offline capture does not match the requested diagnosis.")
    source = verify_source(base)
    verify_reference_source(reference)
    parts, flows, pages, expected, income_outliers = {}, [], [], [], []
    stage_parts, stage_expected, stage_paths, stage_inputs, stage_reasons = [], [], {}, {}, []
    for date in dates:
        stage_path, inputs = build_index(base, "sdk_stages", date, PROFILE)
        stage_paths[date], stage_inputs[date] = stage_path, inputs
        pages.extend({"product": "sdk_stages", "date": date, "root": str(base), **r} for r in inputs)
        stage_expected.append(expected_events(base, "sdk_stages", [date]))
        with sqlite3.connect(stage_path) as db:
            table = pd.read_sql_query("""SELECT cohort,event_id,ad_type,COUNT(*) AS events,
                COUNT(DISTINCT user_id) AS users FROM events GROUP BY cohort,event_id,ad_type""", db)
            table.insert(0, "date", date)
            table.insert(0, "product", "sdk_stages")
            stage_parts.append(table)
            reasons = pd.read_sql_query("""SELECT cohort,scene,ad_type,error AS guard_code,COUNT(*) AS events,
                COUNT(DISTINCT user_id) AS users FROM events WHERE event_id=40404 GROUP BY cohort,scene,ad_type,error""", db)
            reasons.insert(0, "date", date)
            stage_reasons.append(reasons)
    for product, root, profile in (("swift", base, PROFILE), *[(p, reference, v) for p, v in REFERENCES.items()]):
        expected.append(expected_events(root, product, dates))
        for date in dates:
            path, inputs = build_index(root, product, date, profile)
            pages.extend({"product": product, "date": date, "root": str(root), **r} for r in inputs)
            with sqlite3.connect(path) as db:
                for name, table in raw_tables(db, product, date).items():
                    parts.setdefault(name, []).append(table)
                high = pd.read_sql_query("""SELECT cohort,scene,COUNT(*) AS large_callbacks,
                    SUM(revenue_usd) AS large_callback_usd FROM events WHERE event_id=40303
                    AND scene IN ('1','2','4','5') AND revenue_usd>2.5 GROUP BY cohort,scene""", db)
                high.insert(0, "date", date)
                high.insert(0, "product", product)
                income_outliers.append(high)
                print(f"Reconstruct animation entries: {product} {date}", flush=True)
                flow_inputs = inputs + stage_inputs[date] if product == "swift" else inputs
                flows.append(cached_flows(db, base, product, date, flow_inputs,
                                         stage_paths[date] if product == "swift" else None))
    print("Reconcile event partitions and compare entry populations", flush=True)
    tables = {name: pd.concat(items, ignore_index=True) for name, items in parts.items()}
    tables["event_reconciliation"] = reconcile_event_partitions(tables["event_counts"], pd.concat(expected, ignore_index=True))
    tables["sdk_stage_reconciliation"] = reconcile_event_partitions(pd.concat(stage_parts, ignore_index=True), pd.concat(stage_expected, ignore_index=True))
    tables["sdk_guard_reasons"] = pd.concat(stage_reasons, ignore_index=True)
    all_flows = pd.concat(flows, ignore_index=True)
    tables["entry_summary"] = summarize_flows(all_flows)
    tables["entry_country"] = summarize_flows(all_flows, KEYS + ["country"])
    tables["entry_os"] = summarize_flows(all_flows, KEYS + ["os"])
    tables["matched_country"], tables["matched_country_cells"] = match_country(all_flows)
    tables["matched_os"], _ = match_country(all_flows, ("os",))
    acquisition, proxy = acquisition_tables(base, reference, dates)
    tables["acquisition_cells"], tables["source_resume_proxy"] = acquisition, proxy
    tables["large_income_callbacks"] = pd.concat(income_outliers, ignore_index=True)
    tables["scene_reconciliation"] = reconcile_scenes(tables["scene"], acquisition, tables["large_income_callbacks"])
    tables["matched_source_proxy"], tables["matched_source_cells"] = match_sources(proxy)
    summary = tables["entry_summary"]
    audit = tables["scene"][[*KEYS, "triggers", "shows"]].merge(summary, on=KEYS, how="outer")
    audit = audit[audit["scene"].isin(SCENES)].copy()
    audit["unmatched_show_events"] = audit["shows"] - audit["observed_show_events"]
    audit["unmatched_40300_events"] = audit["triggers"] - audit["raw_40300_in_windows"]
    if (audit["unmatched_show_events"].lt(0).any() or audit["unmatched_40300_events"].lt(0).any()):
        raise IncompleteCollection("A raw opening event was assigned to multiple animation entries.")
    audit["show_coverage_pct"] = audit["observed_show_events"] * 100 / audit["shows"].replace(0, float("nan"))
    audit["raw_event_ratio_pct"] = audit["shows"] * 100 / audit["triggers"].replace(0, float("nan"))
    audit["marker_exposure_ratio_pct"] = audit["shows"] * 100 / audit["marker_entries"].replace(0, float("nan"))
    tables["entry_audit"] = audit
    tables["swift_trend"], tables["swift_overview"] = trend_tables(base)
    loads = []
    for date in dates:
        rows = aggregate_rows(base, f"swift_{date}_supply_counts.json", ["event_date", "event_id", "app_version_name", "user_type", "ad_type"])
        loads.extend({"date": date, "cohort": str(r["userType"]), "ad_type": str(r["adType"]),
                      "event_id": r["eventId"], "events": r["eventCount"], "users": r["userCount"]} for r in rows)
    tables["supply_aggregate"] = pd.DataFrame(loads)
    tables["metric_notes"] = pd.DataFrame([
        ("raw_event_ratio_pct", "40301/40300，同日原始次数比，Swift分母有业务重复打点。"),
        ("marker_exposure_ratio_pct", "40301次数/动画开始次数；可有多次回调，不是逐次成功概率。正常启动按首个场景标记分类，回切为100301。"),
        ("flow_success_pct", "同用户同场景60秒或下一次动画前，至少一次候选曝光的有效进入比例；缺实例ID，只能候选关联。"),
        ("valid", "动画与首个场景标记均存在、时钟可用、无同时间动画冲突、距服务端日终至少60秒。下一次进入会截断当前候选窗口。"),
        ("sdk_duplicate_candidates", "首个40300之后、100103/100302后的500ms内又报40300；源码证实Swift误调带打点SDK接口。"),
        ("same_time_extra_40300", "与首个40300完全同时间的重复行。无可靠唯一日志ID，保留且不强称为SDK重复打点。"),
        ("cohort", "0新用户/1老用户，来自独立核对的服务端筛选；原始userType默认值不可信。"),
        ("outcomes", "互斥的可观察结果，不等于已证实原因。无结束打点不直接解释为用户退出，晚结束不直接解释为网络超时。"),
        ("sdk_stages", "40404为SDK展示前拦截，type2=3缓存不可用、4页面失效、5环境不满足、6正在展示；101301为SDK已派发展示。仅Swift补采，有同用户/场景/时间候选关联，缺实例ID。"),
        ("p50_s,p90_s", "有效流程有曝光且客户端时钟可用时，从动画开始到首次候选曝光的分位数。"),
        ("matched", "每个共同单元两边至少30名进入用户；固定Swift进入次数权重。覆盖率<50%不判断整体策略优劣。"),
        ("source_resume_proxy", "买量来源只来自平台汇总；按国家+来源比较40301_scene2/100301，不虚构逐人来源。"),
        ("supply_aggregate", "40101/40201/40202为SDK请求、填充及请求错误的全场景供给观察，不能归给某次回切，更不能相除为实例成功率。"),
        ("income", "40303.type3是eCPM尺度，USD金额除以1000；事件收入与结算/概览收入分开。"),
        ("large_income_callbacks", "单条USD金额>2.5仅作为异常排查样本，不是平台阈值结论，不用于改写原始收入。场景金额差额另列，只有次数一致可声明曝光核账通过。"),
        ("retained_duplicates", "平台id=0不能去重；不同原始行及同时间回调全部保留，输入分区不可重叠，逐次成功按有/无曝光统计。"),
    ], columns=["field", "meaning"])
    print("Write entry summaries and workbook", flush=True)
    output.mkdir(parents=True, exist_ok=True)
    all_flows.to_csv(output / "flow_candidates.csv.gz", index=False, compression="gzip")
    for name, table in tables.items():
        table.map(spreadsheet_cell).to_csv(output / f"{name}.csv", index=False, encoding="utf-8-sig")
    write_excel(tables, output / "analysis.xlsx")
    aggregate_files = [(base, base / "aggregates" / f"swift_{suffix}.json")
                       for suffix in ("events_trend", "scene_trend", "overview_trend")]
    aggregate_files += [(base, base / "aggregates" / f"swift_{d}_{suffix}.json") for d in dates
                       for suffix in ("country_source", "scene_country_source", "supply_counts")]
    aggregate_files += [(reference, reference / "aggregates" / f"{p}_{d}_{suffix}.json")
                       for p in REFERENCES for d in dates for suffix in ("country_source", "scene_country_source")]
    aggregate_inputs = [{"root": str(root), "path": str(p.relative_to(root)),
                         "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for root, p in aggregate_files]
    write_json(output / "input_manifest.json", {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "scope": scope, "reference_profiles": REFERENCES, "input_pages": pages,
        "aggregate_inputs": aggregate_inputs,
        "source_sha256": hashlib.sha256((base / "source/evidence.json").read_bytes()).hexdigest(),
        "reference_source_sha256": hashlib.sha256((reference / "source/evidence.json").read_bytes()).hexdigest(),
        "analysis_code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    write_report(output / "report.md", tables, dates, source)
    print(f"Report: {output / 'report.md'}\nWorkbook: {output / 'analysis.xlsx'}", flush=True)
    return tables


def write_report(path, tables, dates, source):
    def md(frame):
        return _table(frame.round(3))

    current = tables["entry_audit"][tables["entry_audit"]["date"].eq(dates[-1])].copy()
    current["包"] = current["product"].map({"swift": "Swift", "deep": "Deep", "pure": "Pure"})
    current["用户"] = current["cohort"].map(COHORTS)
    display = {"包": "包", "用户": "用户", "triggers": "40300次数", "marker_entries": "动画开始次数",
               "shows": "曝光次数", "raw_event_ratio_pct": "原始展示率%", "marker_exposure_ratio_pct": "曝光/动画%",
               "flow_success_pct": "有效进入有曝光%", "p50_s": "首次曝光P50秒", "p90_s": "首次曝光P90秒"}
    resume = current[current["scene"].eq("2")].sort_values(["cohort", "product"])
    duplicate = tables["entry_audit"][tables["entry_audit"]["product"].eq("swift")]
    duplicate = duplicate[["date", "cohort", "scene", "triggers", "marker_entries", "extra_40300_in_windows",
        "sdk_duplicate_candidates", "same_time_extra_40300", "unexplained_extra_40300", "unmatched_40300_events", "show_coverage_pct"]]
    missing = tables["entry_summary"][tables["entry_summary"]["product"].eq("swift") & tables["entry_summary"]["scene"].eq("2")]
    losses = missing[["date", "cohort", "valid_entries", "exposed_valid_entries", "no_show_valid_entries",
        "no_show_sdk_guard", "no_show_after_ad_dispatch", "no_show_after_sdk_call", "no_show_late_decision", "no_show_early_decision",
        "no_show_no_decision_next_entry", "no_show_no_decision_unknown", "insufficient_observation"]]
    source_rows = tables["source_resume_proxy"]
    source_rows = source_rows[source_rows["product"].eq("swift") & source_rows["date"].eq(dates[-1])]
    source_rows = source_rows.groupby(["cohort", "source"], as_index=False)[["marker_entries", "marker_users", "shows"]].sum()
    source_rows["marker_exposure_ratio_pct"] = source_rows["shows"] * 100 / source_rows["marker_entries"].replace(0, float("nan"))
    def outcome_total(name):
        return missing[missing["date"].eq(dates[-1])][name].sum()

    latest_new = current[current["cohort"].eq("0") & current["scene"].eq("2")].set_index("product")
    latest_old = current[current["cohort"].eq("1") & current["scene"].eq("2")].set_index("product")
    swift_new, pure_new = latest_new.loc["swift"], latest_new.loc["pure"]
    swift_old, pure_old = latest_old.loc["swift"], latest_old.loc["pure"]
    matched_country = tables["matched_country"]
    matched_new = matched_country[matched_country["date"].eq(dates[-1]) & matched_country["cohort"].eq("0")
                                  & matched_country["scene"].eq("2") & matched_country["reference"].eq("pure")].iloc[0]
    source_new = source_rows[source_rows["cohort"].eq("0")]
    source_total = source_new["marker_entries"].sum()
    mtg_share = ratio(source_new[source_new["source"].eq("MTG")]["marker_entries"].sum() * 100, source_total)
    def country_row(product, country):
        frame = tables["entry_country"]
        return frame[frame["product"].eq(product) & frame["date"].eq(dates[-1]) & frame["cohort"].eq("0")
                     & frame["scene"].eq("2") & frame["country"].eq(country)].iloc[0]

    ru, us = country_row("swift", "RU"), country_row("swift", "US")
    total_unexposed = outcome_total("no_show_valid_entries")
    guard_reasons = tables["sdk_guard_reasons"]
    guard_rows = guard_reasons[guard_reasons["date"].eq(dates[-1]) & guard_reasons["scene"].eq("2")]
    environment_rejections = guard_rows[guard_rows["guard_code"].eq("5")]["events"].sum()
    duplicate_current = duplicate[duplicate["date"].eq(dates[-1]) & duplicate["scene"].eq("2")]
    sdk_extra = duplicate_current["sdk_duplicate_candidates"].sum()
    text = [
        "# Antivirus Swift 开屏与回切展示率诊断", "",
        f"分析日：{', '.join(dates)}，平台 UTC-8。Swift {PROFILE['version']}；对照 Deep 1.2.0.0、Pure 1.6.0.0。",
        f"Swift 源码固定 {PROFILE['release']}，平台日志 App ID {PROFILE['app_id']}。", "",
        "## 主要发现", "",
        "**Swift 存在确定的重复 40300 上报，原始展示率被压低。** "
        "SplashSwiftActivity / GoSwiftActivity 先调用 startScene；随后 AdEntra2.showIntersWithoutEvent "
        "误调用 SDK.showInters，而非 SDK.showIntersWithoutEvent。SDK 的 needEvent=true 会再次上报 40300。"
        "Deep、Pure 的线上源码使用了正确接口。修正这一调用会改变分母，本身不会增加真实曝光。", "",
        f"{dates[-1]}回切中，识别到 {int(sdk_extra)} 条符合SDK重复打点签名的额外40300。"
        f"Swift新用户原始展示率 {swift_new['raw_event_ratio_pct']:.2f}%，有效进入候选曝光率 {swift_new['flow_success_pct']:.2f}%；"
        f"Pure同期候选曝光率 {pure_new['flow_success_pct']:.2f}%。Swift老用户分别为 {swift_old['raw_event_ratio_pct']:.2f}% 和 "
        f"{swift_old['flow_success_pct']:.2f}%，Pure为 {pure_old['flow_success_pct']:.2f}%。重复打点解释了很大一部分低值，校正后仍有差距。", "",
        f"新用户同国家匹配覆盖Swift {matched_new['swift_coverage_pct']:.2f}% 的有效回切进入；"
        f"固定Swift国家权重后，Swift {matched_new['flow_success_pct_swift']:.2f}% 对 Pure "
        f"{matched_new['flow_success_pct_reference']:.2f}%，相差 "
        f"{matched_new['flow_success_pct_reference'] - matched_new['flow_success_pct_swift']:.2f} 个百分点。"
        "国家构成解释了部分全量差距，剩余部分还受来源、设备、归因和代码策略影响，不能视为策略因果效应。", "",
        f"Swift新用户有效回切进入中，俄罗斯占 {ru['valid_entries'] * 100 / swift_new['valid_entries']:.2f}%，"
        f"美国占 {us['valid_entries'] * 100 / swift_new['valid_entries']:.2f}%；两国候选率分别 "
        f"{ru['flow_success_pct']:.2f}%、{us['flow_success_pct']:.2f}%。"
        f"按平台来源汇总，MTG占新用户回切动画次数 {mtg_share:.2f}%。来源与Pure差异明显，"
        "国家+来源共同样本不足，不能把剩余差距全部归给开屏实现。", "",
        f"Swift当天 {int(total_unexposed)} 次有效未曝光回切中，{int(outcome_total('no_show_late_decision'))} 次晚结束，"
        f"{int(outcome_total('no_show_sdk_guard'))} 次匹配到SDK展示前拦截，"
        f"{int(outcome_total('no_show_after_ad_dispatch'))} 次已派发广告展示仍未匹配到曝光。"
        f"全量回切40404中 {int(environment_rejections)} 条是屏幕/前台/锁屏环境拦截。"
        "这证实部分调用时环境不满足展示条件，不能确定每条具体是灭屏、后台还是锁屏。", "",
        f"回切首次候选曝光P50：Swift新用户 {swift_new['p50_s']:.2f}秒、Pure {pure_new['p50_s']:.2f}秒。"
        "源码上Swift有统一约2.4秒最短等待，Pure归因用户可立即检查缓存。数据与这一差异一致，"
        "但无法仅靠现有日志计算取消等待后会增加多少曝光。", "",
        "以下同时给出原始次数比、动画次数辅助口径和逐次候选曝光率。"
        "逐次候选率只纳入可观察范围明确的流程，仍不是 SDK 实例级成功率。", "",
        md(resume[list(display)].rename(columns=display)), "",
        "## 重复打点与关联覆盖率", "", md(duplicate), "",
        "sdk_duplicate_candidates 采用源码对应的‘动画结束/准备展示后500ms内再次40300’签名；"
        "同时间重复行和无法解释的额外打点分别保留。没有稳定实例ID，不能直接从所有40300减去所有40301。", "",
        "## 回切真实未曝光的观察结果", "", md(losses), "",
        "no_show_sdk_guard：匹配到同场景SDK展示前拦截40404；"
        "no_show_after_ad_dispatch：已派发广告展示101301但无候选曝光。"
        "no_show_after_sdk_call：看到额外SDK调用标记但未匹配到曝光；"
        "no_show_late_decision：等待至少22秒才结束/准备展示，仍未曝光；"
        "no_show_early_decision：较早结束/准备展示而无曝光。"
        "另外两类没有结束打点，分别标记后续新进入和原因未知；不能直接判定用户退出或SDK故障。", "",
        "Swift 全量SDK拦截原因（含有曝光及观察不完整的进入，不能直接相加为未曝光损耗）：", "",
        md(tables["sdk_guard_reasons"][tables["sdk_guard_reasons"]["scene"].eq("2")]), "",
        "## 控制用户构成后的比较", "",
        "国家与系统表比较逐次候选成功率；国家+买量来源表使用40301_scene2/100301辅助口径。"
        "统一采用Swift进入次数权重，两侧单元至少30名用户；覆盖率低于50%不外推。", "",
        md(tables["matched_country"][tables["matched_country"]["scene"].eq("2")] ), "",
        md(tables["matched_source_proxy"]), "",
        "Swift 最新分析日来源分布（marker_users为国家单元内用户数之和，不是来源级全局去重）：", "",
        md(source_rows), "",
        "## 其他开屏与版本趋势", "",
        md(current[current["scene"].ne("2")][["包", "用户", "scene", "raw_event_ratio_pct", "flow_success_pct", "p50_s", "p90_s"]]), "",
        md(tables["swift_trend"][tables["swift_trend"]["main_version"] & tables["swift_trend"]["scene"].eq("2")]), "",
        "## 代码机制与修复优先级", "",
        "1. **修正统计接口。** AdEntra2.kt:495 的封装应调用 SDK.showIntersWithoutEvent；"
        "验证一次进入、一次准备展示只产生一次场景40300，曝光40301与收入40303保持真实回调。",
        "2. **针对校正后的真实损耗优化。** Swift 进度必须超过9才尝试展示，25秒/200步对应约2.4秒最短等待；"
        "归因用户前半程走插页缓存，后半程转hasSplash，SDK配置为2时直到95%才允许插页兜底。"
        "结合等待时间、晚结束和国家/系统分层决定是否调整缓存复用、提前展示及兜底。"
        "不能仅凭与Pure原始比率差距归因于这一策略。",
        "优先验证前台切换期间暂停/恢复展示流程、缓存已就绪时提前展示、25秒等待后的兜底路径。"
        "保留SDK的前台/锁屏保护，避免为了统计提高而放宽实际展示环境限制。",
        "3. **补齐可归因证据。** 为进入、load、show和错误增加同一流程/广告实例ID、实际策略分支、"
        "缓存状态、前台状态及结束原因。现有40302常无scene，且并行预加载会产生错误，不能归给某次回切。", "",
        "## 完整性与限制", "",
        f"事件/新老用户/广告格式分区对账 {len(tables['event_reconciliation'])} 组；"
        f"补充SDK阶段事件核对 {len(tables['sdk_stage_reconciliation'])} 组全部一致。"
        f"场景事件次数核对 {len(tables['scene_reconciliation'])} 组全部一致；"
        f"其中 {int((~tables['scene_reconciliation']['income_match']).sum())} 组原始收入与平台汇总有差额，"
        f"合计 {tables['scene_reconciliation']['income_difference_usd'].sum():.6f} 美元。"
        "差额在数值上等于对应组单条金额>2.5美元的回调金额之和；平台处理政策尚未确认，"
        "两边金额均保留，未据此改写收入。"
        "源文件、SDK、压缩原始日志和汇总输入校验值见input_manifest.json与source/evidence.json。", "",
        md(tables["scene_reconciliation"].loc[~tables["scene_reconciliation"]["income_match"],
            KEYS + ["income_usd_raw", "income_usd_aggregate", "income_difference_usd", "large_callbacks", "large_callback_usd"]]), "",
        "原始时间相同的回调保留；跨日不足60秒、时钟异常、同时出现多个动画及缺场景标记均单列。"
        "捕获范围是选定事件，不代表全部行为日志；没有前台时长和广告实例ID。"
        "广告供给汇总是全场景，不能证明某次回切无填充。没有修改Android代码。", "",
    ]
    Path(path).write_text("\n".join(text), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--date", action="append", help="UTC-8 day; repeat for multiple days")
    when.add_argument("--end-date", help="Last of two complete UTC-8 days")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--reference-data", type=Path, default=REFERENCE_DATA)
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--capture-only", action="store_true")
    args = parser.parse_args()
    if args.offline and args.capture_only:
        parser.error("--offline and --capture-only cannot be combined")
    if args.offline and not args.date and not args.end_date:
        scope = json.loads((args.data / "scope.json").read_text(encoding="utf-8"))
        dates = tuple(scope["dates"])
    else:
        dates = selected_dates(args.date, args.end_date)
    if not args.offline:
        capture(args.data, dates, args.repo)
        if not args.capture_only:
            ensure_references(args.reference_data, dates, args.repo)
    if not args.capture_only:
        analyze(args.data, args.output, args.reference_data, dates)


if __name__ == "__main__":
    main()
