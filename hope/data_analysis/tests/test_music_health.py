import json
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hope.data_analysis.collection import IncompleteCollection, Page, collect, write_json
from hope.data_analysis.music_health import (
    error_summary, first_flow, health_scope, load_health, main, matched_acquisition,
    matched_behavior, notification_routes, notification_summary, overview_reconciliation,
    pct, request_outcomes, retention, revenue, user_rows,
)
from hope.data_analysis.music_splash import PACKAGE, normalize_rows, query_day, sha256
from hope.data_analysis.tests.test_music_splash import DATE, VERSION, FakeClient, record


def rows(*records):
    from datetime import datetime, timedelta, timezone
    return normalize_rows([
        (f"page:{i}", datetime.fromtimestamp(r['eventTime']/1000,
            timezone(timedelta(hours=-8))).date().isoformat(),
         {'cohort':r['_cohort'], 'record':r}) for i,r in enumerate(records)])


class HealthSemanticsTests(unittest.TestCase):
    def test_scope_includes_sdk_entry_missing_from_workbook(self):
        scope=health_scope(DATE,'2026-10-25','2026-10-12',
                           {'events':{},'excluded_events':{},'sha256':'doc'})
        self.assertTrue({40300,40301,40303,101301,100415,10000} <= set(scope['event_ids']))

    def test_income_is_ecpm_scale_and_does_not_guess_currency(self):
        rs=rows(record(40303,params={'type3':'12.5','type4':'USD'}),
                record(40303,params={'type3':'12.5','type4':'EUR'}),
                record(40303,params={'type3':'NaN','type4':'USD'}))
        self.assertEqual(revenue(rs[0]),.0125)
        self.assertIsNone(revenue(rs[1]))
        self.assertIsNone(revenue(rs[2]))
        self.assertIsNone(pct(0,0))

    def test_local_position_marker_is_valid_without_online_ready(self):
        u=user_rows(rows(record(100101),record(100401,101,params={'type':'6'}),
                         record(100412,110,params={'type':'1'})))[0]
        self.assertEqual(u['ready_users'],0)
        self.assertEqual(u['local_position5_users'],1)
        self.assertEqual(u['first_flow_stage'],'position5')
        self.assertEqual(u['seconds_to_position5'],10)

    def test_background_notification_events_are_not_foreground_returns(self):
        us=user_rows(rows(record(100101),record(100229,date='2026-10-21',cohort='1',params={'type':'2'})))
        d1=next(r for r in retention(us,'2026-10-21') if r['version']=='ALL' and r['lag']==1 and r['cohort_date']==DATE)
        self.assertEqual(d1['observed_event_users'],1)
        self.assertEqual(d1['foreground_marker_users'],0)
        self.assertEqual(d1['position5_users'],0)

    def test_retention_joins_identity_across_versions_and_includes_return_screen(self):
        us=user_rows(rows(record(100101),record(100301,date='2026-10-21',cohort='1',version='1.3.0.0')))
        rr=retention(us,'2026-10-21')
        d1=next(r for r in rr if r['version']==VERSION and r['lag']==1)
        d3=next(r for r in rr if r['version']==VERSION and r['lag']==3)
        self.assertEqual(d1['foreground_marker_users'],1)
        self.assertFalse(d3['mature'])
        self.assertIsNone(d3['foreground_marker_users'])
        self.assertIsNone(d3['foreground_marker_pct'])

    def test_same_day_version_change_is_one_user_day_and_excluded_from_matching(self):
        us=user_rows(rows(record(100101),record(100412,120,version='1.3.0.0',params={'type':'2'})))
        self.assertEqual(len(us),1)
        self.assertEqual(us[0]['versions'],'1.2.0.0,1.3.0.0')
        self.assertEqual(us[0]['played_position5_users'],1)
        matched=matched_behavior(us,minimum=1)
        self.assertTrue(all(r['users']==0 for r in matched))

    def test_first_window_stops_at_next_foreground_entry(self):
        r=first_flow(rows(record(100101),record(100103,110),record(100301,130),record(100412,140,params={'type':'2'})))
        self.assertFalse(r['first_position5'])
        self.assertEqual(r['first_flow_stage'],'load_end')

    def test_late_install_is_marked_right_censored(self):
        r=first_flow(rows(record(100101,86390)))
        self.assertTrue(r['first_flow_right_censored'])

    def test_notification_content_scene_does_not_supply_ad_scene_impression(self):
        rs=rows(record(100208,scene=4),record(100209,101,scene=4),
                record(100210,102,scene=4),record(40300,103,scene=5),record(40301,104,scene=5))
        notice=notification_summary(rs,['content_id'])[0]
        route=notification_routes(rs)[0]
        self.assertEqual(notice['content_id'],'4')
        self.assertEqual(notice['shown_events'],1)
        self.assertEqual(route['advertising_scene'],'4')
        self.assertFalse(route['unique_opening'])
        self.assertFalse(route['impression_observed'])

    def test_two_clicks_cannot_both_claim_one_opening(self):
        rr=notification_routes(rows(record(100210,scene=8),record(100210,101,scene=8),
            record(40300,102,scene=4),record(40301,110,scene=4)))
        self.assertEqual(len(rr),2)
        self.assertTrue(all(not r['unique_opening'] and r['association']=='ambiguous' for r in rr))

    def test_request_summary_does_not_call_ad_user_state_a_request_failure(self):
        rr=request_outcomes(rows(record(101701,params={'type':'2'}),
            record(101703,params={'type':'2'})))
        self.assertEqual(len(rr),1)
        self.assertEqual(rr[0]['event_id'],'101703')
        self.assertEqual(rr[0]['failure_users'],1)

    def test_repeated_errors_keep_affected_user_denominator(self):
        rr=request_outcomes(rows(*[record(100404,100+i,params={'type':'2'}) for i in range(10)]))[0]
        self.assertEqual((rr['failure_events'],rr['failure_users']),(10,1))

    def test_full_error_message_is_kept_and_query_secrets_are_removed(self):
        message='Unable to resolve host example; '+('detail '*100)+' https://example.test/?token=private'
        rr=error_summary(rows(record(40202,params={'error_code':'9990','error_msg':message})))[0]
        self.assertIn('Unable to resolve host',rr['message'])
        self.assertGreater(len(rr['message']),500)
        self.assertNotIn('private',rr['message'])

    def test_player_media_type_is_not_mislabeled_as_error_code(self):
        rr=error_summary(rows(record(100406,params={'type':'2',
            'msg':'ERROR_CODE_IO_BAD_HTTP_STATUS: Source error'})))[0]
        self.assertEqual(rr['media_type'],'2')
        self.assertEqual(rr['code'],'ERROR_CODE_IO_BAD_HTTP_STATUS')


class StandardizationTests(unittest.TestCase):
    def test_matching_uses_fixed_new_version_weights_instead_of_pooled_ratio(self):
        records=[]
        for version,counts in [('1.2.0.0',{'A':(8,8),'B':(2,0)}),('1.3.0.0',{'A':(2,2),'B':(8,0)})]:
            for country,(total,homes) in counts.items():
                for i in range(total):
                    uid=f'{version}{country}{i}'
                    r=record(100101,user=uid,version=version);r['country']=country;records.append(r)
                    if i<homes:
                        h=record(100402,120,user=uid,version=version);h['country']=country;records.append(h)
        matched=matched_behavior(user_rows(rows(*records)),minimum=1)
        adjusted=[r for r in matched if r['country']=='STANDARDIZED']
        self.assertEqual(len(adjusted),2)
        self.assertAlmostEqual(adjusted[0]['first_home_pct'],20)
        self.assertAlmostEqual(adjusted[1]['first_home_pct'],20)

    def test_acquisition_uses_ratio_of_standardized_money_per_user(self):
        data=[]
        for period,day in [('before','20261022'),('after','20261023')]:
            for country,cost,rev in [('A',10,2),('B',100,50)]:
                data.append({'dimension':'country_source','date':day,'country':country,'source':'google',
                    'dnu':10,'cost':cost,'new_est_revenue':rev,'new_impressions':100})
        adjusted=[r for r in matched_acquisition(data,'2026-10-20','2026-10-25') if r['country']=='STANDARDIZED']
        for r in adjusted:self.assertAlmostEqual(r['estimated_roi_d0_pct'],100*52/110,places=3)

    def test_group_gaps_are_preserved_instead_of_redistributed(self):
        base={'date':'20261020','dnu':10,'cost':10,'revenue':2,'new_est_revenue':1,'impressions':8,'new_impressions':6}
        rows_=[dict(base,dimension='daily'),dict(base,dimension='source',cost=7)]
        gaps=overview_reconciliation(rows_,DATE,DATE)
        row=next(r for r in gaps if r['dimension']=='source' and r['field']=='cost')
        self.assertEqual(row['difference'],-3)


def health_fixture(root):
    catalog={'events':{},'excluded_events':{},'sha256':'fixture-document'}
    requested=health_scope(DATE,DATE,DATE,catalog)
    snapshot=root/'capture-fixture';snapshot.mkdir()
    source={}
    for version in ('1.2.0.0','1.3.0.0'):
        p=snapshot/'source'/version/'android/claim.kt'
        p.parent.mkdir(parents=True);p.write_text('val fixture = true',encoding='utf-8')
        source[version]={'files':{'android/claim.kt':sha256(p)}}
    records=[record(100101),record(40300,scene=1),record(40301,105,scene=1),
             record(100101,user='test-user',package='com.terhy.player.kb')]
    envelopes,proof=query_day(FakeClient(records),DATE,event_ids=requested['event_ids'])
    relative=f'logs/{DATE}'
    collect(lambda cursor,size:Page(envelopes,total=len(envelopes),exhausted=True,
            exhaustion_evidence=proof['completion_basis']),snapshot/relative,dict(requested,raw_date=DATE))
    documents={'aggregates.json':{},'event_catalog.json':catalog,'source_evidence.json':source,
               'reconciliation.json':{DATE:{'directory':relative,'proof':proof,'records':len(envelopes)}}}
    for name,value in documents.items():write_json(snapshot/name,value)
    info={'scope':requested,'captured_at_utc':'2026-10-27T00:00:00+00:00',
          'auxiliary_hashes':{name:sha256(snapshot/name) for name in documents},
          'manifest_hashes':{relative+'/manifest.json':sha256(snapshot/relative/'manifest.json')}}
    write_json(snapshot/'capture_info.json',info)
    write_json(root/'latest.json',{'snapshot':snapshot.name,'sha256':sha256(snapshot/'capture_info.json')})
    return requested,snapshot


class OfflineEvidenceTests(unittest.TestCase):
    def test_other_packages_are_reconciled_but_excluded_from_formal_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);requested,snapshot=health_fixture(root)
            rs,packages,*_=load_health(root,requested)
            self.assertEqual(len(rs),3)
            self.assertTrue(all(r['package']==PACKAGE for r in rs))
            self.assertEqual(packages['com.terhy.player.kb'],1)

    def test_changed_source_is_rejected_before_analysis(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);requested,snapshot=health_fixture(root)
            (snapshot/'source/1.3.0.0/android/claim.kt').write_text('changed',encoding='utf-8')
            with self.assertRaisesRegex(IncompleteCollection,'source input changed'):
                load_health(root,requested)

    def test_changed_aggregate_is_rejected_even_if_logs_are_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);requested,snapshot=health_fixture(root)
            write_json(snapshot/'aggregates.json',{'modified':True})
            with self.assertRaisesRegex(IncompleteCollection,'snapshot input changed'):
                load_health(root,requested)

    def test_offline_entry_uses_frozen_catalog_without_platform_client(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);requested,snapshot=health_fixture(root)
            def verify(root,output,scope):
                self.assertEqual(scope,requested)
                load_health(root,scope)
            with patch('hope.data_analysis.music_health.PlatformClient',side_effect=AssertionError('network')) as client, \
                 patch('hope.data_analysis.music_health.analyze_health',side_effect=verify), \
                 contextlib.redirect_stdout(io.StringIO()):
                status=main(['--offline','--start-date',DATE,'--end-date',DATE,'--trend-days','1',
                             '--data-dir',str(root),'--output',str(root/'output')])
            self.assertEqual(status,0)
            client.assert_not_called()


if __name__=='__main__':
    unittest.main()
