import gzip
import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import openpyxl

from hope.data_analysis.analysis import analyze, associate_fills
from hope.data_analysis.catalog import read_catalog
from hope.data_analysis.capture import aggregate_counts, validate_records
from hope.data_analysis.diagnostics import opportunity_evidence
from hope.data_analysis.collection import IncompleteCollection, Page, collect, verify_inputs
from hope.data_analysis.platform import CredentialsRequired, PlatformClient, PlatformError
from hope.data_analysis.storage import day_bounds, import_logs, normalize, parse_time


def record(eid, seconds=0, **extra):
    return {"eventId": eid, "userId": "user-a", "appId": "1549182774", "version": "1.2.0.1",
            "dateTime": f"2026-09-14 12:00:{seconds:02d}", "clientTime": f"2026-09-14 12:00:{seconds:02d}",
            "params": {"unit_id": "unit-a", "ad_type": "1"}} | extra


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def database(self, records):
        path = self.root / "input.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        database = self.root / "events.sqlite"
        import_logs([path], database)
        return database


class NormalizationTests(TemporaryCase):
    def test_actual_platform_fields_and_millisecond_times(self):
        start, _ = day_bounds("2026-09-14")
        result = normalize({"id": 0, "eventId": 40300, "userPseudoId": "user-a", "appId": 1549182774,
                            "appVersionName": "1.2.0.1", "appPackageName": "com.burn.glow.workout.beauty",
                            "eventTime": int(start * 1000), "clientTime": int(start * 1000),
                            "params": '{"scene":"7","ad_type":"1"}'})
        self.assertEqual(result["user_id"], "user-a")
        self.assertEqual(result["version"], "1.2.0.1")
        self.assertEqual(result["server_ts"], start)
        self.assertEqual(result["scene"], "7")

    def test_business_scene_does_not_become_ad_scene(self):
        result = normalize(record("Mobi_100602", params={"scene": "9", "type": "1"}))
        self.assertEqual(result["event_id"], "100602")
        self.assertEqual(result["business_scene"], "9")
        self.assertEqual(result["scene"], "")

    def test_json_params_and_missing_placement(self):
        result = normalize(record("Mobi_ 40300", params=json.dumps({"scene": "7", "ad_type": "1"})))
        self.assertEqual((result["event_id"],result["scene"],result["unit_id"]), ("40300","7",""))

    def test_timezones_and_day_boundaries(self):
        start,end = day_bounds("2026-09-14")
        self.assertEqual(start, parse_time("2026-09-14T08:00:00Z"))
        self.assertEqual(end-start, 86400)
        self.assertEqual(parse_time("2026/9/14 0:00:00"), start)
        self.assertEqual(parse_time(int(start*1000)), start)

    def test_invalid_parameter_payload_is_reported(self):
        result = normalize(record("40301", params="not-json"))
        self.assertIn("invalid_params_json", result["issues_json"])
        self.assertIn("not-json", result["raw_json"])

    def test_same_second_same_event_is_not_deleted(self):
        database = self.database([record("40300"), record("40300")])
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_missing_timestamp_not_assigned_current_time(self):
        result = normalize({"eventId":"40301", "userId":"u"})
        self.assertIsNone(result["server_ts"])
        self.assertIsNone(result["event_ts"])

    def test_catalog_continuation_rows_keep_event_ownership(self):
        path = self.root / "events.xlsx"
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "广告打点"
        sheet.append(["事件ID", "名称", "参数", "说明"])
        sheet.append(["Mobi_40201", "填充", "unit_id", "广告位"])
        sheet.append([None,None,"time1","请求至填充"])
        sheet.append(["Mobi_40300","触发","scene","广告场景"])
        book.save(path)
        book.close()
        catalog = read_catalog(path)
        self.assertEqual([p["parameter"] for p in catalog["events"]["40201"]["parameters"]], ["unit_id","time1"])
        self.assertEqual([p["parameter"] for p in catalog["events"]["40300"]["parameters"]], ["scene"])


class CollectionTests(TemporaryCase):
    scope = {"date":"2026-09-14", "app_id":"1549182774", "utc_offset":-8}

    def test_resume_does_not_refetch_committed_page(self):
        calls = []
        def first(cursor, size):
            calls.append(cursor)
            if cursor is None:
                return Page([record("40101")], next_cursor=1, total=2)
            raise TimeoutError("interrupted")
        with self.assertRaises(TimeoutError):
            collect(first, self.root, self.scope)
        second = Mock(return_value=Page([record("40201",1)], total=2, exhausted=True, exhaustion_evidence="authoritative total"))
        result = collect(second, self.root, self.scope)
        second.assert_called_once_with(1,5000)
        self.assertTrue(result["complete"])
        self.assertEqual(result["records"],2)
        paths, manifest = verify_inputs(self.root)
        self.assertEqual(len(paths),2)

    def test_limit_without_exhaustion_cannot_pass_as_complete(self):
        with self.assertRaises(IncompleteCollection):
            collect(lambda *_: Page([record("40301")]), self.root, self.scope)
        self.assertFalse(json.loads((self.root/"manifest.json").read_text())["complete"])

    def test_repeated_page_rejected(self):
        def fetch(cursor, size):
            return Page([record("40301")], next_cursor=1 if cursor is None else 2)
        with self.assertRaisesRegex(IncompleteCollection,"same page"):
            collect(fetch,self.root,self.scope)

    def test_total_mismatch_rejected(self):
        with self.assertRaisesRegex(IncompleteCollection,"total"):
            collect(lambda *_: Page([record("40301")],total=10000,exhausted=True,exhaustion_evidence="end"),self.root,self.scope)

    def test_changed_scope_rejected(self):
        collect(lambda *_: Page([],total=0,exhausted=True,exhaustion_evidence="empty result"),self.root,self.scope)
        with self.assertRaisesRegex(IncompleteCollection,"scope changed"):
            collect(Mock(),self.root,self.scope|{"date":"2026-09-15"})

    def test_modified_raw_page_rejected(self):
        collect(lambda *_: Page([],total=0,exhausted=True,exhaustion_evidence="empty result"),self.root,self.scope)
        (self.root/"page-00000.jsonl.gz").write_bytes(b"changed")
        with self.assertRaises(IncompleteCollection):
            verify_inputs(self.root)


class AssociationTests(TemporaryCase):
    def associations(self, records):
        database = self.database(records)
        with closing(sqlite3.connect(database)) as db:
            return associate_fills(db, day_bounds("2026-09-14"))

    def test_unique_candidate_is_not_confirmed(self):
        fills,shows = self.associations([record("40201"),record("40301",5)])
        self.assertEqual(fills.iloc[0]["association"],"unique_time_candidate")

    def test_multiple_candidates_are_not_force_matched(self):
        fills,shows = self.associations([record("40201"),record("40201",1),record("40301",5)])
        self.assertEqual(set(fills["association"]),{"ambiguous_candidate"})
        self.assertEqual(shows.iloc[0]["fill_rows"],"1,2")

    def test_verified_instance_can_disambiguate(self):
        records = [record("40201",ad_instance_id="a"),record("40201",1,ad_instance_id="b"),record("40301",5,ad_instance_id="b")]
        fills,shows = self.associations(records)
        self.assertEqual(fills.iloc[1]["association"],"verified_instance")
        self.assertEqual(fills.iloc[0]["association"],"no_matching_show_observed")

    def test_conflicting_instance_ids_do_not_match(self):
        fills,_ = self.associations([record("40201",ad_instance_id="a"),record("40301",5,ad_instance_id="b")])
        self.assertEqual(fills.iloc[0]["association"],"no_matching_show_observed")

    def test_process_initialization_breaks_cache_candidates(self):
        fills,_ = self.associations([record("40201"),record("10001",1),record("40301",5)])
        self.assertEqual(fills.iloc[0]["association"],"no_matching_show_observed")

    def test_cross_day_show_is_context_not_a_missing_show(self):
        fill = record("40201",dateTime="2026-09-14 23:59:58",clientTime="2026-09-14 23:59:58")
        show = record("40301",dateTime="2026-09-15 00:00:05",clientTime="2026-09-15 00:00:05")
        fills,_ = self.associations([fill,show])
        self.assertEqual(fills.iloc[0]["association"],"unique_time_candidate")

    def test_out_of_order_upload_uses_client_time(self):
        fill = record("40201",dateTime="2026-09-14 12:00:20",clientTime="2026-09-14 12:00:01")
        show = record("40301",dateTime="2026-09-14 12:00:10",clientTime="2026-09-14 12:00:05")
        fills,_ = self.associations([show,fill])
        self.assertEqual(fills.iloc[0]["association"],"unique_time_candidate")

    def test_separate_apps_cannot_share_candidates(self):
        fills,_ = self.associations([record("40201"),record("40301",5,appId="another-app")])
        self.assertEqual(fills.iloc[0]["association"],"no_matching_show_observed")

    def test_invalid_client_clock_is_not_used_for_matching(self):
        fill = record("40201",clientTime="2026-09-10 12:00:00")
        show = record("40301",5,clientTime="2026-09-10 12:00:05")
        fills,_ = self.associations([fill,show])
        self.assertEqual(fills.iloc[0]["association"],"insufficient_fields")


class ReportingTests(TemporaryCase):
    def test_open_interstitial_fallback_stays_in_open_flow(self):
        database = self.database([
            record("40300", params={"scene":"1", "ad_type":"5"}),
            record("40301", 1, params={"scene":"1", "ad_type":"1", "unit_id":"open-unit"}),
            record("40300", 2, params={"scene":"7", "ad_type":"1"}),
        ])
        analyze(database,"2026-09-14",self.root/"out",{"events":{},"scenes":{}},{"facts":[],"baseline_matches":True})
        import csv
        with (self.root/"out/trigger_funnel.csv").open(encoding="utf-8-sig", newline="") as stream:
            flows = {r["flow"]: r for r in csv.DictReader(stream)}
        self.assertEqual(flows["open_flow"]["show_rate_pct"], "100.0")
        self.assertEqual(flows["regular_interstitial"]["shows"], "0")

    def test_empty_day_still_produces_explicit_report(self):
        database = self.database([])
        quality = analyze(database,"2026-09-14",self.root/"out",{"events":{},"scenes":{}},{"facts":[],"baseline_matches":True})
        self.assertEqual(quality["day_rows"],0)
        self.assertFalse(quality["complete"])

    def test_offline_report_separates_scene_and_placement_and_marks_incomplete(self):
        database = self.database([record("40101"),record("40201",1,params={"unit_id":"unit-a","ad_type":"1","time1":"12"}),
                                  record("40300",2,params={"scene":"7","ad_type":"1"}),
                                  record("40301",3,params={"unit_id":"unit-a","ad_type":"1","scene":"7"})])
        quality = analyze(database,"2026-09-14",self.root/"out",{"events":{},"scenes":{}},{"facts":[],"baseline_matches":True})
        self.assertFalse(quality["complete"])
        self.assertEqual(quality["day_rows"],4)
        self.assertTrue((self.root/"out/analysis.xlsx").exists())
        self.assertIn("未证明全天完整",(self.root/"out/report.md").read_text(encoding="utf-8"))


class ReconciliationTests(unittest.TestCase):
    def test_grand_total_not_double_counted_and_groups_checked(self):
        expected = aggregate_counts({"aaData": [
            {"eventId":None,"eventCount":2},
            {"eventId":40300,"appVersionName":"1.2.0.1","eventCount":1},
            {"eventId":40301,"appVersionName":"1.2.0.1","eventCount":1},
        ]})
        self.assertEqual(sum(expected.values()), 2)
        start, _ = day_bounds("2026-09-14")
        row = {"eventId":40300,"appVersionName":"1.2.0.1","appId":1549182774,"eventTime":int(start*1000)}
        # Equal overall totals cannot hide missing event groups.
        with self.assertRaises(IncompleteCollection):
            validate_records([row,row], expected, "1549182774", "2026-09-14", -8)
        validate_records([row,row | {"eventId":40301}], expected, "1549182774", "2026-09-14", -8)

    def test_inconsistent_aggregate_total_rejected(self):
        with self.assertRaises(IncompleteCollection):
            aggregate_counts({"aaData":[{"eventId":None,"eventCount":2},{"eventId":40300,"eventCount":1}]})


class OpportunityTests(TemporaryCase):
    def test_errors_after_detail_navigation_are_not_prior_wait_failures(self):
        database = self.database([
            record("40300", params={"scene":"7","ad_type":"1"}),
            record("40101",1,params={"scene":"7","ad_type":"1","unit_id":"unit-a"}),
            record("100505",5,params={}),
            record("40202",6,params={"scene":"52","ad_type":"1","unit_id":"unit-a","error_code":"3","error_msg":"No fill."}),
        ])
        with closing(sqlite3.connect(database)) as db:
            ledger,_,_ = opportunity_evidence(db,"1.2.0.1",day_bounds("2026-09-14"))
        self.assertEqual(ledger.iloc[0]["load_errors_in_10s"],0)
        self.assertFalse(ledger.iloc[0]["no_fill_in_10s"])
        self.assertEqual(ledger.iloc[0]["detail_delay_seconds"],5)


class LoginTests(unittest.TestCase):
    def response(self, html, url="https://sso.hopemobi.com/login?sys=6"):
        response = Mock()
        response.text, response.url = html, url
        return response

    @patch("hope.data_analysis.platform.requests.Session")
    def test_missing_credentials_stops_before_post(self, session_class):
        session_class.return_value.get.return_value = self.response('<input id="username"><input id="password">')
        client = PlatformClient("", "")
        with self.assertRaises(CredentialsRequired):
            client.login()
        session_class.return_value.post.assert_not_called()

    @patch("hope.data_analysis.platform.requests.Session")
    def test_login_success_code_but_no_session_is_rejected(self, session_class):
        session = session_class.return_value
        session.get.return_value = self.response('<input id="username"><input id="password">')
        session.post.return_value.json.return_value = {"code":200,"data":"https://data.hopemobi.com/callback"}
        with self.assertRaisesRegex(PlatformError,"did not establish"):
            PlatformClient("test-user","test-password").login()


if __name__ == "__main__":
    unittest.main()
