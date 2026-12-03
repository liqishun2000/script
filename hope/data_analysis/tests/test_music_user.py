import contextlib
import io
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import openpyxl
from openpyxl.styles import Font

from hope.data_analysis.collection import IncompleteCollection, Page, collect, write_json
from hope.data_analysis.music_user import (
    APP_ID, PACKAGE, analyze_snapshot, ad_intervals, capture_scope, covered_seconds,
    load_snapshot, main, query_cohort, read_music_catalog, sha256, summarize, user_timeline,
)
from hope.data_analysis.platform import PlatformClient
from hope.data_analysis.storage import day_bounds

DATE, VERSION = "2026-10-19", "1.2.0.0"
START = day_bounds(DATE)[0]


def record(eid, seconds=0, *, user="u1", server=None, params=None, unit=""):
    return {"id": 0, "eventId": eid, "userPseudoId": user, "appId": int(APP_ID),
            "appVersionName": VERSION, "appPackageName": PACKAGE,
            "clientTime": int((START + seconds) * 1000),
            "eventTime": int((START + (seconds if server is None else server)) * 1000),
            "unitId": unit, "params": json.dumps(params or {})}


def aggregate(records):
    counts = Counter((str(r["eventId"]), r["appVersionName"]) for r in records)
    return {"aaData": [{"eventId": None, "eventCount": len(records), "userCount": len({r['userPseudoId'] for r in records})}]
            + [{"eventId": int(e), "appVersionName": v, "eventCount": n} for (e, v), n in counts.items()]}


def catalog():
    return {"events": {eid: {"name": eid, "sheet": "新行为打点", "row": i}
                       for i, eid in enumerate(["100101", "100103", "100104", "100119", "100412", "100413"], 1)},
            "scenes": {"18": {"name": "返回"}}, "excluded_events": {}}


def timeline(records):
    return user_timeline([(f"page.jsonl.gz:{i}", r) for i, r in enumerate(records, 1)], "u1", catalog())


class MusicCatalogTests(unittest.TestCase):
    def test_only_new_generation_and_struck_events_are_not_required(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "events.xlsx"
            book = openpyxl.Workbook()
            ads = book.active
            ads.title = "广告打点"
            ads.append(["Mobi_40301", "广告展示", "ad_type", "1插页"])
            old = book.create_sheet("行为打点")
            old.append([None, "Mobi_100412", "旧版音乐管理返回", None])
            new = book.create_sheet("新行为打点")
            new.append(["模块", "事件ID", "名称", "参数", "说明", "备注"])
            new.append([None, "Mobi_100412", "播放进度达标", "type", "1本地2线上", None])
            new.append([None, None, None, "source", "来源", None])
            new.append([None, "Mobi_100106", "已删除的超时", None, None, None])
            new.cell(4, 2).font = Font(strike=True)
            new.append([None, None, None, "time", "不能挂到上个活动事件", None])
            scenes = book.create_sheet("新广告场景")
            scenes.append([15, "迷你播放器", "插页"])
            book.create_sheet("广告场景").append([15, "旧版场景"])
            book.save(path)
            book.close()
            result = read_music_catalog(path)
            self.assertEqual(result["events"]["100412"]["name"], "播放进度达标")
            self.assertEqual([p["parameter"] for p in result["events"]["100412"]["parameters"]], ["type", "source"])
            self.assertNotIn("100106", result["events"])
            self.assertEqual(result["excluded_events"]["100106"]["parameters"][0]["parameter"], "time")
            self.assertEqual(result["scenes"]["15"]["name"], "迷你播放器")


class MusicCaptureTests(unittest.TestCase):
    def fake_client(self, records, truncated=False, changing=False):
        class Client:
            filters = staticmethod(PlatformClient.filters)

            def __init__(self):
                self.calls = []
                self.events = 0

            def query(self, kind, filters):
                self.calls.append((kind, dict(filters)))
                if kind == "events":
                    self.events += 1
                    return aggregate(records[:-1] if changing and self.events == 1 else records)
                return {"aaData": records[:-1] if truncated else records}
        return Client()

    def test_aggregate_ignores_user_filter_so_entire_cohort_is_reconciled(self):
        records = [record(10000), record(100412, 10), record(10000, user="u2")]
        client = self.fake_client(records)
        captured, proof = query_cohort(client, DATE, VERSION, {10000, 100412})
        self.assertEqual(len(captured), 3)
        self.assertEqual(len(timeline(captured)), 2)
        self.assertFalse(proof["user_id_filter_supported"])
        for _, query in client.calls:
            self.assertEqual(query["userIds"], [])
            self.assertEqual(query["userTypes"], ["0"])

    def test_truncated_response_is_rejected_even_if_response_total_would_match_limit(self):
        records = [record(10000), record(100412, 10)]
        client = self.fake_client(records, truncated=True)
        with self.assertRaises(IncompleteCollection):
            query_cohort(client, DATE, VERSION, {10000, 100412})
        self.assertEqual(client.events, 6)

    def test_updates_during_open_day_retry_until_counts_are_stable(self):
        records = [record(10000), record(100412, 10)]
        _, proof = query_cohort(self.fake_client(records, changing=True), DATE, VERSION, {10000, 100412})
        self.assertEqual(proof["attempts"], 2)

    def test_another_package_cannot_enter_the_verified_snapshot(self):
        records = [record(10000) | {"appPackageName": "another.package"}]
        with self.assertRaises(IncompleteCollection):
            query_cohort(self.fake_client(records), DATE, VERSION, {10000})


class MusicTimelineTests(unittest.TestCase):
    def test_client_order_is_preserved_when_upload_order_is_reversed(self):
        rows = timeline([record(100412, 20, server=21), record(100119, 10, server=30)])
        self.assertEqual([r["event_id"] for r in rows], ["100119", "100412"])

    def test_duplicate_id_zero_and_same_millisecond_are_not_deduplicated(self):
        rows = timeline([record(100412, 20), record(100412, 20)])
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["same_timestamp_count"] for r in rows], [2, 2])
        groups = summarize(rows, [])["suspected_duplicate_business_groups"]
        self.assertEqual((groups[0]["event_id"], groups[0]["count"]), ("100412", 2))

    def test_bad_client_clock_uses_server_without_mixing_duration_clocks(self):
        rows = timeline([record(100101, 0), record(100412, 90000, server=20, params={"type": "1"})])
        summary = summarize(rows, [])
        self.assertEqual(rows[1]["ordering"], "server_fallback")
        self.assertIsNone(summary["startup_to_first_local_qualification_seconds"])

    def test_invalid_params_are_flagged_not_guessed(self):
        rows = timeline([record(100412) | {"params": "invalid-json"}])
        self.assertIn("invalid_params", rows[0]["issues"])
        self.assertEqual(summarize(rows, [])["local_qualification_events"], 0)

    def test_two_qualification_events_do_not_invent_unique_songs_or_listening_time(self):
        rows = timeline([record(100101), record(100119, 160),
                         record(100412, 200, params={"type": "1"}),
                         record(100413, 206, params={"type": "6"}),
                         record(100412, 266, params={"type": "1"})])
        result = summarize(rows, [])
        self.assertEqual(result["local_qualification_events"], 2)
        self.assertEqual(result["startup_to_first_local_qualification_seconds"], 200)
        self.assertIsNone(result["unique_local_songs"])
        self.assertIsNone(result["continuous_listening_seconds"])

    def test_delayed_upload_does_not_turn_long_ad_into_zero_seconds(self):
        rows = timeline([record(40301, 10, server=75, unit="ad1", params={"scene": "18", "ad_type": "1"}),
                         record(40402, 75, server=75, unit="ad1", params={"ad_type": "1"})])
        flows = ad_intervals(rows, catalog())
        self.assertEqual(flows[0]["duration_seconds"], 65)
        self.assertEqual(flows[0]["server_duration_seconds"], 0)
        self.assertEqual(covered_seconds(flows, rows[0], rows[-1]), 65)

    def test_ambiguous_impressions_are_not_forced_into_a_close(self):
        rows = timeline([record(40301, 10, unit="ad1", params={"scene": "18", "ad_type": "1"}),
                         record(40301, 11, unit="ad1", params={"scene": "15", "ad_type": "1"}),
                         record(40402, 20, unit="ad1", params={"ad_type": "1"})])
        flows = ad_intervals(rows, catalog())
        self.assertEqual([f["association"] for f in flows], ["ambiguous_multiple_impressions"] * 2)
        self.assertTrue(all(f["close_sequence"] is None for f in flows))

    def test_wrong_ad_type_is_not_matched_even_with_same_unit(self):
        rows = timeline([record(40301, 10, unit="ad1", params={"scene": "18", "ad_type": "1"}),
                         record(40402, 20, unit="ad1", params={"ad_type": "2"})])
        self.assertIsNone(ad_intervals(rows, catalog())[0]["close_sequence"])


class MusicOfflineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "capture-test"
        self.snapshot.mkdir()
        records = [record(10000), record(100412, 10, params={"type": "1"}), record(10000, user="u2")]
        collect(lambda c, n: Page(records, total=3, exhausted=True, exhaustion_evidence="verified fixture"),
                self.snapshot, capture_scope(DATE, VERSION))
        write_json(self.snapshot / "event_counts.json", {"after": aggregate(records)})
        write_json(self.snapshot / "event_catalog.json", catalog())
        write_json(self.snapshot / "source_evidence.json", {"files": {}, "facts": [], "root": "reference", "commit": "abc", "limitation": "未对应线上构建"})
        auxiliary = ["event_counts.json", "event_catalog.json", "source_evidence.json"]
        write_json(self.snapshot / "capture_info.json", {"scope": capture_scope(DATE, VERSION),
            "captured_at_utc": "2026-10-20T07:00:00+00:00", "day_closed_at_capture": False,
            "auxiliary_hashes": {p: sha256(self.snapshot / p) for p in auxiliary}})
        write_json(self.root / "latest.json", {"snapshot": self.snapshot.name,
            "capture_info_sha256": sha256(self.snapshot / "capture_info.json")})

    def tearDown(self):
        self.temp.cleanup()

    def test_offline_cli_does_not_login_and_separates_target_from_cohort(self):
        output = self.root / "output"
        with patch("hope.data_analysis.music_user.PlatformClient", side_effect=AssertionError("offline login")), contextlib.redirect_stdout(io.StringIO()):
            status = main(["--offline", "--date", DATE, "--version", VERSION, "--user-id", "u1",
                           "--data-dir", str(self.root), "--output", str(output)])
        self.assertEqual(status, 0)
        quality = json.loads((output / "quality.json").read_text(encoding="utf-8"))
        self.assertEqual((quality["cohort_records"], quality["cohort_users"], quality["target_records"]), (3, 2, 2))
        self.assertFalse(quality["day_closed_at_capture"])
        self.assertIn("尚未结束", (output / "report.md").read_text(encoding="utf-8"))

    def test_changed_catalog_is_not_silently_used_for_offline_recalculation(self):
        (self.snapshot / "event_catalog.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(IncompleteCollection):
            load_snapshot(self.root, DATE, VERSION)

    def test_wrong_version_cannot_reuse_the_snapshot(self):
        with self.assertRaises(IncompleteCollection):
            load_snapshot(self.root, DATE, "2.0.0.0")

    def test_absent_user_is_not_reported_as_zero_engagement(self):
        with self.assertRaises(ValueError):
            analyze_snapshot(self.root, self.root / "output", DATE, VERSION, "absent")


if __name__ == "__main__":
    unittest.main()
