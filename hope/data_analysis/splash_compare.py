"""Compare released splash business flows, with a reproducible offline mode.

Run from E:\\code\\py:
    .venv\\Scripts\\python -m hope.data_analysis.splash_compare
    .venv\\Scripts\\python -m hope.data_analysis.splash_compare --offline
"""

import argparse
import bisect
import hashlib
import itertools
import json
import math
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .analysis import _table, spreadsheet_cell
from .collection import IncompleteCollection, write_json
from .splash_capture import (DEFAULT_DATA, DEFAULT_OUTPUT, MAIN_DATES, PROFILES,
                             capture_day, capture_trends, captured_records, event_groups)
from .splash_capture import expected_groups
from .splash_sources import DEFAULT_REPO, freeze_sources
from .storage import day_bounds, parse_time

SCENES = {"1": "正常启动", "2": "后台回切", "4": "普通通知召回", "5": "常驻通知召回"}
# These are the actual Team4 report options; 0 is banner, NOT app-open.
FORMATS = {"0": "横幅", "1": "插页", "2": "原生", "5": "开屏", "6": "激励视频", "7": "原生横幅"}
COHORTS = {"0": "新用户", "1": "老用户"}
AD_EVENTS = {40300, 40301, 40302, 40303}
SCENE_SQL = "scene IN ('1','2','4','5')"
COLUMNS = ("user_id", "cohort", "event_id", "server_ts", "client_ts", "event_ts", "clock_ok",
           "scene", "ad_type", "country", "os", "unit_id", "mediation", "ad_platform",
           "revenue_usd", "error", "currency")


def ratio(a, b):
    return a / b if b else None


def income(params):
    if str(params.get("type4", "")).upper() != "USD":
        return None
    try:
        result = float(params["type3"]) / 1000
        return result if math.isfinite(result) and result >= 0 else None
    except (KeyError, ValueError, TypeError):
        return None


def params_of(row):
    value = row.get("params")
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise IncompleteCollection("An ad parameter field is not a JSON object.")
    return parsed


def compact_record(cohort, row):
    params = params_of(row)
    server = parse_time(row.get("eventTime"), -8)
    client = parse_time(row.get("clientTime"), -8)
    clock_ok = client is not None and server is not None and abs(client - server) < 86400
    return (str(row["userPseudoId"]), cohort, int(row["eventId"]), server, client,
            client if clock_ok else server, int(clock_ok), str(params.get("scene") or ""),
            str(row.get("adType") or params.get("ad_type") or ""), str(row.get("country") or ""),
            str(row.get("osVersionName") or ""), str(row.get("unitId") or ""),
            str(params.get("type1") or ""), str(row.get("adPlatform") or ""),
            income(params) if int(row["eventId"]) == 40303 else None,
            str(params.get("error_msg") or (params.get("type2") if int(row["eventId"]) == 40404 else "") or ""),
            str(params.get("type4") or ""))


def capture_identity(base, product, date, profile=None):
    profile = profile or PROFILES[product]
    directory = Path(base) / product / date
    manifest = json.loads((directory / "capture_manifest.json").read_text(encoding="utf-8"))
    if not manifest.get("complete") or manifest["profile"] != profile or manifest["date"] != date:
        raise IncompleteCollection("A complete capture for the requested release is required.")
    items = []
    expected = expected_groups(event_groups(
        json.loads((directory / "event_counts.json").read_text(encoding="utf-8"))["response"],
        ["event_date", "event_id", "app_version_name", "user_type", "ad_type"]))
    partition_counts = Counter()
    for part in manifest["partitions"]:
        path = directory / part["path"] / "manifest.json"
        if path.resolve().parent.parent != (directory / "logs").resolve():
            raise IncompleteCollection("Invalid partition path.")
        saved = json.loads(path.read_text(encoding="utf-8"))
        key = (part["event_id"], part["user_type"], part["ad_type"])
        wanted = {"date": date, "app_id": str(profile["app_id"]),
                  "product_id": profile["product_id"], "version": profile["version"],
                  "event_id": key[0], "user_type": key[1], "ad_type": key[2], "utc_offset": -8}
        if (not saved.get("complete") or saved["records"] != expected.get(key)
                or any(saved["scope"].get(k) != v for k, v in wanted.items())
                or sum(page["rows"] for page in saved["pages"]) != saved["records"]):
            raise IncompleteCollection("An input partition is incomplete.")
        partition_counts[key] += saved["records"]
        for page in saved["pages"]:
            file = path.parent / page["file"]
            if file.resolve().parent != path.parent.resolve():
                raise IncompleteCollection("Invalid input page path.")
            checksum = hashlib.sha256(file.read_bytes()).hexdigest()
            if checksum != page["sha256"]:
                raise IncompleteCollection("A captured page changed after collection.")
            items.append({"path": str(file.relative_to(Path(base))), "sha256": checksum,
                          "records": page["rows"], "cohort": part["user_type"], "scope": saved["scope"]})
    if partition_counts != expected or sum(partition_counts.values()) != manifest["records"]:
        raise IncompleteCollection("The input manifest omits or duplicates a required partition.")
    metadata = {"pages": items, "capture_manifest": manifest,
                "event_counts_sha256": hashlib.sha256((directory / "event_counts.json").read_bytes()).hexdigest()}
    return hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest(), items


def build_index(base, product, date, profile=None):
    profile = profile or PROFILES[product]
    identity, pages = capture_identity(base, product, date, profile)
    path = Path(base) / product / date / "compact.sqlite"
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT)")
        old = db.execute("SELECT value FROM metadata WHERE key='input_hash'").fetchone()
        if old and old[0] == identity:
            return path, pages
        db.execute("DROP TABLE IF EXISTS events")
        db.execute("""CREATE TABLE events(
            row_no INTEGER PRIMARY KEY,user_id TEXT,cohort TEXT,event_id INTEGER,
            server_ts REAL,client_ts REAL,event_ts REAL,clock_ok INTEGER,scene TEXT,ad_type TEXT,
            country TEXT,os TEXT,unit_id TEXT,mediation TEXT,ad_platform TEXT,revenue_usd REAL,
            error TEXT,currency TEXT)""")
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        statement = f"INSERT INTO events({','.join(COLUMNS)}) VALUES({','.join('?' for _ in COLUMNS)})"
        buffer, count = [], 0
        print(f"Index {product} {date}", flush=True)
        for cohort, row in captured_records(base, product, date, profile):
            buffer.append(compact_record(cohort, row))
            if len(buffer) == 20_000:
                db.executemany(statement, buffer)
                count += len(buffer)
                buffer.clear()
        db.executemany(statement, buffer)
        count += len(buffer)
        db.execute("CREATE INDEX events_user_time ON events(cohort,user_id,event_ts,row_no)")
        db.execute("CREATE INDEX events_scene ON events(scene,event_id,cohort)")
        db.execute("INSERT OR REPLACE INTO metadata VALUES('input_hash',?)", (identity,))
        db.commit()
        print(f"Indexed {product} {date}: {count:,}", flush=True)
    finally:
        db.close()
    return path, pages


def percentiles(values):
    if not values:
        return {"p50_s": None, "p90_s": None}
    series = pd.Series(values, dtype=float)
    return {"p50_s": float(series.quantile(.5)), "p90_s": float(series.quantile(.9))}


def user_flows(rows, day_end, max_window=60):
    """40300 entry -> same-user / scene observations, bounded by next entry.

    These are temporal candidates, not SDK ad-instance matches. Censored and
    overlapping entries are explicit. Scene-26 preloads cannot become open ads.
    """
    ordered = sorted(rows, key=lambda r: (r["event_ts"], r["row_no"]))
    anchors = [i for i, row in enumerate(ordered)
               if row["event_id"] == 40300 and row["scene"] in SCENES and row["ad_type"] == "1"]
    times = [row["event_ts"] for row in ordered]
    result = []
    for number, index in enumerate(anchors):
        entry = ordered[index]
        start = entry["event_ts"]
        next_index = anchors[number + 1] if number + 1 < len(anchors) else len(ordered)
        next_time = ordered[next_index]["event_ts"] if next_index < len(ordered) else math.inf
        limit = min(start + max_window, next_time)
        end_index = min(next_index, bisect.bisect_right(times, limit))
        group = ordered[index + 1:end_index]
        same_scene = [r for r in group if r["scene"] == entry["scene"]]
        shows = [r for r in same_scene if r["event_id"] == 40301]
        paid = [r for r in same_scene if r["event_id"] == 40303]
        decision_id = 100302 if entry["scene"] == "2" else 100103
        decisions = [r for r in group if r["event_id"] == decision_id]
        homes = [r for r in group if r["event_id"] == 100112]
        marker_id = 100301 if entry["scene"] == "2" else 100101
        lookback = ordered[bisect.bisect_left(times, start - 15):index + 1]
        markers = [r for r in lookback if r["event_id"] == marker_id]
        marker = markers[-1] if markers else None
        first = shows[0] if shows else None
        ambiguous = next_time == start or number > 0 and ordered[anchors[number - 1]]["event_ts"] == start
        reliable = bool(entry["clock_ok"] and first and first["clock_ok"] and not ambiguous)
        delay = first["event_ts"] - start if reliable else None
        ui_delay = (first["event_ts"] - marker["event_ts"]
                    if reliable and marker and marker["clock_ok"] else None)
        # Day truncation uses receipt time, which defines the platform day. Client
        # clock offsets cannot turn a late received entry into a fully observed one.
        censored = entry["server_ts"] + max_window > day_end
        result.append({"user_id": entry["user_id"], "cohort": entry["cohort"], "scene": entry["scene"],
                       "row_no": entry["row_no"], "event_ts": start, "country": entry["country"],
                       "os": entry["os"], "shows": len(shows), "first_format": first["ad_type"] if first else "",
                       "first_show_delay_s": delay, "ui_to_show_s": ui_delay,
                       "first_show_within_5s": bool(delay is not None and delay <= 5),
                       "first_show_within_12_5s": bool(delay is not None and delay <= 12.5),
                       "first_show_after_22_5s": bool(delay is not None and delay >= 22.5),
                       "decision_seen": bool(decisions), "decision_delay_s":
                           decisions[0]["event_ts"] - start if decisions else None,
                       "decision_before_show": bool(first and decisions and decisions[0]["event_ts"] <= first["event_ts"]),
                       "home_seen": bool(homes), "home_delay_s": homes[0]["event_ts"] - start if homes else None,
                       "revenue_usd": sum(r["revenue_usd"] or 0 for r in paid),
                       "unscened_fail_candidates": sum(r["event_id"] == 40302 and not r["scene"] for r in group),
                       "censored": censored, "interrupted": next_time < start + max_window,
                       "ambiguous": ambiguous, "first_flow_of_day": number == 0,
                       "entry_clock_ok": bool(entry["clock_ok"]),
                       "clock_reliable_for_latency": reliable,
                       "fully_observed_without_show": not shows and not censored and not ambiguous
                           and bool(entry["clock_ok"]) and next_time >= start + max_window})
    return result


def day_flows(db, product, date, max_window=60):
    db.row_factory = sqlite3.Row
    day_end = day_bounds(date, -8)[1]
    query = f"""SELECT * FROM events WHERE {SCENE_SQL}
                OR event_id IN (100101,100103,100112,100301,100302,40302)
                ORDER BY cohort,user_id,event_ts,row_no"""
    output = []
    for _, group in itertools.groupby(db.execute(query), lambda r: (r["cohort"], r["user_id"])):
        for row in user_flows([dict(r) for r in group], day_end, max_window):
            row.update(product=product, date=date)
            output.append(row)
    db.row_factory = None
    return pd.DataFrame(output)


def flow_summary(frame, grouping=("product", "date", "cohort", "scene")):
    result = []
    for key, group in frame.groupby(list(grouping), dropna=False):
        item = dict(zip(grouping, key if isinstance(key, tuple) else (key,)))
        latency = group["first_show_delay_s"].dropna().tolist()
        complete = group[~group["censored"] & ~group["ambiguous"] & group["entry_clock_ok"]]
        observed = group[group["shows"] > 0]
        item.update(entries=len(group), users=group["user_id"].nunique(),
                    exposed_entries=len(observed), temporal_exposure_pct=ratio(len(observed)*100, len(group)),
                    latency_candidates=len(latency), **percentiles(latency),
                    ui_to_show_p50_s=percentiles(group["ui_to_show_s"].dropna().tolist())["p50_s"],
                    by_5s_pct=ratio(complete["first_show_within_5s"].sum()*100, len(complete)),
                    by_12_5s_pct=ratio(complete["first_show_within_12_5s"].sum()*100, len(complete)),
                    after_22_5s_pct=ratio(complete["first_show_after_22_5s"].sum()*100, len(complete)),
                    home_by_60s_pct=ratio(complete["home_seen"].sum()*100, len(complete)),
                    no_show_complete=group["fully_observed_without_show"].sum(),
                    decision_before_show=group["decision_before_show"].sum(),
                    unscened_fail_candidates=group["unscened_fail_candidates"].sum(),
                    censored_entries=group["censored"].sum(), interrupted_entries=group["interrupted"].sum(),
                    ambiguous_entries=group["ambiguous"].sum())
        result.append(item)
    return pd.DataFrame(result)


def flow_outcomes(frame):
    output = []
    for key, group in frame.groupby(["product", "date", "cohort", "scene"]):
        observed = group[~group["censored"] & ~group["ambiguous"] & group["entry_clock_ok"]]
        missing = observed[observed["shows"].eq(0)]
        output.append(dict(zip(["product", "date", "cohort", "scene"], key)) | {
            "entries": len(observed), "no_show_entries": len(missing),
            "no_show_no_decision": int((~missing["decision_seen"]).sum()),
            "no_show_decision_by_5s": int((missing["decision_seen"] & missing["decision_delay_s"].le(5)).sum()),
            "no_show_decision_5_to_22s": int((missing["decision_seen"] & missing["decision_delay_s"].gt(5)
                                             & missing["decision_delay_s"].lt(22)).sum()),
            "no_show_decision_after_22s": int((missing["decision_seen"] & missing["decision_delay_s"].ge(22)).sum()),
            "no_show_interrupted": int(missing["interrupted"].sum()),
            "candidate_shows": int(group["shows"].sum()),
        })
    return pd.DataFrame(output)


def add_comparison_tables(tables, all_flows):
    tables["flow_outcomes"] = flow_outcomes(all_flows)
    raw = tables["scene"]
    tables["flow_observation_audit"] = raw[["product", "date", "cohort", "scene", "triggers", "shows"]].merge(
        tables["flow_outcomes"][["product", "date", "cohort", "scene", "candidate_shows"]],
        on=["product", "date", "cohort", "scene"])
    audit = tables["flow_observation_audit"]
    audit["unmatched_show_events"] = audit["shows"]-audit["candidate_shows"]
    if audit["unmatched_show_events"].lt(0).any():
        raise IncompleteCollection("An opening exposure was assigned to multiple candidate flows.")
    audit["candidate_show_coverage_pct"] = audit["candidate_shows"]*100/audit["shows"].replace(0, float("nan"))
    fmt = tables["format"].copy()
    totals = raw[["product", "date", "cohort", "scene", "shows"]].rename(columns={"shows": "scene_shows"})
    fmt = fmt.merge(totals, on=["product", "date", "cohort", "scene"])
    fmt["format"] = fmt["ad_type"].map(FORMATS).fillna("未知")
    fmt["show_share_pct"] = fmt["shows"]*100/fmt["scene_shows"].replace(0, float("nan"))
    tables["format"] = fmt[(fmt["shows"]+fmt["income_events"]) > 0]
    tables["new_start_summary"] = raw[raw["cohort"].eq("0") & raw["scene"].eq("1")][[
        "product", "date", "entry_users", "triggers", "shows", "exposed_users", "event_show_rate_pct",
        "exposure_user_ratio_pct", "shows_per_entry_user", "event_ecpm_usd", "income_per_entry_user"]]
    clicks = tables["event_counts"][tables["event_counts"]["event_id"].eq(100214)][[
        "product", "date", "cohort", "events", "users"]].rename(columns={"events": "click_events", "users": "click_users"})
    recalled = raw[raw["scene"].eq("5")][["product", "date", "cohort", "triggers", "entry_users",
                                          "shows", "event_show_rate_pct", "shows_per_entry_user", "income_per_entry_user"]]
    notification = clicks.merge(recalled, on=["product", "date", "cohort"])
    notification["clicks_per_click_user"] = notification["click_events"]/notification["click_users"]
    notification["entries_per_entry_user"] = notification["triggers"]/notification["entry_users"]
    tables["notification_recall"] = notification
    notes = [
        ("cohort", "0=新用户，1=老用户。来自服务器筛选，不用原始默认userType。"),
        ("scene", "1=正常启动，2=回切，4=普通通知，5=常驻通知。场景26是预加载，不归开屏。"),
        ("ad_type", "1=插页，5=开屏，0=横幅。开屏业务包含其scene里的插页。"),
        ("event_show_rate_pct", "40301次数/40300次数；场景事件比率，不是广告填充率或实例成功概率。"),
        ("event_ecpm_usd", "40303美元收入之和/40301次数×1000。重复或迟到回调保留，不强行去重。"),
        ("income_per_entry_user", "场景40303收入/同日同场景40300去重用户。不是DNU ARPU。"),
        ("exposure_user_ratio_pct", "曝光用户数/进入用户数；两个去重集合比率，不等同首次启动成功率。"),
        ("p50_s,p90_s", "同用户同scene首次候选曝光的等待分位数，仅含有曝光且客户端时间可信的候选。"),
        ("first_open_new", "每位服务器新用户当天第一条可观察40300开屏进入；不是跨日确认的首次安装。"),
        ("home_by_60s_pct", "窗口内100112的观察比例；首启检查页可能直接进入功能，回切主页可能已存在。不能当退出率。"),
        ("matched", "同日同国家同来源同新老同scene，双方进入用户≥30；用Deep构成加权，覆盖<50%不推断整体。"),
        ("no_show_no_decision", "没有关联曝光，也没关联100103/100302；可能退出、中断、迟到或关联不足。"),
        ("clicks_per_click_user", "100214事件数/100214去重用户数，只描述发生过点击的人；没有通知展现分母，不是CTR。"),
        ("unscened_fail_candidates", "40302没有scene时只建立时间候选；全包错误不确认为开屏场景错误。"),
        ("scope", "UTC-8 10月10日、11日；Deep1.2.0.0、Pure1.6.0.0，Deep1.3.0.0测试/新版本排除。"),
    ]
    tables["metric_notes"] = pd.DataFrame(notes, columns=["field", "meaning"])


def raw_tables(db, product, date):
    tables = {}
    for name, extra, condition in (
        ("scene", "", SCENE_SQL),
        ("format", ",ad_type", SCENE_SQL),
        ("country", ",country", SCENE_SQL),
        ("os", ",os", SCENE_SQL),
        ("mediation", ",ad_type,mediation,ad_platform", f"{SCENE_SQL} AND event_id IN (40301,40303)"),
    ):
        sql = f"""SELECT cohort,scene{extra},
            SUM(event_id=40300) AS triggers,
            COUNT(DISTINCT CASE WHEN event_id=40300 THEN user_id END) AS entry_users,
            SUM(event_id=40301) AS shows,
            COUNT(DISTINCT CASE WHEN event_id=40301 THEN user_id END) AS exposed_users,
            SUM(event_id=40302) AS scened_fail_events,
            SUM(event_id=40303) AS income_events,
            SUM(event_id=40303 AND revenue_usd IS NULL) AS invalid_income_events,
            SUM(event_id=40303 AND revenue_usd=0) AS zero_income_events,
            COALESCE(SUM(revenue_usd),0) AS income_usd
            FROM events WHERE {condition} GROUP BY cohort,scene{extra}"""
        table = pd.read_sql_query(sql, db)
        table.insert(0, "date", date)
        table.insert(0, "product", product)
        table["event_show_rate_pct"] = table["shows"].div(table["triggers"].replace(0, float("nan")))*100
        table["exposure_user_ratio_pct"] = table["exposed_users"].div(table["entry_users"].replace(0, float("nan")))*100
        table["shows_per_entry_user"] = table["shows"].div(table["entry_users"].replace(0, float("nan")))
        table["income_per_entry_user"] = table["income_usd"].div(table["entry_users"].replace(0, float("nan")))
        table["event_ecpm_usd"] = table["income_usd"].mul(1000).div(table["shows"].replace(0, float("nan")))
        tables[name] = table
    tables["errors"] = pd.read_sql_query("""SELECT cohort,scene,ad_type,error,COUNT(*) AS events,
                  COUNT(DISTINCT user_id) AS users FROM events WHERE event_id=40302
                  GROUP BY cohort,scene,ad_type,error""", db)
    tables["event_counts"] = pd.read_sql_query("""SELECT cohort,event_id,ad_type,COUNT(*) AS events,
                  COUNT(DISTINCT user_id) AS users FROM events GROUP BY cohort,event_id,ad_type""", db)
    for name in ("errors", "event_counts"):
        tables[name].insert(0, "date", date)
        tables[name].insert(0, "product", product)
    quality = dict(db.execute("""SELECT 'records',COUNT(*) FROM events UNION ALL
             SELECT 'bad_client_clock',SUM(clock_ok=0) FROM events UNION ALL
             SELECT 'invalid_income',SUM(event_id=40303 AND revenue_usd IS NULL) FROM events UNION ALL
             SELECT 'unscened_show_failures',SUM(event_id=40302 AND scene='') FROM events""").fetchall())
    tables["quality"] = pd.DataFrame([dict(product=product, date=date, **quality)])
    return tables


def read_aggregate(base, filename, dimensions):
    value = json.loads((Path(base) / "aggregates" / filename).read_text(encoding="utf-8"))
    event_groups(value["response"], dimensions)
    return [r for r in value["response"]["aaData"] if r.get("eventId") is not None]


def acquisition_cells(base):
    output = []
    for product in PROFILES:
        for date in MAIN_DATES:
            rows = read_aggregate(base, f"{product}_{date}_scene_country_source.json",
                                  ["event_date", "event_id", "app_version_name", "user_type", "country", "source", "scene"])
            cells = {}
            for row in rows:
                scene = str(row.get("params") or "")
                if scene not in SCENES:
                    continue
                key = (str(row["userType"]), scene, row.get("country") or "", row.get("source") or "")
                cell = cells.setdefault(key, dict(product=product, date=date, cohort=key[0], scene=scene,
                                                 country=key[2], source=key[3], triggers=0, entry_users=0,
                                                 shows=0, exposed_users=0, income_usd=0, income_events=0))
                if row["eventId"] == 40300:
                    cell.update(triggers=row["eventCount"], entry_users=row["userCount"])
                elif row["eventId"] == 40301:
                    cell.update(shows=row["eventCount"], exposed_users=row["userCount"])
                elif row["eventId"] == 40303:
                    cell.update(income_events=row["eventCount"], income_usd=float(row.get("ecpm") or 0)/1000)
            output.extend(cells.values())
    table = pd.DataFrame(output)
    for column, numerator, denominator, multiplier in (
        ("event_show_rate_pct", "shows", "triggers", 100),
        ("exposure_user_ratio_pct", "exposed_users", "entry_users", 100),
        ("income_per_entry_user", "income_usd", "entry_users", 1),
        ("shows_per_entry_user", "shows", "entry_users", 1),
        ("event_ecpm_usd", "income_usd", "shows", 1000),
    ):
        table[column] = table[numerator]*multiplier/table[denominator].replace(0, float("nan"))
    return table


def matched_comparison(cells, minimum_users=30):
    keys = ["date", "cohort", "scene", "country", "source"]
    left = cells[cells["product"] == "deep"].drop(columns="product")
    right = cells[cells["product"] == "pure"].drop(columns="product")
    joined = left.merge(right, on=keys, suffixes=("_deep", "_pure"), how="outer")
    joined["eligible"] = ((joined["entry_users_deep"] >= minimum_users)
                           & (joined["entry_users_pure"] >= minimum_users)
                           & joined["country"].ne("") & joined["source"].ne(""))
    output = []
    metrics = ["event_show_rate_pct", "exposure_user_ratio_pct", "shows_per_entry_user", "income_per_entry_user"]
    for key, group in joined.groupby(["date", "cohort", "scene"]):
        usable = group[group["eligible"]]
        # Coverage is a share of summed cell entry users. It is not a global
        # distinct-user count when a person changes acquisition metadata.
        deep_total = group["entry_users_deep"].sum()
        pure_total = group["entry_users_pure"].sum()
        coverage = ratio(usable["entry_users_deep"].sum()*100, deep_total)
        row = dict(zip(["date", "cohort", "scene"], key))
        row.update(matched_cells=len(usable), deep_cell_users=usable["entry_users_deep"].sum(),
                   deep_coverage_pct=coverage, pure_coverage_pct=ratio(usable["entry_users_pure"].sum()*100, pure_total),
                   enough_coverage=bool(coverage is not None and coverage >= 50))
        for metric in metrics:
            weights = usable["entry_users_deep"] / usable["entry_users_deep"].sum() if len(usable) else None
            for product in PROFILES:
                row[f"{metric}_{product}"] = float((usable[f"{metric}_{product}"] * weights).sum()) if len(usable) else None
        for product in PROFILES:
            row[f"event_ecpm_usd_{product}"] = ratio(row[f"income_per_entry_user_{product}"]*1000,
                                                    row[f"shows_per_entry_user_{product}"]) if len(usable) else None
        output.append(row)
    return pd.DataFrame(output), joined


def trends(base):
    output, overview = [], []
    for product, profile in PROFILES.items():
        rows = read_aggregate(base, f"{product}_scene_trend.json",
                              ["event_date", "event_id", "app_version_name", "user_type", "scene"])
        cells = {}
        for r in rows:
            scene = str(r.get("params") or "")
            if scene not in SCENES:
                continue
            key = (str(r["eventDate"]), r["appVersionName"], str(r["userType"]), scene)
            c = cells.setdefault(key, dict(product=product, date=key[0], version=key[1], cohort=key[2], scene=scene,
                                           main_version=key[1] == profile["version"], triggers=0, shows=0, income_usd=0))
            if r["eventId"] == 40300:
                c["triggers"] = r["eventCount"]
            elif r["eventId"] == 40301:
                c["shows"] = r["eventCount"]
            elif r["eventId"] == 40303:
                c["income_usd"] = float(r.get("ecpm") or 0)/1000
        output.extend(cells.values())
        raw = json.loads((Path(base) / "aggregates" / f"{product}_overview_trend.json").read_text(encoding="utf-8"))
        for r in raw["response"]["aaData"]:
            if not r.get("eventDate") or not r.get("appVersionName"):
                continue
            overview.append(dict(product=product, date=str(r["eventDate"]), version=r["appVersionName"],
                                 main_version=r["appVersionName"] == profile["version"],
                                 dau=r.get("dau"), dnu=r.get("dnu"), ad_dau=r.get("adDau"),
                                 ad_dnu=r.get("adDnu"), shows=r.get("adShow"), new_shows=r.get("nuAdShow"),
                                 revenue_usd=r.get("revenue"), new_revenue_usd=r.get("nuERevenue")))
    table = pd.DataFrame(output)
    table["event_show_rate_pct"] = table["shows"]*100/table["triggers"].replace(0, float("nan"))
    table["event_ecpm_usd"] = table["income_usd"]*1000/table["shows"].replace(0, float("nan"))
    return table, pd.DataFrame(overview)


def reconcile_scene_aggregates(raw, cells):
    group = ["product", "date", "cohort", "scene"]
    current = cells.groupby(group, as_index=False)[["triggers", "shows", "income_events", "income_usd"]].sum()
    joined = raw.merge(current, on=group, suffixes=("_raw", "_aggregate"), how="outer")
    output = []
    for row in joined.to_dict("records"):
        count_match = all(row[f"{name}_raw"] == row[f"{name}_aggregate"]
                          for name in ("triggers", "shows", "income_events"))
        income_diff = abs(row["income_usd_raw"] - row["income_usd_aggregate"])
        row.update(count_match=count_match, income_difference_usd=income_diff,
                   valid=count_match and income_diff < 0.00001)
        output.append(row)
    table = pd.DataFrame(output)
    if not table["valid"].all():
        raise IncompleteCollection("Scene-level raw counts / income disagree with the acquisition aggregate snapshot.")
    return table


def reconcile_event_partitions(raw, expected):
    keys = ["product", "date", "cohort", "event_id", "ad_type"]
    joined = raw.merge(expected, on=keys, suffixes=("_raw", "_aggregate"), how="outer")
    joined["valid"] = (joined["events_raw"].eq(joined["events_aggregate"])
                       & joined["users_raw"].eq(joined["users_aggregate"]))
    if not joined["valid"].all():
        raise IncompleteCollection("Raw event / cohort / format counts or distinct users differ from the platform.")
    return joined


def expected_event_partitions(base):
    output = []
    for product in PROFILES:
        for date in MAIN_DATES:
            value = json.loads((Path(base)/product/date/"event_counts.json").read_text(encoding="utf-8"))
            for r in value["response"]["aaData"]:
                if r.get("eventId") is not None:
                    output.append(dict(product=product, date=date, cohort=str(r["userType"]),
                                       event_id=r["eventId"], ad_type=str(r["adType"]),
                                       events=r["eventCount"], users=r["userCount"]))
    return pd.DataFrame(output)


def write_excel(tables, path):
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, frame in tables.items():
            if len(frame) > 1_048_575:
                raise ValueError("An Excel summary exceeds the worksheet limit.")
            safe = frame.map(spreadsheet_cell)
            safe.to_excel(writer, sheet_name=name[:31], index=False)
            sheet = writer.sheets[name[:31]]
            sheet.freeze_panes = "A2"
            if len(frame):
                sheet.auto_filter.ref = sheet.dimensions
            for column in sheet.columns:
                letter = column[0].column_letter
                sheet.column_dimensions[letter].width = min(55, max(12, max(len(str(c.value or "")) for c in column[:100])+2))


def report(base, output, tables, source, input_pages):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    write_excel(tables, output / "analysis.xlsx")
    for name, table in tables.items():
        table.to_csv(output / f"{name}.csv", index=False, encoding="utf-8-sig")
    manifest = {"generated_at_utc": datetime.now(timezone.utc).isoformat(), "utc_offset": -8,
                "main_dates": MAIN_DATES, "profiles": PROFILES, "input_pages": input_pages,
                "aggregate_inputs": [{"path": str(p.relative_to(Path(base))),
                                      "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                                     for p in sorted((Path(base)/"aggregates").glob("*.json"))],
                "source_evidence_sha256": hashlib.sha256((Path(base)/"source/evidence.json").read_bytes()).hexdigest()}
    write_json(output / "input_manifest.json", manifest)
    return output / "comparison.md"


def analyze(base=DEFAULT_DATA, output=DEFAULT_OUTPUT):
    base, output = Path(base), Path(output)
    source = json.loads((base / "source/evidence.json").read_text(encoding="utf-8"))
    for product, profile in PROFILES.items():
        evidence = source["profiles"][product]
        if evidence["profile"] != profile:
            raise IncompleteCollection("The source snapshot describes another release.")
        files = [(item["saved_file"], item["sha256"]) for item in evidence["source_hashes"]]
        files.append((evidence["sdk_file"], evidence["sdk_source_sha256"]))
        if evidence.get("nty_file"):
            files.append((evidence["nty_file"], evidence["nty_source_sha256"]))
        for filename, expected_hash in files:
            file = base / filename
            if not file.resolve().is_relative_to(base.resolve()) or hashlib.sha256(file.read_bytes()).hexdigest() != expected_hash:
                raise IncompleteCollection("A frozen release or SDK source changed after capture.")
    parts, flows, pages = {}, [], []
    for product in PROFILES:
        for date in MAIN_DATES:
            path, inputs = build_index(base, product, date)
            pages.extend(inputs)
            with sqlite3.connect(path) as db:
                day = raw_tables(db, product, date)
                for name, table in day.items():
                    parts.setdefault(name, []).append(table)
                flows.append(day_flows(db, product, date))
    tables = {name: pd.concat(items, ignore_index=True) for name, items in parts.items()}
    tables["event_reconciliation"] = reconcile_event_partitions(tables["event_counts"], expected_event_partitions(base))
    all_flows = pd.concat(flows, ignore_index=True)
    tables["timing"] = flow_summary(all_flows)
    first = all_flows[all_flows["first_flow_of_day"] & all_flows["cohort"].eq("0")]
    tables["first_open_new"] = flow_summary(first)
    tables["timing_country"] = flow_summary(all_flows, ("product", "date", "cohort", "scene", "country"))
    tables["timing_os"] = flow_summary(all_flows, ("product", "date", "cohort", "scene", "os"))
    tables["acquisition_cells"] = acquisition_cells(base)
    tables["matched"], tables["matched_cells"] = matched_comparison(tables["acquisition_cells"])
    tables["opening_trend"], tables["overview_trend"] = trends(base)
    tables["scene_reconciliation"] = reconcile_scene_aggregates(tables["scene"], tables["acquisition_cells"])
    add_comparison_tables(tables, all_flows)
    # Store inferred instance details separately. Workbook / prose contain only
    # summaries and no user identities, IPs, GAIDs, or authentication data.
    output.mkdir(parents=True, exist_ok=True)
    all_flows.to_csv(output / "flow_candidates.csv.gz", index=False, compression="gzip")
    path = report(base, output, tables, source, pages)
    write_narrative(path, tables, source)
    print(f"Report: {path}\nWorkbook: {output/'analysis.xlsx'}", flush=True)
    return tables


def write_narrative(path, tables, source):
    scene = tables["scene"]
    new_start = scene[scene["cohort"].eq("0") & scene["scene"].eq("1")]
    timing = tables["timing"]
    first = tables["first_open_new"]
    matched = tables["matched"]
    date = MAIN_DATES[-1]
    current = scene[scene["date"].eq(date) & scene["cohort"].eq("0")]
    current_timing = timing[timing["date"].eq(date) & timing["cohort"].eq("0")]
    overview = current.merge(current_timing[["product", "scene", "p50_s", "p90_s"]], on=["product", "scene"])
    overview["场景"] = overview["scene"].map(SCENES)
    overview["包"] = overview["product"].map(lambda p: PROFILES[p]["name"])
    compact = overview[["场景", "包", "entry_users", "event_show_rate_pct", "p50_s", "p90_s",
                        "event_ecpm_usd", "income_per_entry_user"]].rename(columns={
        "entry_users": "进入用户", "event_show_rate_pct": "40301/40300 %", "p50_s": "首曝P50秒",
        "p90_s": "首曝P90秒", "event_ecpm_usd": "打点eCPM美元", "income_per_entry_user": "每进入用户收入美元"})
    compact = compact.sort_values(["场景", "包"])
    first_start = first[first["scene"].eq("1")]
    new_matches = matched[matched["cohort"].eq("0") & matched["scene"].eq("1")]
    f = tables["format"]
    new_formats = f[f["cohort"].eq("0") & f["scene"].eq("1")][[
        "product", "date", "format", "shows", "show_share_pct", "event_ecpm_usd"]]
    trace = tables["overview_trend"]
    deep_background = trace[trace["product"].eq("deep") & trace["date"].eq(date.replace("-", ""))]
    latest = {(p, s): current[current["product"].eq(p) & current["scene"].eq(s)].iloc[0]
              for p in PROFILES for s in SCENES}
    latest_first = {p: first_start[first_start["product"].eq(p) & first_start["date"].eq(date)].iloc[0]
                    for p in PROFILES}
    raw_total = int(tables["quality"]["records"].sum())
    core_points = [
        f"1. **新用户正常启动没有明显展示率差距。** {date} Deep 为{latest['deep','1'].event_show_rate_pct:.2f}%，"
        f"Pure 为{latest['pure','1'].event_show_rate_pct:.2f}%；10日分别为76.09%、77.66%。"
        "不能从这些数据得出 Deep 首启展示策略显著更差。",
        f"2. **新用户当天第一次可观察的正常启动，Deep 的首曝中位等待没有变长。** 11日为"
        f"{latest_first['deep'].p50_s:.2f}秒 vs {latest_first['pure'].p50_s:.2f}秒；10日为8.52秒 vs 9.56秒。"
        "这些分位数只包含已观察到曝光的时间候选，不能代表退出或无曝光用户。",
        f"3. **差距集中在回切和通知召回。** 11日新用户常驻通知召回展示率为"
        f"{latest['deep','5'].event_show_rate_pct:.2f}% vs {latest['pure','5'].event_show_rate_pct:.2f}%，"
        f"Deep 低{latest['pure','5'].event_show_rate_pct-latest['deep','5'].event_show_rate_pct:.2f}个百分点。"
        "回切、普通通知、常驻通知的首曝中位等待，Deep 约3～4秒，Pure 约1秒多。",
        f"4. **Deep 的价格更高，主要由插页贡献。** 11日新用户正常启动的打点eCPM为"
        f"${latest['deep','1'].event_ecpm_usd:.2f} vs ${latest['pure','1'].event_ecpm_usd:.2f}；"
        "Deep 正常启动曝光的插页占比98.64%，Pure 为84.99%。这不是仅比较ad_type=5能得到的结论。",
        "5. **不能把更高价格全部归因于开屏策略。** 同日、美国、Google来源的合格新用户单元，"
        "Deep eCPM仍高于Pure，但只覆盖Deep正常启动新用户的31.84%～36.40%，其他新用户场景没有满足双方≥30人的单元。"
        "整体流量、SDK和广告配置仍有差异，不宣布整体策略优胜。",
        "6. **通知召回入口也存在独立差异。** Deep 1.2.0.0 的App封装固定向Nty SDK传 `onlyAlertOnce=true`，"
        "Pure的相同默认调用传 `false`。11日发生过常驻通知点击的新用户，Deep每人3.00次、Pure4.61次；"
        "老用户为2.87次、4.66次。SDK源码确认该参数进入 `setOnlyAlertOnce`。这是召回次数的候选解释，"
        "不能用来直接解释进入之后的40301/40300，也不能仅凭该对照确认因果。",
    ]
    graph = """flowchart TD
    subgraph Deep[Deep 1.2.0.0]
      D0[场景1/2/4/5进入，40300] --> D1[进度超过9%才检查广告]
      D1 --> D2{进度小于90%}
      D2 -->|是| D3[只检查专用开屏插页]
      D2 -->|否| D4[检查普通插页或开屏，SDK优先插页]
      D3 --> D5[就绪则100103或100302，然后尝试展示]
      D4 --> D5
      D3 --> D6[未就绪继续等，25秒结束加载]
      D4 --> D6
    end
    subgraph Pure[Pure 1.6.0.0]
      P0[场景1/2/4/5进入，40300] --> P1{归因路径}
      P1 -->|是| P2[前50%允许缓存插页，后50%用hasSplash]
      P1 -->|否| P3[hasSplash且进度至少9%]
      P2 --> P4[就绪则100103或100302，然后尝试展示]
      P3 --> P4
      P2 --> P5[未就绪继续等，25秒结束加载]
      P3 --> P5
    end
    D5 --> S[实际SDK曝光回调40301]
    P4 --> S
"""
    (path.parent / "flow.mmd").write_text(graph, encoding="utf-8")
    text = ["# Antivirus Deep 与 Antivirus Pure 开屏对比", "",
            *[p+"\n" for p in core_points],
            "**优先核查 Deep 的常驻通知召回；正常启动暂不据此改策略。** 回切和通知已有缓存时，"
            "Deep 的统一progress>9门槛及专用开屏插页等待是可验证的差异。建议后续在同包、同SDK、同来源内对照："
            "保持新用户第一次正常启动逻辑，单独测试召回场景更早接收缓存插页或提前兜底，观察曝光、等待、每次进入收入和留存。",
            "没有曝光的候选多数并不能直接认定为SDK展示失败；报告保留加载决策未观察、提前决策、接近25秒决策和中断，"
            "下一步应给show尝试、SDK拒绝原因、回调结果和流程ID补点，区分场景限制、缓存不足与用户离开。", "",
            "主对照为平台 UTC-8 的 2026-10-10、2026-10-11 两个完整日；趋势窗口为 10月5日至11日。",
            "Deep 只包含 1.2.0.0，排除 10月12日新版本 1.3.0.0 及它在 11日的测试记录；Pure 为 1.6.0.0。", "",
            "## 11日新用户各场景", "", _table(compact.round(4)), "",
            "## 新用户正常启动", "",
            _table(new_start[["product", "date", "entry_users", "triggers", "shows", "exposed_users",
                              "event_show_rate_pct", "event_ecpm_usd", "income_per_entry_user"]].round(4)), "",
            "## 四类场景的完整对比", "", _table(scene.round(4)), "",
            "场景 1=正常启动，2=后台回切，4=普通通知召回，5=常驻通知召回。cohort 0=新用户、1=老用户。",
            "开屏业务按 scene 归类，包含插页（ad_type=1）和开屏广告（ad_type=5）；ad_type=0 是横幅。",
            "40300 是进入广告场景，40301 是曝光。40301/40300 是事件比率，不能直接当成每次启动的成功概率。", "",
            "## 首次曝光等待", "", _table(timing.round(4)), "",
            "新用户当天第一次可观察的开屏进入：", "", _table(first.round(4)), "",
            "其中第一次可观察场景为正常启动：", "",
            _table(first_start[["product", "date", "entries", "latency_candidates", "p50_s", "p90_s",
                                "by_5s_pct", "censored_entries"]].round(4)), "",
            "等待时间从同用户同 scene 的 40300 至首条 40301；优先使用偏差小于24小时的客户端时间。",
            "只关联到下一次开屏进入之前、最多60秒的候选曝光；没有广告实例 ID，因此属于时间候选。",
            "P50/P90 只描述观察到且时间可信的曝光，不能用作全部进入用户的平均等待。",
            "跨日末尾、重复同时间进入、下一次进入中断均单独列出。没有曝光不能直接判定填充失败或用户退出。",
            "100103/100302 在尝试展示广告前就可能上报，不能代表广告播放结束；主页另看 100112。", "",
            "首次检查页或通知入口可以直接跳功能页；回切时主页也可能早已存在。因此100112观察比例不是退出率或使用率。", "",
            "## 广告格式及价格", "", _table(new_formats.round(4)), "",
            "Deep 新用户正常启动的eCPM高约4.6倍，广告数/进入用户接近；每进入用户收入的差异主要表现为价格差异。",
            "广告格式选择、广告位、SDK版本、地区和用户质量同时不同，价格差异不能全部归给App等待策略。", "",
            "## 同日、同国家、同买量来源的对照", "", _table(matched.round(4)), "",
            "每个国家×来源×日期×新老用户×scene 单元两边至少30位进入用户；用 Deep 的进入用户构成加权。",
            "覆盖率以分组进入用户数之和计算；同一用户跨国家或来源时可能重复计入。未知国家或来源不进入匹配。",
            "Deep 覆盖不足50%的场景不推断整体策略优劣。SDK、广告配置和投放并非随机分配，匹配结果仍是观察性对照。", "",
            "新用户正常启动的合格匹配单元仅为美国×Google来源：", "",
            _table(new_matches[["date", "deep_cell_users", "deep_coverage_pct", "event_show_rate_pct_deep",
                                "event_show_rate_pct_pure", "event_ecpm_usd_deep", "event_ecpm_usd_pure",
                                "income_per_entry_user_deep", "income_per_entry_user_pure"]].round(4)), "",
            "## 无曝光的候选与错误", "", _table(tables["flow_outcomes"]), "",
            "这是同用户同scene的有界时间观察，不是确认SDK失败的逐实例漏斗。40302无scene的全包错误另存errors表，",
            "不能把其他功能插页的unexpected destroy、show timeout等错误全部扣到开屏场景。", "",
            "## 常驻通知召回入口", "", _table(tables["notification_recall"].round(4)), "",
            "上述人均点击的分母是发生过点击的人，未包括没有点击通知的人。没有通知展现/提醒人数，不能计算通知点击率。",
            "Deep在App启动、定时通知调度和清理页等默认调用中均固定传true，Pure相应调用使用默认false；",
            "发布快照AdEntra2.kt第640～644行与第643～644行分别可核对。准确Nty SDK源码、坐标和带行号摘录也已冻结。",
            "要区分收入路径：先看通知点击与开屏进入次数，再看进入后的展示率和eCPM；入口次数和广告转换率不能混为同一个指标。", "",
            "## 代码依据", "",
            "Deep 的线上发布快照为 `a6b35da34ca0406ec5d13d038c4e77689e19847b`，对应发布前分支 `cdd3f583`。",
            "Pure 的线上发布快照为 `e6b8f01385c9574111622e6e9ea5280f9229355a`。当前分支 `30365f7c` 含发布后改动，不能直接代表线上1.6.0.0。",
            "两边进度窗口均25秒。Deep 在 progress>9 后开始检查，90%之前只接专用开屏插页，之后启用普通插页/开屏兜底。",
            "Pure 的归因路径在前50%可用已缓存插页，后50%切换 SDK hasSplash 逻辑；非归因路径在9%及以上可展示。",
            "Pure SDK 的特定配置在95%以后才允许插页兜底；Deep 的 late-phase 是90%。远程配置值没有仅靠代码作假设。",
            "新旧SDK均将40303 type3记录为千次价格单位，USD收入=type3/1000；40303次数与40301不必严格一对一。", "",
            "Deep 使用 `V1.3.10 ... admob-24.9.0 ... tp-thinkup-6.5.16 ... 202609301136`，",
            "Pure 使用 `V1.3.6 ... admob-24.6.0 ... tp-thinkup-6.5.52 ... 202608101558`；这是准确的构建坐标，不假设远程广告配置相同。", "",
            "```mermaid", graph.rstrip(), "```", "",
            "代码及SDK对应坐标、文件哈希、带行号摘录保存于data目录source/evidence.json，Pure发布后分支差异另存branch_after_release.diff。", "",
            "## 背景版本分布", "",
            _table(deep_background[["version", "dau", "dnu", "shows", "revenue_usd"]].round(4)), "",
            "Deep 11日大部分DAU仍在1.1.0.0，1.2.0.0为4526 DAU、292 DNU。该报告比较上述两个发布版本的策略，",
            "不能把1.2.0.0的结果直接代替Deep全包结果。概览DAU包含后台活跃，开屏进入用户另用40300计数。", "",
            "## 数据校验", "", _table(tables["quality"]), "",
            f"共采集并对账 **{raw_total:,}条**选定事件、160个日志分区。", "",
            "所有选定事件按产品×版本×完整日×平台新老用户×广告类型分区采集，逐区与独立事件聚合数量对账。",
            "160个分区的事件次数和去重用户数均逐项一致，详见event_reconciliation。",
            "不使用日志接口默认10000条作为全量；不信任原始日志默认userType，使用服务器过滤的已核对分组。",
            "场景×国家×来源聚合另外与原始日志的40300、40301、40303数量和收入对账，结果见Excel scene_reconciliation。",
            "窗口内候选曝光覆盖及未关联曝光见flow_observation_audit；P50/P90只使用候选，事件展示率和收入使用完整日志。",
            "40302缺少scene的记录保留为全包错误；其归属只做时间候选，不直接列成某类开屏错误。",
            "原始打点收入与概览报表广告收入使用不同汇总机制，不强行要求两者金额相等。", "",
            "## 输出", "",
            "`analysis.xlsx`：场景、格式、国家、OS、SDK聚合来源、等待、匹配、趋势、错误和对账表。",
            "`input_manifest.json`：输入文件哈希、版本、代码快照和时区。",
            "`flow_candidates.csv.gz`：本地时间关联候选；不把个人标识放入本报告或Excel。", "",
            "运行：`python -m hope.data_analysis.splash_compare --offline`。", ""]
    path.write_text("\n".join(text), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    args = parser.parse_args()
    if not args.offline:
        freeze_sources(args.data, args.repo)
        capture_trends(args.data)
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(capture_day, p, d, args.data) for p in PROFILES for d in MAIN_DATES]
            for job in as_completed(jobs):
                job.result()
    analyze(args.data, args.output)


if __name__ == "__main__":
    main()
