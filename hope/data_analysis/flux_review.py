"""Offline review of saved Antivirus Flux platform snapshots."""
import json
import hashlib
from pathlib import Path
import pandas as pd
from .analysis import _table
from .project import ROOT


def event_table(base, name):
    payload = json.loads((base / name).read_text(encoding='utf-8'))['response']
    rows = [row for row in payload['aaData'] if row.get('eventId') is not None]
    totals = [row['eventCount'] for row in payload['aaData'] if row.get('eventId') is None]
    if totals != [sum(row['eventCount'] for row in rows)]:
        raise ValueError(f'{name}: event groups do not reconcile')
    frame = pd.DataFrame(rows)
    frame['events_per_user'] = frame.eventCount / frame.userCount.replace(0, float('nan'))
    return frame


def matched_notification(frame, keys):
    pairs = frame[frame.appVersionName == '2.0.0.1'].merge(
        frame[frame.appVersionName == '2.0.0.0'], on=keys, suffixes=('_new', '_old'))
    pairs = pairs[(pairs.userCount_new >= 30) & (pairs.userCount_old >= 30)].copy()
    summaries = []
    for (date, user_type), group in pairs.groupby(['eventDate', 'userType']):
        weights = group.userCount_new / group.userCount_new.sum()
        new = (weights * group.events_per_user_new).sum()
        old = (weights * group.events_per_user_old).sum()
        summaries.append({'eventDate': int(date), 'userType': int(user_type), 'groups': len(group),
                          'new_click_users': int(group.userCount_new.sum()),
                          'new_events_per_user': new, 'old_standardized_events_per_user': old,
                          'change_pct': 100 * (new / old - 1)})
    columns = keys + ['userCount_new', 'userCount_old', 'eventCount_new', 'eventCount_old',
                      'events_per_user_new', 'events_per_user_old']
    return pd.DataFrame(summaries), pairs[columns]


def release_tables(base, versions):
    tables = {}
    notifications = pd.concat([event_table(base, f'notification_{day}.json')
                               for day in ['2026-10-08', '2026-10-09', '2026-10-10']],
                              ignore_index=True)
    columns = ['eventDate', 'appVersionName', 'userType', 'userCount', 'eventCount', 'events_per_user']
    tables['notification_versions'] = notifications[columns].sort_values(columns[:3])
    tables['notification_matched'], tables['notification_strata'] = matched_notification(
        event_table(base, 'notification_matched.json'), ['eventDate', 'country', 'source', 'userType'])
    controls = event_table(base, 'notification_controls_2026-10-09.json')
    tables['notification_control_raw'] = controls[
        ['eventId', 'country', 'source'] + columns
    ]
    summaries = []
    for event in [100206, 100210]:
        summary, _ = matched_notification(controls[controls.eventId == event],
                                          ['eventDate', 'country', 'source', 'userType'])
        summary.insert(0, 'eventId', event)
        summaries.append(summary)
    resident = tables['notification_matched'].copy()
    resident.insert(0, 'eventId', 100214)
    tables['notification_controls'] = pd.concat([resident] + summaries, ignore_index=True)
    os_frames = [event_table(base, f'notification_os_{day}.json')
                 for day in ['2026-10-09', '2026-10-10']]
    os_frame = pd.concat(os_frames, ignore_index=True)
    tables['notification_os'] = os_frame[columns + ['osVersionName']]
    tables['notification_os_match'], tables['notification_os_strata'] = matched_notification(
        os_frame, ['eventDate', 'osVersionName', 'userType'])
    new_users = notifications[notifications.userType == 0].merge(
        versions[['eventDate', 'appVersionName', 'dnu']], on=['eventDate', 'appVersionName'],
        validate='one_to_one')
    new_users['click_users_per_dnu'] = new_users.userCount / new_users.dnu.replace(0, float('nan'))
    new_users['click_events_per_dnu'] = new_users.eventCount / new_users.dnu.replace(0, float('nan'))
    tables['notification_new_users'] = new_users[columns + ['dnu', 'click_users_per_dnu', 'click_events_per_dnu']]
    lifecycle = pd.concat([event_table(base, f'lifecycle_{day}.json')
                           for day in ['2026-10-09', '2026-10-10']], ignore_index=True)
    tables['lifecycle'] = lifecycle[['eventId'] + columns]
    ratios = []
    key = ['eventDate', 'appVersionName', 'userType']
    for end, start in [(100103, 100101), (100302, 100301), (100111, 100110)]:
        paired = lifecycle[lifecycle.eventId == end].merge(
            lifecycle[lifecycle.eventId == start], on=key, suffixes=('_end', '_start'),
            validate='one_to_one')
        paired['user_count_ratio'] = paired.userCount_end / paired.userCount_start
        paired['event_count_ratio'] = paired.eventCount_end / paired.eventCount_start
        paired['event_ratio'] = f'{end}/{start}'
        ratios.append(paired[key + ['event_ratio', 'user_count_ratio', 'event_count_ratio']])
    tables['lifecycle_ratios'] = pd.concat(ratios, ignore_index=True)
    # mbrType is a platform segment, not the app's scene ID. Sum only event
    # counts across these segments; distinct user counts are not additive.
    ads = pd.concat([event_table(base, f'ad_segments_{day}.json')
                     for day in ['2026-10-09', '2026-10-10']], ignore_index=True)
    tables['ad_segments'] = ads[['eventId', 'adType', 'mbrType'] + columns]
    wide = ads.groupby(key + ['adType', 'eventId'], dropna=False).eventCount.sum().unstack(fill_value=0)
    wide['show_trigger_ratio'] = wide[40301] / wide[40300].replace(0, float('nan'))
    wide['failure_trigger_ratio'] = wide[40302] / wide[40300].replace(0, float('nan'))
    tables['ad_format_ratios'] = wide.rename(columns={
        number: f'event_{number}' for number in [40300, 40301, 40302]
    }).reset_index()
    return tables


def main():
    base = ROOT / 'data/antivirus_flux/2026-10-12'
    out = ROOT / 'output/antivirus_flux/2026-10-12'
    out.mkdir(parents=True, exist_ok=True)
    def read(name):
        frame = pd.DataFrame(json.loads((base / name).read_text(encoding='utf-8'))['response']['aaData'])
        frame = frame[frame.eventDate.notna()].copy()
        frame['cost'] = frame.adsCost + frame.amount
        frame['profit_calc'] = frame.revenue - frame.cost
        frame['ecpm_calc'] = 1000 * frame.revenue / frame.adShow.replace(0, float('nan'))
        frame['new_aipu'] = frame.nuAdShow / frame.dnu.replace(0, float('nan'))
        frame['new_ecpm'] = 1000 * frame.nuERevenue / frame.nuAdShow.replace(0, float('nan'))
        return frame
    daily = read('daily.json')
    versions = pd.concat([read('version_'+day+'.json') for day in ['20260925','20261002','20261008']], ignore_index=True)
    columns = ['eventDate','dau','dnu','adDau','revenue','cost','profit_calc','adShow','ecpm_calc','new_aipu','new_ecpm']
    tables = {'daily': daily[columns], 'versions': versions[['appVersionName']+columns]}
    audits = []
    for name, keys in [('source',['source']),('country',['country']),('campaign',['source','campaignId'])]:
        frame = read(name+'.json')
        tables[name] = frame[keys+columns]
        part = frame[frame.eventDate.between(20261005,20261010)].copy()
        part['period'] = part.eventDate.ge(20261008)
        grouped = part.groupby(keys+['period'],dropna=False)[['revenue','cost','profit_calc']].sum().unstack(fill_value=0)/3
        grouped.columns = [f'{metric}_{"after" if period else "before"}' for metric, period in grouped.columns]
        grouped['profit_delta'] = grouped.profit_calc_after-grouped.profit_calc_before
        tables[name+'_delta'] = grouped.sort_values('profit_delta').reset_index()
        summed = frame.groupby('eventDate')[['revenue','cost','adShow']].sum()
        for row in daily.itertuples():
            if row.eventDate in summed.index:
                for metric in ['revenue','cost','adShow']:
                    audits.append({'date':row.eventDate,'dimension':name,'metric':metric,
                                   'difference':summed.loc[row.eventDate,metric]-getattr(row,metric)})
    tables['reconciliation'] = pd.DataFrame(audits)
    matched = read('matched.json')
    pairs = matched[matched.appVersionName=='2.0.0.1'].merge(matched[matched.appVersionName=='2.0.0.0'],on=['eventDate','country','source'],suffixes=('_new','_old'))
    pairs = pairs[(pairs.dnu_new>=30)&(pairs.dnu_old>=30)]
    summaries=[]
    for day, group in pairs.groupby('eventDate'):
        weights=group.dnu_new/group.dnu_new.sum()
        for side in ['new','old']:
            shows=(weights*group['nuAdShow_'+side]/group['dnu_'+side]).sum()
            revenue=(weights*group['nuERevenue_'+side]/group['dnu_'+side]).sum()
            summaries.append({'date':day,'version':side,'strata':len(group),'covered_new_users':group.dnu_new.sum(),
                              'aipu':shows,'ecpm':1000*revenue/shows,'arpu':revenue})
    tables['matched'] = pd.DataFrame(summaries)
    tables['matched_strata'] = pairs[['eventDate','country','source','dnu_new','dnu_old','nuAdShow_new','nuAdShow_old','nuERevenue_new','nuERevenue_old']]
    tables.update(release_tables(base, versions))
    with pd.ExcelWriter(out/'analysis.xlsx',engine='openpyxl') as writer:
        for name, frame in tables.items():
            frame.to_csv(out/(name+'.csv'),index=False,encoding='utf-8-sig')
            frame.to_excel(writer,sheet_name=name,index=False)
    sections=['# Antivirus Flux 平台数据核对','UTC-8；10月11日尚未结束，不参与完整日比较。利润按收入减adsCost+amount重算。版本DAU可重复，不跨版本求和作为产品DAU。']
    for name in ['daily','source_delta','campaign_delta','country_delta','matched',
                 'notification_versions','notification_matched','notification_os_match',
                 'notification_controls','notification_new_users','lifecycle_ratios','ad_format_ratios']:
        sections += ['## '+name,_table(tables[name].head(20).round(4))]
    sections += ['分组与总览对账差额见reconciliation.csv；收入版本比较固定新版国家/来源权重，两版组内新用户均至少30人。通知比较固定新版点击用户权重，两版组内点击用户均至少30人。国家/渠道匹配与系统版本匹配分别进行，并非同时控制所有维度。这是观察性关联，未控制安装时刻、升级和流量分配。',
                 '100214人均分母是发生点击的用户，不是DAU或收到通知的用户。new_click_users在匹配表里是分组用户数之和，可能重复，并非全产品去重用户数。click_users_per_dnu仅为两份聚合报表之比；lifecycle_ratios为当天事件/用户数之比，未配对到同一次启动，不能当成严格转化率。mbrType不是业务广告场景；本轮不使用平台未返回参数分组的notification_function快照。']
    (out/'tables.md').write_text('\n\n'.join(sections),encoding='utf-8')
    inputs = {}
    for path in sorted(base.glob('*.json')):
        if path.name in ['version.json'] or path.name.startswith('notification_function_'):
            continue
        inputs[path.name] = {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                             'modified_at': path.stat().st_mtime}
    (out/'input_manifest.json').write_text(json.dumps(inputs, indent=2), encoding='utf-8')
    print(out)


if __name__ == '__main__':
    main()
