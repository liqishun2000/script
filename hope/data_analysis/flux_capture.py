"""Capture small, read-only Antivirus Flux aggregates for release diagnosis.

Run from E:\\code\\py:
    python -m hope.data_analysis.flux_capture --date 2026-10-09 --date 2026-10-10
Credentials are loaded privately by PlatformClient from config_local.py.
"""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .capture import aggregate_filters
from .platform import PlatformClient, PlatformError
from .project import ROOT

PRODUCT_ID = 912
SNAPSHOT_DIRECTORY = ROOT / "data/antivirus_flux/2026-10-12"
SPECS = {
    "notification_os": ([100214], ["os_version_name"]),
    "notification_controls": ([100206, 100210], ["country", "source"]),
    "lifecycle": (
        [100101, 100103, 100104, 100107, 100109, 100110, 100111, 100112,
         100203, 100301, 100302], [],
    ),
    "ad_segments": ([40300, 40301, 40302], ["mbr_type", "ad_type"]),
}


def validate_response(response, dimensions):
    if response.get("success") is False:
        raise PlatformError("The report rejected the query.")
    totals = [row["eventCount"] for row in response["aaData"] if row.get("eventId") is None]
    rows = [row for row in response["aaData"] if row.get("eventId") is not None]
    if len(totals) != 1 or totals[0] != sum(row["eventCount"] for row in rows):
        raise PlatformError("The groups do not reconcile to the event total.")
    fields = {"os_version_name": "osVersionName", "mbr_type": "mbrType", "ad_type": "adType",
              "country": "country", "source": "source"}
    for dimension in dimensions:
        if rows and not any(fields[dimension] in row for row in rows):
            raise PlatformError(f"The report did not return {dimension}; the grouping was ignored.")
    return rows, totals[0]


def capture(client, date, kind, directory):
    path = Path(directory) / f"{kind}_{date}.json"
    event_ids, dimensions = SPECS[kind]
    if path.exists():
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if snapshot["query"]["productIds"] != [PRODUCT_ID]:
            raise PlatformError("The saved snapshot belongs to another product.")
        validate_response(snapshot["response"], dimensions)
        print(f"Reuse {path.name}", flush=True)
        return
    filters = aggregate_filters(client, date, PRODUCT_ID, event_ids)
    filters["group"] += ["user_type"] + dimensions
    print(f"Query {path.name}", flush=True)
    response = client.query("events", filters)
    # Validate the event partition using event counts, not distinct user counts.
    rows, total = validate_response(response, dimensions)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "query": filters, "response": response,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(rows)} groups; {total} events", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", action="append", required=True)
    parser.add_argument("--kind", choices=SPECS, action="append")
    parser.add_argument("--directory", type=Path, default=SNAPSHOT_DIRECTORY)
    args = parser.parse_args()
    for date in args.date:
        datetime.strptime(date, "%Y-%m-%d")
    client = PlatformClient()
    try:
        client.login()
        for date in args.date:
            for kind in args.kind or SPECS:
                capture(client, date, kind, args.directory)
    finally:
        client.close()


if __name__ == "__main__":
    main()
