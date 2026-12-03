"""Reconciled new-user snapshots and a document-backed Rhythm playback trace."""

import argparse
import csv
import hashlib
import json
import re
import statistics
import subprocess
import sys
import unicodedata
import warnings
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openpyxl
import requests
from bs4 import BeautifulSoup

from .capture import aggregate_counts, aggregate_filters, validate_records
from .catalog import EVENT_PATTERN, event_id
from .collection import IncompleteCollection, Page, collect, verify_inputs, write_json
from .platform import CredentialsRequired, PlatformClient, PlatformError
from .project import ROOT
from .storage import day_bounds, iter_records, parse_time

PRODUCT_ID = "1130"
APP_ID = "1654744288"
PACKAGE = "music.local.rhythm.bitdan"
APP_NAME = "Rhythm Music Player"
UTC_OFFSET = -8
DEFAULT_DATE = "2026-10-19"
DEFAULT_USER = "7c65dde6de1f5abc"
DEFAULT_VERSION = "1.2.0.0"
DEFAULT_DOC = Path("E:/tem/音乐播放器广告场景与行为打点.xlsx")
DEFAULT_CODE = Path("E:/code/overseas-lx-stream2")
BEHAVIOR_SHEET = "新行为打点"
SCENE_SHEET = "新广告场景"
FALLBACK_NAMES = {
    "40300": "广告场景触发", "100999": "SDK辅助事件", "50000": "SDK归因辅助事件",
    "50505": "SDK归因辅助事件",
}
SOURCE_SPECS = [
    ("player_position", "播放器按进度达标上报，未要求 isPlaying；不是连续收听时长", "ui/player/MediaPlayerActivity.kt", "if (np.positionMs >= 5_000L && lastReportedPlayId != np.videoId)"),
    ("player_instance", "去重变量属于播放页实例，重新创建页面会重新初始化", "ui/player/MediaPlayerActivity.kt", "private var lastReportedPlayId: String? = null"),
    ("local_type", "100412 的本地歌曲参数为 type=1", "tools/Analytics.kt", 'fun songPlayed(local: Boolean)'),
    ("offline_detail", "线上界面的离线/本地音乐页面也会上报歌单详情 100414", "ui/library/OfflineMusicActivity.kt", "Analytics.playlistDetail()"),
    ("offline_tabs", "该页面提供下载歌曲和设备本地歌曲两个入口", "ui/library/OfflineMusicActivity.kt", "binding.tabLocal.setOnClickListener"),
    ("offline_mini", "离线页面绑定迷你播放器时未开启首页点击事件", "ui/library/OfflineMusicActivity.kt", "binding.playView.bind(this)"),
    ("mini_event", "仅首页绑定的迷你播放器会上报 100411，其他页面仍可触发场景15", "ui/elements/PlayerControlView.kt", "if (reportHomeOpen) Analytics.homeMiniPlayer()"),
    ("mini_ad", "迷你播放器点击在打开完整播放页前请求场景15", "ui/elements/PlayerControlView.kt", "AdActionCoordinator.runBefore(activity, LaunchAdScenes.MINI_PLAYER"),
    ("startup_duration", "本地参考源码的开屏动画为25秒", "ui/launch/StartupScreenActivity.kt", "const val SPLASH_DURATION_MS = 25_000L"),
]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_music_catalog(path):
    """Read only the requested generation, retaining styles and continuation rows."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    events, excluded, scenes = {}, {}, {}
    try:
        for name, id_column in (("广告打点", 0), (BEHAVIOR_SHEET, 1)):
            if name not in book.sheetnames:
                raise ValueError(f"Missing required event sheet: {name}")
            current = None
            for row_number, row in enumerate(book[name].iter_rows(), 1):
                cell = row[id_column]
                match = EVENT_PATTERN.search(str(cell.value or ""))
                if match:
                    eid = match.group(1)
                    struck = bool(cell.font.strike or row[id_column + 1].font.strike)
                    current = {"event_id": eid, "name": str(row[id_column + 1].value or ""),
                               "sheet": name, "row": row_number, "parameters": [], "excluded": struck}
                    if struck:
                        excluded[eid] = current
                        events.pop(eid, None)
                    else:
                        events[eid] = current
                        excluded.pop(eid, None)
                if current is None:
                    continue
                parameter_cell = row[id_column + 2]
                if parameter_cell.value is not None and not parameter_cell.font.strike:
                    current["parameters"].append({"parameter": str(parameter_cell.value),
                        "description": " | ".join(str(c.value) for c in row[id_column + 3:] if c.value is not None),
                        "row": row_number})
        if SCENE_SHEET not in book.sheetnames:
            raise ValueError(f"Missing required scene sheet: {SCENE_SHEET}")
        for number, row in enumerate(book[SCENE_SHEET].iter_rows(), 1):
            if row[0].value is not None and str(row[0].value).isdigit() and not row[0].font.strike:
                scenes[str(row[0].value)] = {"name": str(row[1].value or "").replace("\n", " "),
                    "sheet": SCENE_SHEET, "row": number,
                    "rules": [str(c.value) for c in row[2:] if c.value is not None]}
    finally:
        book.close()
    return {"source": str(Path(path).resolve()), "sha256": sha256(path),
            "behavior_sheet": BEHAVIOR_SHEET, "scene_sheet": SCENE_SHEET,
            "events": events, "excluded_events": excluded, "scenes": scenes}


def git_read(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, encoding="utf-8")
    if result.returncode:
        raise ValueError("Unable to read the requested Android Git reference.")
    return result.stdout


def source_evidence(root, ref, directory):
    commit = git_read(root, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    files, facts = {}, []
    prefix = "app/src/main/java/com/vibestream/music/"
    for key, description, relative, needle in SOURCE_SPECS:
        relative = prefix + relative
        if relative not in files:
            content = git_read(root, "show", f"{commit}:{relative}")
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            files[relative] = {"sha256": sha256(path), "lines": content.splitlines()}
        lines = files[relative]["lines"]
        line = next((i for i, value in enumerate(lines, 1) if needle in value), None)
        facts.append({"key": key, "description": description, "file": relative, "line": line,
            "verified": line is not None, "snippet": "\n".join(lines[max(0, line - 2):line + 3]) if line else ""})
    return {"root": str(Path(root).resolve()), "commit": commit, "requested_ref": ref,
            "release_mapping_verified": False,
            "limitation": "参考源码尚未与该线上版本构建对应；代码解释属于候选，不能单独证明线上故障。",
            "files": {p: {"sha256": v["sha256"]} for p, v in files.items()}, "facts": facts}


def capture_scope(date, version):
    return {"date": date, "version": version, "product_id": PRODUCT_ID, "app_id": APP_ID,
            "package": PACKAGE, "utc_offset": UTC_OFFSET, "user_type": "0",
            "selection": "all new users; select target offline", "contract": "music-new-user-v1"}


def validate_cohort(records, expected, date, version):
    validate_records(records, expected, APP_ID, date, UTC_OFFSET)
    if any(str(r.get("appPackageName")) != PACKAGE or str(r.get("appVersionName")) != version
           or not r.get("userPseudoId") for r in records):
        raise IncompleteCollection("Unexpected package, version or missing user in the cohort capture.")


def query_cohort(client, date, version, event_ids, attempts=3):
    """Aggregates ignore userIds. Reconcile the full cohort, then select one user offline."""
    filters = aggregate_filters(client, date, PRODUCT_ID, event_ids, version)
    filters["userTypes"] = ["0"]
    for attempt in range(attempts):
        before = client.query("events", filters)
        expected = aggregate_counts(before)
        total = sum(expected.values())
        if not total:
            raise IncompleteCollection("No new-user events exist for this product/date/version.")
        partitions = [None] if total <= 100_000 else sorted(expected)
        records, queries = [], []
        for partition in partitions:
            wanted = expected if partition is None else Counter({partition: expected[partition]})
            query = client.filters(date, PRODUCT_ID, version)
            query.update(userTypes=["0"], limit=str(max(1000, sum(wanted.values()) + 1)))
            if partition:
                query.update(eventIds=[int(partition[0])], versions=[partition[1]])
            # Never rely on the event aggregate accepting a user-ID filter.
            result = client.query("logs", query)
            records.extend(result["aaData"])
            queries.append(query)
        after = client.query("events", filters)
        current = aggregate_counts(after)
        actual = Counter((str(r.get("eventId")), str(r.get("appVersionName") or "")) for r in records)
        if expected == current == actual:
            validate_cohort(records, current, date, version)
            return records, {"query": filters, "before": before, "after": after,
                "log_queries": queries, "attempts": attempt + 1,
                "user_id_filter_supported": False,
                "completion_basis": "Full new-user cohort matches independent event/version aggregates before and after capture."}
    raise IncompleteCollection("New-user logs are truncated or changed during capture; no complete snapshot was saved.")


def capture(client, root, date, version, catalog, code_dir, code_ref):
    page = client.login()
    soup = BeautifulSoup(page.text, "html.parser")
    products = [o["value"] for o in soup.select("#appId option[value]")
        if "".join(c for c in o.get_text(strip=True) if unicodedata.category(c) != "Cf") == APP_NAME]
    zone = re.search(r'var\s+timeZone\s*=\s*"(-?\d+)"', page.text)
    if products != [PRODUCT_ID] or not zone or int(zone.group(1)) != UTC_OFFSET:
        raise IncompleteCollection("The authenticated product or reporting timezone differs from the music profile.")
    registry = client._get("https://data.hopemobi.com/cat/religion/attribute/filter/local-event-name").json()
    ids = {event_id(r.get("fieldValue")) for r in registry["aaData"]
           if int(PRODUCT_ID) in r.get("appIds", []) or r.get("appId") == int(PRODUCT_ID)}
    ids = {e for e in ids if e.isdigit()} | set(catalog["events"]) | set(catalog["excluded_events"])
    records, reconciliation = query_cohort(client, date, version, ids)
    captured_at = datetime.now(timezone.utc)
    directory = root / captured_at.strftime("capture-%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True)
    collect(lambda cursor, size: Page(records, total=len(records), exhausted=True,
        exhaustion_evidence=reconciliation["completion_basis"]), directory, capture_scope(date, version))
    write_json(directory / "event_counts.json", reconciliation)
    write_json(directory / "event_catalog.json", catalog)
    source = source_evidence(code_dir, code_ref, directory / "source")
    write_json(directory / "source_evidence.json", source)
    _, end = day_bounds(date, UTC_OFFSET)
    auxiliary = ["event_counts.json", "event_catalog.json", "source_evidence.json"]
    info = {"scope": capture_scope(date, version), "captured_at_utc": captured_at.isoformat(),
        "day_closed_at_capture": captured_at.timestamp() >= end,
        "auxiliary_hashes": {p: sha256(directory / p) for p in auxiliary}}
    write_json(directory / "capture_info.json", info)
    write_json(root / "latest.json", {"snapshot": directory.name, "capture_info_sha256": sha256(directory / "capture_info.json")})
    return directory


def load_snapshot(root, date, version):
    pointer = json.loads((root / "latest.json").read_text(encoding="utf-8"))
    name = pointer["snapshot"]
    if Path(name).name != name or not name.startswith("capture-"):
        raise IncompleteCollection("Invalid music snapshot path.")
    directory = root / name
    if sha256(directory / "capture_info.json") != pointer["capture_info_sha256"]:
        raise IncompleteCollection("Music snapshot metadata checksum mismatch.")
    info = json.loads((directory / "capture_info.json").read_text(encoding="utf-8"))
    if info["scope"] != capture_scope(date, version):
        raise IncompleteCollection("Snapshot scope differs from requested date/version.")
    for name, expected in info["auxiliary_hashes"].items():
        if Path(name).name != name or sha256(directory / name) != expected:
            raise IncompleteCollection("Music analysis input checksum mismatch.")
    paths, manifest = verify_inputs(directory)
    if not manifest["complete"] or manifest["scope"] != info["scope"]:
        raise IncompleteCollection("Music snapshot is incomplete or has another scope.")
    records = []
    for path in paths:
        for line, record in iter_records(path):
            records.append((f"{path.name}:{line}", record))
    reconciliation = json.loads((directory / "event_counts.json").read_text(encoding="utf-8"))
    validate_cohort([r for _, r in records], aggregate_counts(reconciliation["after"]), date, version)
    catalog = json.loads((directory / "event_catalog.json").read_text(encoding="utf-8"))
    source = json.loads((directory / "source_evidence.json").read_text(encoding="utf-8"))
    for relative, item in source["files"].items():
        path = directory / "source" / relative
        if not path.resolve().is_relative_to((directory / "source").resolve()) or sha256(path) != item["sha256"]:
            raise IncompleteCollection("Android reference snapshot checksum mismatch.")
    return records, info, manifest, catalog, source, directory


def clock_text(stamp, seconds=False):
    if stamp is None:
        return ""
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=UTC_OFFSET))).isoformat(
        sep=" ", timespec="seconds" if seconds else "milliseconds")


def safe_params(params):
    allowed = {"type", "type1", "type2", "scene", "ad_type", "time", "time1", "msg", "error_code", "error_msg"}
    return {k: v for k, v in params.items() if k in allowed and len(str(v)) <= 200}


def user_timeline(records, user_id, catalog):
    result = []
    for index, (source_row, record) in enumerate(records):
        if str(record.get("userPseudoId")) != user_id:
            continue
        try:
            params = record.get("params") or {}
            params = json.loads(params) if isinstance(params, str) else params
            if not isinstance(params, dict):
                raise ValueError("non-object params")
            issues = []
        except (ValueError, TypeError):
            params, issues = {}, ["invalid_params"]
        server, client = parse_time(record.get("eventTime")), parse_time(record.get("clientTime"))
        client_valid = client is not None and server is not None and abs(server - client) <= 86400
        if not client_valid:
            issues.append("client_time_unavailable_or_over_24h")
        ts = client if client_valid else server
        eid = event_id(record.get("eventId"))
        definition = catalog["events"].get(eid)
        category = "业务行为" if definition and definition["sheet"] == BEHAVIOR_SHEET and not eid.startswith("1017") else "SDK/归因/配置"
        if eid.startswith(("401", "402", "403", "404", "405")) or eid in {"101301", "101302"}:
            category = "广告"
        result.append({"source_row": source_row, "original_index": index, "event_id": eid,
            "name": definition["name"] if definition else FALLBACK_NAMES.get(eid, "未在所选文档定义的事件"),
            "category": category, "definition": f'{definition["sheet"]}:{definition["row"]}' if definition else "SDK约定/待核对",
            "params": params, "params_json": json.dumps(safe_params(params), ensure_ascii=False),
            "type": str(params.get("type", "")), "type1": str(params.get("type1", "")),
            "scene": str(params.get("scene", "")), "ad_type": str(params.get("ad_type") or record.get("adType") or ""),
            "unit_id": str(record.get("unitId") or params.get("unit_id") or ""),
            "server_ts": server, "client_ts": client, "client_valid": client_valid, "ts": ts,
            "client_time": clock_text(client), "server_time": clock_text(server),
            "ordering": "client" if client_valid else "server_fallback",
            "server_minus_client_seconds": round(server - client, 3) if server is not None and client is not None else None,
            "issues": issues})
    result.sort(key=lambda r: (r["ts"] if r["ts"] is not None else float("inf"), r["server_ts"] or 0, r["original_index"]))
    ties = Counter(r["ts"] for r in result)
    for number, row in enumerate(result, 1):
        row["sequence"] = number
        row["same_timestamp_count"] = ties[row["ts"]]
    if not result:
        raise ValueError("Requested user is absent from this complete new-user snapshot.")
    return result


def elapsed(start, end):
    if start and end and start["client_valid"] and end["client_valid"]:
        value = end["client_ts"] - start["client_ts"]
        return round(value, 3) if value >= 0 else None
    return None


def ad_intervals(rows, catalog):
    pending, triggers, result = [], [], []
    for row in rows:
        if row["event_id"] == "40300":
            triggers.append(row)
        elif row["event_id"] == "40301":
            entries = [e for e in triggers if e["scene"] == row["scene"] and e["ad_type"] == row["ad_type"]]
            entry = entries[-1] if entries else None
            if entry:
                triggers.remove(entry)
            flow = {"scene": row["scene"], "scene_name": catalog["scenes"].get(row["scene"], {}).get("name", "未知场景"),
                "ad_type": row["ad_type"], "unit_id": row["unit_id"], "impression_sequence": row["sequence"],
                "trigger_sequence": entry["sequence"] if entry else None, "trigger_candidates": len(entries),
                "shown_at": clock_text(row["ts"]), "closed_at": "", "duration_seconds": None,
                "server_duration_seconds": None, "close_sequence": None,
                "trigger_to_show_seconds": elapsed(entry, row), "association": "unmatched", "_start": row, "_end": None}
            result.append(flow)
            pending.append(flow)
        elif row["event_id"] == "40402":
            candidates = [f for f in pending
                if (not row["unit_id"] or not f["unit_id"] or f["unit_id"] == row["unit_id"])
                and (not row["ad_type"] or not f["ad_type"] or f["ad_type"] == row["ad_type"])
                and (not row["scene"] or not f["scene"] or f["scene"] == row["scene"])]
            if len(candidates) == 1:
                flow = candidates[0]
                pending.remove(flow)
                duration = elapsed(flow["_start"], row)
                flow.update(closed_at=clock_text(row["ts"]), close_sequence=row["sequence"], _end=row,
                    duration_seconds=duration,
                    server_duration_seconds=round(row["server_ts"] - flow["_start"]["server_ts"], 3),
                    association="same_user_unit_type_order_candidate" if duration is not None else "clock_unavailable_candidate")
            elif len(candidates) > 1:
                for flow in candidates:
                    flow["association"] = "ambiguous_multiple_impressions"
    return result


def covered_seconds(flows, start, end):
    if not start or not end or not start["client_valid"] or not end["client_valid"]:
        return None
    spans = sorted((max(start["client_ts"], f["_start"]["client_ts"]), min(end["client_ts"], f["_end"]["client_ts"]))
        for f in flows if f["_end"] and f["duration_seconds"] is not None and f["duration_seconds"] <= 3600)
    total, previous = 0, start["client_ts"]
    for left, right in spans:
        left = max(left, previous)
        if right > left:
            total += right - left
            previous = right
    return round(total, 3)


def summarize(rows, flows):
    def first(eid, **params):
        return next((r for r in rows if r["event_id"] == eid and all(str(r["params"].get(k)) == str(v) for k, v in params.items())), None)
    launch = first("100101") or first("10000")
    local = [r for r in rows if r["event_id"] == "100412" and r["type"] == "1"]
    counts = Counter(r["event_id"] for r in rows)
    first_local = local[0] if local else None
    delays = [r["server_ts"] - r["client_ts"] for r in rows if r["client_valid"]]
    repeats = {}
    for row in rows:
        if row["category"] == "业务行为" and row["client_valid"]:
            key = (row["event_id"], row["client_ts"], json.dumps(row["params"], sort_keys=True))
            repeats.setdefault(key, []).append(row)
    suspected_duplicates = [{"event_id": group[0]["event_id"], "client_time": group[0]["client_time"],
        "sequences": [r["sequence"] for r in group], "count": len(group)}
        for group in repeats.values() if len(group) > 1]
    return {"user_events": len(rows), "event_counts": dict(sorted(counts.items())),
        "first_event": clock_text(rows[0]["ts"]), "last_event": clock_text(rows[-1]["ts"]),
        "startup_loading_seconds": elapsed(launch, first("100103")),
        "startup_to_home_seconds": elapsed(launch, first("100104")),
        "startup_to_first_local_qualification_seconds": elapsed(launch, first_local),
        "media_permission_to_first_local_qualification_seconds": elapsed(first("100119"), first_local),
        "ads_covered_before_first_local_seconds": covered_seconds(flows, launch, first_local),
        "ads_covered_total_seconds": covered_seconds(flows, rows[0], rows[-1]),
        "local_qualification_events": len(local), "local_qualification_sequences": [r["sequence"] for r in local],
        "unique_local_songs": None, "continuous_listening_seconds": None,
        "online_play_success_events": counts["100405"], "online_play_failure_events": counts["100406"],
        "discovery_success_events": sum(r["event_id"] == "100403" and r["type"] == "1" for r in rows),
        "display_modes": sorted({r["type1"] for r in rows if r["event_id"] == "100120"}),
        "impressions": counts["40301"], "ad_entries": counts["40300"], "ad_closes": counts["40402"],
        "server_minus_client_median_seconds": round(statistics.median(delays), 3) if delays else None,
        "server_minus_client_max_seconds": round(max(delays), 3) if delays else None,
        "suspected_duplicate_business_groups": suspected_duplicates,
        "unmatched_ad_impressions": sum(f["_end"] is None for f in flows)}


def action_label(row):
    label = row["name"]
    if row["event_id"] == "100412":
        label = "本地歌曲播放进度达标" if row["type"] == "1" else "线上歌曲播放进度达标"
    elif row["event_id"] == "100413":
        label += "：" + {"0": "MV", "1": "Song", "2": "保存", "3": "下载", "4": "喜欢", "5": "更多", "6": "Up next / 播放队列", "7": "歌词", "8": "相关推荐"}.get(row["type"], "未知按钮")
    elif row["event_id"] == "100120":
        label += "：" + {"1": "本地模式", "2": "线上模式"}.get(row["type1"], "未知模式")
    return label.replace("\n", " ")


def markdown(value):
    return str(value if value is not None else "证据不足").replace("|", "\\|").replace("\n", " ")


def csv_file(path, columns, rows):
    with Path(path).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("'" + v if isinstance(v, str) and v.startswith(("=", "+", "@")) else v) for k, v in row.items() if k in columns})


def render_report(rows, flows, summary, quality, catalog, source):
    s = summary
    lines = [f"# {APP_NAME} 新用户播放流程核查", "",
        f"平台日期：{quality['date']}（UTC-8）；版本：{quality['version']}；用户：`{quality['user_id']}`。",
        f"取数时间：{quality['captured_at_utc']}；新用户群体共 {quality['cohort_records']} 条、{quality['cohort_users']} 人；目标用户 {len(rows)} 条。",
        "日志已按完整新用户群体与事件/版本汇总在取数前后逐项对账，再离线筛选该用户。汇总接口忽略 userIds，未拿产品汇总冒充个人汇总。",
        "该平台自然日取数时尚未结束，结论截至上述快照时间。" if not quality["day_closed_at_capture"] else "该平台自然日取数时已结束；后续平台回补仍可能改变历史统计。",
        "", "## 判断", ""]
    if s["local_qualification_events"]:
        lines += [f"**本地播放的行为链已到达，未看到该用户播放失败的直接证据。** `100412(type=1)` 共 {s['local_qualification_events']} 次，证明存在本地歌曲的进度达标记录；它不能证明连续听满5秒，也不能证明播放了相同数量的不同歌曲。"]
    else:
        lines += ["**证据不足：该用户没有本地歌曲进度达标记录，不能认定完成了本地播放。**"]
    lines += ["", "| 核查项 | 判断 | 证据与限制 |", "|---|---|---|"]
    checks = [
        ("新用户及完整性", "正常", f"服务端新用户筛选；目标日志{len(rows)}条来自已完整对账群体；10000={s['event_counts'].get('10000', 0)}，100104={s['event_counts'].get('100104', 0)}。"),
        ("线上首页播放本地歌曲", "正常路径/源码参考", f"100120.type1={','.join(s['display_modes'])}标记首页模式；100412.type=1标记歌曲来源，两个参数含义不同。参考源码的线上Offline页面包含Local标签，并上报100414。仅凭100414不能唯一定位该页面。"),
        ("授权至本地播放", "正常" if s['media_permission_to_first_local_qualification_seconds'] is not None else "证据不足", f"100119之后存在本地达标记录；间隔{s['media_permission_to_first_local_qualification_seconds']}秒包含操作、扫描、等待等，不能全部算权限或播放加载耗时。" if s['local_qualification_events'] and s['media_permission_to_first_local_qualification_seconds'] is not None else "授权/播放的前后顺序或时间信息不足。"),
        ("首播前耗时", "需要关注体验", f"启动至首次本地进度达标{s['startup_to_first_local_qualification_seconds']}秒，启动至首页{s['startup_to_home_seconds']}秒；不是播放器纯加载耗时。"),
        ("开屏等待规则", "疑似文档/实现差异", f"100101至100103为{s['startup_loading_seconds']}秒；新广告场景文档写最长20秒，参考源码动画常量25秒。尚未对应线上构建，不能直接认定线上超时Bug。"),
        ("广告打断", "需要关注体验", f"曝光{s['impressions']}次、关闭{s['ad_closes']}次；首条本地达标前可候选匹配的广告展示至关闭覆盖{s['ads_covered_before_first_local_seconds']}秒。展示到关闭包含用户停留，不能当成广告素材固定时长。"),
        ("两次或多次100412", "证据不足以判换歌", "参考实现仅在播放页实例内按最后媒体ID去重；重新创建页面、A→B→A、进度跳转均可能再次满足条件。日志没有歌曲ID、播放会话ID或累计播放时长。"),
        ("同一时刻重复业务事件", "疑似重复，需核对" if s["suspected_duplicate_business_groups"] else "未发现", "; ".join(f"{g['event_id']}在{g['client_time']}出现{g['count']}次（序号{g['sequences']}）" for g in s["suspected_duplicate_business_groups"]) + "。原始记录全部保留，缺少页面实例ID，不能区分重复上传与重复创建页面。" if s["suspected_duplicate_business_groups"] else "没有同一客户端毫秒、同事件、同参数的重复业务记录。"),
        ("100413.type=6", "正常语义", "表示打开Up next播放队列，不是点击下一首，更不能单独证明切歌。"),
        ("100411与场景15", "没有发现必然矛盾", "参考实现只在首页迷你播放器点击时上报100411；其他页面的迷你播放器仍触发场景15。不能要求每次场景15之前都有100411。"),
        ("线上音乐是否故障", "证据不足", f"Discovery成功{s['discovery_success_events']}次；线上播放成功{s['online_play_success_events']}次、失败{s['online_play_failure_events']}次。没有播放尝试事件时，零成功不能解释为线上播放失败。"),
    ]
    for item in checks:
        lines.append("| " + " | ".join(map(markdown, item)) + " |")
    lines += ["", "## 操作时间线", "", f"完整{len(rows)}条事件见 timeline.csv；下表保留行为与广告关键节点。",
        "客户端时间用于还原操作，服务器时间用于平台日期和上传延迟核查；同一毫秒内事件不强行判定先后。", "",
        "| 序号 | 客户端时间（UTC-8） | 服务器时间（UTC-8） | 事件 | 含义 / 参数 |", "|---|---|---|---|---|"]
    for r in rows:
        if r["category"] == "业务行为" or r["event_id"] in {"10000", "40300", "40301", "40402"}:
            detail = action_label(r)
            if r["scene"]:
                detail += f"；scene={r['scene']} " + catalog["scenes"].get(r["scene"], {}).get("name", "")
            elif r["type"] or r["type1"]:
                detail += f"；{r['params_json']}"
            lines.append("| " + " | ".join(map(markdown, [r["sequence"], r["client_time"][11:23], r["server_time"][11:23], r["event_id"], detail])) + " |")
    lines += ["", "## 广告展示与关闭", "",
        "关闭事件没有场景时，按同用户、广告位、类型及时间顺序寻找唯一候选；没有广告实例ID，以下属于候选关联。有多个候选时不强行配对。", "",
        "| 场景 | 含义 | 展示时间 | 关闭时间 | 客户端间隔（秒） | 服务器间隔（秒） | 证据序号 |", "|---|---|---|---|---|---|---|"]
    for f in flows:
        lines.append("| " + " | ".join(map(markdown, [f["scene"], f["scene_name"], f["shown_at"][11:23], f["closed_at"][11:23], f["duration_seconds"], f["server_duration_seconds"], f"{f['impression_sequence']}→{f['close_sequence']}"])) + " |")
    lines += ["", f"全部候选广告区间合并覆盖{s['ads_covered_total_seconds']}秒。服务器减客户端的典型时间差为{s['server_minus_client_median_seconds']}秒，最大{s['server_minus_client_max_seconds']}秒；不能用服务器同秒入库把广告停留算成0秒。",
        "", "## 打点与源码限制", "",
        "100412的文档描述为播放时长≥5秒；参考源码实际判断positionMs≥5000，且未检查isPlaying。拖动进度、恢复已有进度或重建页面均可能触发，因此它适合作为播放页进度达标事件，不能直接用于累计收听或不同歌曲计数。",
        "100119每天至多上报一次，表示已观察到授权；没有它不必然表示未授权。SDK归因、配置、保活和预加载事件不计为用户点击或再次启动。",
        "若本地达标事件在场景15关闭后很快再次出现，这与重新打开播放页后对已有进度再次上报一致，但缺少歌曲/页面实例ID，不能据此确认换歌或重复故障。",
        "快照末尾的点击不保证有后续结果事件；没有后续达标点不能证明页面卡住、用户退出或音乐停止。",
        "已划掉的100105、100106、100109、100110等事件不列为流程必需节点；没有退出事件时不推断最终离开或停止播放。",
        f"参考源码：`{source['root']}`，提交`{source['commit']}`。{source['limitation']}", "",
        "| 源码事实 | 位置 | 静态核对 |", "|---|---|---|"]
    for fact in source["facts"]:
        lines.append("| " + " | ".join(map(markdown, [fact["description"], f"{fact['file']}:{fact['line']}", fact["verified"]])) + " |")
    lines += ["", "## 建议", "",
        "优先确认线上开屏等待配置与文档是否一致，并关注返回场景长时间占用对首次使用的影响；本例没有证据支持先修复本地播放功能。",
        "核对首页100112/100402同一毫秒成组重复的来源；在查明SDK重传或Activity实例创建之前，保留计数并标记疑点，不按多次独立操作解释。",
        "若要准确评估听歌质量，补充稳定歌曲标识、播放会话ID、累计有效收听时长、开始/暂停/失败及进入来源；播放达标应明确采用播放进度还是实际收听时间。",
        "只有同一用户的一次观察，不能外推该包整体用户流失或ROI原因。", ""]
    return "\n".join(lines)


def analyze_snapshot(data_root, output, date, version, user_id):
    records, info, manifest, catalog, source, directory = load_snapshot(data_root, date, version)
    rows = user_timeline(records, user_id, catalog)
    flows = ad_intervals(rows, catalog)
    summary = summarize(rows, flows)
    quality = {"date": date, "version": version, "user_id": user_id,
        "captured_at_utc": info["captured_at_utc"], "day_closed_at_capture": info["day_closed_at_capture"],
        "snapshot_complete": True, "reconciliation": "exact full-new-user-cohort event/version counts before and after capture",
        "cohort_records": len(records), "cohort_users": len({str(r.get('userPseudoId')) for _, r in records}),
        "target_records": len(rows), "snapshot": str(directory), "raw_pages": manifest["pages"],
        "auxiliary_hashes": info["auxiliary_hashes"], "source_commit": source["commit"],
        "source_release_mapping_verified": False,
        "unknown_event_ids": sorted({r["event_id"] for r in rows if r["event_id"] not in catalog["events"]}),
        "issues": [{"sequence": r["sequence"], "issues": r["issues"]} for r in rows if r["issues"]],
        "unmatched_ad_impressions": summary["unmatched_ad_impressions"]}
    output.mkdir(parents=True, exist_ok=True)
    csv_file(output / "timeline.csv", ["sequence", "client_time", "server_time", "event_id", "name", "category", "params_json", "scene", "ad_type", "unit_id", "definition", "source_row", "ordering", "same_timestamp_count", "server_minus_client_seconds"], rows)
    csv_file(output / "ad_intervals.csv", ["scene", "scene_name", "ad_type", "unit_id", "shown_at", "closed_at", "duration_seconds", "server_duration_seconds", "trigger_sequence", "impression_sequence", "close_sequence", "trigger_candidates", "trigger_to_show_seconds", "association"], flows)
    csv_file(output / "event_counts.csv", ["event_id", "name", "count", "definition"], [
        {"event_id": eid, "name": next(r["name"] for r in rows if r["event_id"] == eid), "count": count,
         "definition": next(r["definition"] for r in rows if r["event_id"] == eid)} for eid, count in summary["event_counts"].items()])
    for name, value in (("summary.json", summary), ("quality.json", quality), ("event_catalog.json", catalog), ("source_evidence.json", source)):
        write_json(output / name, value)
    (output / "report.md").write_text(render_report(rows, flows, summary, quality, catalog, source), encoding="utf-8")
    return summary, quality


def main(argv=None):
    parser = argparse.ArgumentParser(description="Rhythm Music Player: reconciled new-user playback timeline (UTC-8).")
    parser.add_argument("--date", default=DEFAULT_DATE)
    parser.add_argument("--user-id", default=DEFAULT_USER)
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--event-doc", type=Path, default=DEFAULT_DOC)
    parser.add_argument("--code-dir", type=Path, default=DEFAULT_CODE)
    parser.add_argument("--code-ref", default="HEAD", help="Read committed Git source; never changes the Android checkout")
    parser.add_argument("--data-dir", type=Path, help="Snapshot root containing latest.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--offline", action="store_true", help="Verify and reuse the latest saved snapshot, without login")
    args = parser.parse_args(argv)
    try:
        day_bounds(args.date, UTC_OFFSET)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.user_id) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", args.version):
            raise ValueError("Invalid user ID or version.")
        data_root = args.data_dir or ROOT / "data" / "rhythm_music_player" / args.date / args.user_id
        output = args.output or ROOT / "output" / "rhythm_music_player" / args.date / args.user_id
        if not args.offline:
            catalog = read_music_catalog(args.event_doc)
            client = PlatformClient()
            try:
                capture(client, data_root, args.date, args.version, catalog, args.code_dir, args.code_ref)
            finally:
                client.close()
        summary, quality = analyze_snapshot(data_root, output, args.date, args.version, args.user_id)
        print(json.dumps({"report": str(output / "report.md"), "target_events": summary["user_events"],
            "cohort_events": quality["cohort_records"], "local_qualification_events": summary["local_qualification_events"],
            "snapshot_complete": quality["snapshot_complete"], "day_closed_at_capture": quality["day_closed_at_capture"]}, ensure_ascii=False))
        return 0
    except CredentialsRequired:
        print("Set USERNAME and PASSWORD in the ignored data_analysis/config_local.py.", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"Platform network error ({type(exc).__name__}).", file=sys.stderr)
        return 3
    except (PlatformError, IncompleteCollection, ValueError, OSError, KeyError) as exc:
        print(f"Music analysis failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
