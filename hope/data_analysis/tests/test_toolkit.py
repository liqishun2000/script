import contextlib
import copy
import gzip
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from hope.data_analysis.collection import IncompleteCollection
from hope.data_analysis.toolkit import (
    TruncatedLogs, additive_differences, capture_logs_day, export_toolkit,
    grouping_issues, log_query, main, remember, report_views, saved_query, stream_logs,
    verify_snapshot,
)
from hope.data_analysis.toolkit_analysis import ad_metrics, analyze_snapshot, overview_metrics, parameters
from hope.data_analysis.toolkit_support import (
    CONTRACT, ENDPOINTS, bounds, choose_dates, digest, dump_json, event_counts,
    load_json, report_rows, resolve_product, split_totals,
)

DAY = "2026-11-28"


def scope():
    return {"product": {"id": "1113", "name": "A renamed product"}, "days": [DAY],
            "reports": ["ad", "logs", "overview"], "utc_offset": -8,
            "filters": {"countries": [], "versions": [], "sources": []}, "custom_views": {}}


def row(eid, user="u1", **extra):
    start, _ = bounds(DAY, -8)
    return {"id": 0, "eventId": eid, "appId": 123456, "appPackageName": "example.test",
            "appVersionName": "2.0", "userPseudoId": user, "eventTime": int((start+10)*1000),
            "clientTime": int((start+9)*1000), "country": "United States", "brand": "brand",
            "params": '{"scene":"4"}', "userType": 1, **extra}


class Response:
    def __init__(self, value=None, raw=None):
        self.raw = io.BytesIO(raw if raw is not None else json.dumps(value).encode())
        self.status_code = 200
        self.headers = {"content-type": "application/json"}

    def raise_for_status(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.raw.close()


class FakeClient:
    def __init__(self, records):
        self.records = records
        self.session = SimpleNamespace(post=self.post)
        self.calls = []
        self.truncate = None
        self.change_after = False
        self.aggregate_calls = 0
        self.cap_whole_day = False

    def post(self, url, json=None, **kwargs):
        records = self.selected(json)[:int(json["limit"])]
        if self.cap_whole_day and not json.get("eventIds"):
            records = records[:1]
        if self.truncate is not None:
            records = records[:self.truncate]
        return Response({"aaData": records, "iTotalRecords": len(records), "iTotalDisplayRecords": len(records)})

    def selected(self, q):
        return [r for r in self.records if (not q.get("eventIds") or r["eventId"] in q["eventIds"])
                and (not q.get("versions") or r["appVersionName"] in q["versions"])
                and r["eventId"] not in q.get("excludeEventIds", [])]

    def report(self, kind, query):
        self.calls.append((kind, copy.deepcopy(query)))
        if kind == "logs":
            return {"aaData": self.selected(query)[:int(query["limit"])]}
        if kind == "events":
            self.aggregate_calls += 1
            counts = Counter()
            cohort = "user_type" in query["group"]
            for i, record in enumerate(self.records):
                key = (record["eventId"], record["appVersionName"], str(i % 2) if cohort else None)
                counts[key] += 1
            rows = [{"eventDate": int(DAY.replace("-", "")), "eventId": key[0],
                     "appVersionName": key[1], "eventCount": n, "userCount": 1,
                     **({"userType": key[2]} if cohort else {})} for key, n in counts.items()]
            if self.change_after and self.aggregate_calls == 2:
                rows[0]["eventCount"] += 1
            return {"aaData": [{"eventCount": sum(r["eventCount"] for r in rows)}, *rows]}
        raise AssertionError(kind)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "snapshot"
        self.root.mkdir()
        self.manifest = {"contract": CONTRACT, "scope": scope(), "complete": False,
                         "status": "collecting", "files": {}, "reports": {}, "limitations": []}
        dump_json(self.root / "manifest.json", self.manifest)
        dump_json(self.root / "capabilities.json", {"country_names": {"US": "United States"}})
        remember(self.root, self.manifest, self.root / "capabilities.json", kind="capabilities")

    def stream(self, records, expected=None, raw=None):
        client = FakeClient(records)
        if raw is not None:
            client.session = SimpleNamespace(post=lambda *a, **k: Response(raw=raw))
        expected = expected if expected is not None else Counter((str(r["eventId"]), r["appVersionName"]) for r in records)
        path = self.root / "stream.jsonl.gz"
        proof = stream_logs(client, path, log_query(scope(), DAY, sum(expected.values())+1),
                            expected, DAY, scope(), "123456", {})
        return path, proof


class ScopeTests(unittest.TestCase):
    def test_complete_days_use_platform_not_shanghai(self):
        now = datetime(2026, 11, 30, 7, 59, tzinfo=timezone.utc)
        days, today = choose_dates(now=now)
        self.assertEqual(today, "2026-11-29")
        self.assertEqual(days, [f"2026-11-{d}" for d in range(22, 29)])
        days, _ = choose_dates(now=now.replace(hour=8))
        self.assertEqual(days[-1], "2026-11-29")

    def test_partial_future_and_conflicting_dates_rejected(self):
        now = datetime(2026, 11, 30, 7, tzinfo=timezone.utc)
        for kwargs in ({"start": DAY}, {"last_days": 0},
                       {"start": DAY, "end": DAY, "last_days": 7},
                       {"start": DAY, "end": "2026-11-30"},
                       {"start": DAY, "end": "2026-11-29"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                choose_dates(now=now, **kwargs)
        days, _ = choose_dates(DAY, "2026-11-29", include_partial=True, now=now)
        self.assertEqual(len(days), 2)

    def test_product_switch_rename_and_ambiguity(self):
        products = [{"id": "1113", "name": "Chair Workout\u200b"}, {"id": "5", "name": "Music"}]
        self.assertEqual(resolve_product(products, "Chair Workout")["id"], "1113")
        self.assertEqual(resolve_product(products, "5")["name"], "Music")
        with self.assertRaises(ValueError):
            resolve_product(products, "Chair")
        with self.assertRaises(ValueError):
            resolve_product(products + [{"id": "6", "name": "Music"}], "Music")


class AggregateTests(unittest.TestCase):
    def test_total_not_counted_twice_and_unknown_fields_preserved(self):
        payload = {"aaData": [{"dateTime": 0, "impression": 10},
                              {"dateTime": 20261128, "impression": 10, "futureField": "keep"}]}
        detail, total = split_totals(payload, "ad", DAY)
        self.assertEqual(sum(r["impression"] for r in detail), 10)
        self.assertEqual(len(total), 1)
        self.assertEqual(detail[0]["futureField"], "keep")

    def test_truncated_aggregate_and_wrong_day_fail(self):
        with self.assertRaises(IncompleteCollection):
            split_totals({"aaData": [], "iTotalRecords": 100}, "ad", DAY)
        with self.assertRaises(IncompleteCollection):
            split_totals({"aaData": [{"dateTime": 20261127}]}, "ad", DAY)

    def test_response_envelopes_and_application_errors(self):
        for payload in ([{}], {"aaData": [{}]}, {"data": [{}]}):
            self.assertEqual(report_rows(payload), [{}])
        with self.assertRaises(RuntimeError):
            report_rows({"success": False, "aaData": []})

    def test_metric_formulas_and_null_denominators(self):
        ad = ad_metrics({"request": 100, "matched": 50, "impression": 10, "click": 2, "estEarning": 1, "dau": 5})
        self.assertEqual(ad, {"fill_rate": .5, "show_rate": .2, "ctr": .2, "ecpm": 100, "aipu": 2})
        overview = overview_metrics({"revenue": 20, "nuERevenue": 4, "adsCost": 8, "amount": 2, "dnu": 2, "adConversion": 4})
        self.assertEqual(overview["roi_d0"], .4)
        self.assertEqual(overview["profit"], 10)
        self.assertEqual(overview["cpi"], 2)
        self.assertIsNone(ad_metrics({})["show_rate"])

    def test_unique_users_not_additive_metric(self):
        self.assertEqual(additive_differences([{"dau": 5, "impression": 5}, {"dau": 5, "impression": 5}],
                                              {"dau": 5, "impression": 10}, ["impression"]), [])

    def test_ignored_grouping_and_duplicate_keys_detected(self):
        self.assertTrue(grouping_issues([{"dateTime": 20261128}], ["date", "ad_unit"], "ad"))
        rows = [{"dateTime": 20261128, "adType": 1}] * 2
        self.assertTrue(grouping_issues(rows, ["date", "ad_type"], "ad"))


class StreamingTests(Case):
    def test_preserves_identical_id_zero_rows(self):
        records = [row(40300), row(40300)]
        path, proof = self.stream(records)
        with gzip.open(path, "rt", encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 2)
        self.assertEqual(proof["records"], 2)

    def test_limit_total_not_accepted_as_complete(self):
        with self.assertRaises(TruncatedLogs):
            self.stream([row(40300)], Counter({("40300", "2.0"): 2}))
        self.assertFalse((self.root / "stream.jsonl.gz").exists())

    def test_unknown_event_and_wrong_product_fail(self):
        with self.assertRaises(IncompleteCollection):
            self.stream([row(99999)], Counter({("40300", "2.0"): 1}))
        with self.assertRaises(IncompleteCollection):
            self.stream([row(40300, appId=8)])

    def test_invalid_json_and_server_day_boundary(self):
        with self.assertRaises(IncompleteCollection):
            self.stream([], raw=b'{"aaData":[{"eventId":')
        _, end = bounds(DAY, -8)
        with self.assertRaises(IncompleteCollection):
            self.stream([row(40300, eventTime=int(end*1000))])

    def test_empty_day_verified_with_unfiltered_request(self):
        path, proof = self.stream([])
        self.assertTrue(path.exists())
        self.assertEqual(proof["records"], 0)

    def test_cohorts_are_independent_and_resume_uses_saved_day(self):
        client = FakeClient([row(40300), row(40301, user="u2")])
        capture_logs_day(client, self.root, self.manifest, DAY, [40300, 40301], {}, progress=lambda *a, **k: None)
        before_hash = digest(self.root / "raw/logs" / DAY / "all.jsonl.gz")
        client.session = SimpleNamespace(post=Mock(side_effect=AssertionError("Raw day must be reused")))
        capture_logs_day(client, self.root, self.manifest, DAY, [40300, 40301], {}, progress=lambda *a, **k: None)
        self.assertEqual(digest(self.root / "raw/logs" / DAY / "all.jsonl.gz"), before_hash)
        cohorts = load_json(self.root / "raw/logs" / DAY / "cohorts.json")["response"]["aaData"]
        self.assertIn("0", [r.get("userType") for r in cohorts])

    def test_changed_counts_cannot_complete_capture(self):
        client = FakeClient([row(40300)])
        client.change_after = True
        with self.assertRaises(IncompleteCollection):
            capture_logs_day(client, self.root, self.manifest, DAY, [40300], {}, progress=lambda *a, **k: None)
        self.assertNotIn(DAY, self.manifest["reports"].get("logs", {}))

    def test_truncated_day_partitions_and_excludes_unknown_events(self):
        dump_json(self.root / "event_registry.json", {"candidate_event_ids": [40300, 40301]})
        remember(self.root, self.manifest, self.root / "event_registry.json", kind="registry")
        client = FakeClient([row(40300), row(40300), row(40301)])
        client.cap_whole_day = True
        capture_logs_day(client, self.root, self.manifest, DAY, [40300, 40301], {}, progress=lambda *a, **k: None)
        proof = load_json(self.root / "raw/logs" / DAY / "stream_info.json")
        self.assertEqual(proof["strategy"], "event_version_partitions")
        self.assertEqual(len(proof["parts"]), 2)
        self.manifest["scope"]["reports"] = ["logs"]
        self.manifest.update(complete=True, status="complete")
        dump_json(self.root / "manifest.json", self.manifest)
        verify_snapshot(self.root)
        with gzip.open(self.root / "raw/logs" / DAY / "all.jsonl.gz", "rt", encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 3)

    def test_partition_complement_rejects_unregistered_events(self):
        dump_json(self.root / "event_registry.json", {"candidate_event_ids": [40300]})
        remember(self.root, self.manifest, self.root / "event_registry.json", kind="registry")
        client = FakeClient([row(40300), row(99999)])
        client.cap_whole_day = True
        with self.assertRaises(IncompleteCollection):
            capture_logs_day(client, self.root, self.manifest, DAY, [40300, 99999], {}, progress=lambda *a, **k: None)


class HandoffTests(Case):
    def test_unavailable_os_and_server_error_do_not_become_zero_activity(self):
        def query(kind, q):
            dimensions = q["visibles"]
            if "operating_system" in dimensions:
                return {"aaData": []}
            if "country" in dimensions and "ad_unit" in dimensions:
                response = requests.Response()
                response.status_code = 500
                raise requests.HTTPError(response=response)
            fields = {"date": ("dateTime", 20261128), "product": ("productId", 1113),
                      "ad_type": ("adType", 1), "country": ("countryCode", "US"), "ad_unit": ("adUnitId", "unit")}
            data = {fields[d][0]: fields[d][1] for d in dimensions}
            data.update(request=100, matched=50, impression=10, click=2, estEarning=1)
            return {"aaData": [{"dateTime": 0, "impression": 10}, data]}
        client = Mock()
        client.report.side_effect = query
        result = report_views(client, self.root, self.manifest, DAY, "ad",
                              {"ad_dimensions": ["date", "product", "operating_system", "ad_type", "country", "ad_unit"]},
                              progress=lambda *a, **k: None)
        self.assertEqual(result["operating_system"]["status"], "unavailable")
        self.assertEqual(result["detail"]["status"], "unavailable")
        self.assertEqual(result["detail_without_country"]["status"], "complete")
        failed = load_json(self.root / result["detail"]["path"])
        self.assertIsNone(failed["response"])
        self.assertEqual(failed["status_code"], 500)

    def test_unsupported_log_source_filter_fails_before_login(self):
        with patch("hope.data_analysis.toolkit.ReportClient", side_effect=AssertionError("Should reject before login")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["fetch", "--product", "1113", "--ad-source", "google"]), 4)

    def test_offline_analysis_reproducible_and_checks_input_hash(self):
        records = [row(40300), row(40300), row(40301, user="u2", params='{"scene":"4","errorCode":"blocked"}')]
        capture_logs_day(FakeClient(records), self.root, self.manifest, DAY, [40300, 40301], {}, progress=lambda *a, **k: None)
        self.manifest["scope"]["reports"] = ["logs"]
        self.manifest.update(complete=True, status="complete")
        dump_json(self.root / "manifest.json", self.manifest)
        output = Path(self.tmp.name) / "analysis"
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Offline analysis used network")), contextlib.redirect_stdout(io.StringIO()):
            analyze_snapshot(self.root, output)
            first = load_json(output / "analysis_manifest.json")["files"]
            (output / "user-note.txt").write_text("keep")
            analyze_snapshot(self.root, output)
        self.assertEqual(first, load_json(output / "analysis_manifest.json")["files"])
        self.assertEqual((output / "user-note.txt").read_text(), "keep")
        with contextlib.closing(sqlite3.connect(output / "events.sqlite")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM platform_event_counts WHERE user_type='0'").fetchone()[0], 2)
        verify_snapshot(self.root)
        raw = self.root / "raw/logs" / DAY / "all.jsonl.gz"
        with raw.open("ab") as f:
            f.write(b"changed")
        with self.assertRaises(IncompleteCollection):
            verify_snapshot(self.root)

    def test_incomplete_snapshot_rejected(self):
        with self.assertRaises(IncompleteCollection):
            verify_snapshot(self.root)

    def test_export_is_portable_and_contains_only_empty_credentials(self):
        dest = Path(self.tmp.name) / "a renamed directory"
        with contextlib.redirect_stdout(io.StringIO()):
            export_toolkit(dest)
        self.assertEqual((dest / "config_local.py").read_text(), 'USERNAME = ""\nPASSWORD = ""\n')
        self.assertFalse((dest / "data").exists())
        self.assertFalse((dest / "output").exists())
        result = subprocess.run([sys.executable, "-B", str(dest / "run_toolkit.py"), "--help"], cwd=self.tmp.name,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("export-toolkit", result.stdout)
        with self.assertRaises(ValueError):
            export_toolkit(dest)

    def test_exported_tool_runs_offline_analysis_in_isolated_python(self):
        capture_logs_day(FakeClient([row(40300)]), self.root, self.manifest, DAY, [40300], {}, progress=lambda *a, **k: None)
        self.manifest["scope"]["reports"] = ["logs"]
        self.manifest.update(complete=True, status="complete")
        dump_json(self.root / "manifest.json", self.manifest)
        destination = Path(self.tmp.name) / "copied-tool"
        with contextlib.redirect_stdout(io.StringIO()):
            export_toolkit(destination)
        result = subprocess.run([sys.executable, "-I", "-B", str(destination / "run_toolkit.py"), "analyze",
                                 "--snapshot", str(self.root), "--output", str(Path(self.tmp.name) / "isolated-analysis")],
                                cwd=self.tmp.name, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(load_json(Path(self.tmp.name) / "isolated-analysis/summary.json")["log_records"], 1)

    def test_query_cache_not_reused_for_other_product(self):
        client = Mock()
        client.report.return_value = {"aaData": []}
        saved_query(client, self.root, self.manifest, "raw/test.json", "ad", {"productIds": [1113]})
        with self.assertRaises(IncompleteCollection):
            saved_query(client, self.root, self.manifest, "raw/test.json", "ad", {"productIds": [5]})

    def test_raw_parameter_errors_preserved_as_issues(self):
        self.assertEqual(parameters({"params": "invalid"})[1], ["invalid_params_json"])
        self.assertEqual(parameters({"params": [{"key": "scene", "value": "4"}]})[0], {"scene": "4"})


if __name__ == "__main__":
    unittest.main()
