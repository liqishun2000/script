"""The verified Team4 query contract: limit queries, reconciled to event aggregates."""

import json
import re
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup

from .collection import IncompleteCollection, Page, collect, verify_inputs, write_json
from .project import DEFAULT_APP_ID
from .storage import day_bounds, iter_records, parse_time


def aggregate_filters(client, date, product_id, event_ids, version=None):
    filters = client.filters(date, product_id, version)
    filters.update({name: [] for name in (
        "oss", "devices", "brands", "mobileModels", "adTypes", "userTypes", "turnTypes", "unitIds",
        "adPlatforms", "channels", "days", "mbrTypes", "adSources", "adAccounts", "adCampaigns", "adGroups",
    )})
    filters.update(productIds=[int(product_id)], eventIds=sorted(map(int, event_ids)),
                   group=["event_date", "event_id", "app_version_name"])
    return filters


def aggregate_counts(payload):
    counts = Counter()
    totals = []
    for row in payload["aaData"]:
        if row.get("eventId") is None:
            if not row.get("appVersionName"):
                totals.append(int(row["eventCount"]))
            continue
        pair = (str(row["eventId"]), str(row.get("appVersionName") or ""))
        if pair in counts:
            raise IncompleteCollection("Unexpected duplicate grouping in event aggregates.")
        counts[pair] = int(row["eventCount"])
    if totals and (len(totals) != 1 or totals[0] != sum(counts.values())):
        raise IncompleteCollection("The aggregate total and event/version groups disagree.")
    return counts


def validate_records(records, expected, app_id, date, utc_offset):
    start, end = day_bounds(date, utc_offset)
    actual = Counter()
    for row in records:
        if str(row.get("appId")) != str(app_id):
            raise IncompleteCollection("A log belongs to another application.")
        timestamp = parse_time(row.get("eventTime"), utc_offset)
        if timestamp is None or not start <= timestamp < end:
            raise IncompleteCollection("A log is outside the requested platform day.")
        actual[(str(row.get("eventId")), str(row.get("appVersionName") or ""))] += 1
    if actual != expected:
        raise IncompleteCollection("Raw logs do not reconcile with every platform event/version count.")
    return actual


def fetch_logs(client, directory, date, app_id, version, utc_offset, progress=print, user_type=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    page = client.login()
    soup = BeautifulSoup(page.text, "html.parser")
    products = [option["value"] for option in soup.select("#appId option[value]") if option.get_text(strip=True) == "Glow Burn"]
    if str(app_id) != DEFAULT_APP_ID or len(products) != 1:
        raise IncompleteCollection("The Glow Burn product could not be uniquely verified on the query page.")
    product_id = products[0]
    zone = re.search(r'var\s+timeZone\s*=\s*"(-?\d+)"', page.text)
    if not zone or int(zone.group(1)) != utc_offset:
        raise IncompleteCollection("Requested timezone does not match the authenticated reporting page.")
    registry = client._get("https://data.hopemobi.com/cat/religion/attribute/filter/local-event-name").json()
    event_ids = {str(row["fieldValue"]) for row in registry["aaData"]
                 if (int(product_id) in row.get("appIds", []) or row.get("appId") == int(product_id))
                 and str(row.get("fieldValue", "")).isdigit()}
    if not event_ids:
        raise IncompleteCollection("No registered product events were returned.")
    filters = aggregate_filters(client, date, product_id, event_ids, version)
    if user_type is not None:
        filters["userTypes"] = [str(user_type)]
    aggregate = client.query("events", filters)
    expected = aggregate_counts(aggregate)
    write_json(directory / "event_counts.json", {"query": filters, "response": aggregate})
    write_json(directory / "query_contract.json", {"product_id": product_id, "app_id": app_id,
               "utc_offset": utc_offset, "registered_event_ids": sorted(event_ids),
               "log_endpoint": "/local/religion/report/event/logs/query", "pagination": "limit-only",
               "completion": "exact reconciliation against every registered event/version aggregate"})
    scope = {"date": date, "app_id": str(app_id), "product_id": product_id, "version": version,
             "utc_offset": utc_offset, "countries": [], "contract": "team4-limit-reconciled-v1"}
    if user_type is not None:
        scope["user_type"] = str(user_type)
    total = sum(expected.values())
    progress(f"Platform aggregate: {total} events, {len(expected)} event/version groups.")
    if (directory / "manifest.json").exists():
        paths, saved = verify_inputs(directory)
        if saved["scope"] != scope:
            raise IncompleteCollection("Saved capture has another scope; choose a new data directory.")
        if saved.get("complete"):
            try:
                validate_records((row for path in paths for _, row in iter_records(path)), expected, app_id, date, utc_offset)
            except IncompleteCollection:
                saved.update(complete=False, error="PlatformAggregateChanged")
                write_json(directory / "manifest.json", saved)
                raise
            progress("Existing complete capture matches the current platform aggregates.")
            return saved

    # Reuse a discovery snapshot only after validating its scope AND all current aggregate counts.
    snapshot = directory / "snapshot.jsonl.gz"
    snapshot_info = directory / "snapshot_info.json"
    cached = None
    if snapshot.exists() and snapshot_info.exists():
        previous = json.loads(snapshot_info.read_text(encoding="utf-8"))["query"]
        wanted = client.filters(date, product_id, version)
        if user_type is not None:
            wanted["userTypes"] = [str(user_type)]
        if all(previous.get(k) == wanted.get(k) for k in wanted if k != "draw"):
            candidate = [row for _, row in iter_records(snapshot)]
            try:
                validate_records(candidate, expected, app_id, date, utc_offset)
                cached = candidate
                progress("Discovery snapshot reconciled; reusing downloaded data.")
            except IncompleteCollection:
                pass

    # Large days split by disjoint event/version groups; the manifest checkpoints each group.
    partitions = [None] if total <= 500_000 or cached is not None else sorted(expected)
    def fetch_partition(cursor, size):
        index = 0 if cursor is None else int(cursor)
        partition = partitions[index]
        expected_partition = expected if partition is None else Counter({partition: expected[partition]})
        filters = client.filters(date, product_id, version)
        if user_type is not None:
            filters["userTypes"] = [str(user_type)]
        if partition:
            filters.update(eventIds=[int(partition[0])], versions=[partition[1]])
        filters["limit"] = str(max(1000, sum(expected_partition.values()) + 1))
        records = cached if cached is not None else client.query("logs", filters)["aaData"]
        validate_records(records, expected_partition, app_id, date, utc_offset)
        last = index == len(partitions) - 1
        if last:
            # Resumed partitions may predate the current aggregate snapshot.
            paths = verify_inputs(directory)[0] if (directory / "manifest.json").exists() else []
            def all_records():
                for path in paths:
                    for _, row in iter_records(path):
                        yield row
                yield from records
            validate_records(all_records(), expected, app_id, date, utc_offset)
        return Page(records, next_cursor=None if last else index + 1, total=total, exhausted=last,
                    exhaustion_evidence="Every event/version count equals the independent platform aggregate." if last else "")
    return collect(fetch_partition, directory, scope, page_size=500_000,
                   progress=lambda count, pages: progress(f"Captured {count}/{total} records ({pages} partitions)."))
