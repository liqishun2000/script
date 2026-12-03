"""Descriptive funnels and conservative event association, with auditable uncertainty."""

import hashlib
import itertools
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from .project import AD_EVENTS, FAILURE_EVENTS, INTERSTITIAL_SCENES, OPEN_SCENES
from .diagnostics import opportunity_evidence
from .storage import day_bounds

REASONS = {"1": "正在加载", "2": "其他", "3": "未填充", "4": "页面已销毁",
           "5": "不在前台/暗屏/锁屏", "6": "其他场景插页正在展示"}


def spreadsheet_cell(value):
    if not isinstance(value, str):
        return value
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def _percent(numerator, denominator):
    return round(numerator / denominator * 100, 4) if denominator else None


def _table(rows, columns=None):
    if isinstance(rows, pd.DataFrame):
        columns = list(rows.columns)
        rows = rows.to_dict("records")
    if not rows:
        return "无记录。"
    columns = columns or list(rows[0])
    def cell(value):
        if value is None or isinstance(value, float) and math.isnan(value):
            return ""
        return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    return "\n".join([
        "| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |",
        *("| " + " | ".join(cell(row.get(c, "")) for c in columns) + " |" for row in rows),
    ])


def associate_fills(connection, bounds):
    """Unique temporal candidates are explicitly NOT confirmed ad-instance matches."""
    connection.row_factory = sqlite3.Row
    sql = """SELECT row_no, event_id, user_id, app_id, package, version, unit_id, ad_type, scene,
                    event_ts, server_ts, ad_instance_id, issues_json
             FROM events WHERE event_id IN ('10001','40201','40301')
             ORDER BY app_id, package, user_id, version, event_ts, row_no"""
    outcomes, links = [], []
    for (_, _, user, version), group in itertools.groupby(connection.execute(sql), lambda r: (r["app_id"], r["package"], r["user_id"], r["version"])):
        pending = defaultdict(list)
        user_fills = {}
        for row in group:
            row = dict(row)
            if row["event_id"] == "10001":
                pending.clear()
                continue
            complete_key = bool(user and row["unit_id"] and row["ad_type"] and row["event_ts"] is not None
                                and "client_server_clock_difference_over_24h" not in row["issues_json"])
            cache_key = (row["unit_id"], row["ad_type"])
            if row["event_id"] == "40201":
                row.update(state="no_matching_show_observed" if complete_key else "insufficient_fields", show_rows=[])
                user_fills[row["row_no"]] = row
                if complete_key:
                    pending[cache_key].append(row)
                continue
            if not complete_key:
                links.append({"show_row": row["row_no"], "version": version, "in_day": row["server_ts"] is not None and bounds[0] <= row["server_ts"] < bounds[1], "fill_rows": "", "association": "insufficient_fields"})
                continue
            ttl = 14400 if row["ad_type"] == "5" else 3600
            candidates = [f for f in pending[cache_key] if 0 <= row["event_ts"] - f["event_ts"] <= ttl
                          and f["state"] not in {"verified_instance", "unique_time_candidate"}]
            strong = [f for f in candidates if row["ad_instance_id"] and f["ad_instance_id"] == row["ad_instance_id"]]
            if strong:
                candidates = strong
            else:
                # Conflicting known instance IDs must never become temporal matches.
                candidates = [f for f in candidates if not (row["ad_instance_id"] and f["ad_instance_id"])]
            state = "unmatched_show"
            if len(candidates) == 1:
                fill = candidates[0]
                state = "verified_instance" if strong else "unique_time_candidate"
                if fill["state"] == "ambiguous_candidate":
                    state = "ambiguous_candidate"
                fill["state"] = state
                fill["show_rows"].append(row["row_no"])
            elif len(candidates) > 1:
                state = "ambiguous_candidate"
                for fill in candidates:
                    fill["state"] = state
                    fill["show_rows"].append(row["row_no"])
            links.append({"show_row": row["row_no"], "version": version, "in_day": row["server_ts"] is not None and bounds[0] <= row["server_ts"] < bounds[1], "fill_rows": ",".join(str(f["row_no"]) for f in candidates),
                          "association": state})
        for fill in user_fills.values():
            if fill["server_ts"] is not None and bounds[0] <= fill["server_ts"] < bounds[1]:
                outcomes.append({"fill_row": fill["row_no"], "user_id": user, "version": version,
                                 "unit_id": fill["unit_id"], "ad_type": fill["ad_type"], "load_scene": fill["scene"],
                                 "association": fill["state"], "show_rows": ",".join(map(str, fill["show_rows"]))})
    connection.row_factory = None
    return pd.DataFrame(outcomes, columns=["fill_row", "user_id", "version", "unit_id", "ad_type", "load_scene", "association", "show_rows"]), pd.DataFrame(links, columns=["show_row", "version", "in_day", "fill_rows", "association"])


def analyze(database, date, output, catalog, source, manifest=None, utc_offset=-8, version=None):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    bounds = day_bounds(date, utc_offset)
    condition, values = "server_ts >= ? AND server_ts < ?", list(bounds)
    if version:
        condition += " AND version = ?"
        values.append(version)
    def query(sql):
        return pd.read_sql_query(f"WITH day AS (SELECT * FROM events WHERE {condition}) {sql}", connection, params=values)
    tables = {}
    try:
        tables["events"] = query("SELECT event_id, COUNT(*) AS events, COUNT(DISTINCT NULLIF(user_id,'')) AS users FROM day GROUP BY event_id ORDER BY events DESC")
        tables["events"].insert(1, "name", tables["events"]["event_id"].map(lambda v: catalog["events"].get(v, {}).get("name", "未收录")))
        tables["versions"] = query("SELECT version, COUNT(*) AS events, COUNT(DISTINCT NULLIF(user_id,'')) AS users FROM day GROUP BY version ORDER BY events DESC")
        metrics = """COUNT(CASE WHEN event_id='40101' THEN 1 END) AS requests,
            COUNT(CASE WHEN event_id='40201' THEN 1 END) AS fills,
            COUNT(CASE WHEN event_id='40301' THEN 1 END) AS shows,
            COUNT(CASE WHEN event_id='40302' THEN 1 END) AS show_failures,
            COUNT(CASE WHEN event_id='40405' THEN 1 END) AS retries,
            COUNT(DISTINCT NULLIF(user_id,'')) AS users"""
        for name, columns in (("placements", "version,unit_id,ad_type"), ("countries", "version,country,ad_type"),
                              ("networks", "version,aggregation,ad_type")):
            frame = query(f"SELECT {columns}, {metrics} FROM day WHERE event_id IN ('40101','40201','40301','40302','40405') GROUP BY {columns}")
            frame["fill_rate_pct"] = [_percent(a, b) for a, b in zip(frame["fills"], frame["requests"])]
            frame["fill_utilization_pct"] = [_percent(a, b) for a, b in zip(frame["shows"], frame["fills"])]
            tables[name] = frame.sort_values("fills", ascending=False)
        offset_seconds = int(utc_offset * 3600)
        tables["hourly"] = query(f"SELECT strftime('%H',server_ts+({offset_seconds}),'unixepoch') AS hour, ad_type, {metrics} FROM day WHERE event_id IN ('40101','40201','40301','40302','40405') GROUP BY hour,ad_type ORDER BY hour,ad_type")
        tables["scenes"] = query("""SELECT version,scene,
            COUNT(CASE WHEN event_id='40300' THEN 1 END) AS triggers,
            COUNT(CASE WHEN event_id='40301' THEN 1 END) AS shows,
            COUNT(CASE WHEN event_id='40302' THEN 1 END) AS show_failures,
            COUNT(CASE WHEN event_id='40404' THEN 1 END) AS trigger_failures,
            COUNT(CASE WHEN event_id IN ('101801','101802','101803','60601') THEN 1 END) AS restriction_events
            FROM day WHERE scene != '' AND event_id IN ('40300','40301','40302','40404','101801','101802','101803','60601')
            GROUP BY version,scene ORDER BY triggers DESC""")
        tables["scenes"].insert(2, "name", tables["scenes"]["scene"].map(lambda v: catalog["scenes"].get(v, {}).get("name", "未收录")))
        tables["scenes"]["show_rate_pct"] = [_percent(a,b) for a,b in zip(tables["scenes"]["shows"],tables["scenes"]["triggers"])]
        flow = """CASE WHEN scene IN ('1','2','4','5') THEN 'open_flow'
                       WHEN scene = '' THEN 'unknown_scene'
                       WHEN ad_type = '1' THEN 'regular_interstitial'
                       WHEN ad_type = '2' THEN 'native'
                       ELSE 'other' END"""
        primary_metrics = """COUNT(CASE WHEN event_id='40300' THEN 1 END) AS triggers,
                             COUNT(CASE WHEN event_id='40301' THEN 1 END) AS shows"""
        for name, dimensions in (("trigger_funnel", "version"), ("trigger_countries", "version,country"),
                                 ("trigger_hourly", f"strftime('%H',server_ts+({offset_seconds}),'unixepoch') AS hour")):
            group_columns = "hour" if name == "trigger_hourly" else dimensions
            frame = query(f"SELECT {dimensions}, {flow} AS flow, {primary_metrics} FROM day WHERE event_id IN ('40300','40301') GROUP BY {group_columns},flow")
            frame["show_rate_pct"] = [_percent(a,b) for a,b in zip(frame["shows"],frame["triggers"])]
            frame["trigger_minus_show"] = frame["triggers"] - frame["shows"]
            tables[name] = frame
        tables["trigger_overall"] = query(f"SELECT {flow} AS flow, {primary_metrics} FROM day WHERE event_id IN ('40300','40301') GROUP BY flow")
        tables["trigger_overall"]["show_rate_pct"] = [_percent(a,b) for a,b in zip(tables["trigger_overall"]["shows"],tables["trigger_overall"]["triggers"])]
        tables["scene_countries"] = query(f"SELECT version,scene,country,{primary_metrics} FROM day WHERE event_id IN ('40300','40301') AND scene != '' GROUP BY version,scene,country")
        tables["scene_countries"]["show_rate_pct"] = [_percent(a,b) for a,b in zip(tables["scene_countries"]["shows"],tables["scene_countries"]["triggers"])]
        tables["format_errors"] = query("""SELECT version,country,unit_id,ad_type,event_id,
            COUNT(*) AS events, COUNT(DISTINCT NULLIF(user_id,'')) AS users
            FROM day WHERE error_msg LIKE '%match format%' GROUP BY version,country,unit_id,ad_type,event_id""")
        ids = ",".join(f"'{eid}'" for eid in sorted(FAILURE_EVENTS))
        tables["failures"] = query(f"SELECT version,event_id,ad_type,scene,error_code,error_msg,type2,COUNT(*) AS events,COUNT(DISTINCT NULLIF(user_id,'')) AS users FROM day WHERE event_id IN ({ids}) GROUP BY version,event_id,ad_type,scene,error_code,error_msg,type2 ORDER BY events DESC")
        tables["failures"]["reason"] = [REASONS.get(t, "未知") if e == "40404" else catalog["events"].get(e, {}).get("name", "未收录") for e,t in zip(tables["failures"]["event_id"], tables["failures"]["type2"])]
        fills = query("SELECT version,unit_id,ad_type,time1 FROM day WHERE event_id='40201'")
        fills["seconds"] = pd.to_numeric(fills["time1"], errors="coerce")
        valid = fills[fills["seconds"].notna() & (fills["seconds"] >= 0)]
        latency = []
        for keys, group in valid.groupby(["version", "unit_id", "ad_type"], dropna=False):
            seconds = group["seconds"]
            latency.append(dict(zip(["version", "unit_id", "ad_type"], keys)) | {
                "valid_fills": len(group), "p50_seconds": seconds.quantile(.5), "p90_seconds": seconds.quantile(.9),
                "p95_seconds": seconds.quantile(.95), "over_10s": int((seconds > 10).sum()), "over_25s": int((seconds > 25).sum())})
        tables["latency"] = pd.DataFrame(latency, columns=["version","unit_id","ad_type","valid_fills","p50_seconds","p90_seconds","p95_seconds","over_10s","over_25s"])
        tables["fill_association"], tables["show_association"] = associate_fills(connection, bounds)
        if version:
            tables["fill_association"] = tables["fill_association"].query("version == @version")
            tables["show_association"] = tables["show_association"].query("version == @version")
        counts = {r.event_id: int(r.events) for r in tables["events"].itertuples()}
        quality_counts = Counter()
        for issues, in connection.execute("SELECT issues_json FROM events"):
            quality_counts.update(json.loads(issues))
        totals = connection.execute("SELECT COUNT(*), SUM(server_ts IS NULL) FROM events").fetchone()
        complete = bool(manifest and manifest.get("complete") is True)
        quality = {"date": date, "utc_offset_hours": utc_offset, "complete": complete,
                   "scope": manifest.get("scope", {}) if manifest else {}, "imported_rows": totals[0],
                   "day_rows": sum(counts.values()), "missing_server_time": totals[1] or 0,
                   "issues": dict(quality_counts), "latency_valid_rows": len(valid),
                   "latency_missing_or_invalid": len(fills) - len(valid),
                   "unknown_event_ids": sorted(set(counts) - set(catalog["events"])),
                   "source_baseline_matches": source.get("baseline_matches", False)}
        tables["quality"] = pd.DataFrame([{"item": k, "value": json.dumps(v, ensure_ascii=False) if isinstance(v,(dict,list)) else v} for k,v in quality.items()])
        tables["code_evidence"] = pd.DataFrame(source["facts"])
        focus_version = version or "1.2.0.1"
        tables["opportunities"], tables["opportunity_summary"], tables["scene7_timeline"] = opportunity_evidence(connection, focus_version, bounds)
        selected_users = []
        for frame in (tables["fill_association"].query("association == 'no_matching_show_observed'"),
                      tables["fill_association"].query("association == 'ambiguous_candidate'"), tables["fill_association"]):
            for user in frame["user_id"].drop_duplicates().head(4):
                if user and user not in selected_users:
                    selected_users.append(user)
        failure_users = query(f"SELECT DISTINCT user_id FROM day WHERE event_id IN ({ids}) AND user_id != '' LIMIT 4")
        selected_users = list(dict.fromkeys(selected_users + failure_users["user_id"].tolist()))[:16]
        timelines = []
        for user in selected_users:
            frame = pd.read_sql_query("SELECT row_no,user_id,version,event_id,server_time,client_time,unit_id,ad_type,scene,business_scene,type,type1,type2,time1,error_code,error_msg FROM events WHERE user_id=? ORDER BY event_ts,row_no", connection, params=[user])
            frame["event_name"] = frame["event_id"].map(lambda eid: catalog["events"].get(eid, {}).get("name", "未收录"))
            timelines.append(frame)
        tables["timelines"] = pd.concat(timelines, ignore_index=True) if timelines else pd.DataFrame(columns=["user_id", "event_id"])
        artifacts = {}
        with pd.ExcelWriter(output / "analysis.xlsx", engine="openpyxl") as writer:
            for name, frame in tables.items():
                safe_frame = frame.copy()
                for column in safe_frame.select_dtypes(include=["object", "string"]).columns:
                    safe_frame[column] = safe_frame[column].map(spreadsheet_cell)
                safe_frame.to_csv(output / f"{name}.csv", index=False, encoding="utf-8-sig")
                # CSVs remain complete even if a worksheet exceeds Excel's row limit.
                for start in range(0, max(1, len(frame)), 1_000_000):
                    sheet = name if start == 0 else f"{name[:24]}_{start // 1_000_000 + 1}"
                    safe = safe_frame.iloc[start:start + 1_000_000]
                    safe.to_excel(writer, sheet_name=sheet[:31], index=False)
                artifacts[name] = {"rows": len(frame), "sha256": hashlib.sha256((output / f"{name}.csv").read_bytes()).hexdigest()}
        findings = [
            {"category": "observed_show_failure", "events": counts.get("40302", 0), "denominator": "all 40302 events", "confidence": "explicit_event"},
            {"category": "observed_trigger_failure", "events": counts.get("40404", 0), "denominator": "all 40404 events", "confidence": "explicit_event"},
            {"category": "observed_restriction", "events": sum(counts.get(e,0) for e in ("101801","101802","101803","60601")), "denominator": "restriction events, not unique lost impressions", "confidence": "explicit_event"},
        ]
        for name, value in (("quality",quality), ("event_catalog",catalog), ("source_evidence",source),
                            ("summary",{"quality": quality, "event_counts": counts, "findings":findings, "artifacts": artifacts})):
            (output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        association_counts = tables["fill_association"]["association"].value_counts().to_dict()
        reconciled = complete and manifest.get("scope", {}).get("contract") == "team4-limit-reconciled-v1"
        completeness_text = "原始日志已与平台每个事件、版本分组逐项对账一致" if reconciled else "采集清单标记完整，仍需与平台汇总对账" if complete else "未证明全天完整，仅可描述当前样本，不能外推全天根因比例"
        text = f"""# Glow Burn 广告展示率诊断：{date}

## 数据口径与结论边界

- 完整性：{completeness_text}。
- 统计按服务端时间、UTC{utc_offset:+g}的自然日；用户时间线优先按客户端时间排序，同时保留两种时间。
- 导入 {totals[0]} 条，当日选中 {sum(counts.values())} 条；缺少服务端时间的记录不进入当日分母。
- 代码基线：`{source.get('branch')}` / `{source.get('commit')}`；日志版本与发布版本的映射需独立核实，不能由分支名替代。
- 请求、填充、展示为事件次数；不同广告位用户数不能相加当作DAU。下列比率为同日事件比率，不是广告实例转化率。
- 广告触发40300可能没有unit_id，开屏触发与实际展示广告类型也可能不同，因此场景统计与广告位统计分开。

## 主展示率：40301 / 40300

{_table(tables['trigger_overall'])}

{_table(tables['trigger_funnel'])}

主指标以场景触发40300为分母、实际曝光40301为分子。开屏场景1/2/4/5可能最终选择开屏素材或插页素材，统一按open_flow统计，避免用不同广告类型的分子和分母相除。分版本、国家、小时明细分别见trigger_funnel、trigger_countries、trigger_hourly。

## 辅助指标：填充利用情况

{_table(tables['placements'].head(30))}

## 场景触发与展示

{_table(tables['scenes'].head(30))}

## 明确上报的失败与限制

{_table(tables['failures'].head(30))}

失败次数不能直接等同于未消费填充数；同一次机会可能经历重试、限制和后续成功。App层提前返回可能没有线上失败事件，缺少40301不等于SDK展示失败。

## 普通插页机会追踪：{focus_version}

{_table(tables['opportunity_summary'])}

按同用户、版本、场景，在触发后120秒或下一次普通插页触发之前寻找曝光候选。没有流程ID，以上属于时间线证据；不能把窗口未匹配次数直接等同于触发数减曝光数。前10秒错误、No fill、晚到填充、约10秒进入详情页是可重叠的观察标签，不相加作为损耗分类。进入详情页后的新预加载不计入此前等待窗口。完整证据见opportunities.csv与scene7_timeline.csv。

### 场景7的国家分布：{focus_version}

{_table(tables['scene_countries'].query("version == @focus_version and scene == '7'").sort_values('triggers', ascending=False))}

### 广告格式错误（与插页No fill分别统计）

{_table(tables['format_errors'])}

这里仅统计错误原文包含match format的事件。40202与40406可能来自同一失败链路，不能将两者相加当作失败机会数；需核对远端下发广告位与实际请求格式。

## 填充耗时

{_table(tables['latency'].head(20))}

当前SDK填充回调通过getAdLoadedSeconds上报40201.time1，按秒解释。超过10秒是慢填充线索；预加载可能早于用户触发，不能直接归为10秒等待超时。

## 填充与展示关联

{_table([{'association':k,'fills':v} for k,v in association_counts.items()])}

关联范围为同用户、版本、广告位、广告类型；SDK初始化作为候选缓存边界。普通广告候选窗口1小时，开屏4小时，对应当前SDK缓存上限；此处从填充时间起算，是保守的候选范围。
只有明确的ad_instance_id一致才记verified_instance；unique_time_candidate仍只是时间候选。多候选不强行配对，no_matching_show_observed只代表当前数据未找到可匹配曝光，不能证明丢弃、过期或用户退出。跨日上下文不足与客户端时钟异常会降低关联可信度。

## 代码证据与待验证原因

{_table([{'事实':f['description'],'位置':f"{f['file']}:{f['line']}",'已核对':f['verified']} for f in source['facts']])}

优先验证：预加载库存未被使用；开屏优先策略导致插页未被选中；普通插页填充迟于等待窗口；App或SDK频控/归因拦截；生命周期和并发展示状态。需要日志时间线与这些分支共同支持后，才能把某项列为线上根因。

## 后续核验与建议

1. 采集器已按事件和版本对账；外部导入数据须自行核验完整性。40301/40201仅表示填充利用情况，不作为主展示率。
2. 先按failures.csv中的明确错误和场景排序，再查timelines.csv中对应用户；不要把不同事件类型的失败率相加。
3. 将填充来源场景50/51/52与后续实际展示场景对照，区分提前加载、没有业务触发和已有触发但未展示。
4. 若App层拦截缺少线上事件，建议增加带原因、场景、流程ID和缓存状态的诊断点；本轮不修改Android代码。
5. 字段不足、跨日上下文或真实配置缺失的结论保持未确认，不推算未经证实的收入提升。

完整明细见analysis.xlsx及同名CSV；事件原文可通过SQLite的row_no回溯。报告只包含观察和候选原因，最终业务归因需结合真实样本复核。
"""
        (output / "report.md").write_text(text, encoding="utf-8")
        return quality
    finally:
        connection.close()
