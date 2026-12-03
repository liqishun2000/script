"""Portable primitives for the generic, read-only reporting toolkit."""

import csv
import gzip
import hashlib
import json
import math
import re
import time
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from .collection import IncompleteCollection, write_json
from .platform import (PlatformClient, PlatformError, PermissionDenied, SessionExpired,
                       VerificationRequired, is_login_page, requires_verification)

ROOT = Path(__file__).resolve().parent
CONTRACT = "hopemobi-product-toolkit-v1"
ENDPOINTS = {
    "ad": "/cat/religion/report/ad/list",
    "overview": "/history/religion/report/overview/query",
    "events": "/local/religion/report/event/query",
    "logs": "/local/religion/report/event/logs/query",
}
AD_FIELDS = {
    "date": "dateTime", "product": "productId", "operating_system": "operatingSystem",
    "ad_type": "adType", "country": "countryCode", "ad_source": "adSource",
    "app_version": "appVersion", "ad_union": "adUnionId", "ad_union_type": "adUnionType",
    "ad_unit": "adUnitId", "user_type": "userType",
}
EVENT_FIELDS = {"event_date": "eventDate", "event_id": "eventId",
                "app_version_name": "appVersionName", "user_type": "userType",
                "country": "country", "ad_type": "adType", "brand": "brand"}
OVERVIEW_FIELDS = {"event_date": "eventDate", "product_id": "productId", "country": "country",
                   "app_version_name": "appVersionName", "source": "source", "account_id": "accountId",
                   "campaign_id": "campaignId", "ad_group_id": "adGroupId", "channel": "channel",
                   "brand": "brand", "product_type": "productType", "user_type": "userType", "user_id": "userId"}
OVERVIEW_VIEWS = {
    "daily": ["event_date", "product_id"],
    "country": ["event_date", "country"],
    "source": ["event_date", "source"],
    "version": ["event_date", "app_version_name"],
    "country_source": ["event_date", "country", "source"],
    "acquisition": ["event_date", "source", "account_id", "campaign_id", "ad_group_id"],
    "channel": ["event_date", "channel"],
    "brand": ["event_date", "brand"],
}


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def clean_name(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value))
                   if unicodedata.category(c) != "Cf").strip()


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def dump_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, value)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def child(root, relative):
    root = Path(root).resolve()
    dest = (root / relative).resolve()
    if not dest.is_relative_to(root) or dest == root:
        raise IncompleteCollection("A snapshot contains an invalid relative path.")
    return dest


def report_rows(payload):
    if isinstance(payload, list):
        result = payload
    elif isinstance(payload, dict):
        if payload.get("success") is False or payload.get("msg") or payload.get("error"):
            raise PlatformError("The report returned an application error; response text is not logged.")
        result = payload.get("aaData", payload.get("data"))
    else:
        result = None
    if not isinstance(result, list) or any(not isinstance(r, dict) for r in result):
        raise PlatformError("Unexpected report schema; expected an array of objects.")
    return result


def verify_response_size(payload):
    rows = report_rows(payload)
    if isinstance(payload, dict):
        for key in ("iTotalRecords", "iTotalDisplayRecords", "recordsFiltered"):
            total = payload.get(key)
            if total is not None and int(total) > len(rows):
                raise IncompleteCollection("The aggregate response is truncated; pagination is required.")
    return rows


def split_totals(payload, kind, day):
    """Every query has the date dimension; date 0/null denotes the UI total."""
    rows = verify_response_size(payload)
    field = "dateTime" if kind == "ad" else "eventDate"
    wanted = day.replace("-", "")
    details, totals = [], []
    for row in rows:
        stamp = str(row.get(field) or "")
        if stamp in ("", "0", "Total", "total"):
            totals.append(row)
        elif stamp == wanted:
            details.append(row)
        else:
            raise IncompleteCollection("An aggregate response contains a day outside the requested scope.")
    if len(totals) > 1:
        raise IncompleteCollection("Unexpected multiple total rows in a one-day report.")
    return details, totals


def event_counts(payload, day):
    details, totals = split_totals(payload, "events", day)
    counts = Counter()
    for row in details:
        if row.get("eventId") is None:
            raise IncompleteCollection("An event aggregate lacks event IDs.")
        key = (str(row["eventId"]), str(row.get("appVersionName") or ""))
        if key in counts:
            raise IncompleteCollection("Event/version aggregate keys are not unique.")
        count = int(row["eventCount"])
        if count < 0:
            raise IncompleteCollection("Negative event count.")
        counts[key] = count
    if totals and int(totals[0]["eventCount"]) != sum(counts.values()):
        raise IncompleteCollection("The event total and event/version details disagree.")
    return counts


def stamp(value, utc_offset):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (float, int)) or re.fullmatch(r"\d{10}|\d{13}", str(value)):
            number = float(value)
            return number / 1000 if abs(number) > 100_000_000_000 else number
        value = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace("/", "-"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone(timedelta(hours=utc_offset)))
        return value.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def bounds(day, utc_offset):
    start = datetime.combine(date.fromisoformat(day), datetime.min.time(),
                             timezone(timedelta(hours=utc_offset)))
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def days_between(start, end):
    current, end = date.fromisoformat(start), date.fromisoformat(end)
    if current > end:
        raise ValueError("Start date must not follow end date.")
    while current <= end:
        yield current.isoformat()
        current += timedelta(days=1)


def choose_dates(start=None, end=None, last_days=None, utc_offset=-8, include_partial=False, now=None):
    today = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=utc_offset))).date()
    if bool(start) != bool(end):
        raise ValueError("Specify both --start and --end.")
    if start and last_days is not None:
        raise ValueError("Use a date range or --last-days, not both.")
    if not start:
        last_days = 7 if last_days is None else last_days
        if last_days < 1:
            raise ValueError("--last-days must be positive.")
        end = (today - timedelta(days=1)).isoformat()
        start = (date.fromisoformat(end) - timedelta(days=last_days-1)).isoformat()
    days = list(days_between(start, end))
    if date.fromisoformat(end) > today:
        raise ValueError("Future platform dates cannot be collected.")
    if date.fromisoformat(end) == today and not include_partial:
        raise ValueError("The platform day is unfinished; choose an earlier end or --include-partial.")
    return days, today.isoformat()


def iter_jsonl(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for n, line in enumerate(stream, 1):
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise IncompleteCollection("A raw log row is not an object.")
                yield n, row


def ratio(numerator, denominator, scale=1):
    if numerator is None or denominator in (None, 0, "", "0"):
        return None
    try:
        result = float(numerator) / float(denominator) * scale
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def write_csv(path, rows, fields=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fields is None:
        rows = list(rows)
        fields = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False, sort_keys=True)
                             if isinstance(v, (dict, list)) else v for k, v in row.items()})


class ReportClient(PlatformClient):
    """Uses the existing in-memory login without changing legacy adapters."""

    def report(self, kind, query):
        if kind not in ENDPOINTS:
            raise ValueError("Unknown read-only report.")
        url = "https://data.hopemobi.com" + ENDPOINTS[kind]
        for attempt in range(3):
            try:
                response = self.session.post(url, json=query, timeout=(15, 300), allow_redirects=False)
                if response.status_code in (301, 302, 303, 307, 308, 401):
                    raise SessionExpired("The reporting session has expired.")
                if response.status_code == 403:
                    raise PermissionDenied("The account does not have permission for this report.")
                if response.status_code in (429, 502, 503, 504) and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                response.raise_for_status()
                if "html" in response.headers.get("content-type", ""):
                    if requires_verification(response.text):
                        raise VerificationRequired("The platform requires additional login verification.")
                    if is_login_page(response):
                        raise SessionExpired("The reporting session has expired.")
                    raise PlatformError("A report returned HTML instead of JSON; check login/permission.")
                payload = response.json()
                report_rows(payload)
                return payload
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        raise PlatformError("Report retry limit reached.")


def discover(client):
    page = client.login()
    if is_login_page(page):
        raise PlatformError("Login could not be verified.")
    soup = BeautifulSoup(page.text, "html.parser")
    products = [{"id": str(o["value"]), "name": clean_name(o.get_text())}
                for o in soup.select("#appId option[value]") if str(o["value"]).isdigit()]
    zone = re.search(r'var\s+timeZone\s*=\s*[\"\'](-?\d+)[\"\']', page.text)
    if not products or not zone:
        raise PlatformError("The authenticated product list or timezone could not be read.")
    country_names = {str(o["value"]): clean_name(o.get_text()) for o in soup.select("#country option[value]")}
    capabilities = {"products": products, "utc_offset": int(zone.group(1)), "country_names": country_names,
                    "endpoints": ENDPOINTS, "captured_at_utc": now_utc()}
    for kind, path in (("ad", "/cat/religion/report/ad"), ("overview", "/local/religion/report/overview")):
        result = client._get("https://data.hopemobi.com" + path)
        if is_login_page(result):
            raise PlatformError("A report page requires additional permission.")
        parsed = BeautifulSoup(result.text, "html.parser")
        capabilities[kind + "_dimensions"] = [x.get("value").removeprefix("c_")
            for x in parsed.select("input[name=groups][value]")]
        capabilities[kind + "_labels"] = {x.get("id"): {
            str(o.get("value")): clean_name(o.get_text()) for o in x.select("option[value]")}
            for x in parsed.select("select[id]") if x.get("id") not in ("userId", "userIdLookup", "userType")}
        if ENDPOINTS[kind] not in result.text:
            raise PlatformError("The live report endpoint changed; an adapter update is required.")
    return capabilities


def resolve_product(products, selector):
    needle = clean_name(selector).casefold()
    matches = [p for p in products if p["id"] == needle or clean_name(p["name"]).casefold() == needle]
    if len(matches) != 1:
        raise ValueError("Product not found or ambiguous; run products and select its numeric ID.")
    return matches[0]


def product_catalogs(client, product_id):
    """These are the live lazy-select endpoints, not the truncated HTML options."""
    catalogs = {}
    for kind in ("placement", "ad-unit", "all-version"):
        endpoint = "/cat/religion/attribute/filter/" + kind
        payload = client._get("https://data.hopemobi.com" + endpoint).json()
        rows = verify_response_size(payload)
        selected = []
        for row in rows:
            ids = row.get("appIds") or []
            if not isinstance(ids, list):
                ids = [ids]
            if str(product_id) in {str(v) for v in [row.get("appId"), *ids]}:
                selected.append(row)
        catalogs[kind] = {"endpoint": endpoint, "source_total_rows": len(rows), "entries": selected,
                          "selection": "GET all visible attributes; retain matching appId/appIds locally"}
    return {"product_id": str(product_id), "captured_at_utc": now_utc(), "catalogs": catalogs}
