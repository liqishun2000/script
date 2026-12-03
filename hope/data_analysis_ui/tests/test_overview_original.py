import csv
import io
import json
import time
import unittest
from unittest.mock import patch

from hope.data_analysis_ui import native_overview as native
from hope.data_analysis_ui.app import create_app
from hope.data_analysis_ui.contracts import InputError, enrich, normalize_request, query_body
from hope.data_analysis_ui.service import DataService, campaign_options, split_rows
from hope.data_analysis_ui.tests.fixtures import NativeClient


def scope(**extra):
    return dict(report=native.KIND, product_ids=[], start="2026-01-01", end="2026-01-02",
                groups=["event_date"], filters={}) | extra


class MetricTests(unittest.TestCase):
    def test_retention_is_percentage_points_not_a_ratio(self):
        for raw, expected in ((55.172414, .55172414), (1, .01), (.5, .005), (0, 0), (None, None)):
            for kind in ("overview", native.KIND):
                with self.subTest(raw=raw, kind=kind):
                    row = enrich(kind, {"retain": {"1": {"rate": raw, "innerRate": raw}}}, -8, {})
                    if expected is None:
                        self.assertIsNone(row["calc_rr_d1"])
                        self.assertIsNone(row["calc_in_rr_d1"])
                    else:
                        self.assertAlmostEqual(row["calc_rr_d1"], expected)
                        self.assertAlmostEqual(row["calc_in_rr_d1"], expected)
                    self.assertIsNone(row["calc_rr_d7"])

    def test_roi_uses_detail_value_even_without_date(self):
        raw = {"productId": 1113, "retainRoi": {"3": .4, "7": 0}, "retainRevenue": {"3": 8, "7": 0}, "retainCost": {"3": 10, "7": 10}}
        detail = enrich("overview", raw, -8, {})
        total = enrich("overview", raw, -8, {}, aggregate=True)
        self.assertEqual(detail["calc_roi_d3"], .4)
        self.assertEqual(total["calc_roi_d3"], .8)
        self.assertEqual(detail["calc_roi_d7"], 0)
        self.assertEqual(total["calc_roi_d7"], 0)

    def test_main_formulas_and_precision(self):
        row = enrich(native.KIND, dict(revenue=10, adsCost=5, amount=1, dnu=3, dau=10, nuERevenue=4,
                                      ecpm=3000, nEcpm=1000, nuAdShow=20, adShow=100, ruRevenue=6, nuRevenue=2), -8, {})
        self.assertEqual(row["adsCost"], 5)
        self.assertEqual(row["calc_profit"], 4)
        self.assertEqual(row["calc_event_revenue"], 3)
        self.assertAlmostEqual(row["calc_event_roi_d0"], 1/6)
        self.assertEqual(row["calc_ecpm_d0"], 200)
        self.assertEqual(row["calc_ecpm_cpi_ratio_d0"], 120)
        self.assertIsNone(enrich(native.KIND, {"dnu": 0}, -8, {})["calc_ecpm_cpi_ratio_d0"])
        self.assertEqual(len(native.DIMENSIONS) + len(native.MAIN), 51)
        self.assertEqual(next(c for c in native.MAIN if c["key"] == "calc_arpu_d0")["digits"], 4)
        self.assertEqual(sum(c["event"] for c in native.MAIN), 4)

    def test_multiple_products_and_filters_are_independent_of_groups(self):
        result = normalize_request(scope(product_ids=["1113", 222], groups=[], filters={"countries": ["US"], "buyers": ["7"]}), -8, {"1113", "222"})
        query = query_body(result)
        self.assertEqual(query["productIds"], [1113, 222])
        self.assertEqual(query["group"], [])
        self.assertEqual(query["countries"], ["US"])
        self.assertEqual(query["userIds"], ["7"])
        self.assertEqual(query_body(normalize_request(scope(), -8, {"1113", "222"}))["productIds"], [])
        for extra in ({"product_id": "1113"}, {"product_ids": ["999"]}, {"product_ids": [True]}, {"product_ids": "1113"}):
            with self.subTest(extra=extra), self.assertRaises(InputError):
                normalize_request(scope(**extra), -8, {"1113", "222"})

    def test_campaign_id_and_parent_mapping_matches_platform(self):
        row = dict(appIds=[1113], fieldName="campaign-id", fieldValue="Campaign Name", title=["account-id"], userId=[7], parents=["google"])
        option = campaign_options([row], "campaigns", {"1113"})[0]
        self.assertEqual(option["value"], "campaign-id")
        self.assertEqual(option["parents"]["accounts"], ["account-id"])
        self.assertEqual(option["parents"]["buyers"], ["7"])
        self.assertEqual(campaign_options([row], "campaigns", {"222"}), [])

    def test_missing_dimension_is_a_detail_bucket_and_overview_handles_both_totals(self):
        rows = [{"rowShow": "total", "dau": 12}, {"rowShow": "onTotal", "dau": 10},
                {"rowShow": "show", "country": None, "dau": 10}, {"rowShow": "hide", "country": "US", "dau": 2}]
        details, total = native.view(rows, ["country"])
        self.assertEqual(len(details), 1)
        self.assertEqual(total["dau"], 10)
        self.assertFalse(native.aggregate({"country": None}, ["country"]))
        details, total = split_rows("overview", rows, ["country"])
        self.assertEqual(len(details), 2)
        self.assertEqual(total["dau"], 12)


class OriginalServiceTests(unittest.TestCase):
    def setUp(self):
        self.credentials = patch("runpy.run_path", return_value={})
        self.credentials.start()
        self.service = DataService(NativeClient)
        self.service._connect()

    def tearDown(self):
        self.service.close()
        self.credentials.stop()

    def job(self, **extra):
        submitted = self.service.submit("query", scope(**extra))
        for _ in range(200):
            job = self.service.job(submitted["id"])
            if job["status"] != "running":
                self.assertEqual(job["status"], "done", job.get("error"))
                return job["id"], job["result"]
            time.sleep(.01)
        self.fail("job timed out")

    def test_no_groups_returns_one_range_total(self):
        job_id, result = self.job(groups=[])
        self.assertEqual(result["row_count"], 0)
        self.assertEqual(result["total"]["revenue"], 48)
        data = self.service.page(job_id)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["summary"]["revenue"], 48)

    def test_date_only_returns_one_row_per_day(self):
        _, result = self.job()
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(len(result["scope"]["groups"]), 1)
        self.assertAlmostEqual(result["total"]["calc_rr_d1"], .55172414)

    def test_single_day_has_no_duplicated_synthetic_total(self):
        job_id, result = self.job(end="2026-01-01")
        self.assertEqual(result["row_count"], 1)
        self.assertIsNone(result["total"])
        self.assertEqual(self.service.page(job_id)["total"], 1)

    def test_app_group_switches_online_and_all_totals(self):
        job_id, result = self.job(groups=["product_id"], end="2026-01-01")
        self.assertEqual(result["row_count"], 1)
        self.assertNotIn("views", result)
        self.assertEqual(result["total"]["rowShow"], "onTotal")
        online, all_rows = self.service.page(job_id), self.service.page(job_id, row_view="all")
        self.assertEqual(online["total"], 1)
        self.assertEqual(all_rows["total"], 2)
        self.assertEqual(online["summary"]["revenue"], 20)
        self.assertEqual(all_rows["summary"]["revenue"], 24)
        self.assertTrue(all("productId" in r for r in all_rows["rows"]))
        with self.assertRaises(InputError):
            self.service.page(job_id, row_view="arbitrary")

    def test_date_app_country_combinations_and_product_filter(self):
        job_id, _ = self.job(groups=["event_date", "product_id", "country"])
        self.assertEqual(self.service.page(job_id, row_view="all")["total"], 8)
        self.assertEqual(self.service.page(job_id)["total"], 4)
        job_id, _ = self.job(groups=["event_date", "product_id"], product_ids=["1113"], filters={"countries": ["US"]})
        data = self.service.page(job_id)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["summary"]["revenue"], 20)
        self.assertEqual(self.service.client.calls[-1][1]["productIds"], [1113])

    def test_export_view_matches_table_and_preserves_raw_response(self):
        job_id, _ = self.job(groups=["product_id"])
        for mode, count, revenue in (("online", 1, 40), ("all", 2, 48)):
            exported, _, _ = self.service.export(job_id, "json", mode)
            payload = json.loads(exported)
            self.assertEqual(len(payload["rows"]), count)
            self.assertEqual(payload["total"]["revenue"], revenue)
            self.assertEqual(len(payload["raw"]["response"]["aaData"]), 4)
            self.assertEqual(payload["row_view"], mode)
            self.assertNotIn("views", payload)
            csv_bytes, _, _ = self.service.export(job_id, "csv", mode)
            rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
            self.assertEqual(len(rows), count + 1)
            self.assertEqual(sum(r["_row_type"] == "total" for r in rows), 1)

    def test_search_sort_and_pagination_use_selected_view(self):
        job_id, _ = self.job(groups=["product_id", "country"])
        data = self.service.page(job_id, search="222", row_view="online")
        self.assertEqual(data["total"], 0)
        data = self.service.page(job_id, search="222", sort="revenue", row_view="all")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["unfiltered_total"], 4)
        self.assertEqual(data["summary"]["rowShow"], "total")

    def test_multi_product_options_and_native_http_contract(self):
        metadata = self.service._original_metadata(["1113"])
        options = metadata["options"][native.KIND]
        self.assertEqual([o["value"] for o in options["versions"]], ["1.0"])
        self.assertEqual(options["campaigns"][0]["value"], "22")
        self.assertEqual(len(options["products"]), 2)
        job_id, _ = self.job(groups=["product_id"])
        app = create_app(self.service)
        client = app.test_client()
        headers = {"X-Hope-Token": app.config["UI_TOKEN"]}
        response = client.get(f"/api/jobs/{job_id}/rows?row_view=all", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["summary"]["rowShow"], "total")
        self.assertEqual(client.get(f"/api/jobs/{job_id}/rows?row_view=bad", headers=headers).status_code, 400)
        exported = client.post(f"/api/jobs/{job_id}/export", json={"format": "json", "row_view": "all"}, headers=headers)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(json.loads(exported.data)["row_view"], "all")


if __name__ == "__main__":
    unittest.main()
