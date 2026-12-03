"""CLI for reproducible event-log capture and analysis."""

import argparse
import json
import sys
from pathlib import Path

import requests

from .analysis import analyze
from .catalog import read_catalog
from .collection import IncompleteCollection, verify_inputs
from .platform import CredentialsRequired, PlatformClient, PlatformError
from .project import DEFAULT_APP_ID, DEFAULT_CODE_DIR, DEFAULT_DATE, DEFAULT_EVENT_DOC, ROOT, collect_source_evidence
from .storage import day_bounds, import_logs


def parser():
    result = argparse.ArgumentParser(description="Hopemobi event-log analysis (Android source remains read-only).")
    result.add_argument("command", choices=["fetch", "analyze", "run", "discover", "catalog", "roi"])
    result.add_argument("--compare-dates", nargs="*", default=["2026-09-13", "2026-09-15"])
    result.add_argument("--offline", action="store_true", help="ROI: reuse captured inputs without network access")
    result.add_argument("--project", choices=["glow_burn"], default="glow_burn")
    result.add_argument("--date", default=DEFAULT_DATE)
    result.add_argument("--app-id", default=DEFAULT_APP_ID)
    result.add_argument("--version", help="Optional version filter; default: all versions")
    result.add_argument("--utc-offset", type=float, default=-8)
    result.add_argument("--data-dir", type=Path)
    result.add_argument("--output", type=Path)
    result.add_argument("--input", type=Path, nargs="+", help="Offline JSON/JSONL/JSONL.GZ files (completeness unverified)")
    result.add_argument("--event-doc", type=Path, default=DEFAULT_EVENT_DOC)
    result.add_argument("--code-dir", type=Path, default=DEFAULT_CODE_DIR)
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    data_dir = args.data_dir or ROOT / "data" / args.project / args.date
    output = args.output or ROOT / "output" / args.project / args.date
    try:
        day_bounds(args.date, args.utc_offset)
        if args.command == "roi":
            from .roi import run_roi
            for date in args.compare_dates:
                day_bounds(date, args.utc_offset)
            run_roi(args)
            return 0
        if args.command == "discover":
            client = PlatformClient()
            try:
                print(json.dumps(client.discover(data_dir / "discovery"), ensure_ascii=False))
            finally:
                client.close()
            return 0
        if args.command == "catalog":
            output.mkdir(parents=True, exist_ok=True)
            for name, value in (("event_catalog", read_catalog(args.event_doc)), ("source_evidence", collect_source_evidence(args.code_dir))):
                (output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Catalog and source references: {output}")
            return 0
        if args.command in {"fetch", "run"}:
            client = PlatformClient()
            try:
                client.fetch_logs(data_dir, args.date, args.app_id, args.version, args.utc_offset)
            finally:
                client.close()
            if args.command == "fetch":
                print(f"Capture saved: {data_dir}")
                return 0
        if args.input:
            paths, manifest = args.input, None
        else:
            paths, manifest = verify_inputs(data_dir)
            scope = manifest.get("scope", {})
            if scope.get("date") != args.date or str(scope.get("app_id")) != args.app_id or scope.get("utc_offset") != args.utc_offset:
                raise IncompleteCollection("The manifest date, app or timezone differs from the requested analysis.")
        if not paths:
            raise IncompleteCollection("No captured log pages are available.")
        output.mkdir(parents=True, exist_ok=True)
        database = output / "events.sqlite"
        count = import_logs(paths, database, args.utc_offset)
        if manifest and count != manifest["records"]:
            raise IncompleteCollection("Imported row count differs from the collection manifest.")
        print(f"Imported {count} rows. Building report...")
        quality = analyze(database, args.date, output, read_catalog(args.event_doc), collect_source_evidence(args.code_dir), manifest, args.utc_offset, args.version)
        print(f"Report: {output / 'report.md'}")
        print(f"Excel: {output / 'analysis.xlsx'}")
        print(f"Collection complete: {quality['complete']}; selected rows: {quality['day_rows']}")
        return 0
    except CredentialsRequired as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        # Requests exceptions can contain callback URLs or server bodies. Do not echo them.
        print(f"Platform network error ({type(exc).__name__}); capture can be resumed.", file=sys.stderr)
        return 3
    except (PlatformError, IncompleteCollection, ValueError, OSError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
