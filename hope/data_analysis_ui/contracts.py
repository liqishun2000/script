"""Verified per-report filter contracts and presentation metadata."""

from datetime import datetime, timedelta, timezone
import re

from hope.data_analysis.toolkit_analysis import ad_metrics, overview_metrics
from hope.data_analysis.toolkit_support import ratio
from . import native_overview as native


def field(key, label, target, *, advanced=False, options=None, hint="", single=False):
    return dict(key=key, label=label, target=target, advanced=advanced,
                options=options, hint=hint, single=single)


COUNTRIES = field("countries", "国家 / 地区", "countries", options="country", hint="输入国家代码，例如 US、IN")
VERSIONS = field("versions", "应用版本", "versions", options="versions", hint="例如 1.3.0.0")
SOURCES = field("sources", "投放来源", "adSources", options="adSource", hint="例如 google、organic")
USERS = field("user_types", "用户类型", "userTypes", advanced=True, options="userType")
EVENTS = field("event_ids", "事件 ID", "eventIds", options="events", hint="例如 10000、40300、40301")
CAMPAIGNS = [
    field("accounts", "广告账户 ID", "adAccounts", advanced=True),
    field("campaigns", "Campaign ID", "adCampaigns", advanced=True),
    field("ad_groups", "广告组 ID", "adGroups", advanced=True),
    field("channels", "渠道", "channels", advanced=True, options="channel"),
]

REPORTS = {
    "overview": {
        "title": "经营总览", "subtitle": "收入、成本与用户价值，放在一起看。", "eyebrow": "BUSINESS OVERVIEW",
        "path": "/local/religion/report/overview", "date_field": "eventDate",
        "default_groups": ["event_date"],
        "groups": {"event_date": "日期", "product_id": "产品", "country": "国家", "app_version_name": "版本",
                   "source": "投放来源", "account_id": "账户", "campaign_id": "Campaign", "ad_group_id": "广告组",
                   "channel": "渠道", "brand": "手机品牌"},
        "filters": [COUNTRIES, VERSIONS, SOURCES, *CAMPAIGNS,
                    field("brands", "手机品牌", "brands", advanced=True)],
        "cards": ["revenue", "calc_cost", "calc_profit", "calc_roas", "dnu", "calc_roi_d0"],
        "metrics": ["dau", "dnu", "revenue", "nuERevenue", "cumRevenue", "calc_cost", "adConversion", "calc_cpi",
                    "calc_dnu_cpi", "calc_profit", "calc_roas", "calc_roi_d0", "calc_cum_roi", "calc_roi_d3", "calc_roi_d7",
                    "calc_aipu", "calc_aipu_d0", "calc_rr_d1", "calc_rr_d3", "calc_rr_d7", "calc_ecpm", "calc_arpu_d0"],
        "chart": ["revenue", "calc_cost", "calc_profit", "dnu", "dau", "calc_roi_d0", "calc_roas"],
        "note": "ROI D0 = 新用户当日收入 ÷ 总成本；DAU 合计采用平台口径，不代表区间去重人数。",
    },
    "ad": {
        "title": "广告报表", "subtitle": "从请求到曝光，找到收入变化的环节。", "eyebrow": "AD MONETIZATION",
        "path": "/cat/religion/report/ad", "date_field": "dateTime", "default_groups": ["date", "ad_union"],
        "groups": {"date": "日期", "product": "产品", "operating_system": "系统", "ad_type": "广告类型",
                   "country": "国家", "ad_source": "广告来源", "app_version": "版本", "ad_union": "广告位",
                   "ad_union_type": "聚合平台", "ad_unit": "广告单元", "user_type": "新老用户"},
        "filters": [field("countries", "国家 / 地区", "country", options="country"),
                    field("versions", "应用版本", "appVersion", options="versions"),
                    field("sources", "广告来源", "adSource", options="adSource"),
                    field("ad_types", "广告类型", "adType", advanced=True, options="adType"),
                    field("placements", "广告位", "adUnion", advanced=True, options="placements"),
                    field("units", "广告单元", "adUnit", advanced=True, options="units"),
                    field("union_types", "聚合平台", "adUnionType", advanced=True, options="adUnionType"),
                    field("user_types", "用户类型", "userType", advanced=True, options="userType"),
                    field("systems", "系统", "operatingSystem", advanced=True, options="operatingSystem")],
        "cards": ["estEarning", "request", "matched", "impression", "calc_show_rate", "calc_ecpm"],
        "metrics": ["dau", "request", "matched", "calc_fill_rate", "impression", "calc_show_rate", "calc_aipu",
                    "click", "calc_ctr", "estEarning", "calc_ecpm"],
        "chart": ["estEarning", "impression", "request", "matched", "calc_ecpm", "calc_show_rate"],
        "note": "填充利用率（平台 Show Rate）= 曝光 ÷ 填充，与业务触发展示率 40301 ÷ 40300 是两种口径。",
    },
    "events": {
        "title": "事件汇总", "subtitle": "看看用户做了什么，发生了多少次。", "eyebrow": "USER EVENTS",
        "path": "/local/religion/report/event", "date_field": "eventDate", "default_groups": ["event_date", "event_id"],
        "groups": {"event_date": "日期", "event_id": "事件", "country": "国家", "app_version_name": "版本",
                   "source": "投放来源", "account_id": "账户", "campaign_id": "Campaign", "ad_group_id": "广告组",
                   "os_version_name": "系统版本", "brand": "品牌", "model": "型号", "ad_type": "广告类型",
                   "user_type": "新老用户", "ad_platform": "广告平台", "unit_id": "广告 ID", "channel": "渠道",
                   "mbr_type": "会员类型", "days": "Days", "param_value": "事件参数值"},
        "filters": [EVENTS, COUNTRIES, VERSIONS, SOURCES, USERS, *CAMPAIGNS,
                    field("os_versions", "系统版本", "osVersions", advanced=True, options="os_versions"),
                    field("brands", "手机品牌", "brands", advanced=True), field("models", "手机型号", "mobileModels", advanced=True),
                    field("ad_types", "广告类型", "adTypes", advanced=True, options="adType"),
                    field("ad_platforms", "广告平台", "adPlatforms", advanced=True, options="adPlatform"),
                    field("units", "广告 ID", "unitIds", advanced=True, options="local_units"),
                    field("member_types", "会员类型", "mbrTypes", advanced=True, options="mbrType"),
                    field("days", "Days", "days", advanced=True, options="days"),
                    field("event_param", "事件参数名", "eventParam", advanced=True, options="eventParam", single=True, hint="例如 scene、type1、error_code"),
                    field("param_values", "参数值", "paramValues", advanced=True, hint="多个值用英文逗号隔开")],
        "cards": ["eventCount", "userCount", "calc_events_per_user", "calc_event_revenue"],
        "metrics": ["eventName", "userCount", "eventCount", "calc_events_per_user", "calc_event_revenue", "calc_avg_duration"],
        "chart": ["eventCount", "userCount", "calc_events_per_user", "calc_event_revenue"],
        "note": "用户数使用平台当前分组口径，不相加成去重用户；事件打点不直接等同于前台使用。",
    },
    "logs": {
        "title": "用户日志", "subtitle": "沿着事件时间线，查看一次真实的使用过程。", "eyebrow": "EVENT EXPLORER",
        "path": "/local/religion/report/event/logs", "date_field": "eventDate", "default_groups": [], "groups": {},
        "filters": [field("user_ids", "用户 ID", "userIds", hint="输入 userPseudoId"), EVENTS, COUNTRIES, VERSIONS, USERS,
                    field("exclude_events", "排除事件 ID", "excludeEventIds", advanced=True),
                    field("os_versions", "系统版本", "osVersions", advanced=True),
                    field("brands", "手机品牌", "brands", advanced=True, options="brand"),
                    field("ad_types", "广告类型", "adTypes", advanced=True, options="adType"),
                    field("networks", "网络状态", "networkStates", advanced=True, hint="例如 wifi"),
                    field("sdk_versions", "SDK 版本", "sdkVersions", advanced=True)],
        "cards": [], "metrics": ["userPseudoId", "calc_server_time", "calc_client_time", "eventId", "eventName", "params",
                                   "country", "appVersionName", "brand", "model", "userType", "adType", "adPlatform", "unitId"],
        "chart": [], "note": "这是指定条数的日志查询，不代表整天全量。服务端时间与客户端时间均按平台时区展示。",
    },
}

REPORTS[native.KIND] = {
    "title": "Local Overview Report", "subtitle": "按日期、App 与投放维度，查看原平台 Main 完整指标。",
    "eyebrow": "LOCAL OVERVIEW · MAIN", "path": REPORTS["overview"]["path"], "date_field": "eventDate",
    "default_groups": ["event_date"],
    "groups": {"event_date": "Date", "product_id": "App", "country": "Country", "app_version_name": "Version",
               "brand": "Brand", "user_id": "Media Buy", "source": "Ad Source", "account_id": "Account",
               "campaign_id": "Campaign", "ad_group_id": "Ad Group", "channel": "Channel"},
    "filters": [COUNTRIES, VERSIONS, field("brands", "Brand", "brands"),
                field("buyers", "Media Buy", "userIds", options="buyers"), SOURCES,
                field("accounts", "Account", "adAccounts", options="accounts"),
                field("campaigns", "Campaign", "adCampaigns", options="campaigns"),
                field("ad_groups", "Ad Group", "adGroups", options="ad_groups"),
                field("channels", "Channel", "channels", options="channel")],
    "cards": [], "chart": [], "metrics": [c["key"] for c in native.MAIN],
    "note": "复选框控制分组，日期与所选值始终用于筛选。RR 为平台普通留存，IN-RR 为前台留存；Show All 切换上线包与全部包口径。",
}

GROUP_FIELDS = {
    "date": "dateTime", "event_date": "eventDate", "product": "productId", "product_id": "productId",
    "operating_system": "operatingSystem", "ad_type": "adType", "country": "country",
    "ad_source": "adSource", "source": "source", "app_version": "appVersion", "app_version_name": "appVersionName",
    "ad_union": "adUnionId", "ad_union_type": "adUnionType", "ad_unit": "adUnitId", "user_type": "userType",
    "account_id": "accountId", "campaign_id": "campaignId2", "ad_group_id": "adGroupId2", "channel": "channel",
    "brand": "brand", "model": "model", "event_id": "eventId", "os_version_name": "osVersionName", "user_id": "userId",
    "ad_platform": "adPlatform", "unit_id": "unitId", "mbr_type": "mbrType", "days": "days", "param_value": "params",
}

LABELS = {
    "dateTime": "日期", "eventDate": "日期", "productId": "产品", "country": "国家", "countryCode": "国家",
    "appVersion": "版本", "appVersionName": "版本", "operatingSystem": "系统", "adType": "广告类型",
    "adSource": "广告来源", "source": "投放来源", "adUnionId": "广告位", "adUnionType": "聚合平台",
    "adUnitId": "广告单元", "userType": "用户类型", "dau": "DAU", "dnu": "DNU", "request": "请求数",
    "matched": "填充数", "impression": "曝光数", "click": "点击数", "estEarning": "广告收入", "revenue": "收入",
    "nuERevenue": "新用户 D0 收入", "cumRevenue": "累计收入", "adConversion": "CDNU", "adsCost": "广告花费",
    "amount": "其他成本", "accountId": "广告账户", "campaignId2": "Campaign", "adGroupId2": "广告组",
    "channel": "渠道", "brand": "品牌", "model": "型号", "osVersionName": "系统版本", "eventId": "事件 ID",
    "eventName": "事件名称", "userCount": "用户数", "eventCount": "事件数", "params": "事件参数",
    "ecpm": "原始 ecpm", "useTime": "原始 useTime", "userPseudoId": "用户 ID", "appId": "App ID",
    "eventTime": "服务端时间戳", "clientTime": "客户端时间戳", "calc_server_time": "服务端时间",
    "calc_client_time": "客户端时间", "adPlatform": "广告平台", "unitId": "广告 ID", "networkState": "网络",
    "gaid": "GAID", "ipNew": "IP", "appPackageName": "应用包名", "mbrType": "会员类型", "days": "Days",
    "calc_cost": "总成本", "calc_profit": "利润", "calc_roas": "ROAS", "calc_roi_d0": "ROI D0",
    "calc_cum_roi": "累计 ROI", "calc_roi_d3": "ROI D3", "calc_roi_d7": "ROI D7",
    "calc_cpi": "CPI", "calc_dnu_cpi": "DNU CPI", "calc_aipu": "人均曝光", "calc_aipu_d0": "新用户人均曝光",
    "calc_arpu_d0": "新用户 ARPU D0", "calc_rr_d1": "留存 D1", "calc_rr_d3": "留存 D3", "calc_rr_d7": "留存 D7",
    "calc_fill_rate": "填充率", "calc_show_rate": "填充利用率", "calc_ctr": "CTR", "calc_ecpm": "eCPM",
    "calc_events_per_user": "人均事件数", "calc_event_revenue": "打点收入", "calc_avg_duration": "平均时长（平台口径）",
}

PERCENT = {"calc_roas", "calc_roi_d0", "calc_cum_roi", "calc_roi_d3", "calc_roi_d7", "calc_rr_d1",
           "calc_rr_d3", "calc_rr_d7", "calc_in_rr_d1", "calc_in_rr_d3", "calc_in_rr_d7", "calc_fill_rate", "calc_show_rate", "calc_ctr"}
MONEY = {"revenue", "estEarning", "nuERevenue", "cumRevenue", "adsCost", "amount", "calc_cost", "calc_profit",
         "calc_cpi", "calc_dnu_cpi", "calc_arpu_d0", "calc_event_revenue", "calc_ecpm"}
DECIMAL = {"calc_aipu", "calc_aipu_d0", "calc_events_per_user", "calc_avg_duration"}


class InputError(ValueError):
    pass


def normalize_request(body, utc_offset, product_ids, live_groups=None):
    if not isinstance(body, dict):
        raise InputError("查询内容必须是 JSON 对象。")
    if set(body) - {"report", "product_id", "product_ids", "start", "end", "groups", "filters", "limit", "mode"}:
        raise InputError("查询包含不支持的字段。")
    kind = body.get("report")
    if not isinstance(kind, str) or kind not in REPORTS:
        raise InputError("请选择有效的报表。")
    product = None
    products = []
    if kind == native.KIND:
        if "product_id" in body:
            raise InputError("原始概览请使用 product_ids 多选产品。")
        values = body.get("product_ids", [])
        if not isinstance(values, list) or len(values) > len(product_ids) or any(isinstance(v, bool) or not isinstance(v, (int, str)) or str(v) not in product_ids for v in values):
            raise InputError("产品必须是当前账号有权限的 ID 列表；留空表示全部。")
        products = list(dict.fromkeys(str(v) for v in values))
    else:
        if "product_ids" in body:
            raise InputError("该报表使用单个 product_id。")
        product = str(body.get("product_id", ""))
        if product not in product_ids:
            raise InputError("请选择有权限的产品。")
    try:
        start, end = (datetime.strptime(str(body[k]), "%Y-%m-%d").date() for k in ("start", "end"))
    except (KeyError, ValueError, TypeError):
        raise InputError("开始和结束日期必须为 YYYY-MM-DD。") from None
    today = datetime.now(timezone(timedelta(hours=utc_offset))).date()
    if start > end or end > today:
        raise InputError("日期范围无效，不能查询未来的平台日期。")
    spec = REPORTS[kind]
    groups = body.get("groups", spec["default_groups"])
    available = set(spec["groups"]) if live_groups is None else set(live_groups)
    if not isinstance(groups, list) or any(not isinstance(g, str) or g not in available for g in groups):
        raise InputError("包含该报表不支持的分组。")
    groups = list(dict.fromkeys(groups))
    filters = body.get("filters", {})
    allowed = {f["key"]: f for f in spec["filters"]}
    if not isinstance(filters, dict) or set(filters) - set(allowed):
        raise InputError("包含该报表不支持的筛选条件。")
    normalized = {}
    for key, value in filters.items():
        if allowed[key]["single"]:
            if not isinstance(value, str) or len(value) > 64 or (value and not re.fullmatch(r"[\w.-]+", value)):
                raise InputError("参数名只支持文字、数字、下划线、点和短横线。")
            if value and value != "none":
                normalized[key] = value
        else:
            if not isinstance(value, list) or len(value) > 200 or any(not isinstance(v, (str, int)) or isinstance(v, bool) or len(str(v)) > 512 for v in value):
                raise InputError("筛选项必须是最多 200 个值的列表。")
            values = list(dict.fromkeys(str(v).strip() for v in value if str(v).strip()))
            if key in {"event_ids", "exclude_events"} and any(not re.fullmatch(r"\d{1,12}", v) for v in values):
                raise InputError("事件 ID 必须是数字。")
            if key == "user_types" and any(v not in ("0", "1") for v in values):
                raise InputError("新用户为 0，老用户为 1。")
            if values:
                normalized[key] = values
    if ("param_values" in normalized or "param_value" in groups) and "event_param" not in normalized:
        raise InputError("筛选或分组参数值时，请同时填写事件参数名。")
    if kind == "logs":
        limit = body.get("limit", 1000)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10000:
            raise InputError("日志条数必须为 1 到 10,000 的整数。")
        mode = body.get("mode", "LATEST")
        if mode not in ("LATEST", "EARLIEST"):
            raise InputError("日志排序模式只支持最新或最早。")
    else:
        limit, mode = None, None
    result = dict(report=kind, start=start.isoformat(), end=end.isoformat(),
                  groups=groups, filters=normalized, limit=limit, mode=mode, partial=end == today)
    result["product_ids" if kind == native.KIND else "product_id"] = products if kind == native.KIND else product
    return result


def query_body(scope, *, groups=None):
    kind = scope["report"]
    groups = scope["groups"] if groups is None else groups
    products = scope["product_ids"] if kind == native.KIND else [scope["product_id"]]
    q = {"productIds": [int(p) for p in products], "startDate": scope["start"].replace("-", ""),
         "endDate": scope["end"].replace("-", "")}
    for f in REPORTS[kind]["filters"]:
        value = scope["filters"].get(f["key"], "" if f["single"] else [])
        if f["single"] and not value:
            continue
        if f["key"] in {"event_ids", "exclude_events"} or (kind == "logs" and f["key"] == "user_types"):
            value = [int(v) for v in value]
        q[f["target"]] = value
    if kind == "ad":
        q["visibles"] = groups
    elif kind == "logs":
        q.update(productIds=[scope["product_id"]], limit=str(scope["limit"]), sampleMode=scope["mode"], draw=1)
    else:
        q.update(group=groups, oss=[], devices=[], draw=1)
    return q


def number(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def enrich(kind, row, utc_offset, names, *, aggregate=False):
    result = dict(row)
    if kind == "ad":
        result.update({"calc_" + k: v for k, v in ad_metrics(row).items()})
    elif kind in ("overview", native.KIND):
        result.update({"calc_" + k: v for k, v in overview_metrics(row).items()})
        if row.get("adsCost") is None or row.get("amount") is None:
            for key in ("cost", "profit", "roas", "roi_d0"):
                result["calc_" + key] = None
        cost = result.get("calc_cost")
        result["calc_cum_roi"] = ratio(row.get("cumRevenue"), cost)
        result["calc_ecpm"] = ratio(row.get("revenue"), row.get("adShow"), 1000)
        for d in (1, 3, 7):
            retain = (row.get("retain") or {}).get(str(d), {})
            result[f"calc_rr_d{d}"] = ratio(retain.get("rate"), 100) if isinstance(retain, dict) else None
            result[f"calc_in_rr_d{d}"] = ratio(retain.get("innerRate"), 100) if isinstance(retain, dict) else None
        for d in (3, 7):
            result[f"calc_roi_d{d}"] = (ratio((row.get("retainRevenue") or {}).get(str(d)), (row.get("retainCost") or {}).get(str(d)))
                                          if aggregate else number((row.get("retainRoi") or {}).get(str(d))))
        if kind == native.KIND:
            result.update(native.extra_metrics(row, cost))
            for key, alternate in (("campaignId2", "campaignId"), ("adGroupId2", "adGroupId")):
                if result.get(key) in (None, "") and row.get(alternate) not in (None, ""):
                    result[key] = row[alternate]
    elif kind == "events":
        result.update(calc_events_per_user=ratio(row.get("eventCount"), row.get("userCount")),
                      calc_event_revenue=ratio(row.get("ecpm"), 1000),
                      calc_avg_duration=ratio(row.get("useTime"), row.get("eventCount")))
    elif kind == "logs":
        for source, target in (("eventTime", "calc_server_time"), ("clientTime", "calc_client_time")):
            raw = row.get(source)
            result[target] = None
            if isinstance(raw, (int, float)) and raw > 0:
                try:
                    result[target] = datetime.fromtimestamp(raw / 1000, timezone(timedelta(hours=utc_offset))).strftime("%Y-%m-%d %H:%M:%S")
                except (OverflowError, OSError, ValueError):
                    pass
    if kind in ("events", "logs") and row.get("eventId") is not None:
        result["eventName"] = names.get(str(row["eventId"]), str(row["eventId"]))
    return result


def columns_for(kind, rows, groups):
    if kind == native.KIND:
        return native.columns(rows, groups)
    group_fields = ["countryCode" if kind == "ad" and g == "country" else GROUP_FIELDS[g] for g in groups]
    primary = group_fields + REPORTS[kind]["metrics"]
    fields = list(dict.fromkeys(primary + [k for r in rows for k in r]))
    return [{"key": k, "label": LABELS.get(k, k), "format": "percent" if k in PERCENT else "money" if k in MONEY
             else "decimal" if k in DECIMAL else "auto", "visible": k in primary} for k in fields]
