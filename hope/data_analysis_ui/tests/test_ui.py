import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hope.data_analysis.platform import (
    CredentialsRequired, LoginRejected, PermissionDenied, PlatformClient, PlatformError, SessionExpired,
    VerificationRequired, requires_verification,
)
from hope.data_analysis.toolkit_support import ReportClient
from hope.data_analysis_ui.app import create_app
from hope.data_analysis_ui.contracts import InputError, enrich, normalize_request, query_body
from hope.data_analysis_ui.service import BusyError, DataService, catalog_options, public_error, split_rows
from hope.data_analysis_ui.tests.fixtures import FakeClient


def scope(kind="overview", **extra):
    return {"report": kind, "product_id": "1113", "start": "2026-01-01", "end": "2026-01-01",
            "groups": {"overview": ["event_date"], "ad": ["date", "ad_union"],
                       "events": ["event_date", "event_id"], "logs": []}[kind], "filters": {}, **extra}


class ContractTests(unittest.TestCase):
    def test_endpoint_specific_filter_types(self):
        event = normalize_request(scope("events", filters={"event_ids": [40300], "user_types": ["0"], "sources": ["google"]}), -8, {"1113"})
        q = query_body(event)
        self.assertEqual(q["eventIds"], [40300])
        self.assertEqual(q["userTypes"], ["0"])
        self.assertEqual(q["adSources"], ["google"])
        logs = normalize_request(scope("logs", filters={"user_types": ["0"]}), -8, {"1113"})
        self.assertEqual(query_body(logs)["userTypes"], [0])
        ad = normalize_request(scope("ad", filters={"user_types": ["0"], "units": ["314"]}), -8, {"1113"})
        self.assertEqual(query_body(ad)["adUnit"], ["314"])
        self.assertEqual(query_body(ad)["userType"], ["0"])

    def test_rejects_invalid_or_unsupported_scope(self):
        cases = [scope("logs", filters={"sources": ["google"]}), scope(end="2999-01-01"),
                 scope(product_id="999"), scope(report=[]), scope(filters={"countries": "US"}),
                 scope("logs", limit=10001), scope("logs", mode="RANDOM"),
                 scope("events", filters={"user_types": ["2"]}), scope(groups=["made_up"])]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(InputError):
                normalize_request(case, -8, {"1113"})

    def test_parameter_group_needs_parameter_name(self):
        with self.assertRaises(InputError):
            normalize_request(scope("events", groups=["event_id", "param_value"]), -8, {"1113"})
        result = normalize_request(scope("events", groups=["param_value"], filters={"event_param": "scene", "param_values": ["4"]}), -8, {"1113"})
        self.assertEqual(query_body(result)["eventParam"], "scene")

    def test_zero_and_missing_are_not_fake_values(self):
        row = enrich("ad", {"request": 0, "matched": 0, "impression": 0}, -8, {})
        self.assertIsNone(row["calc_show_rate"])
        self.assertIsNone(row["calc_fill_rate"])
        overview = enrich("overview", {"revenue": 4, "adsCost": 2}, -8, {})
        self.assertIsNone(overview["calc_profit"])
        self.assertIsNone(overview["calc_roas"])

    def test_event_units_and_log_timezone(self):
        row = enrich("events", {"ecpm": 2000, "eventCount": 4, "userCount": 2, "useTime": 30}, -8, {})
        self.assertEqual(row["calc_event_revenue"], 2)
        self.assertEqual(row["calc_avg_duration"], 7.5)
        log = enrich("logs", {"eventTime": 1704067200000, "clientTime": None}, -8, {})
        self.assertEqual(log["calc_server_time"], "2023-12-31 16:00:00")
        self.assertIsNone(log["calc_client_time"])

    def test_total_identification_without_date_group(self):
        details, total = split_rows("events", [{"eventDate": 0, "userType": 0}, {"eventDate": 0, "userType": 1}, {"eventDate": 0}], ["user_type"])
        self.assertEqual(len(details), 2)
        self.assertIsNotNone(total)

    def test_catalog_uses_endpoint_unit_id_and_product(self):
        rows = [{"appId": 1113, "fieldName": "314", "fieldValue": "sdk-unit"}, {"appId": 222, "fieldName": "999", "fieldValue": "other"}]
        self.assertEqual(catalog_options(rows, "units", "1113")[0]["value"], "314")
        self.assertEqual(len(catalog_options(rows, "units", "1113")), 1)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.credentials = patch("runpy.run_path", return_value={"USERNAME": "fake", "PASSWORD": "fake"})
        self.credentials.start()
        self.service = DataService(FakeClient)
        self.service._connect()

    def tearDown(self):
        self.service.close()
        self.credentials.stop()

    def wait_job(self, job):
        for _ in range(200):
            result = self.service.job(job["id"])
            if result["status"] != "running":
                return result
            time.sleep(.01)
        self.fail("Worker did not finish")

    def test_independent_total_does_not_add_distinct_users(self):
        result = self.service._query(scope(groups=["event_date", "country"]), lambda _: None)
        self.assertEqual(sum(r["dau"] for r in result["rows"]), 14)
        self.assertEqual(result["total"]["dau"], 10)
        self.assertEqual(result["total"]["calc_roi_d0"], 4/6)
        self.assertEqual(result["total"]["calc_rr_d1"], .5)
        self.assertEqual(result["total"]["calc_roi_d3"], .8)

    def test_single_day_without_appended_total(self):
        result = self.service._query(scope("ad"), lambda _: None)
        self.assertEqual(result["total"]["dau"], 10)
        self.assertEqual(result["total"]["calc_show_rate"], .4)
        self.assertEqual(result["row_count"], 1)

    def test_ungrouped_query_is_a_valid_total_not_missing_detail(self):
        result = self.service._query(scope(groups=[]), lambda _: None)
        self.assertIsNotNone(result["total"])
        self.assertEqual(result["row_count"], 0)

    def test_unsupported_group_does_not_look_like_zero_activity(self):
        original = self.service.client.report
        def no_os_details(kind, query):
            return {"aaData": []} if "operating_system" in query.get("visibles", []) else original(kind, query)
        with patch.object(self.service.client, "report", side_effect=no_os_details):
            result = self.wait_job(self.service.submit("query", scope("ad", groups=["date", "operating_system"])))
        self.assertEqual(result["error"]["code"], "UNSUPPORTED_GROUPING")

    def test_default_events_expand_all_registered_ids(self):
        result = self.service._query(scope("events"), lambda _: None)
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["raw"]["query"]["eventIds"], [10000, 40301])
        self.assertEqual(result["raw"]["summary_query"]["eventIds"], [10000, 40301])

    def test_logs_are_limited_and_json_preserves_raw_params(self):
        job = self.wait_job(self.service.submit("query", scope("logs", limit=25)))
        self.assertEqual(job["status"], "done")
        self.assertNotIn("rows", job["result"])
        self.assertIsNone(job["result"]["total"])
        self.assertTrue(any("不是全天全量" in w for w in job["result"]["warnings"]))
        data, _, filename = self.service.export(job["id"], "json")
        decoded = json.loads(data)
        self.assertIn("<img", decoded["rows"][0]["params"])
        self.assertNotIn("fake", data.decode())
        self.assertTrue(filename.endswith(".json"))

    def test_pagination_sort_search_and_csv_all_rows(self):
        job = self.wait_job(self.service.submit("query", scope(groups=["event_date", "country"])))
        data = self.service.page(job["id"], search="IN", sort="revenue", descending=True)
        self.assertEqual(data["total"], 1)
        csv_data, _, _ = self.service.export(job["id"], "csv")
        self.assertTrue(csv_data.startswith(b"\xef\xbb\xbf"))
        self.assertIn("US", csv_data.decode("utf-8-sig"))

    def test_relogin_exactly_once_on_session_expiry(self):
        with patch.object(self.service, "_query", side_effect=[SessionExpired(), {"rows": [], "raw": {}}]) as query, patch.object(self.service, "_connect", wraps=self.service._connect) as login:
            result = self.wait_job(self.service.submit("query", scope()))
        self.assertEqual(result["status"], "done")
        self.assertEqual(query.call_count, 2)
        self.assertEqual(login.call_count, 1)

    def test_permission_and_challenge_do_not_trigger_retries(self):
        for exception in (PermissionDenied(), VerificationRequired(), LoginRejected()):
            self.service.connection_status = "connected"
            with patch.object(self.service, "_query", side_effect=exception) as query, patch.object(self.service, "_connect") as login:
                result = self.wait_job(self.service.submit("query", scope()))
            self.assertEqual(result["status"], "error")
            self.assertEqual(query.call_count, 1)
            login.assert_not_called()

    def test_only_one_platform_job_at_a_time(self):
        gate = threading.Event()
        def blocked_query(*args):
            gate.wait(2)
            return {"rows": [], "raw": {}}
        with patch.object(self.service, "_query", side_effect=blocked_query):
            first = self.service.submit("query", scope())
            with self.assertRaises(BusyError):
                self.service.submit("query", scope())
            gate.set()
            self.wait_job(first)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.service = DataService(FakeClient)
        self.app = create_app(self.service)
        self.app.testing = True
        self.client = self.app.test_client()
        self.headers = {"X-Hope-Token": self.app.config["UI_TOKEN"]}

    def tearDown(self):
        self.service.close()

    def test_local_page_has_no_remote_assets_or_credentials(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", response.headers["Content-Security-Policy"])
        self.assertNotIn(b"password", response.data.lower())
        self.assertNotIn(b"cdn.", response.data)

    def test_rejects_external_hosts_origins_and_missing_token(self):
        self.assertEqual(self.client.get("/api/status").status_code, 403)
        self.assertEqual(self.client.get("/", base_url="http://evil.example").status_code, 403)
        self.assertEqual(self.client.get("/", environ_overrides={"REMOTE_ADDR": "10.0.0.2"}).status_code, 403)
        self.assertEqual(self.client.post("/api/connect", json={}, headers={**self.headers, "Origin": "https://evil.example"}).status_code, 403)

    def test_metadata_endpoint_does_not_login_again(self):
        with patch.object(self.service, "_connect") as connect:
            self.assertEqual(self.client.get("/api/meta", headers=self.headers).status_code, 200)
        connect.assert_not_called()

    def test_invalid_json_pagination_and_expired_result(self):
        self.assertEqual(self.client.post("/api/queries", data="{", content_type="application/json", headers=self.headers).status_code, 400)
        self.assertEqual(self.client.get("/api/jobs/x/rows?size=999", headers=self.headers).status_code, 400)
        response = self.client.get("/api/jobs/x", headers=self.headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json["error"]["code"], "RESULT_EXPIRED")


class AuthClassificationTests(unittest.TestCase):
    def test_login_html_challenge_is_not_reported_as_bad_password(self):
        client = PlatformClient(username="test", password="test")
        response = Mock(text="浏览器环境变化：请输入邮件验证码")
        with patch.object(client, "_get", return_value=response), self.assertRaises(VerificationRequired):
            client.login()
        client.close()

    def test_malformed_login_json_has_a_sanitized_error(self):
        client = PlatformClient(username="test", password="test")
        login_page = Mock(text='<input id="username"><input id="password">', url="https://sso.hopemobi.com/login?sys=6")
        result = Mock(text="[]")
        result.json.return_value = []
        with patch.object(client, "_get", return_value=login_page), patch.object(client.session, "post", return_value=result):
            with self.assertRaisesRegex(PlatformError, "unexpected JSON"):
                client.login()
        client.close()

    def test_only_explicit_verification_signals_are_classified(self):
        self.assertTrue(requires_verification({"msg": "浏览器环境变化，需填写邮件验证码"}))
        self.assertTrue(requires_verification({"needVerify": True}))
        self.assertFalse(requires_verification({"msg": "wrong password"}))
        for exc in (CredentialsRequired("sensitive"), VerificationRequired("sensitive"), LoginRejected("sensitive"), PlatformError("sensitive")):
            self.assertNotIn("sensitive", json.dumps(public_error(exc)))

    def test_report_challenge_and_permissions_are_distinct(self):
        client = ReportClient(username="", password="")
        try:
            challenge = Mock(status_code=200, headers={"content-type": "text/html"}, text="浏览器环境变化 邮件验证码")
            with patch.object(client.session, "post", return_value=challenge), self.assertRaises(VerificationRequired):
                client.report("logs", {})
            forbidden = Mock(status_code=403)
            with patch.object(client.session, "post", return_value=forbidden), self.assertRaises(PermissionDenied):
                client.report("logs", {})
            expired = Mock(status_code=401)
            with patch.object(client.session, "post", return_value=expired), self.assertRaises(SessionExpired):
                client.report("logs", {})
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
