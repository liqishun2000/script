"""Streaming, product-neutral offline summaries. Raw records remain authoritative."""

import json
import re
import shutil
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from .collection import IncompleteCollection
from .toolkit_support import (
    CONTRACT, ROOT, child, digest, dump_json, event_counts, iter_jsonl, load_json, ratio,
    split_totals, stamp, write_csv,
)

METRICS = {
    "ad.fill_rate": {"formula": "matched / request", "unit": "ratio"},
    "ad.show_rate": {"formula": "impression / matched", "unit": "ratio", "note": "Filled-ad utilization; not SDK scene exposure rate."},
    "ad.ctr": {"formula": "click / impression", "unit": "ratio"},
    "ad.ecpm": {"formula": "estEarning / impression * 1000", "unit": "platform currency / 1000 impressions"},
    "ad.aipu": {"formula": "impression / dau", "unit": "impressions / active user"},
    "overview.cost": {"formula": "adsCost + amount", "unit": "platform currency"},
    "overview.profit": {"formula": "revenue - adsCost - amount", "unit": "platform currency"},
    "overview.roas": {"formula": "revenue / (adsCost + amount)", "unit": "ratio"},
    "overview.roi_d0": {"formula": "nuERevenue / (adsCost + amount)", "unit": "ratio"},
    "overview.cpi": {"formula": "adsCost / adConversion", "unit": "platform currency / ad conversion", "note": "Matches the page CPI formula; CDNU is not platform DNU."},
    "overview.dnu_cpi": {"formula": "adsCost / dnu", "unit": "platform currency / new user"},
    "overview.aipu": {"formula": "adShow / dau", "unit": "impressions / active user"},
    "overview.aipu_d0": {"formula": "nuAdShow / dnu", "unit": "impressions / new user"},
    "overview.arpu_d0": {"formula": "nuERevenue / dnu", "unit": "platform currency / new user"},
    "logs.observed_span_s": {"formula": "max(server_ts) - min(server_ts) per user/platform day", "unit": "seconds", "note": "Includes background events; this is not foreground use time."},
    "logs.scene_show_rate": {"formula": "configured show-event count / configured trigger-event count", "unit": "ratio", "note": "Only computed with explicit event mapping; can exceed 1 when markers have different semantics."},
    "missing_values": {"formula": "Unknown or zero denominator -> null/empty, not zero", "unit": "policy"},
}

EVENT_COLUMNS = (
    "day", "user_id", "event_id", "version", "app_id", "package", "country", "brand", "model",
    "os_version", "server_ts", "client_ts", "ad_type", "ad_platform", "unit_id", "scene",
    "params_json", "error_code", "error_message", "raw_path", "raw_line", "quality_json",
)


def ad_metrics(row):
    return {"fill_rate": ratio(row.get("matched"), row.get("request")),
            "show_rate": ratio(row.get("impression"), row.get("matched")),
            "ctr": ratio(row.get("click"), row.get("impression")),
            "ecpm": ratio(row.get("estEarning"), row.get("impression"), 1000),
            "aipu": ratio(row.get("impression"), row.get("dau"))}


def overview_metrics(row):
    cost = float(row.get("adsCost") or 0) + float(row.get("amount") or 0)
    revenue = row.get("revenue")
    return {"cost": cost, "profit": float(revenue)-cost if revenue is not None else None,
            "roas": ratio(revenue, cost), "roi_d0": ratio(row.get("nuERevenue"), cost),
            "cpi": ratio(row.get("adsCost"), row.get("adConversion")),
            "dnu_cpi": ratio(row.get("adsCost"), row.get("dnu")),
            "aipu": ratio(row.get("adShow"), row.get("dau")),
            "aipu_d0": ratio(row.get("nuAdShow"), row.get("dnu")),
            "arpu_d0": ratio(row.get("nuERevenue"), row.get("dnu"))}


def read_mapping(path):
    value = load_json(path) if path else {}
    if not isinstance(value, dict):
        raise ValueError("Event map must be a JSON object.")
    allowed = {"event_names", "ad_trigger_event", "ad_show_event", "ad_scene_key",
               "error_code_fields", "error_message_fields", "funnels"}
    if set(value) - allowed:
        raise ValueError("Unknown event-map field; see event_map.example.json.")
    if not isinstance(value.get("event_names", {}), dict) or not isinstance(value.get("funnels", {}), dict):
        raise ValueError("event_names and funnels must be objects.")
    for key in ("ad_trigger_event", "ad_show_event"):
        if value.get(key) is not None and not re.fullmatch(r"\d+", str(value[key])):
            raise ValueError("Mapped advertising event IDs must be numeric.")
    if bool(value.get("ad_trigger_event")) != bool(value.get("ad_show_event")):
        raise ValueError("Configure both ad_trigger_event and ad_show_event, or neither.")
    for key in ("error_code_fields", "error_message_fields"):
        if key in value and (not isinstance(value[key], list) or not all(isinstance(x, str) for x in value[key])):
            raise ValueError("Error-field mappings must be string lists.")
    for name, steps in value.get("funnels", {}).items():
        if not isinstance(name, str) or not isinstance(steps, list) or not steps or any(not re.fullmatch(r"\d+", str(x)) for x in steps):
            raise ValueError("Each funnel must have a name and a nonempty numeric event-ID list.")
    return value


def read_workbook(path, sheets=None):
    if not path:
        if sheets:
            raise ValueError("--sheets requires --event-doc.")
        return None
    import openpyxl
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        selected = sheets or book.sheetnames
        if set(selected) - set(book.sheetnames):
            raise ValueError("A requested event-document sheet does not exist.")
        result = {"filename": Path(path).name, "sha256": digest(path), "sheets": {},
                  "note": "Workbook rows are evidence, not automatically inferred SDK semantics. Strikeout is preserved."}
        for name in selected:
            rows = []
            for n, row in enumerate(book[name].iter_rows(), 1):
                cells = [{"column": i+1, "value": str(cell.value), "strikeout": bool(cell.font.strike)}
                         for i, cell in enumerate(row) if cell.value is not None]
                if cells:
                    rows.append({"row": n, "cells": cells})
            result["sheets"][name] = rows
        return result
    finally:
        book.close()


def parameters(record):
    value = record.get("params")
    if value in (None, "", "/"):
        return {}, []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}, ["invalid_params_json"]
    if isinstance(value, list) and all(isinstance(v, dict) and "key" in v for v in value):
        value = {v["key"]: v.get("value") for v in value}
    return (value, []) if isinstance(value, dict) else ({}, ["unsupported_params_shape"])


def field_text(value):
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (list, dict)) else str(value)


def first_field(record, params, fields):
    for key in fields:
        for source in (params, record):
            if source.get(key) not in (None, "", "/"):
                return field_text(source[key])
    return ""


def sql_rows(connection, sql, args=()):
    cursor = connection.execute(sql, args)
    fields = [d[0] for d in cursor.description]
    for row in cursor:
        yield dict(zip(fields, row))


def build_database(root, output, manifest, mapping):
    from .toolkit import validate_log
    destination = output / "events.sqlite"
    temporary = output / "events.sqlite.tmp"
    temporary.unlink(missing_ok=True)
    quality, keys = Counter(), Counter()
    data_counts, packages, app_ids = {}, Counter(), Counter()
    country_names = load_json(root / "capabilities.json")["country_names"]
    with closing(sqlite3.connect(temporary)) as db:
        db.execute("PRAGMA cache_size=-16384")
        db.execute("PRAGMA temp_store=FILE")
        schema = ",".join(f'"{c}" {"REAL" if c.endswith("_ts") else "INTEGER" if c == "raw_line" else "TEXT"}' for c in EVENT_COLUMNS)
        db.execute(f"CREATE TABLE events(row_no INTEGER PRIMARY KEY,{schema})")
        db.execute("CREATE TABLE report_rows(report TEXT,view TEXT,day TEXT,is_total INTEGER,row_json TEXT)")
        db.execute("CREATE TABLE platform_event_counts(day TEXT,event_id TEXT,version TEXT,user_type TEXT,user_count INTEGER,event_count INTEGER)")
        sql = f"INSERT INTO events({','.join(EVENT_COLUMNS)}) VALUES({','.join('?' for _ in EVENT_COLUMNS)})"
        for day, info in sorted(manifest["reports"].get("logs", {}).items()):
            expected = event_counts(load_json(child(root, info["before"]))["response"], day)
            actual, day_packages, day_apps = Counter(), Counter(), Counter()
            batch = []
            for line, record in iter_jsonl(child(root, info["path"])):
                validate_log(record, day, manifest["scope"], country_names=country_names)
                params, issues = parameters(record)
                eid = str(record["eventId"])
                ver = str(record.get("appVersionName") or "")
                user = str(record.get("userPseudoId") or "")
                if user == "/":
                    user = ""
                server = stamp(record.get("eventTime"), manifest["scope"]["utc_offset"])
                client = stamp(record.get("clientTime"), manifest["scope"]["utc_offset"])
                if not user:
                    issues.append("missing_user_id")
                if client is None:
                    issues.append("missing_client_time")
                elif abs(client-server) > 86400:
                    issues.append("client_server_clock_difference_over_24h")
                quality.update(issues)
                keys.update((day, eid, str(k)) for k in params)
                package = str(record.get("appPackageName") or "")
                app = str(record["appId"])
                actual[(eid, ver)] += 1
                day_packages[package] += 1
                day_apps[app] += 1
                values = (day, user, eid, ver, app, package, str(record.get("country") or ""),
                          str(record.get("brand") or ""), str(record.get("model") or ""),
                          str(record.get("osVersionName") or ""), server, client,
                          first_field(record, params, ("ad_type", "adType")),
                          first_field(record, params, ("ad_platform", "adPlatform", "platform")),
                          first_field(record, params, ("unit_id", "unitId")),
                          field_text(params.get(mapping.get("ad_scene_key", "scene"), "")),
                          json.dumps(params, ensure_ascii=False, sort_keys=True),
                          first_field(record, params, mapping.get("error_code_fields", ("error_code", "errorCode"))),
                          first_field(record, params, mapping.get("error_message_fields", ("error_msg", "errorMsg", "error_message"))),
                          info["path"], line, json.dumps(issues))
                batch.append(values)
                if len(batch) >= 4000:
                    db.executemany(sql, batch)
                    batch.clear()
            if batch:
                db.executemany(sql, batch)
            if actual != expected or dict(day_packages) != info["packages"] or dict(day_apps) != info["app_ids"]:
                raise IncompleteCollection("Offline imported rows do not match captured event/app/package proof.")
            data_counts[day] = sum(actual.values())
            packages.update(day_packages)
            app_ids.update(day_apps)
            if info.get("cohorts"):
                rows, _ = split_totals(load_json(child(root, info["cohorts"]))["response"], "events", day)
                db.executemany("INSERT INTO platform_event_counts VALUES(?,?,?,?,?,?)", [
                    (day, str(r["eventId"]), str(r.get("appVersionName") or ""), "" if r.get("userType") is None else str(r["userType"]),
                     r.get("userCount"), r.get("eventCount")) for r in rows])
            db.commit()
            print(f"Offline import {day}: {data_counts[day]:,} rows", flush=True)
        for kind in ("ad", "overview"):
            for day, views in sorted(manifest["reports"].get(kind, {}).items()):
                for name, info in sorted(views.items()):
                    saved = load_json(child(root, info["path"]))
                    if saved.get("unavailable"):
                        continue
                    detail, total = split_totals(saved["response"], kind, day)
                    db.executemany("INSERT INTO report_rows VALUES(?,?,?,?,?)", [
                        (kind, name, day, flag, json.dumps(row, ensure_ascii=False, sort_keys=True))
                        for flag, rows in ((0, detail), (1, total)) for row in rows])
        db.execute("CREATE INDEX events_day_event ON events(day,event_id)")
        db.execute("CREATE INDEX events_user_day ON events(user_id,day,server_ts)")
        db.commit()
    temporary.replace(destination)
    return {"rows_by_day": data_counts, "packages": dict(sorted(packages.items())),
            "app_ids": dict(sorted(app_ids.items())), "issues": dict(sorted(quality.items()))}, keys


def event_names(root, manifest, mapping):
    result = defaultdict(set)
    path = root / "event_registry.json"
    if path.exists():
        for event in load_json(path)["events"]:
            if int(manifest["scope"]["product"]["id"]) in (event.get("product_ids") or []) and event.get("name"):
                result[event["event_id"]].add(str(event["name"]))
    names = {k: " | ".join(sorted(v)) for k, v in result.items()}
    names.update({str(k): str(v) for k, v in mapping.get("event_names", {}).items()})
    return names


def export_aggregates(root, output, manifest):
    daily = {"ad": [], "overview": []}
    availability = []
    capabilities = load_json(root / "capabilities.json")
    labels = capabilities.get("ad_labels", {})
    names = {field: labels.get(select, {}) for field, select in (
        ("adType", "adType"), ("adSource", "adSource"), ("countryCode", "country"),
        ("adUnionType", "adUnionType"), ("productId", "productId"))}
    catalog_path = root / "attribute_catalogs.json"
    if catalog_path.exists():
        attributes = load_json(catalog_path)
        names["adUnionId"] = {str(r["id"]): r.get("displayName", "") for r in attributes["catalogs"]["placement"]["entries"]}
        names["adUnitId"] = {str(r["fieldValue"]): r.get("title") or r.get("fieldValue") for r in attributes["catalogs"]["ad-unit"]["entries"]}
        dump_json(output / "attribute_catalogs.json", attributes)
    for kind in ("ad", "overview"):
        collected = defaultdict(list)
        totals = []
        for day, views in sorted(manifest["reports"].get(kind, {}).items()):
            for name, info in sorted(views.items()):
                availability.append({"report": kind, "day": day, "view": name, "status": info["status"],
                                     "detail_rows": info["detail_rows"], "total_rows": info["total_rows"],
                                     "dimensions": info["dimensions"], "issues": info["issues"], "raw_path": info["path"]})
                saved = load_json(child(root, info["path"]))
                if saved.get("unavailable"):
                    continue
                details, total = split_totals(saved["response"], kind, day)
                for row in details:
                    derived = ad_metrics(row) if kind == "ad" else overview_metrics(row)
                    normalized = {"platform_day": day, "view_status": info["status"], **row,
                                  **{"calc_"+k: v for k, v in derived.items()}}
                    if kind == "ad":
                        normalized.update({"label_"+field: values.get(str(row[field]), "")
                                           for field, values in names.items() if field in row})
                    collected[name].append(normalized)
                    if name == "daily":
                        daily[kind].append(normalized)
                for row in total:
                    totals.append({"platform_day": day, "view": name, **row})
        for view, rows in collected.items():
            write_csv(output / f"{kind}_{view}.csv", rows)
        if totals:
            write_csv(output / f"{kind}_totals.csv", totals)
    write_csv(output / "report_views.csv", availability,
              ["report", "day", "view", "status", "detail_rows", "total_rows", "dimensions", "issues", "raw_path"])
    return daily


def cross_report_reconciliation(output, manifest, daily, quality):
    rows = []
    ad = {r["platform_day"]: r for r in daily["ad"]}
    overview = {r["platform_day"]: r for r in daily["overview"]}
    for day in sorted(ad.keys() & overview.keys()):
        for left, right in (("impression", "adShow"), ("estEarning", "revenue")):
            a, b = ad[day].get(left), overview[day].get(right)
            difference = float(a)-float(b) if a is not None and b is not None else None
            rows.append({"day": day, "left_metric": "ad."+left, "left_value": a,
                         "right_metric": "overview."+right, "right_value": b,
                         "difference": difference, "status": "unknown" if difference is None else (
                             "match" if abs(difference) < 1e-7 else "different"),
                         "note": "Different reports may use different attribution/backfill; no balancing adjustment.",
                         "left_path": manifest["reports"]["ad"][day]["daily"]["path"],
                         "right_path": manifest["reports"]["overview"][day]["daily"]["path"]})
    for day, count in sorted(quality["rows_by_day"].items()):
        rows.append({"day": day, "left_metric": "event_aggregate.eventCount", "left_value": count,
                     "right_metric": "raw_log.rows", "right_value": count, "difference": 0, "status": "match",
                     "note": "Independently validated before/import/after by every event/version group.",
                     "left_path": manifest["reports"]["logs"][day]["before"],
                     "right_path": manifest["reports"]["logs"][day]["path"]})
    write_csv(output / "reconciliation.csv", rows,
              ["day", "left_metric", "left_value", "right_metric", "right_value", "difference", "status", "note", "left_path", "right_path"])


def export_events(db, output, names, mapping):
    counts = []
    for row in sql_rows(db, "SELECT day,event_id,COUNT(*) event_count,COUNT(DISTINCT NULLIF(user_id,'')) user_count FROM events GROUP BY day,event_id ORDER BY day,event_id"):
        row["event_name"] = names.get(row["event_id"], "")
        row["events_per_user"] = ratio(row["event_count"], row["user_count"])
        counts.append(row)
    write_csv(output / "events.csv", counts, ["day", "event_id", "event_name", "event_count", "user_count", "events_per_user"])
    write_csv(output / "users.csv", sql_rows(db, """SELECT day,user_id,COUNT(*) event_count,
        MIN(server_ts) first_server_ts,MAX(server_ts) last_server_ts,
        MAX(server_ts)-MIN(server_ts) observed_span_s,
        COUNT(DISTINCT version) version_count,COUNT(DISTINCT country) country_count
        FROM events WHERE user_id<>'' GROUP BY day,user_id ORDER BY day,user_id"""),
        ["day", "user_id", "event_count", "first_server_ts", "last_server_ts", "observed_span_s", "version_count", "country_count"])
    write_csv(output / "user_activity_distribution.csv", sql_rows(db, """WITH users AS (
        SELECT day,user_id,COUNT(*) n FROM events WHERE user_id<>'' GROUP BY day,user_id)
        SELECT day,CASE WHEN n=1 THEN '1' WHEN n<=5 THEN '2-5' WHEN n<=20 THEN '6-20'
        WHEN n<=100 THEN '21-100' ELSE '101+' END event_count_bucket,COUNT(*) user_count
        FROM users GROUP BY day,event_count_bucket ORDER BY day,event_count_bucket"""),
        ["day", "event_count_bucket", "user_count"])
    write_csv(output / "version_country.csv", sql_rows(db, """SELECT day,version,country,
        COUNT(*) event_count,COUNT(DISTINCT NULLIF(user_id,'')) user_count FROM events
        GROUP BY day,version,country ORDER BY day,version,country"""),
        ["day", "version", "country", "event_count", "user_count"])
    write_csv(output / "errors.csv", sql_rows(db, """SELECT day,event_id,version,ad_type,ad_platform,scene,
        error_code,error_message,COUNT(*) event_count,COUNT(DISTINCT NULLIF(user_id,'')) user_count
        FROM events WHERE error_code<>'' OR error_message<>''
        GROUP BY day,event_id,version,ad_type,ad_platform,scene,error_code,error_message
        ORDER BY day,event_count DESC,event_id,error_code,error_message"""),
        ["day", "event_id", "version", "ad_type", "ad_platform", "scene", "error_code", "error_message", "event_count", "user_count"])
    write_csv(output / "event_cohorts.csv", sql_rows(db, "SELECT * FROM platform_event_counts ORDER BY day,event_id,version,user_type"),
              ["day", "event_id", "version", "user_type", "user_count", "event_count"])
    scene_rates = []
    if mapping.get("ad_trigger_event") and mapping.get("ad_show_event"):
        trigger, show = str(mapping["ad_trigger_event"]), str(mapping["ad_show_event"])
        for row in sql_rows(db, """SELECT day,version,scene,ad_type,
            SUM(CASE WHEN event_id=? THEN 1 ELSE 0 END) trigger_count,
            SUM(CASE WHEN event_id=? THEN 1 ELSE 0 END) show_count FROM events
            WHERE event_id IN (?,?) GROUP BY day,version,scene,ad_type ORDER BY day,version,scene,ad_type""", (trigger, show, trigger, show)):
            row["show_rate"] = ratio(row["show_count"], row["trigger_count"])
            scene_rates.append(row)
        write_csv(output / "scene_rates.csv", scene_rates,
                  ["day", "version", "scene", "ad_type", "trigger_count", "show_count", "show_rate"])
    funnel_rows = []
    for name, steps in sorted(mapping.get("funnels", {}).items()):
        ctes, arguments = [], []
        for i, eid in enumerate(steps):
            if i == 0:
                ctes.append("s0 AS (SELECT day,user_id,MIN(server_ts) ts FROM events WHERE event_id=? AND user_id<>'' GROUP BY day,user_id)")
            else:
                ctes.append(f"s{i} AS (SELECT e.day,e.user_id,MIN(e.server_ts) ts FROM events e JOIN s{i-1} p ON e.day=p.day AND e.user_id=p.user_id AND e.server_ts>=p.ts WHERE e.event_id=? GROUP BY e.day,e.user_id)")
            arguments.append(str(eid))
            for row in sql_rows(db, "WITH " + ",".join(ctes) + f" SELECT day,COUNT(*) user_count FROM s{i} GROUP BY day ORDER BY day", arguments):
                funnel_rows.append({"funnel": name, "step": i+1, "event_id": str(eid), **row})
    if funnel_rows:
        write_csv(output / "funnels.csv", funnel_rows, ["funnel", "day", "step", "event_id", "user_count"])
    return {"event_groups": len(counts), "scene_rate_groups": len(scene_rates), "funnel_rows": len(funnel_rows)}


def markdown_report(manifest, daily, quality):
    scope = manifest["scope"]
    lines = [f"# {scope['product']['name']} 基础数据报告", "",
        f"产品 ID：{scope['product']['id']}；平台时区：UTC{scope['utc_offset']:+}；日期：{scope['days'][0]} 至 {scope['days'][-1]}。", "",
        f"采集状态：**{manifest['status']}**。日志 {sum(quality['rows_by_day'].values()):,} 条。",
        f"筛选条件：`{json.dumps(scope['filters'], ensure_ascii=False, sort_keys=True)}`。", "",
        "## 每日经营数据", "",
        "| 日期 | DAU | DNU | 收入 | 成本 | 利润 | ROAS | ROI D0 |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    def number(v):
        return "—" if v is None else f"{float(v):,.2f}"
    def percent(v):
        return "—" if v is None else f"{float(v)*100:.2f}%"
    for r in daily["overview"]:
        lines.append(f"| {r['platform_day']} | {r.get('dau', '—')} | {r.get('dnu', '—')} | {number(r.get('revenue'))} | {number(r['calc_cost'])} | {number(r['calc_profit'])} | {percent(r['calc_roas'])} | {percent(r['calc_roi_d0'])} |")
    lines += ["", "## 每日广告数据", "", "| 日期 | 请求 | 填充 | 曝光 | 填充率 | 展示率（曝光/填充） | eCPM |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for r in daily["ad"]:
        lines.append(f"| {r['platform_day']} | {r.get('request', '—')} | {r.get('matched', '—')} | {r.get('impression', '—')} | {percent(r['calc_fill_rate'])} | {percent(r['calc_show_rate'])} | {number(r['calc_ecpm'])} |")
    lines += ["", "## 数据质量与分析边界", "",
        "- Ad Report 合计行单独保存在 totals 表中，不重复计入明细；DAU、用户数与比率不跨分组直接相加。",
        "- 日志保留同一秒的重复记录；平台 id=0 不作为唯一标识。服务端时间定义平台日，客户端时间另存。",
        "- 原始 userType、days 不自动解释为新老用户；event_cohorts 使用独立平台分组结果，user_count 不跨事件求和。",
        "- observed_span_s 包含后台事件，不能当作实际使用时长；未配置业务事件时不判断用户是否使用了功能。",
        "- 原始 ecpm、收入参数及 type/type1/type2/type3 不自动换算；金额使用对应报表收入字段，公式见 metric_definitions.json。",
        "- 原始全字段在快照 raw 目录；SQLite raw_path/raw_line 可定位记录。无事件映射时不自动解释错误码或广告场景。",
        "- 各报表是分别查询的快照，平台回补、归因和汇总口径可能导致差异；本报告不把差额分摊到用户。", "",
        f"日志问题计数：`{json.dumps(quality['issues'], ensure_ascii=False, sort_keys=True)}`。", "",
        f"包名分布：`{json.dumps(quality['packages'], ensure_ascii=False, sort_keys=True)}`。", ""]
    if manifest["limitations"]:
        lines += ["### 接口分组限制及对账差异", ""]
        for issue in manifest["limitations"]:
            lines.append("- `" + json.dumps(issue, ensure_ascii=False, sort_keys=True) + "`")
    lines += ["", "其他 AI 请先阅读 AI_GUIDE.md、data_dictionary.json、quality.json，再使用 CSV 或 SQLite 分析。", ""]
    return "\n".join(lines)


def analyze_snapshot(snapshot, output=None, event_map=None, event_doc=None, sheets=None, allow_incomplete=False):
    from .toolkit import verify_snapshot
    root = Path(snapshot).resolve()
    manifest = verify_snapshot(root, scan_logs=False, allow_incomplete=allow_incomplete)
    mapping = read_mapping(event_map)
    document = read_workbook(event_doc, sheets)
    output = Path(output or ROOT / "output/products" / manifest["scope"]["product"]["id"] / root.name).resolve()
    if output == root or root.is_relative_to(output) or output.is_relative_to(root):
        raise ValueError("Analysis output must be separate from the immutable raw snapshot.")
    output.mkdir(parents=True, exist_ok=True)
    # Prevent results from an earlier, different invocation being mistaken for new output.
    index_path = output / "analysis_manifest.json"
    if index_path.exists():
        index = load_json(index_path)
        if index.get("contract") != CONTRACT:
            raise ValueError("The output directory belongs to another analysis; choose a new output directory.")
        for name in index.get("files", {}):
            child(output, name).unlink(missing_ok=True)
    elif any(output.iterdir()):
        raise ValueError("Use an empty output directory to avoid replacing existing files.")
    quality, keys = build_database(root, output, manifest, mapping)
    daily = export_aggregates(root, output, manifest)
    cross_report_reconciliation(output, manifest, daily, quality)
    with closing(sqlite3.connect(output / "events.sqlite")) as db:
        event_summary = export_events(db, output, event_names(root, manifest, mapping), mapping)
    write_csv(output / "parameter_keys.csv", [
        {"day": k[0], "event_id": k[1], "parameter_key": k[2], "event_count": count}
        for k, count in sorted(keys.items())], ["day", "event_id", "parameter_key", "event_count"])
    dump_json(output / "metric_definitions.json", METRICS)
    dump_json(output / "event_mapping.json", mapping)
    if document:
        dump_json(output / "event_document.json", document)
    quality.update(collection_complete=manifest["complete"], capture_status=manifest["status"],
                   limitations=manifest["limitations"], verification="File hashes and before/after proofs; imported logs checked by event/version, app and package.")
    dump_json(output / "quality.json", quality)
    dump_json(output / "summary.json", {"scope": manifest["scope"], "input_manifest_sha256": digest(root / "manifest.json"),
              "log_records": sum(quality["rows_by_day"].values()), "daily": daily, **event_summary})
    dump_json(output / "data_dictionary.json", {
        "events.sqlite": {"events": {"columns": list(EVENT_COLUMNS), "identity": "userPseudoId; empty IDs excluded from distinct-user counts",
            "raw_locator": "raw_path relative to snapshot + raw_line (1-based gzip JSONL line)",
            "params_json": "Parsed params; exact original representation retained in raw logs",
            "scene": "Configured params key, no automatic business/ad interpretation",
            "client_ts": "UTC epoch seconds; kept independently of server_ts"},
            "report_rows": "All ad/overview response rows as JSON; is_total=1 marks the platform total",
            "platform_event_counts": "Independent per-event/version/cohort aggregates; user_type=0 new, 1 returning as platform grouping, not raw-log defaults"},
        "csv": {"ad_*.csv": "All returned raw fields plus calc_ metrics and label_ names from time-stamped product catalogs; totals files kept separate",
                "overview_*.csv": "All returned raw fields; nested objects are JSON strings; calc_ metrics use page formulas",
                "users.csv": "One row per server-day/user; observed span includes background events",
                "events.csv": "Per-day/event counts and distinct users; event names from product registry or explicit map",
                "errors.csv": "Verbatim configured error fields; no invented SDK explanation",
                "event_cohorts.csv": "Server-aggregated cohorts; distinct user counts must not be summed across events",
                "parameter_keys.csv": "Parameter-key presence counts, not value counts",
                "funnels.csv": "Optional ordered, same-platform-day funnels using server timestamps; same-second order is ambiguous"},
        "ratios": "CSV/JSON ratios use 0..1 scale (may exceed 1); Markdown formats percentages. Unknown is null/empty.",
        "money": "Platform reporting currency; no exchange-rate conversion. Raw SDK revenue parameters are not summed.",
        "snapshot": "manifest.json indexes original request/response files, hashes, timestamps, scope and limitations"})
    shutil.copyfile(ROOT / "AI_GUIDE.md", output / "AI_GUIDE.md")
    (output / "report.md").write_text(markdown_report(manifest, daily, quality), encoding="utf-8")
    owned = {"events.sqlite", "events.csv", "users.csv", "user_activity_distribution.csv", "version_country.csv",
             "errors.csv", "event_cohorts.csv", "scene_rates.csv", "funnels.csv", "parameter_keys.csv", "report_views.csv", "reconciliation.csv",
             "metric_definitions.json", "event_mapping.json", "event_document.json", "attribute_catalogs.json", "quality.json",
             "summary.json", "data_dictionary.json", "AI_GUIDE.md", "report.md"}
    for kind in ("ad", "overview"):
        owned.add(f"{kind}_totals.csv")
        for views in manifest["reports"].get(kind, {}).values():
            owned.update(f"{kind}_{name}.csv" for name in views)
    files = sorted(name for name in owned if (output / name).is_file())
    dump_json(index_path, {"contract": CONTRACT, "input_manifest_sha256": digest(root / "manifest.json"),
                          "files": {name: digest(output / name) for name in files}})
    return output
