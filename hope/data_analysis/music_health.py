"""Rhythm Music Player: reconciled business, playback, ads and notification audit."""

import argparse
import bisect
import json
import re
import unicodedata
import warnings
from collections import Counter, defaultdict
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

import openpyxl
from bs4 import BeautifulSoup

from .capture import aggregate_filters, validate_records
from .collection import IncompleteCollection, Page, collect, verify_inputs, write_json
from .music_splash import (ANDROID_FILES, EVENT_IDS, build_attempts, checked_child, csv_output,
                           grouped_counts, md_table, normalize_rows, parse_params, query_day)
from .music_user import (APP_ID, APP_NAME, DEFAULT_DOC, PACKAGE, PRODUCT_ID,
                         UTC_OFFSET, clock_text, git_read, read_music_catalog, sha256)
from .platform import PlatformClient
from .project import ROOT
from .splash_capture import event_groups
from .storage import day_bounds, iter_records

CODE = Path('E:/code/overseas-lx-stream')
PREFIX = 'app/src/main/java/com/vibestream/music/'
CODE_REFS = {'1.2.0.0': '480ce903', '1.3.0.0': 'a8fa1c3'}
EXTRA_FILES = [PREFIX + p for p in (
    'tools/Analytics.kt', 'tools/SdkUtil.kt', 'data/FaceManager.kt', 'data/FaceModeSession.kt',
    'playback/PlaybackController.kt', 'playback/PlaybackLauncher.kt', 'playback/DownloadHelper.kt',
    'ui/player/MediaPlayerActivity.kt', 'ui/online/MainActivity.kt', 'ui/local/LocalMainActivity.kt',
    'ui/launch/FeaturePromotionActivity.kt', 'ui/online/discover/DiscoverRepository.kt',
    'ui/online/discover/DiscoverViewModel.kt', 'ads/AdFrequencyGate.kt',
    'notification/NotificationLanding.kt', 'notification/DecoupledNotificationScene.kt',
    'notification/NotificationSceneDataSource.kt', 'notification/NotificationScenePolicy.kt',
    'notification/MusicNotificationSceneRegistry.kt')] + ['app/build.gradle.kts', 'PROJECT.md']
TZ = timezone(timedelta(hours=UTC_OFFSET))
FUNNEL = {'startup': {'100101'}, 'foreground_return': {'100301'}, 'load_end': {'100103'}, 'promotion': {'100121'},
          'promotion_start': {'100122'}, 'first_home': {'100104'}, 'home': {'100112'},
          'online': {'100402'}, 'local': {'100401'}, 'discover': {'100403'},
          'fallback': {'100415'}, 'search': {'100701'}, 'search_result': {'100702'},
          'search_click': {'100703'}, 'detail': {'100414'}, 'ready': {'100405'},
          'play_error': {'100406'}, 'played_position5': {'100412'},
          'notification_permission': {'100203'}, 'notification_trigger': {'100208'},
          'notification_shown': {'100209'}, 'notification_click': {'100210'},
          'resident_click': {'100214'}, 'exposure': {'40301'}}
SCENE_NAMES = {'1':'普通启动','2':'后台回切','4':'消息通知','5':'常驻通知','6':'媒体通知',
    '7':'歌单/合集','8':'歌手','9':'流派','10':'收藏','11':'离线入口','12':'用户歌单',
    '13':'搜索','14':'切歌','15':'迷你播放器','16':'下载','17':'最近播放','18':'子页返回',
    '19':'Discovery固定入口','20':'新闻原生','21':'新闻Banner','22':'歌曲进入播放器',
    '23':'首页退出','24':'宣传页Start','50':'插页预加载','51':'原生预加载'}


def dates_between(start, end):
    current, last = Date.fromisoformat(start), Date.fromisoformat(end)
    while current <= last:
        yield current.isoformat()
        current += timedelta(days=1)


def health_catalog(path):
    catalog = read_music_catalog(path)
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='Workbook contains no default style')
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        definitions = []
        for no, row in enumerate(book['新行为打点'].iter_rows(), 1):
            m = re.search(r'(\d{5,6})', str(row[1].value or ''))
            if m:
                definitions.append({'event_id': m.group(1), 'row': no,
                    'description': str(row[2].value or ''),
                    'excluded': bool(row[1].font.strike or row[2].font.strike)})
        notifications = []
        for no, row in enumerate(book['新音乐播放器通知栏'].iter_rows(), 1):
            cells = [{'column': i + 1, 'value': str(c.value), 'excluded': bool(c.font.strike)}
                     for i, c in enumerate(row) if c.value is not None]
            if cells:
                notifications.append({'row': no, 'cells': cells})
        catalog['behavior_definitions'] = definitions
        catalog['notification_sheet'] = '新音乐播放器通知栏'
        catalog['notification_rows'] = notifications
        catalog['supplemental_events'] = {'10000':'SDK新增事件，需与平台DNU分开',
            '100415':'源码新增：实际展示内置推荐兜底',
            '40300':'SDK广告场景入口；文档未列出，但必须采集作为主展示率分母',
            '101301':'SDK调用广告展示；101302为调用结束，均与实际曝光分开'}
    finally:
        book.close()
    return catalog


def health_scope(start, end, trend_start, catalog):
    ids = sorted(set(map(int, catalog['events'])) | set(map(int, catalog['excluded_events']))
                 | set(EVENT_IDS) | {10000, 100415})
    return {'contract':'rhythm-health-v1', 'start_date':start, 'end_date':end,
        'trend_start':trend_start, 'product_id':PRODUCT_ID, 'app_id':APP_ID,
        'package':PACKAGE, 'utc_offset':UTC_OFFSET, 'event_ids':ids,
        'release_date_shanghai':'2026-10-23', 'source_refs':CODE_REFS,
        'catalog_sha256':catalog['sha256']}


def freeze_health_sources(repo, directory):
    evidence = {}
    for version, ref in CODE_REFS.items():
        dest = directory / version
        item = {'root':str(repo.resolve()), 'commit':git_read(repo,'rev-parse',f'{ref}^{{commit}}').strip(),
                'requested_ref':ref, 'release_mapping_verified':False, 'files':{}, 'sdk':[]}
        names = set(git_read(repo, 'ls-tree', '-r', '--name-only', item['commit']).splitlines())
        for name in sorted(set(ANDROID_FILES + EXTRA_FILES)):
            if name not in names:
                continue
            target = dest / 'android' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(git_read(repo, 'show', f"{item['commit']}:{name}"), encoding='utf-8')
            item['files']['android/' + name] = sha256(target)
        # Retain the exact SDK sources, including notification reasons and income units.
        build = git_read(repo,'show',f"{item['commit']}:app/build.gradle.kts")
        for coordinate in re.findall(r'implementation\("(com\.lx\.lib\.rhyt:[^"\s]+)"\)',build):
            group, artifact, sdk_version = coordinate.split(':')
            if artifact not in {'libBase','libAd-default-topon','libNty-specialUse'}:continue
            cache = Path.home()/'.gradle/caches/modules-2/files-2.1'/group/artifact/sdk_version
            archive = next(cache.glob(f'*/{artifact}-{sdk_version}-sources.jar'),None)
            if archive is None:raise IncompleteCollection(f'Missing exact SDK sources: {coordinate}')
            item['sdk'].append({'coordinate':coordinate,'archive_sha256':sha256(archive)})
            with ZipFile(archive) as z:
                for name in z.namelist():
                    if not name.endswith(('.kt','.java')):
                        continue
                    relative = f'sdk/{artifact}/{name}'
                    target = checked_child(dest, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(name))
                    item['files'][relative] = sha256(target)
        if {s['coordinate'].split(':')[1] for s in item['sdk']} != {'libBase','libAd-default-topon','libNty-specialUse'}:
            raise IncompleteCollection('The source candidate did not resolve the three required SDKs.')
        item['limitation'] = ('用户确认1.3.0.0于北京时间10月23日上线，之后的提交不在本次线上范围；'
                             '本提交为发版前候选，缺少APK构建到Git的精确对应。')
        evidence[version] = item
    return evidence


def overview_query(start, end, dimensions):
    q = {'productIds':[int(PRODUCT_ID)], 'startDate':start.replace('-',''),
         'endDate':end.replace('-',''), 'group':dimensions}
    q.update({k:[] for k in ('oss','countries','versions','brands','devices','userIds',
                            'adSources','adAccounts','adCampaigns','adGroups','channels')})
    return q


def capture_health(client, root, requested, catalog, repo):
    page = client.login()
    soup = BeautifulSoup(page.text, 'html.parser')
    clean = lambda s: ''.join(c for c in s if unicodedata.category(c) != 'Cf').strip()
    products = [o['value'] for o in soup.select('#appId option[value]') if clean(o.get_text()) == APP_NAME]
    zone = re.search(r'var\s+timeZone\s*=\s*"(-?\d+)"', page.text)
    if products != [PRODUCT_ID] or not zone or int(zone.group(1)) != UTC_OFFSET:
        raise IncompleteCollection('Authenticated product/timezone verification failed.')
    stamp = datetime.now(timezone.utc)
    directory = root / stamp.strftime('capture-%Y%m%dT%H%M%S%fZ')
    directory.mkdir(parents=True)
    print('Capturing source references...', flush=True)
    sources = freeze_health_sources(repo, directory/'source')
    write_json(directory/'source_evidence.json', sources)
    write_json(directory/'event_catalog.json', catalog)
    aggregates = {}
    for name, dims in {'daily':['event_date','product_id'],
        'country':['event_date','country'], 'source':['event_date','source'],
        'country_source':['event_date','country','source'],
        'campaign':['event_date','source','campaign_id'],
        'version':['event_date','app_version_name']}.items():
        q = overview_query(requested['trend_start'], requested['end_date'], dims)
        aggregates['overview_' + name] = {'query':q, 'response':client.query('overview_local', q)}
        print(f'Overview: {name}', flush=True)
    q = overview_query(requested['trend_start'], requested['end_date'], ['event_date','product_id'])
    aggregates['overview_history'] = {'query':q, 'response':client.query('overview', q)}
    q = aggregate_filters(client, requested['trend_start'], PRODUCT_ID, requested['event_ids'])
    q.update(endDate=requested['end_date'].replace('-',''), group=q['group']+['user_type'])
    aggregates['events_trend'] = {'query':q, 'response':client.query('events', q)}
    event_groups(aggregates['events_trend']['response'], q['group'])
    q = aggregate_filters(client, requested['start_date'], PRODUCT_ID,
        [10000,100101,100104,100112,100121,100122,100401,100402,100405,100406,100412,
         100415,100208,100209,100210,100214,40300,40301,40303])
    q.update(endDate=requested['end_date'].replace('-',''), group=q['group']+['user_type','country','source'])
    aggregates['events_country_source'] = {'query':q, 'response':client.query('events', q)}
    event_groups(aggregates['events_country_source']['response'], q['group'])
    q = aggregate_filters(client, requested['start_date'], PRODUCT_ID, [40300,40301,40303])
    q.update(endDate=requested['end_date'].replace('-',''), eventParam='scene',
             group=q['group']+['user_type','scene'])
    aggregates['scene_trend'] = {'query':q, 'response':client.query('events', q)}
    event_groups(aggregates['scene_trend']['response'], q['group'])
    partial = (Date.fromisoformat(requested['end_date'])+timedelta(days=1)).isoformat()
    if Date.fromisoformat(partial) == datetime.now(TZ).date():
        q = overview_query(partial, partial, ['event_date','product_id'])
        aggregates['partial_day'] = {'query':q, 'response':client.query('overview_local', q)}
    write_json(directory/'aggregates.json', aggregates)
    days = {}
    for day in dates_between(requested['start_date'], requested['end_date']):
        print(f'{day}: requesting all behavior/ad/notification partitions...', flush=True)
        records, proof = query_day(client, day, event_ids=requested['event_ids'])
        destination = directory/'logs'/day
        manifest = collect(lambda cursor,size:Page(records,total=len(records),exhausted=True,
            exhaustion_evidence=proof['completion_basis']), destination, dict(requested, raw_date=day))
        days[day] = {'directory':f'logs/{day}', 'records':manifest['records'], 'proof':proof}
        write_json(directory/'reconciliation.json', days)
        print(f'{day}: {len(records):,} reconciled records', flush=True)
        del records
    auxiliaries = ['aggregates.json','event_catalog.json','source_evidence.json','reconciliation.json']
    info = {'scope':requested, 'started_at_utc':stamp.isoformat(),
        'captured_at_utc':datetime.now(timezone.utc).isoformat(),
        'auxiliary_hashes':{p:sha256(directory/p) for p in auxiliaries},
        'manifest_hashes':{d['directory']+'/manifest.json':sha256(directory/d['directory']/'manifest.json')
                           for d in days.values()}}
    write_json(directory/'capture_info.json', info)
    write_json(root/'latest.json', {'snapshot':directory.name,'sha256':sha256(directory/'capture_info.json')})
    print(f'Complete snapshot: {directory}', flush=True)
    return directory


def load_health(root, requested):
    pointer = json.loads((root/'latest.json').read_text(encoding='utf-8'))
    name = pointer['snapshot']
    if Path(name).name != name or not name.startswith('capture-'):
        raise IncompleteCollection('Invalid health snapshot pointer.')
    directory = checked_child(root, name)
    if sha256(directory/'capture_info.json') != pointer['sha256']:
        raise IncompleteCollection('Health snapshot metadata changed.')
    info = json.loads((directory/'capture_info.json').read_text(encoding='utf-8'))
    if info['scope'] != requested:
        raise IncompleteCollection('Health capture scope differs from requested scope.')
    for name,digest in (info['auxiliary_hashes'] | info['manifest_hashes']).items():
        if sha256(checked_child(directory,name)) != digest:
            raise IncompleteCollection('A health snapshot input changed.')
    sources = json.loads((directory/'source_evidence.json').read_text(encoding='utf-8'))
    for version, item in sources.items():
        for name,digest in item['files'].items():
            if sha256(checked_child(directory/'source'/version,name)) != digest:
                raise IncompleteCollection('A health source input changed.')
    days = json.loads((directory/'reconciliation.json').read_text(encoding='utf-8'))
    if set(days) != set(dates_between(requested['start_date'],requested['end_date'])):
        raise IncompleteCollection('Health snapshot lacks a requested day.')
    rows, package_counts = [], Counter()
    for day,item in sorted(days.items()):
        paths,manifest = verify_inputs(checked_child(directory,item['directory']))
        if not manifest['complete'] or manifest['scope'] != dict(requested,raw_date=day):
            raise IncompleteCollection('An incomplete or differently scoped health day was saved.')
        records = [(f"{item['directory']}/{p.name}:{line}",day,e)
                   for p in paths for line,e in iter_records(p)]
        actual = Counter((str(e['record']['eventId']),str(e['record'].get('appVersionName') or ''),e['cohort'])
                         for _,_,e in records)
        proof = item['proof']
        if actual != grouped_counts(proof['before'],proof['query']['group']) or actual != grouped_counts(proof['after'],proof['query']['group']):
            raise IncompleteCollection('Health logs do not match before/after aggregates.')
        plain = Counter()
        for (eid,ver,_),count in actual.items():plain[(eid,ver)]+=count
        validate_records([e['record'] for _,_,e in records],plain,APP_ID,day,UTC_OFFSET)
        package_counts.update(str(e['record'].get('appPackageName') or '') for _,_,e in records)
        formal = [v for v in records if v[2]['record'].get('appPackageName')==PACKAGE]
        day_rows = normalize_rows(formal)
        for r in day_rows:
            r['index'] += len(rows)
        rows.extend(day_rows)
    rows.sort(key=lambda r:(r['ts'],r['server_ts'],r['index']))
    aggregates=json.loads((directory/'aggregates.json').read_text(encoding='utf-8'))
    catalog=json.loads((directory/'event_catalog.json').read_text(encoding='utf-8'))
    return rows,package_counts,info,aggregates,catalog,sources,directory


def pct(a,b):
    return round(100*a/b,4) if b else None


def ratio(a,b):
    return a/b if b else None


def revenue(row):
    if row['event_id']!='40303' or str(row['params'].get('type4','')).upper()!='USD':return None
    try:
        value=float(row['params']['type3'])/1000
        return value if value>=0 and value<float('inf') else None
    except (KeyError,TypeError,ValueError):return None


def quantile(values,q=.5):
    values=sorted(v for v in values if v is not None and v>=0)
    return round(values[round((len(values)-1)*q)],3) if values else None


def groups(rows,fields):
    result=defaultdict(list)
    for r in rows:result[tuple(r.get(k,'') for k in fields)].append(r)
    return result


def behavior_summary(rows,fields):
    result=[]
    for key,rs in sorted(groups(rows,fields).items()):
        item=dict(zip(fields,key));item['observed_users']=len({r['user_tag'] for r in rs})
        item['events']=len(rs)
        for name,ids in FUNNEL.items():
            selected=[r for r in rs if r['event_id'] in ids]
            item[name+'_users']=len({r['user_tag'] for r in selected})
            item[name+'_events']=len(selected)
        item['home_any_users']=len({r['user_tag'] for r in rs if r['event_id'] in {'100104','100112','100401','100402'}})
        for typ,label in [('1','local_position5'),('2','online_position5')]:
            item[label+'_users']=len({r['user_tag'] for r in rs if r['event_id']=='100412' and str(r['params'].get('type'))==typ})
        amounts=[revenue(r) for r in rs if r['event_id']=='40303']
        item['event_revenue_usd']=sum(v for v in amounts if v is not None)
        item['income_events']=len(amounts);item['missing_income_values']=sum(v is None for v in amounts)
        item['event_ecpm']=ratio(item['event_revenue_usd']*1000,item['exposure_events'])
        item['exposure_coverage_pct']=pct(item['exposure_users'],item['observed_users'])
        item['impressions_per_observed_user']=ratio(item['exposure_events'],item['observed_users'])
        item['play_position5_coverage_pct']=pct(item['played_position5_users'],item['observed_users'])
        result.append(item)
    return result


def first_flow(rs):
    """First opening window, not an inferred duration of foreground use."""
    starts=[r for r in rs if r['event_id']=='100101']
    first=starts[0] if starts else None
    boundary=next((r['ts'] for r in rs if first and r['ts']>first['ts'] and r['event_id'] in {'100101','100301'}),float('inf'))
    window=[r for r in rs if first and first['ts']<=r['ts']<boundary]
    found={'startup':first}
    for name,ids in [('load_end',{'100103'}),('promotion',{'100121'}),('promotion_start',{'100122'}),
        ('home',{'100104','100112','100401','100402'}),('ready',{'100405'}),('position5',{'100412'})]:
        found[name]=next((r for r in window if r['event_id'] in ids),None)
    stage='sdk_only'
    for name in ('startup','load_end','promotion','promotion_start','home','ready','position5'):
        if found[name]:stage=name
    result={'first_flow_stage':stage,'has_startup':first is not None,
            'first_origin':first['origin'] if first else '',
            'first_startup_time':clock_text(first['ts']) if first else '',
            'first_flow_clock_uncertain':any(not r['clock_ok'] for r in window),
            'first_flow_right_censored':bool(first and boundary==float('inf') and
                day_bounds(first['date'],UTC_OFFSET)[1]-first['server_ts']<300),
            'first_startup_tied':bool(first and sum(r['ts']==first['ts'] for r in starts)>1)}
    for name,r in found.items():
        result['first_'+name]=r is not None
        result['seconds_to_'+name]=round(r['ts']-first['ts'],3) if first and r else None
    return result


def user_rows(rows):
    result=[]
    for (day,uid),rs in sorted(groups(rows,['date','user_tag']).items()):
        rs.sort(key=lambda r:(r['ts'],r['index']))
        cohorts=sorted({r['cohort'] for r in rs});versions=sorted({r['version'] for r in rs})
        base=rs[0];startup=next((r for r in rs if r['event_id']=='100101'),base)
        summary=behavior_summary(rs,[])[0]
        summary.update(date=day,user_tag=uid,cohort=cohorts[0] if len(cohorts)==1 else 'mixed',
            versions=','.join(versions),version=startup['version'],country=startup['country'],os=startup['os'],
            first_event_time=clock_text(rs[0]['ts']),last_event_time=clock_text(rs[-1]['ts']),
            event_span_seconds=round(rs[-1]['ts']-rs[0]['ts'],3),
            observed_local_reasons=','.join(sorted({str(r['params'].get('type','')) for r in rs if r['event_id']=='100401'})))
        summary.update(first_flow(rs))
        result.append(summary)
    return result


def matched_behavior(users, minimum=5):
    """Standardize both versions to the new version's common-country weights."""
    cohorts={v:[u for u in users if u['cohort']=='0' and u['versions']==v]
             for v in ('1.2.0.0','1.3.0.0')}
    by={v:groups(us,['country']) for v,us in cohorts.items()}
    common=[k for k in sorted(set(by['1.2.0.0']) & set(by['1.3.0.0']))
            if min(len(by[v][k]) for v in by)>=minimum]
    total=sum(len(by['1.3.0.0'][k]) for k in common)
    result=[]
    metrics={'first_home':'first_home', 'any_home':'home_any_users',
             'first_position5':'first_position5','any_position5':'played_position5_users',
             'any_exposure':'exposure_users'}
    for k in common:
        weight=ratio(len(by['1.3.0.0'][k]),total)
        for v in by:
            us=by[v][k]
            item={'country':k[0],'version':v,'users':len(us),'weight':weight}
            item.update({name+'_pct':pct(sum(bool(u[field]) for u in us),len(us))
                         for name,field in metrics.items()})
            result.append(item)
    for v in by:
        selected=[r for r in result if r['version']==v]
        item={'country':'STANDARDIZED','version':v,'users':sum(r['users'] for r in selected),
              'all_version_new_users':len(cohorts[v]),'weight':1 if total else 0,
              'covered_pct':pct(sum(r['users'] for r in selected),len(cohorts[v]))}
        item.update({name+'_pct':sum(r[name+'_pct']*r['weight'] for r in selected)
                     if total else None for name in metrics})
        result.append(item)
    return result


def financial_segments(overview,start,end):
    result=[]
    for dimension in ('daily','country','source','country_source','campaign'):
        selected=[r for r in overview if r['dimension']==dimension and start.replace('-','')<=r['date']<=end.replace('-','')]
        fields={'daily':[], 'country':['country'],'source':['source'],
                'country_source':['country','source'],'campaign':['source','campaign']}[dimension]
        for key,rs in sorted(groups(selected,fields).items()):
            item={'dimension':dimension,**dict(zip(fields,key))}
            for field in ('dnu','cost','new_est_revenue','new_impressions','revenue','impressions'):
                item[field]=sum(r[field] for r in rs)
            item.update(estimated_roi_d0_pct=pct(item['new_est_revenue'],item['cost']),
                profit=item['revenue']-item['cost'],cost_per_dnu=ratio(item['cost'],item['dnu']),
                new_ecpm=ratio(item['new_est_revenue']*1000,item['new_impressions']),
                new_aipu=ratio(item['new_impressions'],item['dnu']))
            result.append(item)
    return result


def financial_periods(overview,start,end):
    result=[]
    for name,rs in groups([dict(r,period='after' if r['date']>='20261023' else 'before')
        for r in overview if r['dimension']=='daily' and start.replace('-','')<=r['date']<=end.replace('-','')],['period']).items():
        item={'period':name[0],'first_date':min(r['date'] for r in rs),'last_date':max(r['date'] for r in rs)}
        for field in ('dnu','cost','revenue','new_est_revenue','impressions','new_impressions'):
            item[field]=sum(r[field] for r in rs)
        item.update(new_aipu=ratio(item['new_impressions'],item['dnu']),
            cost_per_dnu=ratio(item['cost'],item['dnu']),
            new_ecpm=ratio(item['new_est_revenue']*1000,item['new_impressions']),
            estimated_roi_d0_pct=pct(item['new_est_revenue'],item['cost']))
        result.append(item)
    return sorted(result,key=lambda r:r['first_date'])


def overview_reconciliation(overview,start,end):
    result=[]
    for day in dates_between(start,end):
        rs=[r for r in overview if r['date']==day.replace('-','')]
        base=next((r for r in rs if r['dimension']=='daily'),None)
        if not base:raise IncompleteCollection('Missing a completed overview day.')
        for dim in ('country','source','country_source','campaign','version'):
            group=[r for r in rs if r['dimension']==dim]
            for field in ('dnu','cost','revenue','new_est_revenue','impressions','new_impressions'):
                total=sum(r[field] for r in group)
                result.append({'date':day,'dimension':dim,'field':field,'daily_value':base[field],
                               'group_sum':total,'difference':total-base[field]})
    return result


def matched_acquisition(overview, start, end, split='20261023', minimum=5):
    """Country/source adjustment is descriptive: dates are not randomized versions."""
    selected=[r for r in overview if r['dimension']=='country_source'
              and start.replace('-','')<=r['date']<=end.replace('-','')]
    buckets={p:groups([r for r in selected if ('after' if r['date']>=split else 'before')==p],
                      ['country','source']) for p in ('before','after')}
    merged={p:{} for p in buckets}
    for p,gg in buckets.items():
        for key,rs in gg.items():
            merged[p][key]={f:sum(r[f] for r in rs) for f in ('dnu','cost','new_est_revenue','new_impressions')}
    keys=[k for k in sorted(set(merged['before']) & set(merged['after']))
          if min(merged[p][k]['dnu'] for p in merged)>=minimum]
    denominator=sum(merged['after'][k]['dnu'] for k in keys)
    result=[]
    for key in keys:
        weight=ratio(merged['after'][key]['dnu'],denominator)
        for p in merged:
            r=merged[p][key]
            result.append({'period':p,'country':key[0],'source':key[1],**r,'weight':weight,
                'new_aipu':ratio(r['new_impressions'],r['dnu']),
                'cost_per_dnu':ratio(r['cost'],r['dnu']),
                'new_revenue_per_dnu':ratio(r['new_est_revenue'],r['dnu']),
                'estimated_roi_d0_pct':pct(r['new_est_revenue'],r['cost'])})
    for p in merged:
        rr=[r for r in result if r['period']==p]
        item={'period':p,'country':'STANDARDIZED','source':'COMMON','dnu':sum(r['dnu'] for r in rr),
              'all_period_dnu':sum(r['dnu'] for r in selected if ('after' if r['date']>=split else 'before')==p),
              'weight':1 if denominator else 0}
        for field in ('new_aipu','cost_per_dnu','new_revenue_per_dnu'):
            item[field]=sum(r[field]*r['weight'] for r in rr) if denominator else None
        item['estimated_roi_d0_pct']=pct(item['new_revenue_per_dnu'] or 0,item['cost_per_dnu'])
        result.append(item)
    return result


def request_outcomes(rows):
    ids={'100403','100404','100902','101703','101704'}
    result=[]
    for key,rs in sorted(groups([r for r in rows if r['event_id'] in ids],['version','cohort','event_id']).items()):
        item=dict(zip(['version','cohort','event_id'],key))
        ok=[r for r in rs if str(r['params'].get('type'))=='1']
        fail=[r for r in rs if str(r['params'].get('type'))=='2']
        item.update(events=len(rs),users=len({r['user_tag'] for r in rs}),success_events=len(ok),
            failure_events=len(fail),failure_users=len({r['user_tag'] for r in fail}),
            failure_event_pct=pct(len(fail),len(ok)+len(fail)),
            other_type_events=len(rs)-len(ok)-len(fail))
        result.append(item)
    return result


def discovery_contexts(rows):
    result=[]
    for r in rows:
        if r['event_id']!='100403':continue
        raw=r['params'].get('parm','')
        try:p=json.loads(raw) if isinstance(raw,str) else dict(raw)
        except (ValueError,TypeError):p={}
        result.append(dict(r,request_result=str(r['params'].get('type','')),
            client_country=str(p.get('client_gl','')),client_language=str(p.get('client_hl','')),
            preference_country=str(p.get('pref_gl','')),preference_language=str(p.get('pref_hl','')),
            context_source=str(p.get('context_source',''))))
    return [dict(zip(['version','cohort','country','client_country','client_language',
                       'preference_country','preference_language','context_source','request_result'],key),
                  events=len(rs),users=len({r['user_tag'] for r in rs}))
            for key,rs in sorted(groups(result,['version','cohort','country','client_country',
                'client_language','preference_country','preference_language','context_source','request_result']).items())]


def first_flow_groups(users,fields):
    result=[]
    for key,us in sorted(groups([u for u in users if u['cohort']=='0'],fields).items()):
        item=dict(zip(fields,key));item['new_users']=len(us)
        for stage in ('startup','load_end','promotion','promotion_start','home','ready','position5'):
            item[stage+'_users']=sum(bool(u['first_'+stage]) for u in us)
            item[stage+'_pct']=pct(item[stage+'_users'],len(us))
            item[stage+'_seconds_p50']=quantile([u['seconds_to_'+stage] for u in us if not u['first_flow_clock_uncertain']])
            item[stage+'_seconds_p90']=quantile([u['seconds_to_'+stage] for u in us if not u['first_flow_clock_uncertain']],.9)
        for stage,count in Counter(u['first_flow_stage'] for u in us).items():item['deepest_'+stage]=count
        item['clock_uncertain_users']=sum(u['first_flow_clock_uncertain'] for u in us)
        item['right_censored_users']=sum(u['first_flow_right_censored'] for u in us)
        result.append(item)
    return result


def new_user_distribution(users):
    result=[]
    for (version,),us in sorted(groups([u for u in users if u['cohort']=='0'],['version']).items()):
        revenue_total=sum(u['event_revenue_usd'] for u in us)
        item={'version':version,'users':len(us),
            'no_home_users':sum(not u['home_any_users'] for u in us),
            'no_position5_users':sum(not u['played_position5_users'] for u in us),
            'no_exposure_users':sum(not u['exposure_events'] for u in us),
            'exposure_p50':quantile([u['exposure_events'] for u in us]),
            'exposure_p90':quantile([u['exposure_events'] for u in us],.9),
            'event_revenue_usd':revenue_total,
            'top10_revenue_pct':pct(sum(u['event_revenue_usd'] for u in sorted(us,key=lambda u:-u['event_revenue_usd'])[:10]),revenue_total),
            'promotion_without_start_users':sum(u['first_promotion'] and not u['first_promotion_start'] for u in us),
            'promotion_start_without_home_users':sum(u['first_promotion_start'] and not u['first_home'] for u in us)}
        result.append(item)
    return result


def scene_summary(rows,fields):
    result=[]
    ads=[r for r in rows if r['event_id'] in {'40101','40102','40201','40202','40300','40301','40302','40303','40404','101301'}]
    for key,rs in sorted(groups(ads,fields).items()):
        item=dict(zip(fields,key));item['scene_name']=SCENE_NAMES.get(item.get('scene',''),'未分场景')
        counts=Counter(r['event_id'] for r in rs)
        item.update(entries=counts['40300'],impressions=counts['40301'],show_calls=counts['101301'],
                    requests=counts['40101'],fills=counts['40201'],load_errors=counts['40202'],
                    show_failures=counts['40302'],guards=counts['40404'])
        item['entry_users']=len({r['user_tag'] for r in rs if r['event_id']=='40300'})
        item['exposed_users']=len({r['user_tag'] for r in rs if r['event_id']=='40301'})
        item['show_rate_pct']=pct(item['impressions'],item['entries'])
        amounts=[revenue(r) for r in rs if r['event_id']=='40303']
        item['event_revenue_usd']=sum(v for v in amounts if v is not None)
        item['income_events']=len(amounts);item['missing_income_values']=sum(v is None for v in amounts)
        item['ecpm']=ratio(item['event_revenue_usd']*1000,item['impressions'])
        result.append(item)
    return result


def notification_summary(rows,fields):
    result=[]
    notices=[r for r in rows if r['event_id'] in {'100208','100209','100210'}]
    # "scene" is a notification content ID here, not an advertising scene.
    decorated=[dict(r,content_id=r['scene'],touch=str(r['params'].get('touch','')),
                    notification_type=str(r['params'].get('type',''))) for r in notices]
    for key,rs in sorted(groups(decorated,fields).items()):
        item=dict(zip(fields,key))
        for eid,label in [('100208','trigger'),('100209','shown'),('100210','click')]:
            selected=[r for r in rs if r['event_id']==eid]
            item[label+'_events']=len(selected);item[label+'_users']=len({r['user_tag'] for r in selected})
        item['shown_per_trigger_pct']=pct(item['shown_events'],item['trigger_events'])
        item['clicks_per_shown_pct']=pct(item['click_events'],item['shown_events'])
        result.append(item)
    return result


NOTICE_REASONS={
    '100228':{'1':'广播事件间隔','2':'本地轮询间隔','3':'通知权限未开启',
              '4':'前台/暗屏/锁屏条件','5':'场景次数耗尽、准备重置','6':'本地通知小于3秒间隔'},
    '100229':{'1':'App未唤醒，无法启动前台服务','2':'App不在前台，无法启动前台服务',
              '3':'启动前台服务异常','4':'发送常驻通知异常'},
    '100240':{'1':'前台通知成功','2':'前台通知失败','3':'无通知权限跳过'}}


def error_summary(rows):
    result=[]
    chosen=[]
    for r in rows:
        eid,p=r['event_id'],r['params']
        if eid in {'40202','40102','40302','40404','100228','100229','100240','100406'} or (eid in {'100403','101703','101704','100404','100902'} and str(p.get('type'))=='2'):
            code=str(p.get('error_code') or p.get('type2') or p.get('type') or '')
            message=str(p.get('error_msg') or p.get('msg') or '')
            message=re.sub(r'(https?://[^\s?]+)\?[^\s]+',r'\1?[redacted]',message)[:2500]
            if eid=='100406' and message.startswith('ERROR_CODE_'):code=message.partition(':')[0]
            chosen.append(dict(r,code=code,message=message,media_type=str(p.get('type','')) if eid=='100406' else ''))
    fields=['version','cohort','event_id','code','media_type','message']
    for key,rs in sorted(groups(chosen,fields).items()):
        item=dict(zip(fields,key));item['events']=len(rs);item['users']=len({r['user_tag'] for r in rs})
        item['meaning']=NOTICE_REASONS.get(item['event_id'],{}).get(item['code'],'')
        item['days']=','.join(sorted({r['date'] for r in rs}))
        item['first_origin']=rs[0]['origin'];item['sample_user_tag']=rs[0]['user_tag']
        item['scenes']=','.join(sorted({r['scene'] for r in rs}));result.append(item)
    return sorted(result,key=lambda r:(r['version'],r['event_id'],-r['events'],r['code']))


def notification_routes(rows):
    result=[]
    for _,rs in groups(rows,['user_tag']).items():
        rs.sort(key=lambda r:(r['ts'],r['index']));times=[r['ts'] for r in rs]
        candidates={};inverse=Counter()
        clicks=[r for r in rs if r['event_id'] in {'100210','100214'}]
        for r in clicks:
            scene='4' if r['event_id']=='100210' else '5'
            window=rs[bisect.bisect_left(times,r['ts']):bisect.bisect_right(times,r['ts']+120)]
            entries=[v for v in window if v['event_id']=='40300' and v['scene']==scene and v['version']==r['version']]
            candidates[r['index']]=entries
            for entry in entries:inverse[entry['index']]+=1
        for r in clicks:
            scene='4' if r['event_id']=='100210' else '5'
            entries=candidates[r['index']]
            entry=entries[0] if len(entries)==1 and inverse[entries[0]['index']]==1 else None
            if entry:
                next_start=next((v['ts'] for v in rs if v['ts']>entry['ts'] and v['event_id']=='40300' and v['scene'] in {'1','2','4','5','6'}),r['ts']+600)
                tail=[v for v in rs[bisect.bisect_left(times,entry['ts']):bisect.bisect_left(times,min(next_start,r['ts']+600))]
                      if v['version']==entry['version']]
            else:tail=[]
            result.append({'date':r['date'],'version':r['version'],'cohort':r['cohort'],
                'user_tag':r['user_tag'],'click_event':r['event_id'],'content_id':r['scene'] if scene=='4' else '',
                'touch':str(r['params'].get('touch','')),'advertising_scene':scene,
                'click_time':clock_text(r['ts']),'click_origin':r['origin'],
                'opening_candidates':len(entries),'unique_opening':entry is not None,
                'association':'candidate' if entry else ('no_entry' if not entries else 'ambiguous'),
                'opening_seconds':round(entry['ts']-r['ts'],3) if entry else None,
                'impression_observed':any(v['event_id']=='40301' and v['scene']==scene for v in tail),
                'route_end_observed':any(v['event_id']=='100107' for v in tail),
                'home_marker_observed':any(v['event_id'] in {'100112','100401','100402'} for v in tail),
                'position5_observed':any(v['event_id']=='100412' for v in tail),
                'clock_uncertain':not r['clock_ok'] or any(not v['clock_ok'] for v in tail)})
    return sorted(result,key=lambda r:(r['date'],r['click_time'],r['user_tag']))


def retention(users,end):
    byday=defaultdict(dict)
    for u in users:byday[u['date']][u['user_tag']]=u
    result=[]
    for day,us in sorted(byday.items()):
        new=[u for u in us.values() if u['cohort']=='0']
        for version in sorted({u['version'] for u in new}|{'ALL'}):
            cohort=[u for u in new if version=='ALL' or u['version']==version]
            for lag in (1,3,7):
                future=(Date.fromisoformat(day)+timedelta(days=lag)).isoformat()
                mature=future<=end
                actual=[byday.get(future,{}).get(u['user_tag']) for u in cohort] if mature else []
                active=[u for u in actual if u]
                foreground=[u for u in active if u['startup_users'] or u['foreground_return_users'] or u['home_any_users'] or u['played_position5_users']]
                play=[u for u in active if u['played_position5_users']]
                result.append({'cohort_date':day,'version':version,'lag':lag,'mature':mature,'users':len(cohort),
                    'observed_event_users':len(active) if mature else None,
                    'foreground_marker_users':len(foreground) if mature else None,
                    'position5_users':len(play) if mature else None,
                    'foreground_marker_pct':pct(len(foreground),len(cohort)) if mature else None,
                    'position5_pct':pct(len(play),len(cohort)) if mature else None})
    return result


def platform_overview(aggregates,end):
    result=[]
    for label,payload in aggregates.items():
        if not label.startswith('overview_') or label=='overview_history':continue
        dim=label.removeprefix('overview_')
        for r in payload['response']['aaData']:
            if not r.get('eventDate'):continue
            item={'dimension':dim,'date':str(r['eventDate']), 'country':r.get('country',''),
                  'source':r.get('source',''), 'campaign':r.get('campaignId',''),
                  'version':r.get('appVersionName',''),'dau':r.get('dau',0),'dnu':r.get('dnu',0),
                  'install_dnu':r.get('installDnu',0),'inner_dnu':r.get('innerDnu',0),
                  'inner_dau':r.get('innerDau',0),'exposed_dnu':r.get('adDnu',0),
                  'ad_conversions':r.get('adConversion',0),'impressions':r.get('adShow',0),
                  'new_impressions':r.get('nuAdShow',0),'revenue':r.get('revenue',0) or 0,
                  'new_est_revenue':r.get('nuERevenue',0) or 0,
                  'cost':(r.get('adsCost',0) or 0)+(r.get('amount',0) or 0)}
            item.update(profit=item['revenue']-item['cost'],
                estimated_roi_d0_pct=pct(item['new_est_revenue'],item['cost']),
                cost_per_dnu=ratio(item['cost'],item['dnu']),
                new_aipu=ratio(item['new_impressions'],item['dnu']),
                new_ecpm=ratio(item['new_est_revenue']*1000,item['new_impressions']),
                exposed_dnu_pct=pct(item['exposed_dnu'],item['dnu']))
            day=Date.fromisoformat(f"{item['date'][:4]}-{item['date'][4:6]}-{item['date'][6:]}")
            for lag in (1,3,7):
                mature=day+timedelta(days=lag)<=Date.fromisoformat(end)
                detail=r.get('retain',{}).get(str(lag),{}) if mature else {}
                item[f'd{lag}_mature']=mature
                item[f'd{lag}_active_users']=detail.get('userCount')
                item[f'd{lag}_inner_users']=detail.get('innerCount')
                item[f'd{lag}_ad_users']=detail.get('adUserCount')
                item[f'd{lag}_active_pct']=pct(detail.get('userCount',0),item['dnu']) if detail else None
                item[f'd{lag}_inner_pct']=pct(detail.get('innerCount',0),item['dnu']) if detail else None
            result.append(item)
    return result


def error_parameters(params):
    allowed={'type','type1','type2','scene','ad_type','msg','error_code','error_msg','time','time1',
             'touch','count','success_times','type3','type4','parm'}
    return {k:str(v)[:2500] for k,v in params.items() if k in allowed}


def analyze_health(root,output,requested):
    print('Verifying and loading the complete health snapshot...',flush=True)
    rows,packages,info,aggregates,catalog,sources,directory=load_health(root,requested)
    output.mkdir(parents=True,exist_ok=True)
    users=user_rows(rows)
    tables={
        'daily':behavior_summary(rows,['date']),
        'daily_version_cohort':behavior_summary(rows,['date','version','cohort']),
        'version_cohort':behavior_summary(rows,['version','cohort']),
        'country_version_cohort':behavior_summary(rows,['country','version','cohort']),
        'os_version_cohort':behavior_summary(rows,['os','version','cohort']),
        'first_flow':first_flow_groups(users,['date','version']),
        'first_flow_version':first_flow_groups(users,['version']),
        'new_user_distribution':new_user_distribution(users),
        'users':users,
        'ad_scenes':scene_summary(rows,['version','cohort','scene','ad_type']),
        'ad_scenes_daily':scene_summary(rows,['date','version','cohort','scene','ad_type']),
        'ad_scenes_all_types':scene_summary(rows,['version','cohort','scene']),
        'notifications':notification_summary(rows,['version','cohort','content_id','touch']),
        'notifications_daily':notification_summary(rows,['date','version','cohort']),
        'notification_routes':notification_routes(rows),
        'errors':error_summary(rows),
        'retention':retention(users,requested['end_date']),
        'platform_overview':platform_overview(aggregates,requested['end_date'])}
    tables['matched_behavior']=matched_behavior(users)
    tables['financial_segments']=financial_segments(tables['platform_overview'],requested['start_date'],requested['end_date'])
    tables['financial_periods']=financial_periods(tables['platform_overview'],requested['start_date'],requested['end_date'])
    tables['overview_reconciliation']=overview_reconciliation(tables['platform_overview'],requested['start_date'],requested['end_date'])
    tables['matched_acquisition']=matched_acquisition(tables['platform_overview'],requested['start_date'],requested['end_date'])
    tables['request_outcomes']=request_outcomes(rows)
    tables['discovery_contexts']=discovery_contexts(rows)
    tables['version_presence']=[{'version':version,'records':len(rs),
        'first_server_time':clock_text(min(r['server_ts'] for r in rs)),
        'last_server_time':clock_text(max(r['server_ts'] for r in rs)),
        'new_observed_users':len({r['user_tag'] for r in rs if r['cohort']=='0'})}
        for (version,),rs in sorted(groups(rows,['version']).items())]
    print(f'{len(rows):,} formal-package records; {len(users):,} observed user-days',flush=True)
    attempts,opening_links,orphans=build_attempts(rows)
    tables['opening_attempts']=attempts
    tables['opening_timelines']=opening_links
    tables['opening_causes']=[dict(zip(['version','cohort','scene','cause'],key),entries=len(rs),
        users=len({a['user_tag'] for a in rs}))
        for key,rs in sorted(groups(attempts,['version','cohort','scene','cause']).items())]
    tables['local_reasons']=[dict(zip(['version','cohort','reason'],key),events=len(rs),users=len({r['user_tag'] for r in rs}))
        for key,rs in sorted(groups([dict(r,reason=str(r['params'].get('type',''))) for r in rows if r['event_id']=='100401'],['version','cohort','reason']).items())]
    local_components=[dict(r,reason=code) for r in rows if r['event_id']=='100401'
                      for code in sorted(set(str(r['params'].get('type','')).split(','))) if code]
    tables['local_reason_components']=[dict(zip(['version','cohort','reason'],key),events=len(rs),
        users=len({r['user_tag'] for r in rs})) for key,rs in sorted(groups(local_components,['version','cohort','reason']).items())]
    selected=[dict(r,parameter_type=str(r['params'].get('type',''))) for r in rows if r['event_id'] in {'100403','100404','100405','100406','100412','100225','101701','101703','101704'}]
    tables['event_parameters']=[dict(zip(['date','version','cohort','event_id','parameter_type'],key),events=len(rs),users=len({r['user_tag'] for r in rs}))
        for key,rs in sorted(groups(selected,['date','version','cohort','event_id','parameter_type']).items())]
    tables['platform_source_events']=[r for r in aggregates['events_country_source']['response']['aaData'] if r.get('eventId')]
    quality={'scope':requested,'captured_at_utc':info['captured_at_utc'],'raw_records':sum(packages.values()),
        'formal_records':len(rows),'package_record_counts':dict(packages),'reconciliation':'passed before/after per-event/version/server-cohort counts',
        'invalid_params':sum(r['invalid_params'] for r in rows),'clock_uncertain_rows':sum(not r['clock_ok'] for r in rows),
        'mixed_cohort_user_days':sum(u['cohort']=='mixed' for u in users),
        'cross_version_user_days':sum(',' in u['versions'] for u in users),
        'opening_orphan_impressions':len(orphans),
        'missing_income_values':sum(revenue(r) is None for r in rows if r['event_id']=='40303'),
        'source_build_mapping_verified':False,'omitted_because_struck':[x for x in catalog['excluded_events']],
        'limitations':['Product aggregates include other package names; source costs cannot be assigned to individual formal users.',
                      '100405 is READY, 100412 is a page-position threshold, not continuous listening duration.',
                      'Same-day version changes and ambiguous opening instances remain visible.']}
    quality['overview_group_differences']=[r for r in tables['overview_reconciliation'] if abs(r['difference'])>1e-6]
    quality['formal_identity_rows']=len(users)
    # Reconcile the independently captured scene aggregate against every package,
    # while the report itself deliberately uses only the official package.
    expected=Counter()
    for r in aggregates['scene_trend']['response']['aaData']:
        if r.get('eventId'):
            key=(str(r['eventDate']),str(r['eventId']),str(r.get('appVersionName') or ''),str(r['userType']),str(r.get('params') or ''))
            expected[key]+=int(r['eventCount'])
    actual=Counter()
    days=json.loads((directory/'reconciliation.json').read_text(encoding='utf-8'))
    for day,item in days.items():
        paths,_=verify_inputs(directory/item['directory'])
        for path in paths:
            for _,e in iter_records(path):
                r=e['record']
                if str(r['eventId']) in {'40300','40301','40303'}:
                    actual[(day.replace('-',''),str(r['eventId']),str(r.get('appVersionName') or ''),e['cohort'],str(parse_params(r).get('scene') or ''))]+=1
    quality['independent_scene_reconciliation']=actual==expected
    if actual!=expected:raise IncompleteCollection('Independently captured scene totals changed; refresh inputs.')
    for name,data in tables.items():
        columns=list(dict.fromkeys(k for r in data for k in r)) or ['no_rows']
        csv_output(output/(name+'.csv'),data,columns)
    # Evidence for a small deterministic set of users in each observed first-flow stage.
    evidence_users=set()
    for _,us in groups([u for u in users if u['cohort']=='0'],['version','first_flow_stage']).items():
        evidence_users.update(u['user_tag'] for u in sorted(us,key=lambda u:(u['date'],u['user_tag']))[:2])
    evidence=[]
    for r in rows:
        if r['user_tag'] in evidence_users and r['event_id'] not in {'100228','100229','100232','100234','100235','100236','100238','100239','100240','100242','100243'}:
            evidence.append({k:r[k] for k in ('date','user_tag','version','cohort','country','event_id','scene','origin')} |
                {'client_time':clock_text(r['client_ts']),'server_time':clock_text(r['server_ts']),
                 'clock_ok':r['clock_ok'],'params':json.dumps(error_parameters(r['params']),ensure_ascii=False)})
    csv_output(output/'user_timelines.csv',evidence)
    summary={'scope':requested,'snapshot':str(directory),'quality':quality,'tables':tables}
    write_json(output/'quality.json',quality)
    write_json(output/'summary.json',summary)
    write_json(output/'event_catalog.json',catalog)
    write_json(output/'source_evidence.json',sources)
    report=render_health_report(summary,sources,directory)
    (output/'report.md').write_text(report,encoding='utf-8')
    return summary


def render_health_report(summary,sources,directory):
    t,q=summary['tables'],summary['quality'];scope=summary['scope']
    old,new='1.2.0.0','1.3.0.0'
    n=lambda x,d=2: '/' if x is None else f'{x:,.{d}f}'
    pc=lambda x: '/' if x is None else f'{x:.2f}%'
    fraction=lambda a,b:f'{a:,}/{b:,}（{pc(pct(a,b))}）'
    table=lambda rows,columns:md_table(rows,columns)+'\n'
    us={v:[u for u in t['users'] if u['cohort']=='0' and u['version']==v] for v in (old,new)}
    if not all(us.values()):
        raise IncompleteCollection('This release report requires new-user samples of both 1.2.0.0 and 1.3.0.0.')
    flows={r['version']:r for r in t['first_flow_version']}
    distributions={r['version']:r for r in t['new_user_distribution']}
    count=lambda v,k:sum(bool(u[k]) for u in us[v])
    total=next(r for r in t['financial_segments'] if r['dimension']=='daily')
    latest=next(r for r in t['platform_overview'] if r['dimension']=='daily' and r['date']==scope['end_date'].replace('-',''))
    firstday=next(r for r in t['platform_overview'] if r['dimension']=='daily' and r['date']==scope['start_date'].replace('-',''))
    requestmap={(r['version'],r['cohort'],r['event_id']):r for r in t['request_outcomes']}
    prerelease=[u for u in us[new] if u['date']<'2026-10-23']
    local_unattributed=next((r['users'] for r in t['local_reason_components']
        if r['version']==new and r['cohort']=='0' and r['reason']=='6'),0)
    scene_lookup={(r['version'],r['cohort'],r['scene']):r for r in t['ad_scenes_all_types']}
    newreq=requestmap.get((new,'0','100404'),{})
    srcroot=directory/'source'

    def citation(path,needle,version=new):
        target=srcroot/version/path
        if not target.exists():return f'`{path}`（本候选未保存该文件）'
        line=next((i for i,v in enumerate(target.read_text(encoding='utf-8').splitlines(),1) if needle in v),None)
        if line is None:raise IncompleteCollection(f'A report source claim no longer matches: {path}')
        return f'[{target.name}:{line}]({target.as_posix()}:{line})'

    android=lambda path,needle:citation('android/'+PREFIX+path,needle)
    lines=['# Rhythm Music Player：使用、变现与通知召回诊断','',
        f'主分析期：**{scope["start_date"]}～{scope["end_date"]}，平台 UTC-8 完整自然日**；'
        f'趋势期从 {scope["trend_start"]} 开始。取数完成时间：{q["captured_at_utc"]}。', '',
        f'**主要问题是新用户到达产品价值的比例低、真实返回少，以及获客成本高于当前变现能力。** '
        f'本期新增 {total["dnu"]:,} 人，新增 D0 估算收入 ${n(total["new_est_revenue"])}，花费 ${n(total["cost"])}，'
        f'估算 ROI D0 为 **{pc(total["estimated_roi_d0_pct"])}**。同期全部用户的日历收入 ${n(total["revenue"])}，'
        f'减去当期花费的差额为 **${n(total["profit"])}**；这不是这批用户的完整生命周期利润。','',
        f'在按首次启动版本归组的 {len(us[new])} 名 1.3.0.0 新用户中，'
        f'**{distributions[new]["no_home_users"]} 人当天没有首页到达记录，'
        f'{distributions[new]["no_position5_users"]} 人没有播放页进度≥5秒记录**。'
        '后一项不能直接解释为“完全没有听歌”，但足以表明首次使用转化需要优先处理。','',
        '**1.3.0.0 有启动与首页转化变弱的信号，但不能据此认定它让整个产品 ROI 下降。** '
        '后半期 eCPM 和 ROI 实际上升，同时获客更贵、人均曝光更少；版本、国家、投放策略和样本结构一起变化。','',
        '## 1. 数据范围、发版边界与口径','',
        f'- 产品：{APP_NAME}，平台产品 ID `{PRODUCT_ID}`，日志 App ID `{APP_ID}`。',
        f'- 全部采集 **{q["raw_records"]:,}** 条指定行为、广告及通知日志；正式包 '
        f'`{PACKAGE}` **{q["formal_records"]:,}** 条，{q["formal_identity_rows"]:,} 个用户日。不是产品所有未选事件的全量。',
        '- 每天按事件、版本、服务端新老用户分区，与取数前后汇总对账；另与独立场景汇总再次对账，均通过。',
        '- 新老用户使用服务端 `userTypes` 查询结果，忽略原始行里不可靠的 `userType`、`days` 默认值。',
        '- 1.3.0.0 于北京时间 10 月 23 日上线；该时区可能对应平台 10 月 22 日。10 月 26 日及后续代码不在本次线上范围。',
        f'- 源码候选：1.2.0.0=`{sources[old]["commit"][:12]}`；1.3.0.0=`{sources[new]["commit"][:12]}`。'
        '冻结各自精确依赖版本的 SDK 源码。缺少 APK 到 Git 的构建对应，因此代码解释属于发版前候选路径。',
        '- 10 月 26 日是取数时尚未结束的 UTC-8 日期，部分日概览单独保存在原始 aggregates.json，不进入主比较。',
        '- 文档采用“新行为打点”“新广告场景”“新音乐播放器通知栏”，以及通用“广告打点”；保留删除线和原始行号。'
        '100232 在第66行的 FSI 定义已划掉，第74行的保活入口定义有效，不能把保活误判成 FSI。','',
        table([{'package':k,'records':v} for k,v in sorted(q['package_record_counts'].items())],
              [('package','采集包名'),('records','记录数')]),
        '行为、播放和场景指标仅使用正式包。平台概览和渠道汇总仍是产品选择器口径；'
        '不将渠道成本分配给具体正式包用户，也不强行修平汇总差额。跨版本同用户按用户日合并，'
        f'本期有 {q["cross_version_user_days"]} 个跨版本用户日。版本广告表按事件版本分层，用户数可能重叠。','',
        table([{'event':'100405','definition':'线上播放器 STATE_READY；不是持续收听成功'},
               {'event':'100412','definition':'播放页进度≥5秒；type=1本地，type=2线上；拖动、页面重建也可能上报'},
               {'event':'100103','definition':'启动加载结束，常在开始展示广告前上报；不是广告关闭或用户离开'},
               {'event':'100108','definition':'首次首页之后某个不同日期再次到首页，仅一次；不是严格D1'},
               {'event':'40301/40300','definition':'主展示率，曝光次数/广告场景入口次数；不是曝光/填充'},
               {'event':'100208/100209/100210','definition':'通知触发/展示/点击；scene是通知内容编号，与广告scene不是一个命名空间'},
               {'event':'101701.type=2','definition':'广告用户状态，不是请求失败；同用户状态可能随归因完成而改变'}],
              [('event','指标'),('definition','本次采用的语义')]),
        f'播放语义已核对：{android("playback/PlaybackController.kt","if (state == Player.STATE_READY)")}，'
        f'{android("ui/player/MediaPlayerActivity.kt","np.positionMs >= 5_000L")}。'
        '事件跨度、心跳和保活次数均不用于估算听歌分钟数。','',
        table([{'version':r['version'],'first':r['first_server_time'],'users':r['new_observed_users']}
               for r in t['version_presence'] if r['version'] in {old,new}],
              [('version','正式包版本'),('first','本期最早服务端记录（UTC-8）'),('users','有该版本事件的新增用户')]),
        f'本期有 {len(prerelease)} 名新版新增出现在平台10月23日之前。'
        '本次完整快照中最早的新版正式包记录是平台10月22日05:29，即北京时间10月22日21:29，'
        '早于用户确认的上线日期。可能是上线前测试或灰度，缺少构建/渠道证据，不擅自认定。'
        f'全期表保留早期样本；仅看平台10月23日及之后是 {len(us[new])-len(prerelease)} 名新版新增。'
        '不能仅凭版本号把早期记录当大规模正式发布。','',
        '## 2. 收益低：广告价格、曝光量和获客成本分别是什么情况','']

    daily=[]
    for r in sorted(t['platform_overview'],key=lambda r:r['date']):
        if r['dimension']!='daily' or not scope['start_date'].replace('-','')<=r['date']<=scope['end_date'].replace('-',''):continue
        daily.append({'date':r['date'],'dnu':r['dnu'],'cost':n(r['cost']),
            'new_revenue':n(r['new_est_revenue']),'roi':pc(r['estimated_roi_d0_pct']),
            'aipu':n(r['new_aipu']),'ecpm':n(r['new_ecpm']),'cpnu':n(r['cost_per_dnu'],3),
            'profit':n(r['profit'])})
    lines += [table(daily,[('date','平台日期'),('dnu','新增'),('cost','花费$'),('new_revenue','新增D0估算收入$'),
        ('roi','估算ROI D0'),('aipu','新用户AIPU'),('ecpm','新用户eCPM$'),('cpnu','花费/新增$'),('profit','日历收支差额$')]),
        '这里的 D0 收入取平台 `nuERevenue`，曝光取 `nuAdShow`，花费取 `adsCost+amount`。'
        'D0 收入、已入账收入和累计 cohort 收入不混用。“花费/新增”包含自然量，是混合成本，不冒充付费安装 CPI。','',
        f'**不能把当前表现概括为 eCPM 普遍太低。** 主分析期首末日的新用户 eCPM 为 '
        f'${n(firstday["new_ecpm"])}、${n(latest["new_ecpm"])}；人均曝光为 '
        f'{n(firstday["new_aipu"])}、{n(latest["new_aipu"])}，花费/新增为 '
        f'${n(firstday["cost_per_dnu"],3)}、${n(latest["cost_per_dnu"],3)}。'
        '需同时看价格、使用量和获客成本。','',
        table([{'period':r['first_date']+'～'+r['last_date'],
                'users':r['dnu'],'aipu':n(r['new_aipu']),'ecpm':n(r['new_ecpm']),
                'cost':n(r['cost_per_dnu'],3),'roi':pc(r['estimated_roi_d0_pct'])} for r in t['financial_periods']],
              [('period','日期分组'),('users','新增'),('aipu','AIPU'),('ecpm','eCPM$'),('cost','花费/新增$'),('roi','估算ROI D0')]),
        '日期分组只是趋势解释，不等同纯版本对照。前后恒等关系为：'
        '**ROI D0 = AIPU × eCPM / 1000 ÷ 花费每新增**。'
        f'本期平均每新增回收 ${n(total["new_est_revenue"]/total["dnu"],3)}，花费 ${n(total["cost_per_dnu"],3)}。'
        f'若单价和流量结构完全不变，仅靠D0广告回本需约 '
        f'{n(total["cost_per_dnu"]*1000/total["new_ecpm"])} 次曝光/新增，当前为 {n(total["new_aipu"])} 次。'
        '这是静态算术参照，不是建议把广告数量直接加到这个水平。','',
        '国家差异也很大，以下为花费最高的国家；各国行使用各自平台汇总口径：','']
    country=sorted([r for r in t['financial_segments'] if r['dimension']=='country'],key=lambda r:-r['cost'])[:10]
    lines += [table([{'country':r['country'],'users':r['dnu'],'cost':n(r['cost']),
        'cpnu':n(r['cost_per_dnu'],3),'aipu':n(r['new_aipu']),'ecpm':n(r['new_ecpm']),
        'roi':pc(r['estimated_roi_d0_pct'])} for r in country],
        [('country','国家'),('users','新增'),('cost','花费$'),('cpnu','花费/新增$'),('aipu','AIPU'),('ecpm','eCPM$'),('roi','估算ROI D0')]),
        '美国单价高，但买量成本也高；巴西、墨西哥和阿根廷等市场则需要同时看较低单价与使用量。'
        '没有依据把所有损失归到某个国家，也不能只按 eCPM 排投放优先级。','',
        '对“国家×来源”共同分组做固定后半期新增权重的比较，要求前后每组至少5名新增。'
        '它控制部分流量构成差异，结果仍是描述性比较：','',
        table([{'period':r['period'],'covered':r['dnu'],'all':r['all_period_dnu'],
                'aipu':n(r['new_aipu']),'cpnu':n(r['cost_per_dnu'],3),'roi':pc(r['estimated_roi_d0_pct'])}
               for r in t['matched_acquisition'] if r['country']=='STANDARDIZED'],
              [('period','日期分组'),('covered','共同分组新增'),('all','全期新增'),('aipu','标准化AIPU'),('cpnu','标准化花费/新增$'),('roi','标准化ROI D0')]),
        '共同分组覆盖有限，不外推成全产品因果结论。渠道及活动明细见 financial_segments.csv；'
        '渠道行为原口径见 platform_source_events.csv。来源事件汇总不支持可靠逐人归因，不给单个用户虚构渠道。','',
        '来源汇总如下，空来源保留为未知。付费花费主要来自Google，不宜归结为“某个小渠道拖垮了全部结果”：','',
        table([{'source':r.get('source') or '未知','dnu':r['dnu'],'cost':n(r['cost']),
                'rev':n(r['new_est_revenue']),'aipu':n(r['new_aipu']),'roi':pc(r['estimated_roi_d0_pct'])}
               for r in sorted([r for r in t['financial_segments'] if r['dimension']=='source'],key=lambda r:-r['cost'])
               if r['dnu'] or r['cost']],
              [('source','来源'),('dnu','新增'),('cost','花费$'),('rev','新增D0估算收入$'),('aipu','AIPU'),('roi','估算ROI D0')]),
        '花费最高的活动也有明显差异，以下按活动ID定位回平台核对：','',
        table([{'campaign':r['campaign'],'dnu':r['dnu'],'cost':n(r['cost']),
                'cpnu':n(r['cost_per_dnu'],3),'aipu':n(r['new_aipu']),'roi':pc(r['estimated_roi_d0_pct'])}
               for r in sorted([r for r in t['financial_segments'] if r['dimension']=='campaign' and r['cost']],key=lambda r:-r['cost'])[:8]],
              [('campaign','活动ID'),('dnu','新增'),('cost','花费$'),('cpnu','花费/新增$'),('aipu','AIPU'),('roi','估算ROI D0')]),
        '活动差异只是优先复核线索；混合了国家、版本和投放日期，不把低ROI直接称为假量或某条代码造成。','',
        '## 3. 首次使用：主要损失发生在到首页和开始听歌之前','',
        '以下分母为正式包服务端新增用户日，按当天首次启动版本归组；同日跨版本不重复计算。'
        '“首个启动窗口”止于下一次启动/回切或当天结束；各可选页面按窗口内是否观察到统计，不把所有页面硬排成一条必经漏斗。','']
    stages=[('startup','打开启动页'),('load_end','加载结束'),('promotion','看到宣传页（可选）'),
            ('promotion_start','宣传页点击Start（可选）'),('home','首窗口到首页'),
            ('ready','首窗口线上READY'),('position5','首窗口播放页进度≥5秒')]
    lines += [table([{'stage':label,old:fraction(flows[old][key+'_users'],len(us[old])),
                               new:fraction(flows[new][key+'_users'],len(us[new]))}
                         for key,label in stages], [('stage','行为'),(old,old),(new,new)]),
        table([{'metric':'首次到首页P50/P90（秒）',
                old:f'{n(flows[old]["home_seconds_p50"])} / {n(flows[old]["home_seconds_p90"])}',
                new:f'{n(flows[new]["home_seconds_p50"])} / {n(flows[new]["home_seconds_p90"])}'},
               {'metric':'首窗口到播放进度≥5秒P50/P90（秒）',
                old:f'{n(flows[old]["position5_seconds_p50"])} / {n(flows[old]["position5_seconds_p90"])}',
                new:f'{n(flows[new]["position5_seconds_p50"])} / {n(flows[new]["position5_seconds_p90"])}'}],
              [('metric','从首次打开起计'),(old,old),(new,new)]),
        '这些耗时仅针对观察到该行为且时钟可靠的用户，是有条件的到达耗时，不是全体平均使用时长。'
        '加载结束常在广告开始前，因此不能用加载耗时替代首次可用耗时。','',
        f'新版本首窗口中，{distributions[new]["promotion_without_start_users"]} 人看到宣传页但未观察到Start，'
        f'{distributions[new]["promotion_start_without_home_users"]} 人点了Start但窗口内未观察到首页。'
        '这两个相邻损失值得核查，但不能把所有未到首页的人都归因于宣传页，也不能从缺埋点直接断言崩溃。','',
        '发版前候选源码的路径为：','',
        '```mermaid', 'flowchart LR',
        '  A["启动、权限与开屏"] --> B{"宣传页条件满足"}',
        '  B -->|是| C["宣传页 Start"] --> D["场景24插页"] --> E["首页"]',
        '  B -->|否| E',
        '  E --> F["搜索或选歌"] --> G["线上 READY"] --> H["播放页进度达到5秒"]',
        '  E --> I["本地歌曲"] --> H', '```','',
        f'启动动画上限25秒、进度大于9%后选广告，关闭广告后才路由：'
        f'{android("ui/launch/StartupScreenActivity.kt","SPLASH_DURATION_MS = 25_000L")}，'
        f'{android("ui/launch/StartupScreenActivity.kt","private fun handleProgressAction()")}。'
        f'宣传页Start先执行场景24，再进入首页，返回键不离开宣传页：'
        f'{android("ui/launch/FeaturePromotionActivity.kt","Analytics.featurePromotionStartClicked()")}。'
        '因此“首页之前两段广告/等待”是有代码和事件支持的摩擦来源，具体造成多少流失仍需分流实验。','',
        '使用满足样本门槛的共同国家分组进行版本复核（实际分组清单见 matched_behavior.csv；每版每国至少5人），'
        '固定采用新版本用户权重，并排除当天跨版本用户：','']
    matched=[r for r in t['matched_behavior'] if r['country']=='STANDARDIZED']
    lines += [table([{'version':r['version'],'n':r['users'],'coverage':pc(r['covered_pct']),
                      'first_home':pc(r['first_home_pct']),'any_home':pc(r['any_home_pct']),
                      'first_play':pc(r['first_position5_pct']),'any_play':pc(r['any_position5_pct'])} for r in matched],
        [('version','版本'),('n','共同国家样本'),('coverage','本版样本覆盖'),('first_home','首窗口首页'),
         ('any_home','当天首页'),('first_play','首窗口进度≥5秒'),('any_play','当天进度≥5秒')]),
        '控制部分国家结构后，首页和播放转化下降的方向仍在，但差距缩小。'
        '样本少、非随机，同一国家的渠道和投放素材也可能变化，不能把这些百分点直接当成版本净损失。','',
        '## 4. 听歌、搜索、下载与推荐内容：哪些是实质问题','',
        table([{'stage':label,old:fraction(count(old,key),len(us[old])),new:fraction(count(new,key),len(us[new]))}
               for key,label in [('home_any_users','当天到过首页'),('online_users','线上首页模式'),('local_users','本地首页模式'),
                 ('search_users','进入搜索页'),('search_result_users','搜索结果到达'),('search_click_users','点击搜索结果'),
                 ('detail_users','媒体合集/详情到达'),('ready_users','线上READY'),('played_position5_users','播放页进度≥5秒'),
                 ('play_error_users','记录线上播放错误'),('exposure_users','记录广告曝光')]],
              [('stage','当天覆盖（路径可重叠）'),(old,old),(new,new)]),
        f'新版本有 {count(new,"home_any_users")-sum(bool(u["home_any_users"]) and bool(u["played_position5_users"]) for u in us[new])} '
        '名已到首页的新用户，没有当天播放进度达标记录。可见问题并非只在开屏：进入产品后，找到想听的内容并开始使用也有明显空间。','',
        f'广告曝光次数的中位数，旧版为 {n(distributions[old]["exposure_p50"],0)} 次，'
        f'新版为 {n(distributions[new]["exposure_p50"],0)} 次；'
        f'新版本90分位为 {n(distributions[new]["exposure_p90"],0)} 次。'
        f'按事件收入统计，新版本收入最高10名新用户贡献 {pc(distributions[new]["top10_revenue_pct"])}。'
        '平均 AIPU 受少数高频用户影响，不能把平均值当成典型用户体验，也不应据此自动删除高频用户。','',
        '**推荐兜底已有实际覆盖，尚不能证明它是整体转化低的主因。** '
        f'1.3.0.0 中 {count(new,"fallback_users")} 名新用户至少一次实际看到内置推荐兜底，占新增 '
        f'{pc(pct(count(new,"fallback_users"),len(us[new])))}。100415在旧版本没有同样覆盖，旧版0次不能作为健康对照。'
        '兜底可能先显示、稍后被实时数据替换；当前事件不能衡量最后是否成功替换。','',
        table([{'group':label,'users':len(uu),'played':sum(bool(u['played_position5_users']) for u in uu),
                'rate':pc(pct(sum(bool(u['played_position5_users']) for u in uu),len(uu)))}
               for label,uu in [('新版新增：看过asset兜底',[u for u in us[new] if u['fallback_users']]),
                                ('新版新增：到首页且未记录asset兜底',[u for u in us[new] if u['home_any_users'] and not u['fallback_users']])]],
              [('group','关联比较'),('users','用户'),('played','当天进度达标用户'),('rate','覆盖比例')]),
        '这两组的播放覆盖接近，不能直接用出现兜底的人数解释全部未达标。'
        '分组选择、地区、旧缓存与后续实时替换也会影响结果；需要补最终feed展示来源。','',
        f'源码中100403在Home首个请求返回后就记录，随后还要拉continuation、charts，并要求源栏目至少10个：'
        f'{android("ui/online/discover/DiscoverRepository.kt","reportHomeRequest(first)")}，'
        f'{android("ui/online/discover/DiscoverRepository.kt","if (summaries.size < LIVE_MIN)")}。'
        '因此100403成功不等于推荐内容最终可用。某些地区返回少于门槛的有效栏目也会被整批拒绝；'
        '当前线上事件缺栏目数和最终采纳状态，不能据此确定每人的具体兜底原因。','',
        '另外，本地模式原因与广告展示环境拦截是两套逻辑。100401的原因来自SDK模式选择，可能多值；'
        '新版本新增的原因拆分如下，用户可以跨原因重复：','',
        table([{'code':r['reason'],'reason':{'0':'人工选择或未知','1':'模拟器','2':'开发者环境','3':'中文环境',
                    '4':'审核条件','5':'GPI条件','6':'未归因'}.get(r['reason'],'未知'),
                'events':r['events'],'users':r['users']}
               for r in t['local_reason_components'] if r['version']==new and r['cohort']=='0'],
              [('code','100401.type分量'),('reason','文档含义'),('events','事件次数'),('users','用户')]),
        f'其中未归因条件在 {local_unattributed} 名新增用户中出现，可能让用户先进入本地能力而非线上内容；'
        '日志能证明选择结果，不能证明这些用户都由归因DNS错误造成。开发者环境也不能直接当成测试账号，'
        '未获得内部用户清单前不从正式包数据里静默删除。','',
        '请求类事件按各自参数语义统计如下；同用户可先失败后成功，次数失败率不是“用户永远失败率”：','']
    reqnames={'100403':'Home首请求','100404':'下载结果','100902':'新闻列表','101703':'SDK配置','101704':'SDK归因'}
    lines += [table([{'event':f'{r["event_id"]} {reqnames[r["event_id"]]}','events':r['events'],
        'fails':r['failure_events'],'users':r['failure_users'],'rate':pc(r['failure_event_pct'])}
        for r in t['request_outcomes'] if r['version']==new and r['cohort']=='0'],
        [('event','1.3.0.0新用户请求/结果'),('events','次数'),('fails','失败次数'),('users','经历失败的用户'),('rate','事件失败率')]),
        f'下载失败 {newreq.get("failure_events",0)} 次集中在 {newreq.get("failure_users",0)} 人，'
        '不能把次数失败率写成无法下载的用户比例。'
        f'线上播放错误在 {count(new,"play_error_users")} 名新增用户中出现，其中部分用户随后成功；'
        '本地播放错误不经过100406，不能把缺少这个事件当成本地播放零故障。','',
        '具体错误按版本、人群、错误参数与原始消息分别保存于 errors.csv；以下保留新版本的代表性原文：','']
    err=[]
    for eid in ('100403','100406','101703','101704','40202','40302'):
        chosen=sorted([r for r in t['errors'] if r['version']==new and r['cohort']=='0' and r['event_id']==eid],key=lambda r:-r['events'])
        for r in chosen[:5 if eid in {'100403','100406'} else 3]:
            err.append({'event':eid,'code':r['code'],'events':r['events'],'users':r['users'],
                        'message':r['message'][:550] or '该事件未上报详细消息'})
    lines += [table(err,[('event','事件'),('code','代码/参数'),('events','次数'),('users','受影响用户'),('message','消息原文节选')]),
        '错误含义需要区分：`UnknownHostException`/`Unable to resolve host`为域名解析失败；'
        '`4001 Return Ad is empty.`为该次广告返回空库存；`9990 Possible network issue...`为SDK网络错误提示；'
        '`2008 ...load too frequent...`为失败后短期内加载过频；`9999 Exception in sdk.`只提供通用SDK异常。'
        'S5S55/S5SS是混淆后的异常类名，当前消息不能可靠还原成某个HTTP状态，不擅自写成400或403。','',
        '`ERROR_CODE_IO_UNSPECIFIED: Source error`只证明播放器数据源失败，现有日志缺底层cause，不能确定是DNS、HTTP状态还是取流为空。'
        '`ERROR_CODE_DECODING_RESOURCES_RECLAIMED`为解码资源被回收；`ERROR_CODE_DECODER_INIT_FAILED`为解码器初始化失败。'
        '错误中确实出现MediaCodecVideoRenderer，即使业务被记作“歌曲”，底层也可能加载了视频轨。'
        '应核查纯音频模式的取流和解码降级，不把这些设备错误概括成所有人播放失败。','',
        f'失败上报仅拼接errorCodeName和外层message：'
        f'{android("playback/PlaybackController.kt","error.errorCodeName + ") }。'
        '下一版本需要补request/track ID、底层cause、HTTP状态、取流耗时和首音频帧，而非只增加重试次数。','',
        '## 5. 广告：开屏4、5有损失，但不是当前唯一或最大矛盾','',
        '主展示率固定使用40301/40300。以下同时包括开屏中的插页兜底，按相同业务场景合并广告类型：','']
    scene_compare=[]
    for scene in ('1','2','4','5','6','24'):
        for v in (old,new):
            for r in t['ad_scenes_all_types']:
                if r['version']==v and r['cohort']=='0' and r['scene']==scene:
                    scene_compare.append({'version':v,'scene':scene+' '+r['scene_name'],
                        'entries':r['entries'],'imps':r['impressions'],'rate':pc(r['show_rate_pct']),
                        'income':n(r['event_revenue_usd']),'ecpm':n(r['ecpm'])})
    lines += [table(scene_compare,[('version','新用户事件版本'),('scene','场景'),('entries','入口'),('imps','曝光'),
        ('rate','展示率'),('income','事件估算收入$'),('ecpm','事件eCPM$')]),
        f'新版本新增用户的场景4、5主展示率为 '
        f'{pc(scene_lookup.get((new,"0","4"),{}).get("show_rate_pct"))}、'
        f'{pc(scene_lookup.get((new,"0","5"),{}).get("show_rate_pct"))}；'
        f'新版本老用户为 {pc(scene_lookup.get((new,"1","4"),{}).get("show_rate_pct"))}、'
        f'{pc(scene_lookup.get((new,"1","5"),{}).get("show_rate_pct"))}。'
        '需按人群比较，不能据旧截图认定新版本所有通知开屏都只有很低展示率。','']
    newscenes=[r for r in t['ad_scenes_all_types'] if r['version']==new and r['cohort']=='0' and r['scene'] not in {'','50','51'}]
    startupincome=sum(r['event_revenue_usd'] for r in newscenes if r['scene'] in {'1','24'})
    newincome=sum(r['event_revenue_usd'] for r in newscenes)
    lines += [f'新版本新增用户中，普通启动+宣传页Start两处合计事件收入 ${n(startupincome)}，'
        f'占新用户事件收入 **{pc(pct(startupincome,newincome))}**。'
        '收益较依赖用户听歌前的机会；宣传页增加一次变现，但需要与首页转化、首次播放和D1真实返回一起评估。','',
        '业务插页、原生及Banner完整列出如下，避免只盯着开屏：','',
        table([{'scene':r['scene']+' '+r['scene_name'],'entries':r['entries'],'imps':r['impressions'],
                'rate':pc(r['show_rate_pct']),'users':r['entry_users'],'income':n(r['event_revenue_usd'])}
               for r in sorted(newscenes,key=lambda r:int(r['scene'])) if r['scene'] not in {'1','2','4','5','6','24'}],
              [('scene','1.3.0.0新增用户场景'),('entries','入口'),('imps','曝光'),('rate','次数比'),('users','入口用户'),('income','事件收入$')]),
        '场景50、51是预加载，不能当业务展示漏斗。部分广告在40300之前被归因、频控、并发和远程关闭配置挡住；'
        '没有相应机会埋点，所以不能由40300反推所有用户点击次数。Banner/原生刷新和收入回调也不保证一对一；'
        '本期部分场景收入回调次数与曝光次数不同，原始回调全部保留，不擅自去重。','',
        '下面仅统计1.3.0.0场景4、5未关联曝光入口的候选主原因，新老用户合并；'
        '无实例ID，只能利用同用户、版本、相邻开屏入口建立候选关联，不将窗口证据当成已证实因果：','']
    cause_names={'environment':'SDK环境拦截','page_left':'填充时页面已失效','network':'未见可用填充且有网络错误',
        'no_fill':'未见可用填充且有其他加载错误','filled':'观察到候选填充但未见调用展示',
        'dispatched':'调用展示后未关联曝光','unknown':'流程或证据不足','ambiguous':'时钟或入口关联不确定',
        'guard':'SDK其他展示拦截','show_failure':'SDK展示失败','timeout':'等待结束仍无填充证据'}
    causes=[]
    for (scene,cause),rs in sorted(groups([a for a in t['opening_attempts'] if a['version']==new and a['scene'] in {'4','5'} and a['cause']!='shown'],['scene','cause']).items()):
        causes.append({'scene':scene,'cause':cause_names.get(cause,cause),'entries':len(rs),'users':len({a['user_tag'] for a in rs})})
    lines += [table(causes,[('scene','广告场景'),('cause','候选主原因'),('entries','入口数'),('users','去重用户')]),
        '**SDK环境拦截具体是：屏幕未点亮、App进程不在前台、或设备处于锁屏，三者任一不满足展示条件。** '
        f'代码要求interactive、foreground且非keyguard：{citation("sdk/libBase/com/terhy/Audioicate.kt","fun Smellersial()")}。'
        '40404.type2=5只给合并原因，日志无法再拆出当次究竟是哪一个条件；这不是自动等同于模拟器或审核用户。','',
        '**100116说明填充回调到达时页面已失效**，不证明用户一定主动返回，也不能将别的请求的晚到填充强配给该入口。'
        'SDK配置/归因域名DNS失败会拖慢依赖准备，但并不意味着每次都没有缓存或没有广告；'
        '请求失败与曝光缺失的关联详见 opening_attempts.csv、opening_timelines.csv。','',
        f'本期仍有 {q["opening_orphan_impressions"]} 条开屏曝光无法进入可靠入口配对；'
        '原始次数比保留这些曝光，配对转化不强行吸收它们。广告实例级损失额无法从现有日志精确核算。','',
        '## 6. 通知：触发到展示损耗有限，点击与回到产品价值更弱','']
    notices=[]
    for v in (old,new):
        for cohort in ('0','1'):
            rr=[r for r in t['notifications'] if r['version']==v and r['cohort']==cohort]
            c={k:sum(r[k] for r in rr) for k in ('trigger_events','shown_events','click_events')}
            notices.append({'version':v,'cohort':'新用户' if cohort=='0' else '老用户',
                'trigger':c['trigger_events'],'shown':c['shown_events'],'click':c['click_events'],
                'showrate':pc(pct(c['shown_events'],c['trigger_events'])),
                'clickrate':pc(pct(c['click_events'],c['shown_events']))})
    lines += [table(notices,[('version','版本'),('cohort','当天人群'),('trigger','100208触发'),('shown','100209展示'),
        ('click','100210点击'),('showrate','展示/触发'),('clickrate','点击/展示')]),
        '这些是同观察期事件次数比，不是消息实例CTR：没有notification ID配对，点击可能对应更早展示。'
        '100208已在部分权限、模式、频控条件之后，较高的展示/触发并不说明所有计划通知都成功触达。','',
        f'新版本新增用户通知权限成功事件覆盖 {fraction(count(new,"notification_permission_users"),len(us[new]))}。'
        '这是权限事件覆盖，不代替系统权限状态快照。100225同意/拒绝明细见 event_parameters.csv；'
        'Android版本差异和重复申请不能混作固定用户漏斗。','',
        '各内容编号和触发来源已分开保存在 notifications.csv。普通内容1～21与高优先级22～25分别理解；'
        '不能把通知内容scene=4直接与广告scene=4相连。通知点击到开屏，依据100210/100214分别对应广告4/5进行候选配对：','']
    routes=[]
    for eid,name in (('100210','消息通知'),('100214','常驻通知')):
        rr=[r for r in t['notification_routes'] if r['version']==new and r['click_event']==eid]
        routes.append({'type':name,'clicks':len(rr),'unique':sum(r['unique_opening'] for r in rr),
            'imps':sum(r['impression_observed'] for r in rr),'home':sum(r['home_marker_observed'] for r in rr),
            'play':sum(r['position5_observed'] for r in rr),'uncertain':sum(r['clock_uncertain'] for r in rr)})
    lines += [table(routes,[('type','1.3.0.0新老用户'),('clicks','点击次数'),('unique','唯一开屏候选'),
        ('imps','候选内有曝光'),('home','候选内有首页标记'),('play','候选内有进度≥5秒'),('uncertain','时钟不确定')]),
        '配对条件为点击后120秒内唯一对应场景入口，且该入口没有被多个点击争用；'
        '之后观察到下一开屏入口或点击后10分钟，以较早者为止。多候选不强配。'
        '首页标记主要在onCreate上报，复用既有Activity可能不重报，所以“没看到首页标记”不能直接等同落地失败。'
        '但从点击到播放进度达标的观察数仍少，通知召回的价值需要单独验证。','',
        '通知控制日志的具体含义和新版本事件量：','']
    noticeerrors=[r for r in t['errors'] if r['version']==new and r['event_id'] in {'100228','100229'}]
    lines += [table([{'event':r['event_id'],'cohort':r['cohort'],'type':r['code'],'meaning':r['meaning'],
        'events':r['events'],'users':r['users']} for r in noticeerrors],
        [('event','事件'),('cohort','0新增/1老用户'),('type','type'),('meaning','明确含义'),('events','次数'),('users','用户')]),
        f'100229.type=2是SDK主动判断“不在前台且不允许后台启动”后跳过启动服务：'
        f'{citation("sdk/libNty-specialUse/com/terhy/Germevelop.kt","!allowBgStart && !Accelerank.Flelip(app)")}。'
        '不是这些次数都遭遇了Android抛异常，也不能把数千次重试当数千名用户。'
        f'100228.type=4要求通知发送时在后台、亮屏且未锁屏：'
        f'{citation("sdk/libNty-specialUse/com/terhy/Accelerank.kt","Flelip(Germevelop.app) ||")}。'
        '它与广告展示要求处于前台的条件不同。','',
        f'内容构建后、真正由SDK发布通知之前就消费候选：'
        f'{android("notification/DecoupledNotificationScene.kt","NotificationSceneDataSource.consume(selected)")}。'
        '这是异常路径下提前耗用内容的候选风险；当前日志没有足够实例证据量化，不能写成已确认的大规模丢通知。'
        '文档默认小时级间隔与线上服务端可变配置分开看，不凭默认值计算“应展示而未展示”的次数。','',
        '## 7. 留存：SDK还活着与用户真的回来差很多','',
        '从正式包日志按用户跨版本连接。D1/D3仅在目标日期已经完整结束时计算；'
        '前台标记包括启动、回切、首页或进度达标，播放标记仍沿用100412的有限语义。','']
    retain=[r for r in t['retention'] if r['version']=='ALL' and r['mature']]
    lines += [table([{'day':r['cohort_date'],'lag':'D'+str(r['lag']),'n':r['users'],
        'active':fraction(r['observed_event_users'],r['users']),
        'foreground':fraction(r['foreground_marker_users'],r['users']),
        'play':fraction(r['position5_users'],r['users'])} for r in retain],
        [('day','新增日期'),('lag','观察日'),('n','新增用户'),('active','任一所选事件'),('foreground','有前台标记'),('play','有播放进度达标')]),
        '例如10月23日新增122人，次日仍有事件56人，但仅16人有前台标记、5人有播放进度达标。'
        'SDK活跃、FCM到达和保活不代表用户认可产品；应将真实播放返回作为主要留存观察指标。'
        '平台严格inner留存也偏低，详见 platform_overview.csv；它与这里的前台联合事件定义不完全相同。','',
        '1.3.0.0 的10月23日、24日新增分别有106、150名，前台D1约13.21%、12.67%，'
        '播放进度D1约3.77%、8.00%。两天样本不能外推长期LTV。'
        '新增放量从10月20日起，主分析截止10月25日，没有成熟的放量cohort D7；'
        '10月25日的D1、10月23日以后的D3均留空，不记0。','',
        '## 8. 优先处理什么，以及怎样判断有效','',
        table([
            {'priority':'P0','action':'缩短首次到价值：开屏/权限与宣传页场景24分流实验',
             'evidence':'首窗口首页与到达耗时变弱，首页前两次广告路径明确',
             'check':'按国家/来源固定人群，比较首次首页、首音频帧、连续有效播放、D1播放；同时算每新增D0/D3收入'},
            {'priority':'P0','action':'用真实播放与前台返回重建获客质量指标',
             'evidence':f'{pc(pct(distributions[new]["no_position5_users"],len(us[new])))}的新版新增缺进度达标，SDK活跃高于前台返回',
             'check':'后台播放也累计isPlaying有效时长；把安装→首音频帧→30/60秒听歌→D1播放连成带ID漏斗'},
            {'priority':'P1','action':'修推荐最终可用性和配置/归因网络稳定性',
             'evidence':f'{count(new,"fallback_users")}名新版新增看到asset兜底；存在DNS失败；Home成功早于最终采纳',
             'check':'记录请求ID、上下文来源、有效栏目数、拒绝原因、cache/asset/live最终显示、重试后恢复率'},
            {'priority':'P1','action':'通知按内容和触发方式优化点击后使用',
             'evidence':'触发到展示较高，点击/展示和点击后播放观察数偏低',
             'check':'加入通知实例ID与落地ready埋点；分别实验广告前后落地、内容匹配和频率，观察增量播放与退订'},
            {'priority':'P1','action':'按国家×渠道×活动复核回收能力与买量成本',
             'evidence':'高价美国仍不足回收，部分拉美市场单价低；整体成本高于当前D0价值',
             'check':'统一概览口径，待成熟D3/D7比较cohort收入；分组差额不摊给个人，不仅凭eCPM做决策'},
            {'priority':'P2','action':'处理播放器解码降级、下载重试及搜索/本地已知问题',
             'evidence':'存在真实播放器错误；下载失败次数集中少数用户；10月26日修复尚未上线',
             'check':'纯音频路径、content URI、失败后同词重试与过期响应需要设备回归；错误按用户与最终恢复统计'},
        ], [('priority','优先级'),('action','动作'),('evidence','依据'),('check','验收方式')]),
        '10月26日开始的搜索同词重试、过期响应、扫描流程及媒体URI修复不作为“线上已经解决”的证据。'
        '本报告没有修改Android业务代码，也没有把未上线修复的效果写入线上结果。','',
        '## 9. 对账差额、证据与复算','',
        f'原始参数解析失败 {q["invalid_params"]} 条；客户端时钟与服务端相差超过一天或缺失的记录 '
        f'{q["clock_uncertain_rows"]:,} 条，使用服务端时间且标记不确定。'
        '这类记录不能支持可靠的秒级流程归因；首窗口耗时仅使用时钟可靠样本。','',
        '平台产品总览与国家、渠道、活动、版本分组存在不守恒，差异保存在 overview_reconciliation.csv。'
        '以下展示本期分组加总相对产品日总览的差额，不能擅自分摊：','']
    gaps=[]
    for (dim,field),rs in sorted(groups(t['overview_reconciliation'],['dimension','field']).items()):
        if field not in {'cost','new_est_revenue','new_impressions'}:continue
        gaps.append({'dimension':dim,'field':field,'daily':n(sum(r['daily_value'] for r in rs),4),
            'group':n(sum(r['group_sum'] for r in rs),4),'delta':n(sum(r['difference'] for r in rs),4)})
    lines += [table(gaps,[('dimension','分组'),('field','字段'),('daily','产品日总览合计'),('group','分组合计'),('delta','差额')]),
        'SDK事件收入按40303.type3的eCPM尺度除以1000换成USD，依据精确依赖的归一化函数，'
        f'{citation("sdk/libAd-default-topon/com/terhy/Strote.kt","fun Constarehand(value: Any)")}；'
        '它与平台nuERevenue、广告收入结算时点不同，不混合填补差额。所有原始回调保留。','',
        f'原始快照：`{directory}`。各日志分区、汇总、文档与源码均记录SHA256；离线重算逐一验证。','',
        '- report.md：本报告；summary.json、quality.json：全部表与口径、质量、差额。',
        '- users.csv、first_flow.csv、first_flow_version.csv、new_user_distribution.csv、matched_behavior.csv：用户日、首窗口与共同国家比较。',
        '- user_timelines.csv：按版本/最深行为选取的脱敏用户时间线，保留client/server时间与压缩日志行号。',
        '- financial_periods.csv、financial_segments.csv、matched_acquisition.csv、overview_reconciliation.csv：收入、成本、国家渠道与差额。',
        '- ad_scenes.csv、ad_scenes_all_types.csv、ad_scenes_daily.csv、opening_attempts.csv、opening_timelines.csv：完整广告场景及候选流程证据。',
        '- errors.csv、request_outcomes.csv、event_parameters.csv、discovery_contexts.csv、local_reason_components.csv：具体错误、参数与模式原因。',
        '- notifications.csv、notifications_daily.csv、notification_routes.csv、retention.csv：通知与成熟留存。',
        '- event_catalog.json、source_evidence.json：Excel新表定义、删除线、行号及冻结源码清单。','',
        '```powershell',
        '.\\.venv\\Scripts\\python.exe -B -X utf8 -m hope.data_analysis.music_health --offline',
        '.\\.venv\\Scripts\\python.exe -B -X utf8 -m unittest hope.data_analysis.tests.test_music_health hope.data_analysis.tests.test_music_splash hope.data_analysis.tests.test_music_user -v',
        '```','']
    return '\n'.join(lines)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--start-date',default='2026-10-20')
    p.add_argument('--end-date',default='2026-10-25')
    p.add_argument('--trend-days',type=int,default=14)
    p.add_argument('--event-doc',type=Path,default=DEFAULT_DOC)
    p.add_argument('--code-dir',type=Path,default=CODE)
    p.add_argument('--data-dir',type=Path)
    p.add_argument('--output',type=Path)
    p.add_argument('--offline',action='store_true')
    p.add_argument('--capture-only',action='store_true')
    args=p.parse_args(argv)
    if args.offline and args.capture_only:p.error('Choose offline analysis or online capture-only, not both.')
    if Date.fromisoformat(args.start_date)>Date.fromisoformat(args.end_date) or Date.fromisoformat(args.end_date)>=datetime.now(TZ).date():
        p.error('Use completed UTC-8 reporting dates, start <= end.')
    if not 1<=args.trend_days<=31:p.error('Use 1..31 trend days.')
    root=args.data_dir or ROOT/'data/rhythm_music_player/health'/args.end_date
    output=args.output or ROOT/'output/rhythm_music_player/health'/args.end_date
    if args.offline:
        pointer=json.loads((root/'latest.json').read_text(encoding='utf-8'))
        catalog=json.loads((checked_child(root,pointer['snapshot'])/'event_catalog.json').read_text(encoding='utf-8'))
    else:catalog=health_catalog(args.event_doc)
    trend=(Date.fromisoformat(args.end_date)-timedelta(days=args.trend_days-1)).isoformat()
    requested=health_scope(args.start_date,args.end_date,trend,catalog)
    if not args.offline:
        c=PlatformClient()
        try:capture_health(c,root,requested,catalog,args.code_dir)
        finally:c.close()
    if not args.capture_only:
        analyze_health(root,output,requested)
        print(f'Report: {output / "report.md"}',flush=True)
    return 0


if __name__=='__main__':
    raise SystemExit(main())
