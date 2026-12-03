"""Protect the cohort, scene, currency and temporal boundaries of this comparison."""

import unittest

import pandas as pd

from hope.data_analysis.collection import IncompleteCollection
from hope.data_analysis.splash_capture import PROFILES, event_groups, validate_partition
from hope.data_analysis.splash_compare import (FORMATS, flow_summary, income,
                                              matched_comparison, reconcile_event_partitions, user_flows)
from hope.data_analysis.storage import day_bounds


def event(number, event_id, time, scene="", ad_type="", **kwargs):
    return dict(row_no=number, event_id=event_id, event_ts=time, server_ts=time,
                client_ts=time, scene=scene, ad_type=ad_type, user_id="u1", cohort="0",
                clock_ok=1, country="US", os="15", revenue_usd=None, **kwargs)


class SplashScopeTests(unittest.TestCase):
    def test_partition_rejects_other_version_product_date_and_truncation(self):
        start, end = day_bounds("2026-10-11", -8)
        profile = PROFILES["deep"]
        row = dict(appId=profile["app_id"], appVersionName=profile["version"], eventId=40301,
                   adType="1", eventTime=int((start+1)*1000), userPseudoId="u1", userType=1)
        # A raw default userType does not override the reconciled server cohort.
        validate_partition([row], profile, "2026-10-11", "40301", "1", 1)
        for updates in ({"appVersionName": "1.3.0.0"}, {"appId": 1966076524},
                        {"eventTime": int(end*1000)}, {"adType": "5"}):
            with self.subTest(updates=updates), self.assertRaises(IncompleteCollection):
                validate_partition([dict(row, **updates)], profile, "2026-10-11", "40301", "1", 1)
        with self.assertRaises(IncompleteCollection):
            validate_partition([row], profile, "2026-10-11", "40301", "1", 2)

    def test_ignored_grouping_is_rejected_but_null_sources_are_kept(self):
        first = dict(eventId=40300, userType=0, source="google", eventCount=2)
        second = dict(eventId=40301, userType=0, eventCount=1)
        response = {"aaData": [dict(eventCount=3), first, second]}
        self.assertEqual(len(event_groups(response, ["event_id", "user_type", "source"])), 2)
        with self.assertRaises(IncompleteCollection):
            event_groups(response, ["event_id", "user_type", "country"])
        with self.assertRaises(IncompleteCollection):
            event_groups({"aaData": [dict(eventCount=4), first, second]}, ["event_id"])

    def test_income_is_usd_per_impression_and_invalid_values_stay_unknown(self):
        self.assertAlmostEqual(income({"type3": "126.760444", "type4": "USD"}), .126760444)
        for params in ({"type3": "nan", "type4": "USD"}, {"type3": -1, "type4": "USD"},
                       {"type3": "126", "type4": "EUR"}, {"type4": "USD"}):
            self.assertIsNone(income(params))
        self.assertEqual(FORMATS["5"], "开屏")
        self.assertEqual(FORMATS["0"], "横幅")

    def test_identical_event_count_cannot_hide_wrong_user_population(self):
        row = dict(product="deep", date="2026-10-11", cohort="0", event_id=40301,
                   ad_type="1", events=100, users=50)
        raw = pd.DataFrame([row])
        expected = pd.DataFrame([dict(row, users=60)])
        with self.assertRaises(IncompleteCollection):
            reconcile_event_partitions(raw, expected)
        self.assertTrue(reconcile_event_partitions(raw, raw)["valid"].all())


class SplashTemporalTests(unittest.TestCase):
    def test_repeated_entries_and_regular_ads_do_not_cross_scenes(self):
        rows = [event(1, 40300, 10, "1", "1"), event(2, 40301, 12, "26", "1"),
                event(3, 40300, 20, "4", "1"), event(4, 40301, 21, "1", "1"),
                event(5, 40301, 24, "4", "5")]
        flows = user_flows(rows, 1000)
        self.assertEqual(flows[0]["shows"], 0)
        self.assertTrue(flows[0]["interrupted"])
        self.assertEqual(flows[1]["shows"], 1)
        self.assertEqual(flows[1]["first_format"], "5")
        self.assertEqual(flows[1]["first_show_delay_s"], 4)

    def test_day_end_is_censored_and_decision_is_not_exposure(self):
        rows = [event(1, 40300, 950, "1", "1"), event(2, 100103, 974)]
        flow = user_flows(rows, 1000)[0]
        self.assertTrue(flow["censored"])
        self.assertFalse(flow["fully_observed_without_show"])
        self.assertTrue(flow["decision_seen"])
        self.assertEqual(flow["shows"], 0)

    def test_overlapping_entries_are_ambiguous_and_bad_clocks_have_no_latency(self):
        rows = [event(1, 40300, 10, "1", "1"), event(2, 40300, 10, "1", "1"),
                event(3, 40301, 12, "1", "1")]
        flows = user_flows(rows, 1000)
        self.assertTrue(all(row["ambiguous"] for row in flows))
        self.assertTrue(all(row["first_show_delay_s"] is None for row in flows))
        rows = [event(1, 40300, 10, "1", "1"), event(2, 40301, 12, "1", "1")]
        rows[1]["clock_ok"] = 0
        self.assertIsNone(user_flows(rows, 1000)[0]["first_show_delay_s"])

    def test_threshold_denominator_excludes_censored_entries(self):
        good = user_flows([event(1, 40300, 10, "1", "1"), event(2, 40301, 12, "1", "1")], 1000)
        late = user_flows([event(3, 40300, 990, "1", "1"), event(4, 40301, 992, "1", "1")], 1000)
        frame = pd.DataFrame(good+late)
        frame["product"], frame["date"] = "deep", "2026-10-11"
        summary = flow_summary(frame).iloc[0]
        self.assertEqual(summary.by_5s_pct, 100)
        self.assertEqual(summary.censored_entries, 1)


class MatchedPopulationTests(unittest.TestCase):
    def test_matching_uses_deep_population_and_reports_coverage(self):
        rows = []
        for product, us_users, in_users in (("deep", 40, 60), ("pure", 6000, 40)):
            for country, users, rate in (("US", us_users, 90), ("IN", in_users, 50)):
                rows.append(dict(product=product, date="2026-10-11", cohort="0", scene="1",
                                 country=country, source="google", entry_users=users,
                                 event_show_rate_pct=rate, exposure_user_ratio_pct=rate,
                                 shows_per_entry_user=rate/100, income_per_entry_user=.1))
        summary, _ = matched_comparison(pd.DataFrame(rows))
        row = summary.iloc[0]
        self.assertAlmostEqual(row.event_show_rate_pct_pure, 66)
        self.assertEqual(row.deep_coverage_pct, 100)
        self.assertTrue(row.enough_coverage)
        rows[-1]["entry_users"] = 29
        summary, _ = matched_comparison(pd.DataFrame(rows))
        self.assertEqual(summary.iloc[0].deep_coverage_pct, 40)
        self.assertFalse(summary.iloc[0].enough_coverage)


if __name__ == "__main__":
    unittest.main()
