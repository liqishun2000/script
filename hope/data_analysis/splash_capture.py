"""Read-only, reconciled captures for the Deep / Pure released splash flows."""

import argparse
import json
import re
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup

from .capture import aggregate_filters
from .collection import IncompleteCollection, Page, collect, verify_inputs, write_json
from .platform import PlatformClient, PlatformError
from .project import ROOT
from .storage import day_bounds, iter_records, parse_time

PROFILES = {
    "deep": {
        "name": "Antivirus Deep", "product_id": 1124, "app_id": 1010839970,
        "version": "1.2.0.0", "branch": "AIKB/1010839970_AD",
        "release": "a6b35da34ca0406ec5d13d038c4e77689e19847b",
        "branch_snapshot": "cdd3f583021c04033a7547bb8bb66dfbf92b579a",
        "prefix": "app/src/main/java/com/example/test/cl",
        "sdk_group": "com.lx.lib.antideep",
        "sdk_version": "V1.3.10_master_clean_kb_keepalive_admob-24.9.0__tp-thinkup-6.5.16-202609301136",
    },
    "pure": {
        "name": "Antivirus Pure", "product_id": 865, "app_id": 1966076524,
        "version": "1.6.0.0", "branch": "master_ad_antivirus_pure",
        "release": "e6b8f01385c9574111622e6e9ea5280f9229355a",
        "branch_snapshot": "30365f7c966bf3d7eeb89466ba45db01f35a4c07",
        "prefix": "app/src/main/java/com/wqvbx/tuqekbg",
        "sdk_group": "com.lx.lib.antipure",
        "sdk_version": "V1.3.6_master_clean_admob-24.6.0__tp-thinkup-6.5.52-202608101558",
    },
}
DEFAULT_DATA = ROOT / "data/deep_vs_pure/2026-10-12"
DEFAULT_OUTPUT = ROOT / "output/deep_vs_pure/2026-10-12"
MAIN_DATES = ("2026-10-10", "2026-10-11")
TREND_DATES = tuple(f"2026-10-{day:02d}" for day in range(5, 12))
# 40300 is one business-entry marker in these released splash activities. It is
# NOT a count of network requests or filled ads. Non-opening scenes remain in
# the raw capture so event aggregates and income can be reconciled independently.
EVENT_IDS = (100101, 100103, 100112, 100206, 100210, 100214, 100301, 100302,
             40300, 40301, 40302, 40303)
FIELD_NAMES = {"event_date": "eventDate", "event_id": "eventId",
               "app_version_name": "appVersionName", "user_type": "userType",
               "ad_type": "adType", "country": "country", "source": "source",
               "os_version_name": "osVersionName", "scene": "params"}


def event_groups(response, dimensions):
    if response.get("success") is False:
        raise PlatformError("The event report rejected the query.")
    totals = [r for r in response["aaData"] if r.get("eventId") is None]
    rows = [r for r in response["aaData"] if r.get("eventId") is not None]
    if len(totals) != 1 or int(totals[0]["eventCount"]) != sum(int(r["eventCount"]) for r in rows):
        raise IncompleteCollection("Event groups do not match the report total.")
    identities = []
    for d in dimensions:
        if rows and not any(FIELD_NAMES[d] in row for row in rows):
            raise IncompleteCollection("A requested event grouping was ignored.")
    for row in rows:
        if any(FIELD_NAMES[d] not in row for d in dimensions
               if d not in {"source", "country", "os_version_name"}):
            raise IncompleteCollection("A requested event grouping was ignored.")
        identities.append(tuple(str(row.get(FIELD_NAMES[d]) or "") for d in dimensions))
    if len(identities) != len(set(identities)):
        raise IncompleteCollection("Duplicate event grouping; the capture is ambiguous.")
    return rows


def expected_groups(rows):
    return {tuple(str(r[k]) for k in ("eventId", "userType", "adType")): int(r["eventCount"])
            for r in rows if int(r["eventCount"]) > 0}


def validate_partition(records, profile, date, event_id, ad_type, expected, utc_offset=-8):
    start, end = day_bounds(date, utc_offset)
    if len(records) != expected:
        raise IncompleteCollection(f"A log partition returned {len(records)} / {expected} records.")
    for row in records:
        timestamp = parse_time(row.get("eventTime"), utc_offset)
        if str(row.get("appId")) != str(profile["app_id"]):
            raise IncompleteCollection("A log belongs to another product.")
        if str(row.get("appVersionName")) != profile["version"]:
            raise IncompleteCollection("A log belongs to an excluded version.")
        if timestamp is None or not start <= timestamp < end:
            raise IncompleteCollection("A log is outside the requested UTC-8 day.")
        if str(row.get("eventId")) != str(event_id) or str(row.get("adType", "")) != str(ad_type):
            raise IncompleteCollection("An event / ad-type partition filter was ignored.")
        if not row.get("userPseudoId"):
            raise IncompleteCollection("A log is missing its analysis identity.")
    # userType in the raw-log schema is not authoritative. The server filter is
    # checked separately against independently queried cohort aggregates below.


def capture_partition(client, directory, key, profile, date, expected):
    event_id, user_type, ad_type = key
    scope = {"product": profile["name"], "product_id": profile["product_id"],
             "app_id": str(profile["app_id"]), "version": profile["version"],
             "date": date, "utc_offset": -8, "event_id": event_id,
             "user_type": user_type, "ad_type": ad_type,
             "contract": "deep-pure-event-cohort-format-reconciled-v1"}
    if (directory / "manifest.json").exists():
        _, saved = verify_inputs(directory)
        if saved["scope"] != scope:
            raise IncompleteCollection("The saved partition has another scope.")
        if saved.get("complete"):
            if saved["records"] != expected:
                raise IncompleteCollection("The historical event aggregate changed; use a new snapshot directory.")
            return saved
    query = client.filters(date, profile["product_id"], profile["version"])
    query.update(eventIds=[int(event_id)], userTypes=[user_type], limit=str(max(1000, expected + 1)))
    if ad_type:
        query["adTypes"] = [ad_type]
    if expected > 500_000:
        raise IncompleteCollection("A log partition exceeds the verified limit; split by an additional supported dimension.")
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "query.json", query)

    def fetch(_cursor, _size):
        response = client.query("logs", query)
        if response.get("success") is False:
            raise PlatformError("The log report rejected the query.")
        records = response["aaData"]
        validate_partition(records, profile, date, event_id, ad_type, expected)
        return Page(records, total=expected, exhausted=True,
                    exhaustion_evidence="Exact count matches an independent event/version/cohort/ad-type aggregate.")

    return collect(fetch, directory, scope, page_size=500_000)


def save_query(client, directory, filename, kind, query):
    path = directory / filename
    if path.exists():
        value = json.loads(path.read_text(encoding="utf-8"))
        if value["query"] != query:
            raise IncompleteCollection("A saved query has different filters.")
        return value["response"]
    response = client.query(kind, query)
    if response.get("success") is False:
        raise PlatformError("The report rejected the query.")
    write_json(path, {"captured_at_utc": datetime.now(timezone.utc).isoformat(),
                      "query": query, "response": response})
    return response


def capture_day(product, date, base=DEFAULT_DATA, profile=None):
    profile = profile or PROFILES[product]
    directory = Path(base) / product / date
    directory.mkdir(parents=True, exist_ok=True)
    client = PlatformClient()
    try:
        page = client.login()
        soup = BeautifulSoup(page.text, "html.parser")
        def product_name(value):
            return "".join(c for c in value if unicodedata.category(c) != "Cf").strip()

        values = [o["value"] for o in soup.select("#appId option[value]")
                  if product_name(o.get_text(strip=True)) == product_name(profile["name"])]
        zone = re.search(r'var\s+timeZone\s*=\s*"(-?\d+)"', page.text)
        if values != [str(profile["product_id"])] or not zone or int(zone.group(1)) != -8:
            raise IncompleteCollection("The authenticated product or platform timezone could not be verified.")
        query = aggregate_filters(client, date, profile["product_id"], EVENT_IDS, profile["version"])
        query["group"] += ["user_type", "ad_type"]
        response = save_query(client, directory, "event_counts.json", "events", query)
        rows = event_groups(response, query["group"])
        expected = expected_groups(rows)
        # Explicit cohort queries verify that user_type grouping and filtering
        # denote the same cohort rather than a UI label with another meaning.
        for user_type in ("0", "1"):
            cohort_query = dict(query, userTypes=[user_type])
            cohort = save_query(client, directory, f"cohort_{user_type}.json", "events", cohort_query)
            cohort_rows = event_groups(cohort, cohort_query["group"])
            if expected_groups(cohort_rows) != {k: v for k, v in expected.items() if k[1] == user_type}:
                raise IncompleteCollection("Cohort filters disagree with the grouped event report.")
        total = sum(expected.values())
        print(f"{product} {date}: {total:,} events in {len(expected)} verified partitions", flush=True)
        parts, count = [], 0
        for key, number in sorted(expected.items()):
            event_id, user_type, ad_type = key
            name = f"e{event_id}_u{user_type}_a{ad_type or 'none'}"
            capture_partition(client, directory / "logs" / name, key, profile, date, number)
            parts.append({"path": f"logs/{name}", "event_id": event_id, "user_type": user_type,
                          "ad_type": ad_type, "records": number})
            count += number
            print(f"{product} {date}: {count:,}/{total:,} ({name})", flush=True)
        write_json(directory / "capture_manifest.json", {
            "complete": True, "profile": profile, "date": date, "utc_offset": -8,
            "records": count, "partitions": parts,
            "completion_evidence": "All raw partitions match independent event/version/cohort/ad-type counts.",
        })
    finally:
        client.close()


def capture_trends(base=DEFAULT_DATA):
    directory = Path(base) / "aggregates"
    directory.mkdir(parents=True, exist_ok=True)
    client = PlatformClient()
    try:
        client.login()
        for product, profile in PROFILES.items():
            query = aggregate_filters(client, TREND_DATES[0], profile["product_id"], EVENT_IDS)
            query.update(endDate=TREND_DATES[-1].replace("-", ""))
            query["group"] += ["user_type", "ad_type"]
            response = save_query(client, directory, f"{product}_events_trend.json", "events", query)
            event_groups(response, query["group"])
            scene_trend = aggregate_filters(client, TREND_DATES[0], profile["product_id"],
                                            [40300, 40301, 40303])
            scene_trend.update(endDate=TREND_DATES[-1].replace("-", ""), eventParam="scene")
            scene_trend["group"] += ["user_type", "scene"]
            response = save_query(client, directory, f"{product}_scene_trend.json", "events", scene_trend)
            event_groups(response, scene_trend["group"])
            ov = {"productIds": [profile["product_id"]], "startDate": query["startDate"],
                  "endDate": query["endDate"], "group": ["event_date", "app_version_name"]}
            ov.update({k: [] for k in ("oss", "countries", "versions", "brands", "devices", "userIds",
                                      "adSources", "adAccounts", "adCampaigns", "adGroups", "channels")})
            save_query(client, directory, f"{product}_overview_trend.json", "overview", ov)
            for date in MAIN_DATES:
                for name, dimensions in (("country_source", ["country", "source"]),
                                         ("os", ["os_version_name"])):
                    segment = aggregate_filters(client, date, profile["product_id"], EVENT_IDS, profile["version"])
                    segment["group"] += ["user_type"] + dimensions
                    response = save_query(client, directory, f"{product}_{date}_{name}.json", "events", segment)
                    event_groups(response, segment["group"])
                scene_segment = aggregate_filters(client, date, profile["product_id"],
                                                  [40300, 40301, 40303], profile["version"])
                scene_segment.update(eventParam="scene",
                                     group=["event_date", "event_id", "app_version_name", "user_type",
                                            "country", "source", "scene"])
                response = save_query(client, directory, f"{product}_{date}_scene_country_source.json",
                                      "events", scene_segment)
                event_groups(response, scene_segment["group"])
            print(f"{product}: trend and acquisition / OS aggregates saved", flush=True)
    finally:
        client.close()


def captured_records(base, product, date, profile=None):
    """Yield (server-filtered cohort, raw record), after verifying every input."""
    profile = profile or PROFILES[product]
    directory = Path(base) / product / date
    manifest = json.loads((directory / "capture_manifest.json").read_text(encoding="utf-8"))
    if (not manifest.get("complete") or manifest["profile"] != profile
            or manifest["date"] != date or manifest["utc_offset"] != -8):
        raise IncompleteCollection("The capture manifest does not establish the requested released day.")
    expected = expected_groups(event_groups(
        json.loads((directory / "event_counts.json").read_text(encoding="utf-8"))["response"],
        ["event_date", "event_id", "app_version_name", "user_type", "ad_type"]))
    actual = Counter()
    for part in manifest["partitions"]:
        path = directory / part["path"]
        if path.resolve().parent != (directory / "logs").resolve():
            raise IncompleteCollection("Invalid partition path.")
        files, saved = verify_inputs(path)
        key = (part["event_id"], part["user_type"], part["ad_type"])
        scope = saved["scope"]
        if (not saved.get("complete") or saved["records"] != expected.get(key)
                or any(scope.get(k) != v for k, v in {
                    "date": date, "app_id": str(profile["app_id"]),
                    "product_id": profile["product_id"], "version": profile["version"],
                    "event_id": key[0], "user_type": key[1], "ad_type": key[2], "utc_offset": -8,
                }.items())):
            raise IncompleteCollection("A partition scope or count does not match its independent aggregate.")
        for filename in files:
            for _, row in iter_records(filename):
                actual[key] += 1
                yield part["user_type"], row
    if actual != expected or sum(actual.values()) != manifest["records"]:
        raise IncompleteCollection("Captured records do not match the requested complete day.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--product", choices=PROFILES, action="append")
    parser.add_argument("--date", action="append")
    parser.add_argument("--trends-only", action="store_true")
    args = parser.parse_args()
    capture_trends(args.directory)
    if not args.trends_only:
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(capture_day, p, d, args.directory)
                    for p in args.product or PROFILES for d in args.date or MAIN_DATES]
            for job in as_completed(jobs):
                job.result()


if __name__ == "__main__":
    main()
