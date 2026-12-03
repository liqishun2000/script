"""New-user ROI: reconcile platform cohorts before interpreting behavior or value."""

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from .analysis import _table, spreadsheet_cell
from .capture import aggregate_filters
from .collection import IncompleteCollection, verify_inputs, write_json
from .project import DEFAULT_APP_ID, ROOT, collect_source_evidence
from .platform import PlatformClient
from .storage import day_bounds, iter_records, normalize

DIMENSIONS = {
    "daily": ["event_date", "product_id"], "country": ["event_date", "country"],
    "version": ["event_date", "app_version_name"], "source": ["event_date", "source"],
    "campaign": ["event_date", "source", "campaign_id"],
}
BEHAVIORS = {
    "sdk_new": {"10000"}, "splash": {"100101"}, "splash_finished": {"100103"},
    "first_home": {"100104"}, "home": {"100112"}, "detail": {"100505", "100608"},
    "training_start": {"100602"}, "result_page": {"100606"},
    "health_interaction": {"100703", "100705", "100706"},
    "active_action": {"100501", "100502", "100507", "100601", "100602", "100603", "100605",
                      "100607", "100609", "100610", "100702", "100703", "100705", "100706",
                      "100708", "100710", "100712", "100801", "100803", "100804", "100805"},
    "ui_observed": {"100101", "100103", "100104", "100112", "100301", "100302", "100505",
                    "100608", "100606", "100701", "100704", "100707", "100709", "100711", "100802"},
}
SOURCE_EVENTS = sorted(set.union(*BEHAVIORS.values()) | {"40300", "40301", "40303", "40202", "40302"})


def ratio(a, b):
    return a / b if b else None


def overview_filters(date, dimensions):
    result = {"productIds": [1113], "group": dimensions,
              "startDate": date.replace("-", ""), "endDate": date.replace("-", "")}
    result.update({key: [] for key in ("oss", "countries", "versions", "brands", "devices", "userIds",
                                     "adSources", "adAccounts", "adCampaigns", "adGroups", "channels")})
    return result


def capture_roi(client, base, dates, utc_offset=-8):
    for date in dates:
        directory = Path(base) / date / "roi"
        client.fetch_logs(directory / "new_users", date, DEFAULT_APP_ID, utc_offset=utc_offset, user_type="0")
        for name, dimensions in DIMENSIONS.items():
            filters = overview_filters(date, dimensions)
            response = client.query("overview", filters)
            write_json(directory / f"overview_{name}.json", {"query": filters, "response": response})
        # Source filters are supported by event aggregates; logs reject them (HTTP 500).
        for source in ("MTG", "fb", "google", "organic"):
            filters = aggregate_filters(client, date, "1113", SOURCE_EVENTS)
            filters.update(userTypes=["0"], adSources=[source], group=["event_date", "event_id"])
            write_json(directory / f"events_source_{source}.json",
                       {"query": filters, "response": client.query("events", filters)})
        print(f"ROI inputs captured: {date}", flush=True)


def revenue_value(params):
    """SDK Entrrate emits eCPM units; Condrive divides the same value by 1000."""
    if str(params.get("type4", "")).upper() != "USD":
        return None
    try:
        value = Decimal(str(params["type3"])) / Decimal(1000)
        return float(value) if value.is_finite() and value >= 0 else None
    except (KeyError, InvalidOperation, ValueError):
        return None


def flow(row):
    if row["scene"] in {"1", "2", "4", "5"}:
        return "open_flow"
    if row["ad_type"] == "1":
        return "regular_interstitial"
    if row["ad_type"] == "2":
        return "native"
    return "unknown"


def summarize_overview(row, date, dimension):
    users = row.get("dnu", 0) or 0
    shows = row.get("nuAdShow", 0) or 0
    revenue = row.get("nuERevenue", 0) or 0
    cost = (row.get("adsCost", 0) or 0) + (row.get("amount", 0) or 0)
    exposed = row.get("adDnu", 0) or 0
    return {"date": date, "dimension": dimension, "country": row.get("country"),
            "version": row.get("appVersionName"), "source": row.get("source"),
            "campaign": row.get("campaignId"), "new_users": users, "shows": shows,
            "revenue": revenue, "cost": cost, "exposed_users": exposed,
            "sdk_new_users": row.get("installDnu"), "splash_users": row.get("innerDnu"),
            "paid_conversions": row.get("adConversion"),
            "roi_pct": ratio(revenue * 100, cost), "aipu": ratio(shows, users),
            "ecpm": ratio(revenue * 1000, shows), "cost_per_new_user": ratio(cost, users),
            "exposure_coverage_pct": ratio(exposed * 100, users),
            "shows_per_exposed_user": ratio(shows, exposed)}


def cohort_tables(records, date, utc_offset=-8):
    users, events, ads = defaultdict(list), [], defaultdict(list)
    start, end = day_bounds(date, utc_offset)
    for number, raw in enumerate(records, 1):
        row = normalize(raw, source_row=number, utc_offset=utc_offset)
        row["row_no"] = number
        if not row["user_id"] or row["server_ts"] is None or not start <= row["server_ts"] < end:
            raise IncompleteCollection("A new-user log lacks identity or is outside the requested day.")
        row["params"] = json.loads(row["params_json"])
        row["brand"], row["model"] = raw.get("brand", ""), raw.get("model", "")
        row["network"] = raw.get("networkState", "")
        users[row["user_id"]].append(row)
        events.append(row)
        if row["event_id"] in {"40300", "40301", "40303"}:
            ads[(row["version"], flow(row))].append(row)
    ledger = []
    zone = timezone(timedelta(hours=utc_offset))
    for user, rows in users.items():
        ordered = sorted(rows, key=lambda r: (r["server_ts"] or 0, r["row_no"]))
        ids = {r["event_id"] for r in rows}
        item = {"date": date, "user_id": user, "first_version": ordered[0]["version"],
                "country_first": ordered[0]["country"], "countries": ",".join(sorted({r["country"] for r in rows})),
                "brand": ordered[0]["brand"], "model": ordered[0]["model"],
                "first_server_hour": datetime.fromtimestamp(ordered[0]["server_ts"], zone).hour,
                "events": len(rows), "shows": sum(r["event_id"] == "40301" for r in rows),
                "triggers": sum(r["event_id"] == "40300" for r in rows)}
        item.update({name: bool(ids & eid) for name, eid in BEHAVIORS.items()})
        item["ui_observed"] |= item["active_action"]
        ui = [r for r in ordered if r["event_id"] in BEHAVIORS["ui_observed"] | BEHAVIORS["active_action"]]
        first_ui = ui[0]["server_ts"] if ui else None
        item["first_ui_hour"] = datetime.fromtimestamp(first_ui, zone).hour if first_ui is not None else -1
        item["first_hour_observable"] = first_ui is not None and first_ui + 3600 <= end
        first_hour = [r for r in rows if first_ui is not None and first_ui <= r["server_ts"] < first_ui + 3600]
        item["first_hour_active"] = any(r["event_id"] in BEHAVIORS["active_action"] for r in first_hour)
        item["first_hour_shows"] = sum(r["event_id"] == "40301" for r in first_hour)
        item["first_hour_training"] = any(r["event_id"] == "100602" for r in first_hour)
        paid = [r for r in rows if r["event_id"] == "40303"]
        amounts = [revenue_value(r["params"]) for r in paid]
        item.update(revenue_events=len(paid), revenue_missing=sum(v is None for v in amounts),
                    zero_revenue_events=sum(v == 0 for v in amounts),
                    event_revenue_usd=sum(v for v in amounts if v is not None),
                    format_error=any("match format" in r["error_msg"] for r in rows),
                    no_fill=any(r["error_msg"].lower() == "no fill." for r in rows),
                    homogeneous_device=any(r["brand"] == "alps" and r["model"] == "k85v1_64" for r in rows))
        item["depth"] = ("training_start" if item["training_start"] else "health_interaction" if item["health_interaction"]
                         else "other_active_action" if item["active_action"] else "content_view" if item["detail"] or item["result_page"]
                         else "home" if item["home"] else "other_ui" if item["ui_observed"] else "no_ui_observed")
        ledger.append(item)
    ad_rows = []
    for (version, kind), group in ads.items():
        trigger = sum(r["event_id"] == "40300" for r in group)
        shown = [r for r in group if r["event_id"] == "40301"]
        paid = [revenue_value(r["params"]) for r in group if r["event_id"] == "40303"]
        value = sum(v for v in paid if v is not None)
        ad_rows.append({"date": date, "version": version, "flow": kind, "triggers": trigger,
                       "shows": len(shown), "exposed_users": len({r["user_id"] for r in shown}),
                       "show_rate_pct": ratio(len(shown) * 100, trigger), "revenue_events": len(paid),
                       "missing_revenue": sum(v is None for v in paid), "event_revenue_usd": value,
                       "event_ecpm": ratio(value * 1000, len(shown))})
    event_rows = []
    for eid in sorted({r["event_id"] for r in events}):
        part = [r for r in events if r["event_id"] == eid]
        event_rows.append({"date": date, "event_id": eid, "events": len(part), "users": len({r["user_id"] for r in part})})
    user_columns = ["date","user_id","first_version","country_first","countries","brand","model","first_server_hour",
                    "events","shows","triggers",*BEHAVIORS,"first_ui_hour","first_hour_observable","first_hour_active",
                    "first_hour_shows","first_hour_training","revenue_events","revenue_missing","zero_revenue_events",
                    "event_revenue_usd","format_error","no_fill","homogeneous_device","depth"]
    ad_columns = ["date","version","flow","triggers","shows","exposed_users","show_rate_pct","revenue_events",
                  "missing_revenue","event_revenue_usd","event_ecpm"]
    return pd.DataFrame(ledger, columns=user_columns), pd.DataFrame(ad_rows, columns=ad_columns), pd.DataFrame(event_rows, columns=["date","event_id","events","users"])


def matched_comparisons(overview, main_date, dates):
    """Compare shared strata with main-day user weights; never average eCPMs."""
    result = []
    for dimension in ("country", "version", "source"):
        frame = overview[overview.dimension == dimension]
        main = frame[(frame.date == main_date) & (frame.new_users >= 5)]
        for date in dates:
            if date == main_date:
                continue
            other = frame[(frame.date == date) & (frame.new_users >= 5)]
            pairs = main.merge(other, on=dimension, suffixes=("_main", "_other"))
            if pairs.empty:
                continue
            weights = pairs.new_users_main / pairs.new_users_main.sum()
            def weighted(side, metric):
                return float((weights * pairs[metric + "_" + side] / pairs["new_users_" + side]).sum())
            for side in ("main", "other"):
                shows, revenue, cost = [weighted(side, m) for m in ("shows", "revenue", "cost")]
                result.append({"dimension": dimension, "comparison": date, "side": side,
                               "shared_groups": len(pairs), "covered_main_users": int(pairs.new_users_main.sum()),
                               "aipu": shows, "ecpm": ratio(revenue * 1000, shows),
                               "cost_per_user": cost, "roi_pct": ratio(revenue * 100, cost)})
    return pd.DataFrame(result)


def sensitivity(main, comparison):
    result = []
    for factor in ("aipu", "ecpm", "cost_per_new_user"):
        values = {k: main[k] for k in ("aipu", "ecpm", "cost_per_new_user")}
        values[factor] = comparison[factor]
        estimate = (values["aipu"] * values["ecpm"] / (10 * values["cost_per_new_user"])
                    if all(v is not None for v in values.values()) and values["cost_per_new_user"] > 0 else None)
        result.append({"comparison": comparison["date"], "replaced_factor": factor,
                       "actual_roi_pct": main["roi_pct"], "scenario_roi_pct": estimate})
    return result


def analyze_roi(base, dates, output, code_dir, utc_offset=-8):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    all_users, all_ads, all_events, overview, audit, source_events, scenarios = [], [], [], [], [], [], []
    for date in dates:
        directory = Path(base) / date / "roi"
        paths, manifest = verify_inputs(directory / "new_users")
        if not manifest.get("complete") or manifest["scope"].get("user_type") != "0" or manifest["scope"].get("date") != date or manifest["scope"].get("utc_offset") != utc_offset:
            raise IncompleteCollection("ROI requires a complete, server-filtered new-user capture for the requested day/timezone.")
        records = [row for path in paths for _, row in iter_records(path)]
        if len(records) != manifest["records"]:
            raise IncompleteCollection("ROI input row count differs from the capture manifest.")
        users, ads, events = cohort_tables(records, date, utc_offset)
        all_users.append(users); all_ads.append(ads); all_events.append(events)
        daily = None
        for dimension in DIMENSIONS:
            payload = json.loads((directory / f"overview_{dimension}.json").read_text(encoding="utf-8"))
            expected_query = overview_filters(date, DIMENSIONS[dimension])
            if payload["query"] != expected_query:
                raise IncompleteCollection("Cached overview query scope differs from the requested analysis.")
            rows = [summarize_overview(r, date, dimension) for r in payload["response"]["aaData"] if r.get("eventDate") == int(date.replace("-", ""))]
            overview.extend(rows)
            if dimension == "daily":
                if len(rows) != 1:
                    raise IncompleteCollection("Expected one overview total for the day.")
                daily = rows[0]
            for metric in ("new_users", "shows", "revenue", "cost"):
                value = sum(r[metric] for r in rows)
                audit.append({"date": date, "source": "overview_" + dimension, "metric": metric,
                              "value": value, "daily_value": daily[metric], "difference": value - daily[metric]})
        for metric, value in {"new_users": len(users), "shows": int(users.shows.sum()),
                              "revenue": float(users.event_revenue_usd.sum()),
                              "sdk_new_users": int(users.sdk_new.sum()), "exposed_users": int((users.shows > 0).sum())}.items():
            audit.append({"date": date, "source": "filtered_logs", "metric": metric,
                          "value": value, "daily_value": daily[metric], "difference": value - daily[metric]})
        for source in ("MTG", "fb", "google", "organic"):
            payload = json.loads((directory / f"events_source_{source}.json").read_text(encoding="utf-8"))
            expected = aggregate_filters(PlatformClient, date, "1113", SOURCE_EVENTS)
            expected.update(userTypes=["0"], adSources=[source], group=["event_date", "event_id"])
            if payload["query"] != expected:
                raise IncompleteCollection("Source event cache has the wrong cohort.")
            for row in payload["response"]["aaData"]:
                if row.get("eventId") is not None:
                    source_events.append({"date": date, "source": source, "event_id": str(row["eventId"]),
                                          "users": row["userCount"], "events": row["eventCount"]})
    tables = {"users": pd.concat(all_users, ignore_index=True), "ads": pd.concat(all_ads, ignore_index=True),
              "events": pd.concat(all_events, ignore_index=True), "overview": pd.DataFrame(overview),
              "reconciliation": pd.DataFrame(audit), "source_events": pd.DataFrame(source_events)}
    daily = tables["overview"].query("dimension == 'daily'")
    main = daily[daily.date == dates[0]].iloc[0].to_dict()
    for row in daily.to_dict("records"):
        if row["date"] != dates[0]:
            scenarios.extend(sensitivity(main, row))
    tables["sensitivity"] = pd.DataFrame(scenarios)
    tables["matched_comparison"] = matched_comparisons(tables["overview"], dates[0], dates)
    groups = []
    for dimension in ("date", "depth", "country_first", "first_version", "first_server_hour", "first_ui_hour", "homogeneous_device"):
        keys = ["date"] if dimension == "date" else ["date", dimension]
        for key, group in tables["users"].groupby(keys, dropna=False):
            key = key if isinstance(key, tuple) else (key,)
            groups.append({"date": key[0], "dimension": dimension, "value": key[-1], "users": len(group),
                           "no_ui": int((~group.ui_observed).sum()), "active_users": int(group.active_action.sum()),
                           "home_users": int(group.home.sum()), "training_users": int(group.training_start.sum()),
                           "exposed_users": int((group.shows > 0).sum()), "shows": int(group.shows.sum()),
                           "event_revenue_usd": float(group.event_revenue_usd.sum())})
    tables["behavior_groups"] = pd.DataFrame(groups)
    hour_rows = []
    observed = tables["users"][tables["users"].first_hour_observable == True]
    for key, group in observed.groupby(["date", "first_ui_hour"]):
        hour_rows.append({"date": key[0], "first_ui_hour": key[1], "users": len(group),
                          "active_users_in_first_hour": int(group.first_hour_active.sum()),
                          "training_users_in_first_hour": int(group.first_hour_training.sum()),
                          "shows_in_first_hour": int(group.first_hour_shows.sum())})
    tables["first_hour"] = pd.DataFrame(hour_rows)
    artifacts = {}
    with pd.ExcelWriter(output / "roi.xlsx", engine="openpyxl") as writer:
        for name, frame in tables.items():
            safe = frame.copy()
            for column in safe.select_dtypes(include=["object", "string"]).columns:
                safe[column] = safe[column].map(spreadsheet_cell)
            safe.to_csv(output / f"{name}.csv", index=False, encoding="utf-8-sig")
            safe.to_excel(writer, sheet_name=name, index=False)
            artifacts[name] = {"rows": len(frame), "sha256": hashlib.sha256((output / f"{name}.csv").read_bytes()).hexdigest()}
    write_json(output / "summary.json", {"date": dates[0], "dates": dates, "utc_offset": utc_offset,
                                        "artifacts": artifacts, "source": collect_source_evidence(code_dir),
                                        "input_snapshots": [{"file": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                                             "modified_utc": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
                                                            for date in dates for path in sorted((Path(base) / date / "roi").rglob("*.json"))]})
    main_users = tables["users"][tables["users"].date == dates[0]]
    behavior = tables["behavior_groups"].query("dimension == 'date'")
    source = tables["overview"].query("dimension == 'source'")
    report = f"""# 新用户 ROI D0 分析：{dates[0]}

## 总览口径

{_table(daily[['date','new_users','exposed_users','shows','revenue','cost','roi_pct','aipu','ecpm','cost_per_new_user']])}

ROI = 新用户收入 / 成本；亦等于 AIPU × eCPM / (1000 × 每新用户成本)。对照是各自自然日 D0，不是滚动24小时。

## 行为覆盖（服务端筛选新用户的日志）

{_table(behavior)}

主日期逐人覆盖 {len(main_users)} 人；未观察到页面/主动行为 {int((~main_users.ui_observed).sum())} 人，零曝光 {int((main_users.shows == 0).sum())} 人。
后台保活、通知到达和预加载不算主动使用。未观察到事件不等于已证明用户退出；不以首末日志差冒充时长。
训练结果页100606只证明到达页面，不证明完成整次训练；可由提前结束或其他导航进入，不强制组成单一路径漏斗。

## 投放来源

{_table(source[['date','source','new_users','exposed_users','shows','revenue','cost','roi_pct','aipu','ecpm','cost_per_new_user']])}

各来源行为详见source_events.csv，用户数不可跨事件相加；原始日志接口不支持adSources筛选，未将归因来源强行分配给单个用户。

## 广告流程与版本

{_table(tables['ads'])}

事件收入来自40303.type3 / 1000，币种必须为USD：已核实当前SDK Entrrate记录的是eCPM尺度，Condrive才转换为货币金额。
缺失/不支持币种与明确零值分列；无广告实例ID，不自动删除同秒相似回调。事件收入与概览收入分别使用，不能交叉混算。

## 数据对账差异

{_table(tables['reconciliation'].query('difference != 0'))}

总览和分组接口的曝光、收入、成本可能不守恒；这里只记录差额，不推断后台调整算法。版本用户可能跨版本重复。
日志国家可在同一用户内变化；逐人表按首条服务端日志国家分组，同时保留国家集合，不等同于平台归因国家。

## 单因素敏感性分析

{_table(tables['sensitivity'])}

每行仅将一个因素替换为对照日值，其他保持主日期水平；这是算术场景，不是可相加的因果贡献或收入承诺。
分国家、版本、小时及设备的行为分组见behavior_groups.csv；投放活动明细见overview.csv的campaign行。

## 同类分组与可观察时间控制

{_table(tables['matched_comparison'])}

分别在国家、版本、来源维度选择两天均至少5位新用户的共同组，固定主日期用户权重比较。eCPM由加权收入与曝光重算，不能平均各组eCPM。
这是各维度独立控制，不是国家与版本的联合因果控制；分组接口与总览不守恒，结果仅适用于列出的覆盖人群。
first_hour.csv仅纳入首次页面/主动行为距日末至少1小时的人，比较此后1小时的主动行为与曝光；使用服务端接收时间，受上传延迟影响，不代表实际前台时长。

## 范围与证据

自然日UTC{utc_offset:+g}，全国家、全版本。每个日期的新用户日志均与独立事件/版本分组对账完整，原文及查询参数保留在data中。
用户级文件仅存本地被Git忽略的输出目录。源码只读，代码位置及提交记录见summary.json；人工复核解读见diagnosis.md（若已生成）。
"""
    (output / "report.md").write_text(report, encoding="utf-8")
    print(f"ROI report: {output / 'report.md'}", flush=True)
    return tables


def run_roi(args):
    from .platform import PlatformClient
    dates = list(dict.fromkeys([args.date] + args.compare_dates))
    base = args.data_dir or ROOT / "data" / args.project
    output = args.output or ROOT / "output" / args.project / args.date / "roi"
    if args.version or args.input or args.app_id != DEFAULT_APP_ID:
        raise ValueError("ROI uses the complete Glow Burn cohort; use its version breakdown instead of a filter.")
    if not args.offline:
        client = PlatformClient()
        try:
            capture_roi(client, base, dates, args.utc_offset)
        finally:
            client.close()
    return analyze_roi(base, dates, output, args.code_dir, args.utc_offset)
