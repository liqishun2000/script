"""Generic product capture, offline analysis and code-only handoff CLI."""

import argparse
import gzip
import json
import math
import re
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

from .collection import IncompleteCollection
from .platform import CredentialsRequired, PlatformError
from .toolkit_support import (
    AD_FIELDS, CONTRACT, ENDPOINTS, OVERVIEW_FIELDS, OVERVIEW_VIEWS, ROOT, ReportClient, bounds,
    child, choose_dates, digest, discover, dump_json, event_counts, iter_jsonl,
    load_json, now_utc, product_catalogs, report_rows, resolve_product, split_totals, stamp,
)


class TruncatedLogs(IncompleteCollection):
    """The complete JSON response contains fewer logs than the independent count."""


def remember(root, manifest, path, **metadata):
    relative = Path(path).relative_to(root).as_posix()
    manifest["files"][relative] = {"sha256": digest(path), "bytes": Path(path).stat().st_size, **metadata}
    dump_json(root / "manifest.json", manifest)


def saved_query(client, root, manifest, relative, kind, query, allow_unavailable=False):
    path = child(root, relative)
    if relative in manifest["files"]:
        if digest(path) != manifest["files"][relative]["sha256"]:
            raise IncompleteCollection("A saved query file changed; use a new snapshot.")
        saved = load_json(path)
        if saved["query"] != query or saved["endpoint"] != ENDPOINTS[kind]:
            raise IncompleteCollection("A resumed query has different filters.")
        return saved
    try:
        payload = client.report(kind, query)
        value = {"endpoint": ENDPOINTS[kind], "captured_at_utc": now_utc(),
                 "query": query, "response": payload}
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else None
        if not allow_unavailable or code not in (400, 404, 413, 422, 500):
            raise
        value = {"endpoint": ENDPOINTS[kind], "captured_at_utc": now_utc(), "query": query,
                 "response": None, "unavailable": True, "failure_type": "HTTPError", "status_code": code}
    dump_json(path, value)
    remember(root, manifest, path, kind=kind, rows=len(report_rows(value["response"])) if value["response"] is not None else None)
    return value


def base_query(product_id, day, filters):
    result = {"productIds": [int(product_id)], "startDate": day.replace("-", ""),
              "endDate": day.replace("-", ""), "oss": [], "countries": filters.get("countries", []),
              "versions": filters.get("versions", []), "brands": [], "devices": [], "userIds": [],
              "adSources": filters.get("sources", []), "adAccounts": [], "adCampaigns": [],
              "adGroups": [], "channels": []}
    return result


def ad_query(product_id, day, filters, dimensions):
    return {"productIds": [int(product_id)], "startDate": day.replace("-", ""),
            "endDate": day.replace("-", ""), "visibles": dimensions, "operatingSystem": [],
            "adType": [], "country": filters.get("countries", []),
            "appVersion": filters.get("versions", []), "adSource": filters.get("sources", []),
            "adUnit": [], "adUnion": [], "adUnionType": [], "userType": []}


def event_query(scope, day, ids, **extra):
    query = base_query(scope["product"]["id"], day, scope["filters"])
    query.update(eventIds=ids, group=["event_date", "event_id", "app_version_name"])
    query.update({k: [] for k in ("osVersions", "mobileModels", "adTypes", "userTypes", "turnTypes",
                                 "unitIds", "adPlatforms", "days", "mbrTypes")})
    query.update(extra)
    return query


def log_query(scope, day, limit, **extra):
    query = {"productIds": [str(scope["product"]["id"])],
             "startDate": day.replace("-", ""), "endDate": day.replace("-", ""),
             "eventIds": [], "countries": scope["filters"].get("countries", []),
             "versions": scope["filters"].get("versions", []), "osVersions": [], "userIds": [],
             "limit": str(limit), "sampleMode": "LATEST", "draw": 1}
    query.update(extra)
    return query


def additive_differences(rows, baseline, metrics):
    differences = []
    for field in metrics:
        if baseline.get(field) is None:
            continue
        actual = sum(float(row.get(field) or 0) for row in rows)
        expected = float(baseline[field] or 0)
        if not math.isclose(actual, expected, rel_tol=1e-7, abs_tol=1e-7):
            differences.append({"field": field, "detail_sum": actual, "baseline": expected,
                                "difference": actual-expected})
    return differences


def grouping_issues(rows, dimensions, kind):
    if not rows:
        return []
    fields = AD_FIELDS if kind == "ad" else OVERVIEW_FIELDS
    missing = [d for d in dimensions if d not in fields or not any(fields[d] in row for row in rows)]
    if missing:
        return [{"type": "grouping_field_absent", "dimensions": missing,
                 "explanation": "The grouping may be ignored or unavailable; do not infer zero values."}]
    identities = [tuple(json.dumps(row.get(fields[d]), sort_keys=True) for d in dimensions) for row in rows]
    if len(identities) != len(set(identities)):
        return [{"type": "ambiguous_duplicate_group_keys"}]
    return []


def report_views(client, root, manifest, day, kind, capabilities, custom=None, progress=print):
    scope = manifest["scope"]
    supported = capabilities[kind + "_dimensions"]
    if kind == "ad":
        dimensions = [d for d in AD_FIELDS if d in supported and d not in ("date", "product")]
        views = {"daily": ["date", "product"], **{d: ["date", d] for d in dimensions}}
    else:
        views = {name: dims for name, dims in OVERVIEW_VIEWS.items() if set(dims) <= set(supported)}
        if "daily" not in views:
            raise PlatformError("The overview page no longer supports the daily product grouping.")
    if custom:
        for name, dims in custom.items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name in ("daily", "detail"):
                raise ValueError("Custom view names must be simple identifiers other than daily/detail.")
            if not isinstance(dims, list) or not all(isinstance(d, str) for d in dims):
                raise ValueError("Custom dimensions must be a list of strings.")
            date_dim = "date" if kind == "ad" else "event_date"
            if date_dim not in dims or len(dims) != len(set(dims)) or not set(dims) <= set(supported):
                raise ValueError("Custom views must include date and supported, unique dimensions.")
            if kind == "ad" and not set(dims) <= set(AD_FIELDS):
                raise ValueError("An ad dimension has no verified field mapping.")
            views[name] = dims
    results, baseline = {}, None
    for name, dims in list(views.items()):
        query = ad_query(scope["product"]["id"], day, scope["filters"], dims) if kind == "ad" else dict(
            base_query(scope["product"]["id"], day, scope["filters"]), group=dims)
        path = f"raw/{kind}/{day}/{name}.json"
        saved = saved_query(client, root, manifest, path, kind, query, allow_unavailable=name != "daily")
        rows, totals = ([], []) if saved.get("unavailable") else split_totals(saved["response"], kind, day)
        if name == "daily":
            if len(rows) > 1:
                raise IncompleteCollection("A one-day, one-product baseline returned multiple details.")
            baseline = rows[0] if rows else {}
        status = "empty" if not rows else "complete"
        issues = grouping_issues(rows, dims, kind)
        if issues:
            if name == "daily":
                raise IncompleteCollection("The daily baseline grouping was ignored or ambiguous.")
            status = "unavailable"
        if saved.get("unavailable"):
            status = "unavailable"
            issues.append({"type": "grouping_request_failed", "http_status": saved["status_code"]})
        if name != "daily" and baseline and not rows:
            status = "unavailable"
            issues.append({"type": "empty_view_with_nonempty_baseline",
                           "explanation": "Grouping unavailable for this scope; not evidence of zero activity."})
        metrics = ("request", "matched", "impression", "click", "estEarning") if kind == "ad" else (
            "revenue", "nuERevenue", "adsCost", "amount", "adShow", "nuAdShow")
        if rows and name != "daily":
            differences = additive_differences(rows, baseline, metrics)
            if differences:
                issues.append({"type": "group_totals_differ", "differences": differences})
        results[name] = {"path": path, "dimensions": dims, "status": status,
                         "detail_rows": len(rows), "total_rows": len(totals), "issues": issues}
        manifest["reports"].setdefault(kind, {})[day] = results
        dump_json(root / "manifest.json", manifest)
        progress(f"{day} {kind}/{name}: {len(rows):,} detail rows ({status})", flush=True)
    if kind == "ad":
        usable = [d for d in dimensions if results[d]["status"] in ("complete", "empty")]
        dims = ["date", "product", *usable]
        path = f"raw/ad/{day}/detail.json"
        saved = saved_query(client, root, manifest, path, kind,
                            ad_query(scope["product"]["id"], day, scope["filters"], dims), allow_unavailable=True)
        rows, totals = ([], []) if saved.get("unavailable") else split_totals(saved["response"], kind, day)
        issues = grouping_issues(rows, dims, kind)
        status = "empty" if not rows else "complete"
        if issues:
            status = "unavailable"
        if baseline and not rows:
            status = "unavailable"
            issues.append({"type": "combined_grouping_unavailable", "explanation": "Use independent dimension views."})
        if saved.get("unavailable"):
            status = "unavailable"
            issues.append({"type": "grouping_request_failed", "http_status": saved["status_code"]})
        if rows:
            differences = additive_differences(rows, baseline, ("request", "matched", "impression", "click", "estEarning"))
            if differences:
                issues.append({"type": "group_totals_differ", "differences": differences})
        results["detail"] = {"path": path, "dimensions": dims, "status": status,
                             "detail_rows": len(rows), "total_rows": len(totals), "issues": issues}
        manifest["reports"][kind][day] = results
        dump_json(root / "manifest.json", manifest)
        if status == "unavailable":
            # Do not silently discard dimension failures. Retain the failed query
            # and try one useful lower-cardinality view alongside its marginals.
            fallback_dims = [d for d in dims if d != "country"]
            fallback_path = f"raw/ad/{day}/detail_without_country.json"
            fallback = saved_query(client, root, manifest, fallback_path, kind,
                                   ad_query(scope["product"]["id"], day, scope["filters"], fallback_dims),
                                   allow_unavailable=True)
            fr, ft = ([], []) if fallback.get("unavailable") else split_totals(fallback["response"], kind, day)
            fallback_status = "unavailable" if fallback.get("unavailable") or (baseline and not fr) else ("complete" if fr else "empty")
            fallback_issues = grouping_issues(fr, fallback_dims, kind)
            if fallback_issues:
                fallback_status = "unavailable"
            if fallback_status == "unavailable":
                fallback_issues.append({"type": "fallback_grouping_unavailable"})
            if fr:
                diff = additive_differences(fr, baseline, ("request", "matched", "impression", "click", "estEarning"))
                if diff:
                    fallback_issues.append({"type": "group_totals_differ", "differences": diff})
            results["detail_without_country"] = {"path": fallback_path, "dimensions": fallback_dims,
                "status": fallback_status, "detail_rows": len(fr), "total_rows": len(ft), "issues": fallback_issues}
            dump_json(root / "manifest.json", manifest)
    return results


def validate_log(record, day, scope, expected_app_id=None, partition=None, country_names=None):
    start, end = bounds(day, scope["utc_offset"])
    timestamp = stamp(record.get("eventTime"), scope["utc_offset"])
    if timestamp is None or not start <= timestamp < end:
        raise IncompleteCollection("A raw log is outside the selected server day.")
    if not record.get("eventId") or record.get("appId") is None:
        raise IncompleteCollection("A raw log is missing an event/app identifier.")
    if expected_app_id is not None and str(record["appId"]) != str(expected_app_id):
        raise IncompleteCollection("A raw log belongs to a different App ID than the product identity probe.")
    versions = (partition or {}).get("versions", scope["filters"].get("versions", []))
    if versions and str(record.get("appVersionName") or "") not in versions:
        raise IncompleteCollection("The raw log version filter was ignored.")
    countries = (partition or {}).get("countries", scope["filters"].get("countries", []))
    if countries:
        names = country_names or {}
        allowed = {str(v) for v in countries} | {names.get(str(v), str(v)) for v in countries}
        if str(record.get("country") or "") not in allowed:
            raise IncompleteCollection("The raw log country filter was ignored or its label mapping changed.")
    if (partition or {}).get("brands") and str(record.get("brand") or "") not in partition["brands"]:
        raise IncompleteCollection("The raw log brand filter was ignored.")


def stream_logs(client, destination, query, expected, day, scope, app_id, country_names, progress=print):
    """Parse a complete response incrementally; never use the limit-derived total as proof."""
    import ijson
    from ijson.common import ObjectBuilder

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    counter, packages, app_ids = Counter(), Counter(), Counter()
    count = 0
    last_progress = time.monotonic()
    try:
        with client.session.post("https://data.hopemobi.com" + ENDPOINTS["logs"], json=query,
                                 timeout=(15, 300), allow_redirects=False, stream=True) as response:
            if response.status_code in (301, 302, 401, 403):
                raise PlatformError("The log session expired or permission is missing.")
            response.raise_for_status()
            if "html" in response.headers.get("content-type", ""):
                raise PlatformError("The log endpoint returned HTML instead of JSON.")
            response.raw.decode_content = True
            found_array, ended, builder, depth, metadata = False, False, None, 0, {}
            with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=3) as output:
                for prefix, event, value in ijson.parse(response.raw, use_float=True):
                    if builder is not None:
                        builder.event(event, value)
                        if event in ("start_map", "start_array"):
                            depth += 1
                        elif event in ("end_map", "end_array"):
                            depth -= 1
                        if depth == 0:
                            record, builder = builder.value, None
                            validate_log(record, day, scope, app_id, query, country_names)
                            key = (str(record["eventId"]), str(record.get("appVersionName") or ""))
                            counter[key] += 1
                            count += 1
                            if counter[key] > expected.get(key, 0):
                                raise IncompleteCollection("Raw counts exceed event aggregates (unregistered event, stale aggregate or ignored filter).")
                            packages[str(record.get("appPackageName") or "")] += 1
                            app_ids[str(record["appId"])] += 1
                            output.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                            if time.monotonic() - last_progress >= 15:
                                progress(f"{day} logs: {count:,}/{sum(expected.values()):,} streamed", flush=True)
                                last_progress = time.monotonic()
                        continue
                    if prefix == "aaData" and event == "start_array":
                        found_array = True
                    elif prefix == "aaData.item":
                        if event != "start_map":
                            raise IncompleteCollection("A log response contains a non-object record.")
                        builder = ObjectBuilder()
                        builder.event(event, value)
                        depth = 1
                    elif prefix == "" and event == "end_map":
                        ended = True
                    elif prefix in ("success", "msg", "error", "iTotalRecords", "iTotalDisplayRecords"):
                        metadata[prefix] = value
            if not found_array or not ended or metadata.get("success") is False or metadata.get("msg") or metadata.get("error"):
                raise PlatformError("The streaming log response is invalid or reports an application error.")
        if counter != expected:
            raise TruncatedLogs(f"Log response returned {count:,}/{sum(expected.values()):,} independently counted rows.")
        temporary.replace(destination)
        return {"records": count, "app_ids": dict(app_ids), "packages": dict(packages),
                "response_metadata": metadata, "query": query}
    except ijson.JSONError:
        raise IncompleteCollection("The log response contains invalid or truncated JSON.") from None
    finally:
        temporary.unlink(missing_ok=True)


def partition_logs(client, root, manifest, destination, query, expected, day, scope, app_id,
                   country_names, progress=print):
    """Fallback for a real whole-day cap, with an independent unknown-event check."""
    # Fetching only registry IDs would hide unregistered events. The live page
    # supports excludeEventIds; require an empty complementary partition too.
    registered = load_json(root / "event_registry.json")["candidate_event_ids"]
    unknown_q = log_query(scope, day, 1, excludeEventIds=registered)
    unknown = client.report("logs", unknown_q)
    if report_rows(unknown):
        raise IncompleteCollection("Unregistered raw events exist, or excludeEventIds was ignored; cannot prove full partition coverage.")
    check_path = destination.parent / "unregistered_event_check.json"
    dump_json(check_path, {"endpoint": ENDPOINTS["logs"], "query": unknown_q, "response": unknown,
                           "captured_at_utc": now_utc()})
    remember(root, manifest, check_path, kind="log_proof")
    parts, packages, app_ids = [], Counter(), Counter()
    for index, (key, number) in enumerate(sorted(expected.items())):
        if number == 0:
            continue
        event_id, version = key
        path = destination.parent / "parts" / f"{index:05d}.jsonl.gz"
        relative = path.relative_to(root).as_posix()
        part_query = log_query(scope, day, number+1, eventIds=[int(event_id)], versions=[version])
        if relative in manifest["files"]:
            metadata = manifest["files"][relative]
            if digest(path) != metadata["sha256"] or metadata.get("query") != part_query or metadata.get("rows") != number:
                raise IncompleteCollection("A saved log partition has changed or belongs to another query.")
            proof = metadata["proof"]
        else:
            proof = stream_logs(client, path, part_query, Counter({key: number}), day, scope, app_id,
                                country_names, progress)
            remember(root, manifest, path, kind="log_partition", rows=number, query=part_query, proof=proof)
        packages.update(proof["packages"])
        app_ids.update(proof["app_ids"])
        parts.append({"path": relative, "event_id": event_id, "version": version, "records": number})
    temporary = destination.with_suffix(".tmp")
    try:
        # Concatenated gzip members are lossless and can be read as one JSONL stream.
        with temporary.open("wb") as output:
            for part in parts:
                with child(root, part["path"]).open("rb") as input_stream:
                    shutil.copyfileobj(input_stream, output, 1024 * 1024)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {"records": sum(expected.values()), "app_ids": dict(app_ids), "packages": dict(packages),
            "query": query, "strategy": "event_version_partitions", "parts": parts,
            "unregistered_check": check_path.relative_to(root).as_posix(),
            "note": "Whole-day request truncated or rejected; all disjoint registered groups captured plus empty complementary event partition."}


def capture_logs_day(client, root, manifest, day, ids, country_names, progress=print):
    scope = manifest["scope"]
    q = event_query(scope, day, ids)
    before = client.report("events", q)
    expected = event_counts(before, day)
    directory = root / "raw/logs" / day
    before_path = directory / "before.json"
    if before_path.exists():
        previous = load_json(before_path)
        if previous["query"] != q or event_counts(previous["response"], day) != expected:
            raise IncompleteCollection("Event counts changed since this interrupted snapshot; start a new snapshot.")
    else:
        dump_json(before_path, {"endpoint": ENDPOINTS["events"], "query": q, "response": before,
                                "captured_at_utc": now_utc()})
        remember(root, manifest, before_path, kind="event_proof")
    sample_q = log_query(scope, day, 1)
    sample = report_rows(client.report("logs", sample_q))
    if sample:
        validate_log(sample[0], day, scope, country_names=country_names)
    app_id = str(sample[0]["appId"]) if sample else None
    if expected and app_id is None:
        raise IncompleteCollection("The log endpoint is empty although event counts are positive.")
    data_path = directory / "all.jsonl.gz"
    relative = data_path.relative_to(root).as_posix()
    progress(f"{day} logs: {sum(expected.values()):,} rows in {len(expected)} event/version groups", flush=True)
    if relative in manifest["files"]:
        meta = manifest["files"][relative]
        if digest(data_path) != meta["sha256"]:
            raise IncompleteCollection("Saved raw logs changed.")
        actual = Counter()
        for _, row in iter_jsonl(data_path):
            validate_log(row, day, scope, app_id, country_names=country_names)
            actual[(str(row["eventId"]), str(row.get("appVersionName") or ""))] += 1
        if actual != expected:
            raise IncompleteCollection("Saved raw logs differ from current event counts.")
        proof = load_json(directory / "stream_info.json")
    else:
        # There is no real offset/cursor. Stream the WHOLE unfiltered day and ask
        # for one extra row, so an unregistered event cannot be silently omitted.
        query = log_query(scope, day, sum(expected.values()) + 1)
        try:
            proof = stream_logs(client, data_path, query, expected, day, scope, app_id, country_names, progress)
        except (TruncatedLogs, requests.HTTPError) as exc:
            if isinstance(exc, requests.HTTPError) and (exc.response is None or exc.response.status_code not in (413, 500)):
                raise
            progress(f"{day} whole-day log limit encountered; trying disjoint event/version partitions", flush=True)
            proof = partition_logs(client, root, manifest, data_path, query, expected, day, scope,
                                   app_id, country_names, progress)
        dump_json(directory / "stream_info.json", proof)
        remember(root, manifest, directory / "stream_info.json", kind="log_proof")
        remember(root, manifest, data_path, kind="logs", rows=proof["records"], day=day)
    after = client.report("events", q)
    if event_counts(after, day) != expected:
        raise IncompleteCollection("Event counts changed during download; start a new snapshot after backfill stabilizes.")
    dump_json(directory / "after.json", {"endpoint": ENDPOINTS["events"], "query": q,
                                          "response": after, "captured_at_utc": now_utc()})
    remember(root, manifest, directory / "after.json", kind="event_proof")
    cohort_q = event_query(scope, day, ids, group=q["group"] + ["user_type"])
    cohort = saved_query(client, root, manifest, f"raw/logs/{day}/cohorts.json", "events", cohort_q)
    cohort_rows, cohort_totals = split_totals(cohort["response"], "events", day)
    projection = Counter()
    for row in cohort_rows:
        if row.get("userType") is None:
            raise IncompleteCollection("The event report ignored cohort grouping.")
        projection[(str(row["eventId"]), str(row.get("appVersionName") or ""))] += int(row["eventCount"])
    if projection != expected or (cohort_totals and int(cohort_totals[0]["eventCount"]) != sum(expected.values())):
        raise IncompleteCollection("New/returning user aggregates do not match all-user event counts.")
    result = {"path": relative, "records": proof["records"], "app_ids": proof["app_ids"],
              "packages": proof["packages"], "status": "complete",
              "before": before_path.relative_to(root).as_posix(),
              "after": f"raw/logs/{day}/after.json", "stream_info": f"raw/logs/{day}/stream_info.json",
              "cohorts": f"raw/logs/{day}/cohorts.json",
              "completion_basis": ("All disjoint event/version partitions plus empty unregistered-event complement; before = raw = after."
                  if proof.get("strategy") == "event_version_partitions" else
                  "Unfiltered, non-random whole-day response; exact event/version counts before = raw = after. Limit is expected+1.")}
    manifest["reports"].setdefault("logs", {})[day] = result
    dump_json(root / "manifest.json", manifest)
    progress(f"{day} logs: complete ({proof['records']:,} rows)", flush=True)
    return result


def verify_snapshot(root, scan_logs=True, allow_incomplete=False):
    root = Path(root).resolve()
    manifest = load_json(root / "manifest.json")
    if manifest.get("contract") != CONTRACT:
        raise IncompleteCollection("Unsupported snapshot contract.")
    scope = manifest["scope"]
    country_names = load_json(root / "capabilities.json")["country_names"]
    if not manifest.get("complete") and not allow_incomplete:
        raise IncompleteCollection("Snapshot incomplete; inspect manifest or explicitly allow partial analysis.")
    expected_days = set(scope["days"])
    for relative, info in manifest["files"].items():
        path = child(root, relative)
        if not path.is_file() or digest(path) != info["sha256"]:
            raise IncompleteCollection("A snapshot file is missing or its checksum changed.")
    for kind in scope["reports"]:
        days = manifest["reports"].get(kind, {})
        if manifest.get("complete") and set(days) != expected_days:
            raise IncompleteCollection("A complete snapshot is missing requested report days.")
        for day, report in days.items():
            if day not in expected_days:
                raise IncompleteCollection("The snapshot includes an unexpected day.")
            if kind != "logs":
                if "daily" not in report:
                    raise IncompleteCollection("An aggregate report lacks its baseline.")
                for info in report.values():
                    if info["path"] not in manifest["files"]:
                        raise IncompleteCollection("An aggregate file is not indexed.")
                    saved = load_json(child(root, info["path"]))
                    wanted = ad_query(scope["product"]["id"], day, scope["filters"], info["dimensions"]) if kind == "ad" else dict(
                        base_query(scope["product"]["id"], day, scope["filters"]), group=info["dimensions"])
                    if saved["query"] != wanted:
                        raise IncompleteCollection("A report query has a different product, day or filter scope.")
                    if saved.get("unavailable"):
                        if info["status"] != "unavailable":
                            raise IncompleteCollection("An unavailable query was marked as complete.")
                    else:
                        split_totals(saved["response"], kind, day)
                continue
            required = [report[k] for k in ("path", "before", "after", "stream_info", "cohorts")]
            if any(path not in manifest["files"] for path in required):
                raise IncompleteCollection("The log data or its reconciliation proof is not indexed.")
            before = load_json(child(root, report["before"]))
            after = load_json(child(root, report["after"]))
            wanted = event_query(scope, day, before["query"]["eventIds"])
            if before["query"] != wanted:
                raise IncompleteCollection("The independent event proof has a different query scope.")
            expected = event_counts(before["response"], day)
            if before["query"] != after["query"] or event_counts(after["response"], day) != expected:
                raise IncompleteCollection("Log count evidence changed before/after capture.")
            proof = load_json(child(root, report["stream_info"]))
            query = proof["query"]
            if query != log_query(scope, day, sum(expected.values()) + 1):
                raise IncompleteCollection("The log query has a different scope or unsupported filtering.")
            if query["productIds"] != [str(scope["product"]["id"])] or query.get("eventIds") or query.get("sampleSize"):
                raise IncompleteCollection("Raw capture was filtered by event or sampled.")
            if query.get("sampleMode") != "LATEST" or int(query["limit"]) != sum(expected.values()) + 1:
                raise IncompleteCollection("Log query lacks the verified non-random exhaustion contract.")
            if sum(expected.values()) != report["records"] or proof["records"] != report["records"]:
                raise IncompleteCollection("Manifest row count disagrees with independent event counts.")
            if proof.get("strategy") == "event_version_partitions":
                registered = load_json(root / "event_registry.json")["candidate_event_ids"]
                check = proof["unregistered_check"]
                if check not in manifest["files"]:
                    raise IncompleteCollection("Partitioned logs lack an indexed unregistered-event check.")
                value = load_json(child(root, check))
                if value["query"] != log_query(scope, day, 1, excludeEventIds=registered) or report_rows(value["response"]):
                    raise IncompleteCollection("Unknown-event complementary partition is not empty or has different scope.")
                covered = Counter()
                for part in proof["parts"]:
                    if part["path"] not in manifest["files"]:
                        raise IncompleteCollection("A log partition is missing from the snapshot index.")
                    key = (part["event_id"], part["version"])
                    if key in covered:
                        raise IncompleteCollection("A log partition is repeated.")
                    covered[key] = part["records"]
                if covered != expected:
                    raise IncompleteCollection("Partition coverage disagrees with independent event counts.")
            cohort = load_json(child(root, report["cohorts"]))
            if cohort["query"] != dict(wanted, group=wanted["group"] + ["user_type"]):
                raise IncompleteCollection("Cohort query has a different scope.")
            cohort_rows, _ = split_totals(cohort["response"], "events", day)
            projection = Counter()
            for row in cohort_rows:
                if row.get("userType") is None:
                    raise IncompleteCollection("Cohort grouping is absent.")
                projection[(str(row["eventId"]), str(row.get("appVersionName") or ""))] += int(row["eventCount"])
            if projection != expected:
                raise IncompleteCollection("Cohort counts disagree with the independent event total.")
            if scan_logs:
                actual, packages, app_ids = Counter(), Counter(), Counter()
                for _, row in iter_jsonl(child(root, report["path"])):
                    validate_log(row, day, scope, country_names=country_names)
                    actual[(str(row["eventId"]), str(row.get("appVersionName") or ""))] += 1
                    packages[str(row.get("appPackageName") or "")] += 1
                    app_ids[str(row["appId"])] += 1
                if actual != expected or dict(packages) != report["packages"] or dict(app_ids) != report["app_ids"]:
                    raise IncompleteCollection("Raw logs disagree with event/version, app or package evidence.")
    return manifest


def capture(args):
    reports = sorted(set(args.reports or ("ad", "overview", "logs")))
    filters = {"countries": sorted(set(args.country or [])), "versions": sorted(set(args.version or [])),
               "sources": sorted(set(args.ad_source or []))}
    if filters["sources"] and "logs" in reports:
        raise ValueError("Raw logs have no verified acquisition-source filter. Select ad/overview for --ad-source; capture all-user logs separately.")
    custom = load_json(args.views) if args.views else {}
    if not isinstance(custom, dict) or set(custom) - {"ad", "overview"} or any(not isinstance(v, dict) for v in custom.values()):
        raise ValueError("--views must contain ad/overview objects mapping view names to dimension lists.")
    old = None
    if args.snapshot:
        old = verify_snapshot(args.snapshot, scan_logs=False, allow_incomplete=True)
        if not args.product:
            args.product = old["scope"]["product"]["id"]
        if not args.start and not args.end and args.last_days is None:
            args.start, args.end = old["scope"]["days"][0], old["scope"]["days"][-1]
        if args.reports is None:
            reports = old["scope"]["reports"]
        for argument, name in (("country", "countries"), ("version", "versions"), ("ad_source", "sources")):
            if getattr(args, argument) is None:
                filters[name] = old["scope"]["filters"][name]
        if args.views is None:
            custom = old["scope"].get("custom_views", {})
    if not args.product:
        raise ValueError("Select --product by name or numeric ID; use products to list accessible products.")
    client = ReportClient()
    root, manifest = None, None
    try:
        capabilities = discover(client)
        product = resolve_product(capabilities["products"], args.product)
        if args.utc_offset is not None and args.utc_offset != capabilities["utc_offset"]:
            raise ValueError("--utc-offset differs from the authenticated platform timezone.")
        days, today = choose_dates(args.start, args.end, args.last_days, capabilities["utc_offset"], args.include_partial or bool(old))
        scope = {"product": product, "days": days, "utc_offset": capabilities["utc_offset"],
                 "reports": reports, "filters": filters, "custom_views": custom}
        if old:
            scope["product"] = old["scope"]["product"] if product["id"] == old["scope"]["product"]["id"] else product
            if scope != old["scope"]:
                raise IncompleteCollection("Resume scope differs; use a new snapshot directory.")
            root, manifest = Path(args.snapshot).resolve(), old
            if manifest.get("complete"):
                print(f"Reusing immutable complete snapshot: {root}", flush=True)
                return root
        else:
            stamp_name = datetime.now(timezone.utc).strftime("capture-%Y%m%dT%H%M%S%fZ")
            root = (args.data_dir or ROOT / "data/products") / product["id"] / f"{days[0]}_{days[-1]}" / stamp_name
            root.mkdir(parents=True, exist_ok=False)
            manifest = {"contract": CONTRACT, "scope": scope, "started_at_utc": now_utc(),
                        "platform_day_at_start": today, "complete": False, "status": "collecting",
                        "files": {}, "reports": {}, "limitations": []}
            dump_json(root / "manifest.json", manifest)
            dump_json(root / "capabilities.json", capabilities)
            remember(root, manifest, root / "capabilities.json", kind="capabilities")
        print(f"Snapshot: {root}\nProduct: {product['name']} (ID {product['id']}); UTC{scope['utc_offset']:+}; {days[0]} .. {days[-1]}", flush=True)
        if "ad" in reports and "attribute_catalogs.json" not in manifest["files"]:
            dump_json(root / "attribute_catalogs.json", product_catalogs(client, product["id"]))
            remember(root, manifest, root / "attribute_catalogs.json", kind="attribute_catalogs")
        for kind in ("ad", "overview"):
            if kind in reports:
                for day in days:
                    report_views(client, root, manifest, day, kind, capabilities, custom.get(kind))
        if "logs" in reports:
            registry_path = root / "event_registry.json"
            if registry_path.exists():
                registry = load_json(registry_path)
            else:
                payload = client._get("https://data.hopemobi.com/cat/religion/attribute/filter/local-event-name").json()
                values = report_rows(payload)
                ids = sorted({int(r["fieldValue"]) for r in values if str(r.get("fieldValue", "")).isdigit()})
                if not ids:
                    raise PlatformError("The platform event registry is empty.")
                registry = {"captured_at_utc": now_utc(), "candidate_event_ids": ids,
                            "events": [{"event_id": str(r["fieldValue"]), "name": r.get("fieldName"),
                                        "product_ids": r.get("appIds", [r.get("appId")])}
                                       for r in values if str(r.get("fieldValue", "")).isdigit()],
                            "note": "All visible registered IDs are queried, including shared SDK IDs. Raw downloads have no event-ID filter."}
                dump_json(registry_path, registry)
                remember(root, manifest, registry_path, kind="registry")
            for day in days:
                capture_logs_day(client, root, manifest, day, registry["candidate_event_ids"], capabilities["country_names"])
        limitations = []
        for kind in ("ad", "overview"):
            for day, views in manifest["reports"].get(kind, {}).items():
                for name, value in views.items():
                    for issue in value["issues"]:
                        limitations.append({"report": kind, "day": day, "view": name, **issue})
        partial = [day for day in days if day >= today]
        if partial:
            limitations.append({"type": "unfinished_platform_day", "days": partial})
        manifest.update(complete=not partial, status="partial_day" if partial else (
            "complete_with_limitations" if limitations else "complete"), limitations=limitations, finished_at_utc=now_utc())
        manifest.pop("last_failure", None)
        dump_json(root / "manifest.json", manifest)
        print(f"Capture finished: {root} ({manifest['status']})", flush=True)
        return root
    except Exception as exc:
        if root is not None and manifest is not None:
            manifest.update(complete=False, status="incomplete", last_failure={"type": type(exc).__name__, "at_utc": now_utc()})
            dump_json(root / "manifest.json", manifest)
        raise
    finally:
        client.close()


EXPORT_FILES = ("__init__.py", "platform.py", "collection.py", "toolkit.py", "toolkit_support.py",
                "toolkit_analysis.py", "run_toolkit.py", "TOOLKIT.md", "AI_GUIDE.md", "event_map.example.json")


def export_toolkit(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError("Export destination must not already exist; choose a new directory.")
    for name in EXPORT_FILES:
        if not (ROOT / name).is_file():
            raise ValueError("A toolkit source file is missing; cannot export a partial toolkit.")
    destination.mkdir(parents=True)
    for name in EXPORT_FILES:
        shutil.copyfile(ROOT / name, destination / name)
    (destination / "config_local.py").write_text('USERNAME = ""\nPASSWORD = ""\n', encoding="utf-8")
    (destination / "config_local.example.py").write_text('USERNAME = ""\nPASSWORD = ""\n', encoding="utf-8")
    (destination / "requirements.txt").write_text(
        "requests>=2.32,<3\nbeautifulsoup4>=4.12,<5\nijson>=3.3,<4\nopenpyxl>=3.1,<4\n", encoding="utf-8")
    (destination / ".gitignore").write_text("config_local.py\ndata/\noutput/\n__pycache__/\n.venv/\n", encoding="utf-8")
    (destination / "README.md").write_text((ROOT / "TOOLKIT.md").read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Code-only toolkit exported: {destination}\nExported credentials are empty; no local data or session files were copied.")
    print("Reminder: clear USERNAME and PASSWORD in your ORIGINAL config_local.py before sharing that original directory.")
    return destination


def parser():
    p = argparse.ArgumentParser(description="Portable Hopemobi product-data toolkit (read-only).")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("products", help="List accessible product names and numeric IDs")
    for name in ("fetch", "run"):
        cmd = sub.add_parser(name, help="Capture reports" if name == "fetch" else "Capture and analyze")
        cmd.add_argument("--product", "--product-id", help="Exact product name or numeric product ID")
        cmd.add_argument("--reports", nargs="+", choices=("ad", "overview", "logs"))
        cmd.add_argument("--start", help="First platform day, YYYY-MM-DD")
        cmd.add_argument("--end", help="Last platform day, YYYY-MM-DD (inclusive)")
        cmd.add_argument("--last-days", type=int, help="Complete platform days; default 7")
        cmd.add_argument("--utc-offset", type=int, help="Optional assertion of authenticated timezone")
        cmd.add_argument("--country", action="append", help="Country code; repeat to select multiple")
        cmd.add_argument("--version", action="append", help="Version name; repeat to select multiple")
        cmd.add_argument("--ad-source", action="append", help="Acquisition source (ad/overview only)")
        cmd.add_argument("--views", type=Path, help="JSON file of additional ad/overview grouping views")
        cmd.add_argument("--data-dir", type=Path, help="Capture root (default data/products)")
        cmd.add_argument("--snapshot", type=Path, help="Resume a snapshot using its saved scope")
        cmd.add_argument("--include-partial", action="store_true", help="Allow the unfinished platform day; marked incomplete")
        if name == "run":
            cmd.add_argument("--output", type=Path)
            cmd.add_argument("--event-map", type=Path)
            cmd.add_argument("--event-doc", type=Path)
            cmd.add_argument("--sheets", nargs="+")
            cmd.add_argument("--allow-incomplete", action="store_true")
    cmd = sub.add_parser("analyze", help="Analyze a local snapshot without login or network")
    cmd.add_argument("--snapshot", type=Path, required=True)
    cmd.add_argument("--output", type=Path)
    cmd.add_argument("--event-map", type=Path)
    cmd.add_argument("--event-doc", type=Path)
    cmd.add_argument("--sheets", nargs="+")
    cmd.add_argument("--allow-incomplete", action="store_true")
    cmd = sub.add_parser("verify", help="Check file hashes and raw count evidence offline")
    cmd.add_argument("--snapshot", type=Path, required=True)
    cmd.add_argument("--quick", action="store_true", help="Check hashes and proofs; skip parsing every raw row")
    cmd = sub.add_parser("export-toolkit", help="Export code and empty configuration only")
    cmd.add_argument("--output", type=Path, required=True)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "products":
            client = ReportClient()
            try:
                value = discover(client)
                print(json.dumps({"utc_offset": value["utc_offset"], "products": value["products"]}, ensure_ascii=False, indent=2))
            finally:
                client.close()
        elif args.command == "export-toolkit":
            export_toolkit(args.output)
        elif args.command == "verify":
            manifest = verify_snapshot(args.snapshot, scan_logs=not args.quick)
            print(json.dumps({"status": manifest["status"], "files": len(manifest["files"]),
                              "log_rows": sum(v["records"] for v in manifest["reports"].get("logs", {}).values())}, ensure_ascii=False))
        else:
            if args.command in ("fetch", "run"):
                args.snapshot = capture(args)
                if args.command == "fetch":
                    return 0 if load_json(args.snapshot / "manifest.json")["complete"] else 4
            from .toolkit_analysis import analyze_snapshot
            output = analyze_snapshot(args.snapshot, args.output, args.event_map, args.event_doc,
                                      args.sheets, args.allow_incomplete)
            print(f"Analysis: {output}")
        return 0
    except CredentialsRequired:
        print(f"Fill USERNAME and PASSWORD at the top of {ROOT / 'config_local.py'}; do not send credentials in chat.", file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"Platform network error ({type(exc).__name__}); saved checkpoints can be resumed.", file=sys.stderr)
        return 3
    except (PlatformError, IncompleteCollection, ValueError, OSError, KeyError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
