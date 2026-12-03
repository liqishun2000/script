"""In-memory platform session, serialized jobs, and report normalization."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import csv
import io
import json
import logging
import math
import re
import threading
from uuid import uuid4

import requests
from bs4 import BeautifulSoup

from hope.data_analysis.collection import IncompleteCollection
from hope.data_analysis.platform import (
    CredentialsRequired, LoginRejected, PermissionDenied, PlatformError, SessionExpired, VerificationRequired,
)
from hope.data_analysis.toolkit_analysis import METRICS
from hope.data_analysis.toolkit_support import ReportClient, clean_name, report_rows, verify_response_size

from .contracts import GROUP_FIELDS, LABELS, REPORTS, InputError, columns_for, enrich, normalize_request, query_body
from . import native_overview as native

BASE_URL = "https://data.hopemobi.com"
CATALOGS = {
    "versions": "all-version", "events": "local-event-name", "os_versions": "local-os-version",
    "placements": "placement", "units": "ad-unit", "local_units": "local-ad-unit",
}
log = logging.getLogger(__name__)


class BusyError(RuntimeError):
    pass


class UnsupportedGrouping(PlatformError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def public_error(exc):
    """Never return upstream HTML, login payloads, cookies, or exception reprs."""
    if isinstance(exc, CredentialsRequired):
        return {"code": "CREDENTIALS_REQUIRED", "message": "请在 hope/data_analysis/config_local.py 顶部填写 USERNAME 和 PASSWORD，保存后点击重新连接。"}
    if isinstance(exc, VerificationRequired):
        return {"code": "VERIFICATION_REQUIRED", "message": "平台要求验证码或额外登录验证，本次查询已停止。本地 UI 当前不处理验证码，请联系平台管理员确认接口登录方式。"}
    if isinstance(exc, PermissionDenied):
        return {"code": "PERMISSION_DENIED", "message": "当前账号没有访问这项数据的权限。请确认产品与报表授权。"}
    if isinstance(exc, LoginRejected):
        return {"code": "LOGIN_FAILED", "message": "平台拒绝登录。请检查本机账号配置及平台登录要求；账号密码不会显示在界面中。"}
    if isinstance(exc, SessionExpired):
        return {"code": "SESSION_EXPIRED", "message": "平台会话已过期，重新登录后仍未恢复。请稍后点击重新连接。"}
    if isinstance(exc, UnsupportedGrouping):
        return {"code": "UNSUPPORTED_GROUPING", "message": "平台在相同筛选下有日汇总数据，却没有返回所选分组的明细。该分组可能不受支持，请减少分组后重试。"}
    if isinstance(exc, InputError):
        return {"code": "INVALID_QUERY", "message": str(exc)}
    if isinstance(exc, requests.Timeout):
        return {"code": "TIMEOUT", "message": "平台响应超时。请缩小日期范围或减少分组后重新查询。"}
    if isinstance(exc, requests.ConnectionError):
        return {"code": "NETWORK_ERROR", "message": "无法连接数据平台，请检查网络后重试。"}
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        if status == 403:
            return public_error(PermissionDenied())
        return {"code": "UPSTREAM_ERROR", "message": f"平台查询返回 HTTP {status or '错误'}。该筛选或分组可能暂不支持，请缩小范围或调整分组。"}
    if isinstance(exc, IncompleteCollection):
        return {"code": "INCOMPLETE_RESULT", "message": "平台返回的数据存在截断，不能作为完整汇总。请缩小查询范围。"}
    if isinstance(exc, PlatformError):
        return {"code": "PLATFORM_ERROR", "message": "平台返回了无法识别的数据或不支持该查询。请检查筛选与分组，必要时重新连接。"}
    return {"code": "INTERNAL_ERROR", "message": "查询未完成。请重试；若持续出现，请查看终端中的错误类型。"}


def select_options(soup, selector):
    return [{"value": str(o.get("value")), "label": clean_name(o.get_text(" ", strip=True))}
            for o in soup.select(f"#{selector} option[value]") if o.get("value") not in ("", "none")]


def belongs_to(row, product_id):
    ids = row.get("appIds") or []
    if not isinstance(ids, list):
        ids = [ids]
    ids = {str(v) for v in [row.get("appId"), *ids] if v is not None}
    return str(product_id) in ids or not ids or ids <= {"0", "-1"}


def catalog_options(rows, key, product_id):
    result = {}
    for row in rows:
        if not belongs_to(row, product_id):
            continue
        if key == "placements":
            value, label = row.get("id"), row.get("displayName")
        elif key == "units":
            # Ad Report accepts the numeric local unit ID; SDK unit strings are labels.
            value, label = row.get("fieldName"), row.get("title") or row.get("fieldValue")
        elif key == "local_units":
            value, label = row.get("fieldValue"), row.get("fieldName")
        elif key == "events":
            value, label = row.get("fieldValue"), row.get("description") or row.get("title") or row.get("fieldValue")
        else:
            value, label = row.get("fieldValue"), row.get("fieldValue")
        if value is None or str(value) == "":
            continue
        value = str(value)
        label = clean_name(label or value)
        result[value] = {"value": value, "label": label if label == value else f"{label} · {value}"}
    return list(result.values())


def option_values(value):
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, list):
                value = decoded
        except ValueError:
            pass
    return [str(v).strip() for v in (value if isinstance(value, list) else str(value).split(",")) if str(v).strip()]


def campaign_options(rows, key, visible_products):
    options = []
    for row in rows:
        products = option_values(row.get("appIds"))
        if products and not set(products).intersection(visible_products):
            continue
        value = row.get("fieldName") if key == "campaigns" else row.get("fieldValue")
        name = row.get("fieldValue") if key == "campaigns" else row.get("fieldName")
        if value is None or str(value) == "":
            continue
        parents = dict(product_ids=products, buyers=option_values(row.get("userId")), sources=option_values(row.get("parents")))
        if key in ("campaigns", "ad_groups"):
            parents["accounts"] = option_values(row.get("title"))
        if key == "ad_groups":
            parents["campaigns"] = option_values(row.get("description"))
        options.append(dict(value=str(value), label=clean_name(f"{name or value} ({value})"), parents=parents))
    return options


def group_field(kind, group):
    return "countryCode" if kind == "ad" and group == "country" else GROUP_FIELDS[group]


def is_total(kind, row, groups):
    if row.get("total") is True:
        return True
    date_group = "date" if kind == "ad" else "event_date"
    date_value = row.get(REPORTS[kind]["date_field"])
    if date_group in groups:
        return date_value in (None, "", 0, "0", "Total", "total")
    if not groups:
        return True
    # Without date grouping, dimension values distinguish detail rows from total.
    return all(row.get(group_field(kind, g)) in (None, "") or
               (g in ("event_id", "product", "product_id") and row.get(group_field(kind, g)) in (0, "0"))
               for g in groups)


def split_rows(kind, rows, groups):
    if kind == "logs":
        return list(rows), None
    if kind == "overview" and any(r.get("rowShow") in ("total", "onTotal", "show", "hide") for r in rows):
        return native.view(rows, groups, "all")
    details, totals = [], []
    for row in rows:
        (totals if is_total(kind, row, groups) else details).append(row)
    if len(totals) > 1:
        raise PlatformError("Ambiguous aggregate rows.")
    for group in groups:
        field = group_field(kind, group)
        if details and not any(field in row for row in details):
            raise PlatformError("A requested dimension is absent from the platform response.")
    return details, totals[0] if totals else None


def safe_json(value):
    """Normalize non-finite numbers to null for strict browser JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): safe_json(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe_json(v) for v in value]
    return value


class DataService:
    """All requests.Session operations run on one worker; nothing is persisted."""

    def __init__(self, client_factory=ReportClient):
        self.client_factory = client_factory
        self.client = None
        self.metadata = None
        self.options = {}
        self.catalogs = {}
        self.product_options = {}
        self.original_options = None
        self.jobs = OrderedDict()
        self.active = None
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hope-reports")
        self.connection_status = "disconnected"

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        if self.client:
            self.client.close()

    def state(self):
        with self.lock:
            return {"connection": self.connection_status, "active_job": self.active}

    def public_metadata(self):
        with self.lock:
            if self.metadata:
                today = datetime.now(timezone(timedelta(hours=self.metadata["utc_offset"]))).date()
                self.metadata.update(platform_today=today.isoformat(), yesterday=(today-timedelta(days=1)).isoformat(),
                                     default_start=(today-timedelta(days=7)).isoformat())
            return {"metadata": deepcopy(self.metadata), **self.state()}

    def submit(self, action, body=None):
        with self.lock:
            if self.active:
                raise BusyError("已有查询正在进行，请等待完成。")
            job_id = uuid4().hex
            job = {"id": job_id, "action": action, "status": "running", "stage": "准备查询…", "started_at": now()}
            self.jobs[job_id] = job
            self.active = job_id
            # Only a small, bounded working set exists for pagination / export.
            while len(self.jobs) > 12:
                self.jobs.popitem(last=False)
            self.executor.submit(self._work, job_id, action, deepcopy(body))
            return {k: v for k, v in job.items() if k != "result"}

    def _stage(self, job_id, text):
        with self.lock:
            self.jobs[job_id]["stage"] = text

    def _work(self, job_id, action, body):
        try:
            if action == "connect":
                self._stage(job_id, "正在登录并读取报表配置…")
                result = self._connect()
            else:
                if self.metadata is None or self.connection_status != "connected":
                    self._stage(job_id, "正在连接数据平台…")
                    self._connect()
                for attempt in range(2):
                    try:
                        if action == "options":
                            self._stage(job_id, "正在读取该产品的版本与事件选项…")
                            if (body or {}).get("report") == native.KIND:
                                result = self._original_metadata((body or {}).get("product_ids", []))
                            else:
                                result = self._product_metadata(str((body or {}).get("product_id", "")))
                        elif action == "query":
                            result = self._query(body, lambda stage: self._stage(job_id, stage))
                        else:
                            raise InputError("不支持的操作。")
                        break
                    except SessionExpired:
                        self.connection_status = "disconnected"
                        if attempt:
                            raise
                        self._stage(job_id, "会话已过期，正在重新登录（仅一次）…")
                        self._connect()
            with self.lock:
                self.jobs[job_id].update(status="done", stage="查询完成", finished_at=now(), result=safe_json(result))
        except Exception as exc:
            if isinstance(exc, (CredentialsRequired, VerificationRequired, LoginRejected, SessionExpired)):
                self.connection_status = "verification" if isinstance(exc, VerificationRequired) else "disconnected"
            log.warning("UI job failed: %s", type(exc).__name__)
            with self.lock:
                self.jobs[job_id].update(status="error", stage="查询未完成", finished_at=now(), error=public_error(exc))
        finally:
            with self.lock:
                self.active = None

    def job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            value = {k: v for k, v in job.items() if k != "result"}
            if job.get("status") == "done":
                result = job["result"]
                if job["action"] == "query":
                    value["result"] = {k: v for k, v in result.items() if k not in ("rows", "raw", "views")}
                else:
                    value["result"] = result
            return value

    def result(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job["status"] != "done" or job["action"] != "query":
                raise KeyError(job_id)
            return job["result"]

    def _connect(self):
        if self.client:
            self.client.close()
        # Reload only the two local constants, supporting edits while the UI runs.
        # runpy keeps credentials out of import caches and never exports them.
        import runpy
        from hope.data_analysis.platform import CONFIG_PATH
        credentials = runpy.run_path(str(CONFIG_PATH)) if CONFIG_PATH.is_file() else {}
        self.client = self.client_factory(username=credentials.get("USERNAME", ""), password=credentials.get("PASSWORD", ""))
        self.connection_status = "connecting"
        page = self.client.login()
        soup = BeautifulSoup(page.text, "html.parser")
        products = [{"id": o["value"], "name": clean_name(o.get_text())} for o in soup.select("#appId option[value]") if o["value"].isdigit()]
        match = re.search(r'var\s+timeZone\s*=\s*["\'](-?\d+)["\']', page.text)
        if not products or not match:
            raise PlatformError("The platform product list or timezone could not be verified.")
        offset = int(match.group(1))
        today = datetime.now(timezone(timedelta(hours=offset))).date()
        reports = {}
        self.options, self.catalogs, self.product_options = {}, {}, {}
        self.original_options = None
        pages = {}
        for kind, spec in REPORTS.items():
            if spec["path"] not in pages:
                pages[spec["path"]] = soup if kind == "logs" else BeautifulSoup(self.client._get(BASE_URL + spec["path"]).text, "html.parser")
            parsed = pages[spec["path"]]
            live = {t.get("value", "").removeprefix("c_") for t in parsed.select("input[name=groups][value]")}
            groups = {k: v for k, v in spec["groups"].items() if k in live}
            self.options[kind] = {key: select_options(parsed, key) for key in
                                  {f["options"] for f in spec["filters"] if f["options"] and f["options"] not in CATALOGS}}
            if kind == native.KIND:
                self.options[kind]["buyers"] = select_options(parsed, "userId")
            # Hidden owner selectors on Overview are deliberately never exposed.
            if kind in ("events", "logs", "ad"):
                self.options[kind]["userType"] = [{"value": "0", "label": "新用户"}, {"value": "1", "label": "老用户"}]
            reports[kind] = {k: deepcopy(spec[k]) for k in ("title", "subtitle", "eyebrow", "filters", "cards", "chart", "note")}
            reports[kind].update(groups=groups, default_groups=[g for g in spec["default_groups"] if g in groups])
        self.metadata = dict(products=products, utc_offset=offset, platform_today=today.isoformat(),
                             yesterday=(today-timedelta(days=1)).isoformat(), default_start=(today-timedelta(days=7)).isoformat(),
                             reports=reports, labels=LABELS, connected_at=now())
        self.connection_status = "connected"
        return self.metadata

    def _product_metadata(self, product_id):
        if product_id not in {p["id"] for p in self.metadata["products"]}:
            raise InputError("请选择有效产品。")
        if product_id in self.product_options:
            return self.product_options[product_id]
        dynamic, warnings = {}, []
        for key, suffix in CATALOGS.items():
            if key not in self.catalogs:
                try:
                    payload = self.client._get(BASE_URL + "/cat/religion/attribute/filter/" + suffix).json()
                    self.catalogs[key] = verify_response_size(payload)
                except (PermissionDenied, requests.HTTPError, ValueError, PlatformError) as exc:
                    if isinstance(exc, (SessionExpired, VerificationRequired)):
                        raise
                    # Query values may still be entered explicitly; do not lie about coverage.
                    warnings.append(f"{key} 选项目录暂不可用，可手动填写 ID 或版本。")
                    continue
            dynamic[key] = catalog_options(self.catalogs[key], key, product_id)
        options = deepcopy(self.options)
        for kind in REPORTS:
            for key in {f["options"] for f in REPORTS[kind]["filters"] if f["options"] in CATALOGS}:
                options[kind][key] = dynamic.get(key, [])
        names = {o["value"]: o["label"] for o in dynamic.get("events", [])}
        result = dict(product_id=product_id, options=options, warnings=warnings, event_names=names)
        self.product_options[product_id] = result
        return result

    def _original_metadata(self, products):
        allowed = {p["id"] for p in self.metadata["products"]}
        if not isinstance(products, list) or any(isinstance(p, bool) or not isinstance(p, (int, str)) or str(p) not in allowed for p in products):
            raise InputError("请选择当前账号有权限的 App。")
        selected = {str(p) for p in products}
        if self.original_options is None:
            options = deepcopy(self.options[native.KIND])
            warnings = []
            options["products"] = [{"value": p["id"], "label": f"{p['name']} · {p['id']}"} for p in self.metadata["products"]]
            try:
                if "versions" not in self.catalogs:
                    self.catalogs["versions"] = verify_response_size(self.client._get(BASE_URL + "/cat/religion/attribute/filter/all-version").json())
                options["versions"] = [dict(value=str(r["fieldValue"]), label=str(r["fieldValue"]),
                                            parents={"product_ids": option_values(r.get("appIds")) or option_values(r.get("appId"))})
                                       for r in self.catalogs["versions"] if r.get("fieldValue") is not None and
                                       (not (option_values(r.get("appIds")) or option_values(r.get("appId"))) or
                                        any(belongs_to(r, p) for p in allowed))]
            except (ValueError, PlatformError, requests.RequestException) as exc:
                if isinstance(exc, (SessionExpired, VerificationRequired)):
                    raise
                options["versions"] = []
                warnings.append("版本目录暂不可用，可直接输入版本。")
            for key, suffix in (("accounts", "adAccount"), ("campaigns", "adCampaign"), ("ad_groups", "adGroup")):
                try:
                    rows = verify_response_size(self.client._get(BASE_URL + "/cat/religion/attribute/campaign/" + suffix).json())
                    options[key] = campaign_options(rows, key, allowed)
                except (ValueError, PlatformError, requests.RequestException) as exc:
                    if isinstance(exc, (SessionExpired, VerificationRequired)):
                        raise
                    options[key] = []
                    warnings.append(f"{key} 目录暂不可用，可直接填写 ID。")
            self.original_options = dict(options={native.KIND: options}, warnings=warnings, event_names={})
        result = deepcopy(self.original_options)
        if selected:
            for key, values in result["options"][native.KIND].items():
                if key != "products":
                    result["options"][native.KIND][key] = [o for o in values if not o.get("parents", {}).get("product_ids") or selected.intersection(o["parents"]["product_ids"])]
        result["product_ids"] = sorted(selected)
        return result

    def _query_original(self, body, progress):
        spec = self.metadata["reports"][native.KIND]
        scope = normalize_request(body, self.metadata["utc_offset"], {p["id"] for p in self.metadata["products"]}, spec["groups"])
        progress("正在读取原始概览选项…")
        options = self._original_metadata(scope["product_ids"])
        query = query_body(scope)
        progress("正在查询多 App 概览…")
        payload = self.client.report("overview", query)
        raw_rows = verify_response_size(payload)
        rows = [enrich(native.KIND, row, self.metadata["utc_offset"], {}, aggregate=native.aggregate(row, scope["groups"])) for row in raw_rows]
        views = {}
        for mode in ("online", "all"):
            details, total = native.view(rows, scope["groups"], mode)
            views[mode] = dict(rows=details, total=total)
        online = views["online"]
        warnings = list(options["warnings"])
        if scope["partial"]:
            warnings.append("查询范围包含尚未结束的平台自然日，当天数据还会变化。")
        labels = options["options"][native.KIND]
        products = [p for p in self.metadata["products"] if not scope["product_ids"] or p["id"] in scope["product_ids"]]
        return dict(scope=scope, products=products, product=None, utc_offset=self.metadata["utc_offset"], fetched_at=now(),
                    row_count=len(online["rows"]), rows=online["rows"], total=online["total"], views=views,
                    columns=columns_for(native.KIND, rows, scope["groups"]), cards=[], trend=[], chart_metrics=[],
                    date_field="eventDate", warnings=warnings, labels=labels, raw={"query": query, "response": payload})

    def _query(self, body, progress):
        kind = body.get("report") if isinstance(body, dict) else None
        if kind == native.KIND:
            return self._query_original(body, progress)
        live_groups = self.metadata["reports"].get(kind, {}).get("groups", {}) if isinstance(kind, str) else {}
        scope = normalize_request(body, self.metadata["utc_offset"], {p["id"] for p in self.metadata["products"]}, live_groups)
        kind = scope["report"]
        progress("正在读取产品选项…")
        product_meta = self._product_metadata(scope["product_id"])
        warnings = list(product_meta["warnings"])
        query = query_body(scope)
        if kind == "events" and not query.get("eventIds"):
            # The live page expands "all events" into registry IDs; [] returns no data.
            # Include all visible registry IDs, including shared SDK events.
            query["eventIds"] = sorted({int(r["fieldValue"]) for r in self.catalogs.get("events", [])
                                        if str(r.get("fieldValue", "")).isdigit()})
            if not query["eventIds"]:
                raise InputError("事件目录未加载，无法查询全部事件。请填写具体事件 ID 后重试。")
        progress("正在请求平台数据…")
        payload = self.client.report(kind, query)
        rows = report_rows(payload) if kind == "logs" else verify_response_size(payload)
        details, total = split_rows(kind, rows, scope["groups"])
        baseline_payload, baseline_query = payload, query
        date_group = "date" if kind == "ad" else "event_date"
        baseline_rows = details
        if kind != "logs" and scope["groups"] != [date_group]:
            progress("正在核对独立总计与日期趋势…")
            baseline_query = query_body(scope, groups=[date_group])
            if kind == "events":
                baseline_query["eventIds"] = query["eventIds"]
            baseline_payload = self.client.report(kind, baseline_query)
            baseline_rows, total = split_rows(kind, verify_response_size(baseline_payload), [date_group])
            if baseline_rows and not details and scope["groups"]:
                raise UnsupportedGrouping()
            compare_fields = {"overview": ["revenue", "adsCost", "amount"], "ad": ["request", "matched", "impression", "estEarning"], "events": ["eventCount"]}[kind]
            # A single-day response with one row has no appended Total on this platform.
            if total is None and scope["start"] == scope["end"] and len(baseline_rows) == 1:
                total = dict(baseline_rows[0])
                total[REPORTS[kind]["date_field"]] = 0
            for key in compare_fields:
                if total is not None and isinstance(total.get(key), (int, float)) and details and all(key in r and isinstance(r[key], (int, float)) for r in details):
                    if not math.isclose(sum(r[key] for r in details), total[key], rel_tol=1e-6, abs_tol=1e-6):
                        warnings.append(f"分组明细的{LABELS.get(key, key)}合计与独立日汇总不一致；指标卡片采用独立日汇总，请勿分摊差额。")
        if kind != "logs" and total is None and scope["start"] == scope["end"] and len(baseline_rows) == 1:
            total = dict(baseline_rows[0])
            total[REPORTS[kind]["date_field"]] = 0
        offset = self.metadata["utc_offset"]
        names = product_meta["event_names"]
        enriched = [enrich(kind, r, offset, names) for r in details]
        total = enrich(kind, total, offset, names, aggregate=True) if total is not None else None
        if kind == "logs":
            warnings.append(f"仅查询{'最新' if scope['mode'] == 'LATEST' else '最早'} {scope['limit']:,} 条记录，实际返回 {len(rows):,} 条；不是全天全量证明。")
        if scope["partial"]:
            warnings.append("查询范围包含尚未结束的平台自然日，当天数据还会变化。")
        if kind != "logs" and total is None:
            warnings.append("平台未返回可确认的总计，指标卡片保留为空，不通过累加用户数或平均比率生成合计。")
        cards = [{"key": k, "label": LABELS[k], "value": total.get(k) if total else None}
                 for k in REPORTS[kind]["cards"]]
        trend = []
        if kind != "logs" and date_group in scope["groups"]:
            trend = [enrich(kind, r, offset, names) for r in baseline_rows]
            trend.sort(key=lambda r: str(r.get(REPORTS[kind]["date_field"], "")))
        product = next(p for p in self.metadata["products"] if p["id"] == scope["product_id"])
        return dict(scope=scope, product=product, utc_offset=offset, fetched_at=now(), row_count=len(enriched), rows=enriched,
                    total=total, columns=columns_for(kind, enriched + ([total] if total else []), scope["groups"]), cards=cards,
                    trend=trend, chart_metrics=REPORTS[kind]["chart"], date_field=REPORTS[kind]["date_field"],
                    warnings=warnings, labels=product_meta["options"][kind],
                    raw={"query": query, "response": payload, "summary_query": baseline_query, "summary_response": baseline_payload})

    def _view(self, result, row_view):
        if row_view not in ("online", "all") or (result["scope"]["report"] != native.KIND and row_view != "online"):
            raise InputError("该报表不支持此显示范围。")
        return result["views"][row_view] if result["scope"]["report"] == native.KIND else result

    def page(self, job_id, page=1, size=50, search="", sort=None, descending=False, row_view="online"):
        result = self.result(job_id)
        selected = self._view(result, row_view)
        rows = selected["rows"]
        unfiltered = len(rows)
        if search:
            needle = search.casefold()
            def values(value):
                if isinstance(value, dict):
                    return " ".join(values(v) for v in value.values())
                if isinstance(value, list):
                    return " ".join(values(v) for v in value)
                return str(value) if value is not None else ""
            rows = [r for r in rows if needle in values(r).casefold()]
        if sort:
            if sort not in {c["key"] for c in result["columns"]}:
                raise InputError("无效的排序字段。")
            def sort_key(row):
                value = row.get(sort)
                return (value is None, 0 if isinstance(value, (int, float)) else 1,
                        value if isinstance(value, (int, float)) else str(value or ""))
            rows = sorted(rows, key=sort_key, reverse=descending)
        pages = max(1, math.ceil(len(rows) / size))
        page = min(page, pages)
        return {"rows": rows[(page-1)*size:page*size], "page": page, "pages": pages, "total": len(rows), "size": size,
                "summary": selected["total"], "unfiltered_total": unfiltered, "row_view": row_view}

    def export(self, job_id, format, row_view="online"):
        result = self.result(job_id)
        selected = self._view(result, row_view)
        scope = result["scope"]
        stem = f"hope_{scope.get('product_id', 'apps')}_{scope['report']}_{scope['start']}_{scope['end']}"
        if scope["report"] == native.KIND:
            stem += "_" + row_view
        if format == "json":
            payload = {k: v for k, v in result.items() if k not in ("trend", "labels", "views")}
            payload.update(rows=selected["rows"], total=selected["total"], row_count=len(selected["rows"]), row_view=row_view)
            payload["metric_definitions"] = METRICS | {
                "events.avg_duration": {"formula": "useTime / eventCount", "unit": "platform original unit"},
                "events.revenue": {"formula": "ecpm / 1000", "unit": "platform currency"},
            } | native.METRIC_DEFINITIONS
            return (json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8"), "application/json", stem+".json")
        if format != "csv":
            raise InputError("只支持 CSV 或 JSON 导出。")
        fields = [c["key"] for c in result["columns"]]
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=["_row_type", *fields], extrasaction="ignore")
        writer.writeheader()
        rows = [("total", selected["total"])] if selected["total"] else []
        rows += [("detail", r) for r in selected["rows"]]
        for row_type, row in rows:
            values = {"_row_type": row_type}
            for key in fields:
                value = row.get(key)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                values[key] = value
            writer.writerow(values)
        return output.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", stem+".csv"
