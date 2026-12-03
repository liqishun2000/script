import unittest
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

from hope.data_analysis.collection import IncompleteCollection
from hope.data_analysis.capture import fetch_logs
from hope.data_analysis.platform import PlatformClient
from hope.data_analysis.storage import day_bounds
from hope.data_analysis.roi import cohort_tables, matched_comparisons, revenue_value, sensitivity, summarize_overview


def record(event_id, time="12:00:00", **extra):
    return {"eventId": event_id, "userPseudoId": "u", "appId": "1549182774",
            "appVersionName": "1.2.0.1", "country": "US", "dateTime": "2026-09-14 " + time,
            "clientTime": "2026-09-14 " + time} | extra


class RoiTests(unittest.TestCase):
    def test_server_cohort_filter_is_used_for_both_counts_and_logs(self):
        client = Mock()
        client.login.return_value.text = '<select id="appId"><option value="1113">Glow Burn</option></select><script>var timeZone = "-8";</script>'
        client._get.return_value.json.return_value = {"aaData":[{"appIds":[1113],"fieldValue":10000}]}
        client.filters = PlatformClient.filters
        start,_ = day_bounds('2026-09-14')
        client.query.side_effect = [
            {"aaData":[{"eventId":10000,"appVersionName":"1.2.0.1","eventCount":1}]},
            {"aaData":[{"eventId":10000,"appId":1549182774,"appVersionName":"1.2.0.1","eventTime":int(start*1000)}]},
        ]
        with tempfile.TemporaryDirectory() as folder:
            manifest=fetch_logs(client,Path(folder),'2026-09-14','1549182774',None,-8,progress=lambda _:None,user_type='0')
            self.assertTrue(manifest['complete'])
            self.assertEqual(manifest['scope']['user_type'],'0')
        for call in client.query.call_args_list:
            self.assertEqual(call.args[1]['userTypes'],['0'])

    def test_revenue_is_ecpm_scaled_and_missing_is_not_zero(self):
        self.assertEqual(revenue_value({"type3":"12.345", "type4":"USD"}), .012345)
        self.assertEqual(revenue_value({"type3":"0", "type4":"USD"}), 0)
        for params in ({"type3":"12"}, {"type3":"12","type4":"EUR"}, {"type3":"NaN","type4":"USD"}):
            self.assertIsNone(revenue_value(params))

    def test_background_and_sdk_are_not_active_usage(self):
        users, _, _ = cohort_tables([record("10001"),record("100215"),record("100410")],"2026-09-14")
        self.assertEqual(users.iloc[0].depth, "no_ui_observed")
        self.assertEqual(users.iloc[0].shows, 0)
        self.assertFalse(users.iloc[0].ui_observed)

    def test_result_page_does_not_imply_training_start(self):
        users, _, _ = cohort_tables([record("100606")],"2026-09-14")
        self.assertTrue(users.iloc[0].result_page)
        self.assertFalse(users.iloc[0].training_start)
        self.assertEqual(users.iloc[0].depth, "content_view")

    def test_cross_day_input_rejected(self):
        with self.assertRaises(IncompleteCollection):
            cohort_tables([record("40301",dateTime="2026-09-15 00:00:00")],"2026-09-14")

    def test_late_arrival_not_in_full_hour_comparison(self):
        users,_,_ = cohort_tables([record("100112","23:30:00"),record("100502","23:31:00")],"2026-09-14")
        self.assertFalse(users.iloc[0].first_hour_observable)
        self.assertTrue(users.iloc[0].first_hour_active)

    def test_duplicate_callbacks_preserved_and_open_fallback_grouped(self):
        records = [record("40300",params={"scene":"1","ad_type":"5"}),
                   record("40301",params={"scene":"1","ad_type":"1"}),
                   record("40303",params={"scene":"1","ad_type":"1","type3":"10","type4":"USD"})]
        users,ads,_ = cohort_tables(records + [records[-1]],"2026-09-14")
        self.assertEqual(ads.iloc[0].flow, "open_flow")
        self.assertEqual(ads.iloc[0].show_rate_pct,100)
        self.assertEqual(users.iloc[0].revenue_events,2)
        self.assertAlmostEqual(users.iloc[0].event_revenue_usd,.02)

    def test_roi_identity_and_single_factor_sensitivity(self):
        row = summarize_overview({"dnu":100,"nuAdShow":200,"nuERevenue":2,"adsCost":10,"amount":2},"a","daily")
        self.assertAlmostEqual(row["roi_pct"], row["aipu"]*row["ecpm"]/(10*row["cost_per_new_user"]))
        scenarios = sensitivity(row,row | {"date":"b","aipu":4})
        self.assertAlmostEqual(scenarios[0]["scenario_roi_pct"],row["roi_pct"]*2)
        self.assertEqual(scenarios[1]["scenario_roi_pct"],row["roi_pct"])

    def test_matched_ecpm_weights_impressions_not_mean_of_ecpms(self):
        rows=[]
        for date in ['a','b']:
            for country,shows,revenue in [('US',10,1),('IN',100,1)]:
                rows.append(summarize_overview({'country':country,'dnu':10,'nuAdShow':shows,'nuERevenue':revenue,'adsCost':1},date,'country'))
        result=matched_comparisons(pd.DataFrame(rows),'a',['a','b'])
        self.assertAlmostEqual(result.iloc[0].ecpm,2/110*1000)

    def test_empty_day_has_stable_columns(self):
        users,ads,events=cohort_tables([],"2026-09-14")
        self.assertIn('ui_observed',users.columns)
        self.assertIn('show_rate_pct',ads.columns)
        self.assertTrue(events.empty)


if __name__ == '__main__':
    unittest.main()
