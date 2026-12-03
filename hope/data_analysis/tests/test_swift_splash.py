"""Regressions for the real Swift double-entry bug and observation boundaries."""

import unittest
import tempfile
from unittest.mock import patch

import pandas as pd

from hope.data_analysis.collection import IncompleteCollection
from hope.data_analysis.swift_splash import (animation_flows, cached_flows, match_country,
                                             match_sources, reconcile_scenes, selected_dates, summarize_flows)


def event(number, eid, timestamp, scene="", ad_type="", **overrides):
    row = dict(row_no=number, event_id=eid, event_ts=timestamp, server_ts=timestamp,
               client_ts=timestamp, scene=scene, ad_type=ad_type, user_id="local-user",
               cohort="0", clock_ok=1, country="US", os="15", revenue_usd=None)
    row.update(overrides)
    return row


def resume(shown=True, extra=True, start=10):
    rows = [event(1, 100301, start), event(2, 40300, start+.01, "2", "1"),
            event(3, 100302, start+2.4)]
    if extra:
        rows.append(event(4, 40300, start+2.403, "2", "1"))
    if shown:
        rows.append(event(5, 40301, start+2.6, "2", "1"))
    return rows


class AnimationBoundaryTests(unittest.TestCase):
    def test_sdk_double_40300_is_one_entry_and_does_not_orphan_exposure(self):
        rows = animation_flows(resume(), 1000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["raw_40300"], 2)
        self.assertEqual(rows[0]["sdk_duplicate_candidates"], 1)
        self.assertEqual(rows[0]["shows"], 1)
        self.assertAlmostEqual(rows[0]["first_show_delay_s"], 2.6)

    def test_no_show_after_sdk_call_is_not_conflated_with_no_decision(self):
        flow = animation_flows(resume(shown=False), 1000)[0]
        self.assertEqual(flow["outcome"], "no_show_after_sdk_call")
        self.assertEqual(flow["shows"], 0)

    def test_sdk_environment_guard_is_identified_without_claiming_a_network_failure(self):
        rows = resume(shown=False) + [event(6, 40404, 12.41, "2", "1", error="5")]
        flow = animation_flows(rows, 1000)[0]
        self.assertEqual(flow["outcome"], "no_show_sdk_guard")
        self.assertEqual(flow["guard_code_5"], 1)
        self.assertEqual(flow["sdk_guard_events"], 1)

    def test_dispatched_show_without_impression_is_separate_from_a_guard(self):
        rows = resume(shown=False) + [event(6, 101301, 12.41, "2", "1")]
        self.assertEqual(animation_flows(rows, 1000)[0]["outcome"], "no_show_after_ad_dispatch")

    def test_guard_followed_by_exposure_is_not_counted_as_lost_entry(self):
        rows = resume() + [event(6, 40404, 12.41, "2", "1", error="6")]
        flow = animation_flows(rows, 1000)[0]
        self.assertEqual(flow["outcome"], "exposed")
        self.assertEqual(flow["sdk_guard_events"], 1)

    def test_prepare_show_event_is_not_exposure(self):
        flow = animation_flows(resume(shown=False, extra=False), 1000)[0]
        self.assertEqual(flow["outcome"], "no_show_early_decision")
        self.assertEqual(flow["shows"], 0)

    def test_next_animation_closes_previous_window(self):
        rows = [event(1, 100301, 10), event(2, 40300, 10.01, "2", "1"),
                event(3, 100101, 20), event(4, 40300, 20.01, "5", "1"),
                event(5, 40301, 21, "2", "1"), event(6, 40301, 22, "5", "5")]
        first, second = animation_flows(rows, 1000)
        self.assertEqual(first["outcome"], "no_show_no_decision_next_entry")
        self.assertEqual(first["shows"], 0)
        self.assertEqual(second["scene"], "5")
        self.assertEqual(second["shows"], 1)

    def test_identical_callbacks_are_retained_but_binary_success_counts_once(self):
        rows = resume()
        rows.append(event(6, 40301, 12.6, "2", "1"))
        result = animation_flows(rows, 1000)
        self.assertEqual(result[0]["shows"], 2)
        frame = pd.DataFrame(result).assign(product="swift", date="2026-10-11")
        summary = summarize_flows(frame).iloc[0]
        self.assertEqual(summary.exposed_valid_entries, 1)
        self.assertEqual(summary.flow_success_pct, 100)

    def test_same_time_entry_rows_are_not_labelled_sdk_duplicates(self):
        rows = [event(1, 100301, 10), event(2, 40300, 10.01, "2", "1"),
                event(3, 40300, 10.01, "2", "1"), event(4, 40301, 13, "2", "1")]
        flow = animation_flows(rows, 1000)[0]
        self.assertEqual(flow["same_time_extra_40300"], 1)
        self.assertEqual(flow["sdk_duplicate_candidates"], 0)

    def test_unexplained_later_40300_is_not_automatically_called_a_duplicate(self):
        rows = resume(extra=False)
        rows.append(event(6, 40300, 30, "2", "1"))
        flow = animation_flows(rows, 1000)[0]
        self.assertEqual(flow["sdk_duplicate_candidates"], 0)
        self.assertEqual(flow["unexplained_extra_40300"], 1)

    def test_censoring_uses_receipt_time_not_client_time(self):
        rows = resume()
        rows[0]["server_ts"] = 980
        flow = animation_flows(rows, 1000)[0]
        self.assertTrue(flow["censored"])
        self.assertFalse(flow["valid"])
        self.assertIsNone(flow["first_show_delay_s"])

    def test_bad_clocks_and_simultaneous_animations_are_excluded(self):
        rows = resume()
        rows[0]["clock_ok"] = 0
        self.assertFalse(animation_flows(rows, 1000)[0]["valid"])
        rows = resume() + [event(9, 100301, 10)]
        flows = animation_flows(rows, 1000)
        self.assertTrue(all(r["ambiguous"] for r in flows))
        self.assertTrue(all(not r["valid"] for r in flows))

    def test_startup_notification_and_preload_scenes_stay_separate(self):
        rows = [event(1, 100101, 10), event(2, 40300, 10.01, "4", "1"),
                event(3, 40301, 11, "26", "1"), event(4, 40301, 12, "4", "5")]
        flow = animation_flows(rows, 1000)[0]
        self.assertEqual(flow["scene"], "4")
        self.assertEqual(flow["shows"], 1)
        self.assertEqual(flow["first_format"], "5")

    def test_missing_scene_is_explicit_not_fabricated_normal_startup(self):
        flow = animation_flows([event(1, 100101, 10)], 1000)[0]
        self.assertEqual(flow["scene"], "unknown")
        self.assertFalse(flow["valid"])
        flow = animation_flows([event(1, 100301, 10)], 1000)[0]
        self.assertEqual(flow["scene"], "2")
        self.assertFalse(flow["entry_observed"])

    def test_late_end_and_no_end_are_observations_not_assumed_exit(self):
        rows = [event(1, 100301, 10), event(2, 40300, 10.01, "2", "1"), event(3, 100302, 35)]
        self.assertEqual(animation_flows(rows, 1000)[0]["outcome"], "no_show_late_decision")
        self.assertEqual(animation_flows(rows[:2], 1000)[0]["outcome"], "no_show_no_decision_unknown")

    def test_old_exposure_before_scene_entry_is_not_borrowed(self):
        rows = [event(1, 100301, 10), event(2, 40301, 10.1, "2", "1"),
                event(3, 40300, 10.5, "2", "1")]
        self.assertEqual(animation_flows(rows, 1000)[0]["shows"], 0)

    def test_scene_marker_after_15s_is_unclassified(self):
        rows = [event(1, 100101, 10), event(2, 40300, 26, "1", "1")]
        self.assertEqual(animation_flows(rows, 1000)[0]["scene"], "unknown")


class MatchingTests(unittest.TestCase):
    def test_country_matching_weights_swift_entries_and_exposes_low_coverage(self):
        rows = []
        for product, us_count, in_count in (("swift", 40, 60), ("pure", 60, 40), ("deep", 30, 29)):
            for country, count, shown in (("US", us_count, True), ("IN", in_count, False)):
                for i in range(count):
                    row = animation_flows(resume(shown=shown, extra=False), 1000)[0]
                    row.update(product=product, date="2026-10-11", country=country, user_id=f"u{i}")
                    rows.append(row)
        matched, _ = match_country(pd.DataFrame(rows))
        pure = matched[matched.reference.eq("pure")].iloc[0]
        deep = matched[matched.reference.eq("deep")].iloc[0]
        self.assertAlmostEqual(pure.flow_success_pct_reference, 40)
        self.assertEqual(pure.swift_coverage_pct, 100)
        self.assertFalse(deep.enough_coverage)
        self.assertEqual(deep.swift_coverage_pct, 40)

    def test_source_proxy_needs_known_source_and_both_populations(self):
        rows = []
        for product in ("swift", "pure", "deep"):
            for country, source in (("US", "google"), ("IN", "")):
                rows.append(dict(product=product, date="2026-10-11", cohort="0", scene="2",
                    country=country, source=source, marker_users=30, marker_entries=40,
                    marker_exposure_ratio_pct=80, triggers=60, shows=32))
        summary, _ = match_sources(pd.DataFrame(rows))
        self.assertTrue(summary.swift_coverage_pct.eq(50).all())
        self.assertTrue(summary.cells.eq(1).all())

    def test_custom_dates_are_validated_and_explicit(self):
        self.assertEqual(selected_dates(end_date="2026-10-11"), ("2026-10-10", "2026-10-11"))
        self.assertEqual(selected_dates(["2026-10-11", "2026-10-10", "2026-10-11"]), ("2026-10-10", "2026-10-11"))
        with self.assertRaises(ValueError):
            selected_dates(["2026-13-40"])


class IntegrityTests(unittest.TestCase):
    def test_cached_flows_preserve_cohort_scene_bool_and_float_semantics(self):
        frame = pd.DataFrame(animation_flows(resume(), 1000)).assign(product="swift", date="2026-10-11")
        with tempfile.TemporaryDirectory() as directory:
            with patch("hope.data_analysis.swift_splash.collect_flows", return_value=frame) as collect:
                fresh = cached_flows(None, directory, "swift", "2026-10-11", [{"sha256": "fixture"}])
                cached = cached_flows(None, directory, "swift", "2026-10-11", [{"sha256": "fixture"}])
                self.assertEqual(collect.call_count, 1)
            self.assertEqual(cached.loc[0, "cohort"], "0")
            self.assertEqual(cached.loc[0, "scene"], "2")
            self.assertEqual(cached.loc[0, "os"], "15")
            self.assertEqual(cached["valid"].dtype, bool)
            self.assertAlmostEqual(cached.loc[0, "first_show_delay_s"], fresh.loc[0, "first_show_delay_s"])
            self.assertEqual(summarize_flows(cached).loc[0, "flow_success_pct"], 100)

    def test_income_differences_remain_visible_and_counts_cannot_be_waived(self):
        keys = dict(product="swift", date="2026-10-10", cohort="0", scene="2")
        raw = pd.DataFrame([keys | dict(triggers=10, shows=8, income_events=8, income_usd=4)])
        agg = pd.DataFrame([keys | dict(triggers=10, shows=8, income_events=8, income_usd=1)])
        high = pd.DataFrame([keys | dict(large_callbacks=1, large_callback_usd=3)])
        row = reconcile_scenes(raw, agg, high).iloc[0]
        self.assertTrue(row.count_match)
        self.assertFalse(row.income_match)
        self.assertFalse(row.valid)
        self.assertEqual(row.income_usd_raw, 4)
        self.assertEqual(row.income_usd_aggregate, 1)
        with self.assertRaises(IncompleteCollection):
            reconcile_scenes(raw, agg.assign(shows=7), high)
        with self.assertRaises(IncompleteCollection):
            reconcile_scenes(raw, agg.assign(income_usd=2), high)


if __name__ == "__main__":
    unittest.main()
