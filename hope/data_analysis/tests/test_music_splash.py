import contextlib
import io
import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from hope.data_analysis.collection import IncompleteCollection, Page, collect, write_json
from hope.data_analysis.music_splash import (
    APP_ID, PACKAGE, analyze_snapshot, build_attempts, load_snapshot, main,
    normalize_rows, query_day, raw_groups, scope, sha256, summarize_attempts,
)
from hope.data_analysis.platform import PlatformClient
from hope.data_analysis.storage import day_bounds

DATE = "2026-10-20"
COMPARE = "2026-10-19"
VERSION = "1.2.0.0"


def record(eid, seconds=100, *, date=DATE, user="u1", scene=None, cohort="0", package=PACKAGE,
           client=None, params=None, version=VERSION):
    start = day_bounds(date)[0]
    p = dict(params or {})
    if scene is not None:
        p["scene"] = str(scene)
    return {"id": 0, "eventId": eid, "userPseudoId": user, "appId": APP_ID,
        "appPackageName": package, "appVersionName": version, "country": "BD", "osVersionName": "14",
        "eventTime": int((start + seconds) * 1000),
        "clientTime": int((start + (seconds if client is None else client)) * 1000),
        "params": json.dumps(p), "adType": "1", "userType": 1, "_cohort": cohort}


def aggregate(records, scene=False):
    dims = Counter()
    for r in records:
        date = datetime.fromtimestamp(r["eventTime"] / 1000, timezone(timedelta(hours=-8))).strftime("%Y%m%d")
        dims[(date, r["eventId"], r["appVersionName"], r["_cohort"], json.loads(r["params"]).get("scene", "") if scene else "")] += 1
    rows = [{"eventId": None, "eventCount": len(records), "userCount": len({r['userPseudoId'] for r in records})}]
    for (date, eid, version, cohort, value), count in dims.items():
        item = {"eventDate": int(date), "eventId": int(eid), "appVersionName": version,
                "userType": int(cohort), "eventCount": count, "userCount": 1}
        if scene:
            item["params"] = value
        rows.append(item)
    return {"aaData": rows}


def normalized(records):
    return normalize_rows([(f"page:{i}", DATE, {"cohort": r["_cohort"], "record": r}) for i, r in enumerate(records)])


class FakeClient:
    filters = staticmethod(PlatformClient.filters)

    def __init__(self, records, *, truncated=False, ignore_cohort=False, changing=False):
        self.records = records
        self.calls = []
        self.truncated = truncated
        self.ignore_cohort = ignore_cohort
        self.changing = changing
        self.event_calls = 0

    def query(self, kind, query):
        self.calls.append((kind, dict(query)))
        rows = self.records
        if query.get("versions"):
            rows = [r for r in rows if r["appVersionName"] in query["versions"]]
        if query.get("eventIds"):
            rows = [r for r in rows if r["eventId"] in query["eventIds"]]
        if query.get("userTypes") and not self.ignore_cohort:
            rows = [r for r in rows if r["_cohort"] in query["userTypes"]]
        if kind == "events":
            self.event_calls += 1
            payload = aggregate(rows)
            if self.changing and self.event_calls == 3:
                payload["aaData"][0]["eventCount"] += 1
                payload["aaData"][1]["eventCount"] += 1
            return payload
        return {"aaData": rows[:-1] if self.truncated else rows}


class CaptureTests(unittest.TestCase):
    def test_exact_server_cohorts_override_misleading_raw_user_type(self):
        records = [record(40300, scene=4), record(40300, user="old", scene=5, cohort="1")]
        client = FakeClient(records)
        captured, proof = query_day(client, DATE)
        self.assertEqual([e["cohort"] for e in captured], ["0", "1"])
        self.assertTrue(all(r["record"]["userType"] == 1 for r in captured))
        self.assertEqual(proof["attempts"], 1)
        self.assertTrue(all(not q["userIds"] for _, q in client.calls))

    def test_product_selector_other_packages_are_preserved_for_separate_analysis(self):
        records = [record(40300, scene=4), record(40300, user="test", scene=4, package="com.terhy.player.kb")]
        rows, _ = query_day(FakeClient(records), DATE)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["record"]["appPackageName"] for r in rows}, {PACKAGE, "com.terhy.player.kb"})

    def test_ignored_cohort_filter_is_rejected(self):
        records = [record(40300, scene=4), record(40300, user="old", scene=5, cohort="1")]
        with self.assertRaisesRegex(IncompleteCollection, "cohort filter"):
            query_day(FakeClient(records, ignore_cohort=True), DATE)

    def test_truncation_cannot_be_accepted_using_response_total(self):
        client = FakeClient([record(40300, scene=4), record(40301, 105, scene=4)], truncated=True)
        with self.assertRaises(IncompleteCollection):
            query_day(client, DATE)
        self.assertEqual(len([1 for kind, _ in client.calls if kind == "logs"]), 3)

    def test_changed_aggregate_retries_a_complete_snapshot(self):
        rows, proof = query_day(FakeClient([record(40300, scene=4)], changing=True), DATE)
        self.assertEqual(proof["attempts"], 2)
        self.assertEqual(len(rows), 1)


class EntryTests(unittest.TestCase):
    def flow(self, *records):
        return build_attempts(normalized(list(records)))

    def test_duplicate_impressions_preserve_raw_rate_and_one_successful_entry(self):
        rows = normalized([record(40300, scene=4), record(40301, 105, scene=4), record(40301, 105, scene=4)])
        aa, _, orphan = build_attempts(rows)
        raw = raw_groups(rows, ["date", "version", "scene"])[0]
        grouped = summarize_attempts(aa, ["scene"])[0]
        self.assertEqual((raw["triggers"], raw["impressions"], raw["show_rate_percent"]), (1, 2, 200))
        self.assertEqual((grouped["shown_entries"], grouped["entry_success_percent"]), (1, 100))
        self.assertTrue(aa[0]["multiple_impressions"])
        self.assertFalse(orphan)

    def test_impression_later_than_90_seconds_is_retained(self):
        aa, _, orphan = self.flow(record(40300, scene=5), record(101301, 104, scene=5), record(40301, 220, scene=5))
        self.assertEqual(aa[0]["first_show_seconds"], 120)
        self.assertEqual(aa[0]["cause"], "shown")
        self.assertFalse(orphan)

    def test_next_opening_prevents_stealing_previous_scene_callback(self):
        aa, _, orphan = self.flow(record(40300, scene=4), record(100101, 109),
                                  record(40300, 110, scene=5), record(40301, 112, scene=4))
        self.assertTrue(all(a["impressions"] == 0 for a in aa))
        self.assertEqual(len(orphan), 1)
        self.assertTrue(aa[0]["interrupted_by_next_opening"])
        self.assertFalse(aa[0]["right_censored"])

    def test_identical_timestamp_triggers_are_ambiguous_without_deduplication(self):
        aa, _, orphan = self.flow(record(40300, scene=5), record(40300, scene=5), record(40301, 105, scene=5))
        self.assertEqual(len(aa), 2)
        self.assertTrue(all(a["cause"] == "ambiguous" for a in aa))
        self.assertEqual(len(orphan), 1)

    def test_clock_fallback_cannot_establish_a_reliable_flow(self):
        aa, _, _ = self.flow(record(40300, scene=4, client=100000), record(40301, 105, scene=4))
        self.assertEqual(aa[0]["cause"], "ambiguous")

    def test_environment_rejection_keeps_overlapping_late_fill_evidence(self):
        aa, _, _ = self.flow(record(40300, scene=4), record(40404, 103, scene=4, params={"type2": "5"}),
                            record(100107, 104, params={"type": "2"}), record(100116, 110, scene=4))
        self.assertEqual(aa[0]["cause"], "environment")
        self.assertEqual(aa[0]["late_fill_markers"], 1)

    def test_no_fill_network_error_is_distinct_from_empty_inventory(self):
        for code, expected in [("9990", "network"), ("4001", "no_fill")]:
            with self.subTest(code=code):
                aa, _, _ = self.flow(record(40300, scene=4),
                    record(40202, 103, scene=50, params={"error_code": code}),
                    record(100103, 125), record(100107, 125.1, params={"type": "2"}))
                self.assertEqual(aa[0]["cause"], expected)

    def test_network_errors_do_not_override_existing_candidate_fill(self):
        aa, _, _ = self.flow(record(40300, scene=5), record(40202, 102, scene=50, params={"error_code": "9990"}),
                            record(40201, 103, scene=50))
        self.assertEqual(aa[0]["cause"], "filled")
        self.assertEqual(aa[0]["network_errors"], 1)

    def test_unscoped_show_failure_is_not_falsely_assigned_to_scene(self):
        aa, _, _ = self.flow(record(40300, scene=4), record(101301, 103, scene=4),
                            record(40302, 104, params={"error_code": "x"}))
        self.assertEqual(aa[0]["cause"], "dispatched")
        self.assertEqual(aa[0]["show_failures"], 0)
        self.assertEqual(aa[0]["unscoped_show_failures"], 1)

    def test_loading_end_alone_is_not_ad_close_or_exit(self):
        aa, _, _ = self.flow(record(40300, scene=4), record(100103, 103))
        self.assertEqual(aa[0]["cause"], "unknown")
        self.assertEqual(aa[0]["external_ends"], 0)

    def test_preload_immediately_before_scene_entry_is_visible(self):
        aa, _, _ = self.flow(record(100101, 99), record(40201, 99.5, scene=50), record(40300, scene=4))
        self.assertEqual(aa[0]["candidate_fills"], 1)
        self.assertEqual(aa[0]["first_fill_seconds"], -0.5)

    def test_end_of_day_incomplete_observation_stays_unknown(self):
        aa, _, _ = self.flow(record(40300, 86398, scene=5))
        self.assertTrue(aa[0]["right_censored"])
        self.assertEqual(aa[0]["cause"], "unknown")

    def test_server_cohort_change_does_not_break_cross_day_association(self):
        records = [("day19:1", COMPARE, {"cohort": "0", "record": record(40300, 86398, scene=4, date=COMPARE)}),
                   ("day20:1", DATE, {"cohort": "1", "record": record(40301, 1, scene=4, cohort="1")})]
        aa, _, orphan = build_attempts(normalize_rows(records))
        self.assertEqual((aa[0]["impressions"], aa[0]["same_day_impressions"]), (1, 0))
        self.assertFalse(orphan)

    def test_same_user_and_version_in_test_package_cannot_supply_released_impression(self):
        aa, _, orphan = self.flow(record(40300, scene=4), record(40301, 105, scene=4, package="com.terhy.player.kb"))
        self.assertEqual(aa[0]["impressions"], 0)
        self.assertEqual(len(orphan), 1)


def snapshot_fixture(root, records):
    requested = scope(DATE, COMPARE, "2026-10-16", None)
    snapshot = root / "capture-fixture"
    snapshot.mkdir(parents=True)
    days = {}
    for date in (COMPARE, DATE):
        day_records = [r for r in records if day_bounds(date)[0] * 1000 <= r["eventTime"] < day_bounds(date)[1] * 1000]
        envelopes = [{"record": r, "cohort": r["_cohort"]} for r in day_records]
        rel = f"logs/{date}"
        collect(lambda cursor, size: Page(envelopes, total=len(envelopes), exhausted=True, exhaustion_evidence="fixture verified"),
                snapshot / rel, dict(requested, raw_date=date))
        days[date] = {"directory": rel, "records": len(envelopes), "proof": {
            "query": {"group": ["event_date", "event_id", "app_version_name", "user_type"]},
            "before": aggregate(day_records), "after": aggregate(day_records)}}
    source_path = snapshot / "source" / "code.kt"
    source_path.parent.mkdir()
    source_path.write_text("fun fixture() {}", encoding="utf-8")
    source = {"root": "fixture", "commit": "abc123", "limitation": "unverified release mapping", "facts": [],
              "files": {"code.kt": sha256(source_path)}, "sdk": []}
    write_json(snapshot / "source_evidence.json", source)
    write_json(snapshot / "event_catalog.json", {"source": "fixture.xlsx", "sha256": "fixture"})
    write_json(snapshot / "reconciliation.json", days)
    write_json(snapshot / "aggregates.json", {
        "scene_trend": {"response": aggregate([r for r in records if r["eventId"] in (40300, 40301)], scene=True)},
        "country_source": {"response": aggregate([], scene=True)}})
    auxiliary = ["source_evidence.json", "event_catalog.json", "aggregates.json", "reconciliation.json"]
    write_json(snapshot / "capture_info.json", {"scope": requested, "day_closed_at_capture": True,
        "captured_at_utc": "2026-10-21T09:00:00+00:00", "auxiliary_hashes": {p: sha256(snapshot / p) for p in auxiliary},
        "manifest_hashes": {d["directory"] + "/manifest.json": sha256(snapshot / d["directory"] / "manifest.json") for d in days.values()}})
    write_json(root / "latest.json", {"snapshot": snapshot.name, "sha256": sha256(snapshot / "capture_info.json")})
    return requested, snapshot


class OfflineTests(unittest.TestCase):
    def test_offline_pipeline_uses_no_network_and_separates_test_package(self):
        records = [record(40300, scene=4), record(40301, 105, scene=4),
                   record(40300, user="test", scene=5, package="com.terhy.player.kb")]
        with tempfile.TemporaryDirectory() as temp:
            root, output = Path(temp) / "input", Path(temp) / "output"
            requested, _ = snapshot_fixture(root, records)
            with patch("hope.data_analysis.music_splash.PlatformClient", side_effect=AssertionError("offline network")):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["--offline", "--date", DATE, "--data-dir", str(root), "--output", str(output)]), 0)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            quality = json.loads((output / "quality.json").read_text(encoding="utf-8"))
            self.assertEqual(len(summary["attempts"]), 1)
            self.assertEqual(quality["excluded_package_records"], 1)
            self.assertEqual(quality["analyzed_records"], 2)
            first = {p.name: p.read_bytes() for p in output.iterdir()}
            analyze_snapshot(root, output, requested)
            self.assertEqual(first, {p.name: p.read_bytes() for p in output.iterdir()})

    def test_raw_aggregate_and_source_tampering_are_rejected(self):
        for target in ("logs/2026-10-20/page-00000.jsonl.gz", "logs/2026-10-20/manifest.json", "aggregates.json", "source/code.kt"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                requested, snapshot = snapshot_fixture(root, [record(40300, scene=4)])
                path = snapshot / target
                path.write_bytes(path.read_bytes() + b"tampered")
                with self.assertRaises(IncompleteCollection):
                    load_snapshot(root, requested)

    def test_another_scope_and_escaping_pointer_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            requested, _ = snapshot_fixture(root, [record(40300, scene=4)])
            with self.assertRaises(IncompleteCollection):
                load_snapshot(root, dict(requested, version="other"))
            write_json(root / "latest.json", {"snapshot": "../capture-other", "sha256": "x"})
            with self.assertRaises(IncompleteCollection):
                load_snapshot(root, requested)


if __name__ == "__main__":
    unittest.main()
