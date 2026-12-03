"""Small platform fixtures, including actual single-day total behavior."""

from types import SimpleNamespace
from collections import defaultdict
from datetime import datetime, timedelta
from hope.data_analysis_ui.contracts import REPORTS


def page(kind):
    dimensions = dict(REPORTS[kind]["groups"])
    if kind == "overview":
        dimensions.update(REPORTS["overview_original"]["groups"])
    groups = "".join(f'<input name="groups" value="{g}">' for g in dimensions)
    return ('<script>var timeZone = "-8";</script>'
            '<select id="appId"><option value="1113">Chair Workout</option><option value="222">Other Product</option></select>'
            '<select id="country"><option value="US">美国</option></select>'
            '<select id="userType"><option value="0">新用户</option><option value="1">老用户</option></select>'
            '<select id="adType"><option value="1">插屏广告</option></select>'
            '<select id="userId"><option value="7">Buyer Example</option></select>' + groups)


class FakeClient:
    def __init__(self, **kwargs):
        self.closed = False
        self.calls = []

    def login(self):
        return SimpleNamespace(text=page("logs"))

    def close(self):
        self.closed = True

    def _get(self, url):
        if "/attribute/campaign/" in url:
            suffix = url.rsplit("/", 1)[-1]
            values = [{"appIds": [1113], "fieldValue": "11", "fieldName": "Account Example", "userId": [7], "parents": ["google"]}]
            if suffix == "adCampaign":
                values = [{"appIds": [1113], "fieldValue": "Campaign Example", "fieldName": "22", "title": ["11"], "userId": [7], "parents": ["google"]}]
            elif suffix == "adGroup":
                values = [{"appIds": [1113], "fieldValue": "33", "fieldName": "Group Example", "title": ["11"], "description": ["22"], "userId": [7], "parents": ["google"]}]
            return SimpleNamespace(json=lambda: {"aaData": values})
        if "/filter/" in url:
            key = url.rsplit("/", 1)[-1]
            if key == "local-event-name":
                values = [{"appId": 1113, "appIds": [1113, 222], "fieldValue": "10000", "fieldName": "local_event"},
                          {"appId": 222, "fieldValue": "40301", "fieldName": "local_event"}]
            elif key == "placement":
                values = [{"id": 12, "appId": 1113, "displayName": "Splash"}]
            elif key == "ad-unit":
                values = [{"appId": 1113, "fieldName": "314", "fieldValue": "sdk-unit", "title": "SDK Unit"}]
            else:
                values = [{"appId": 1113, "fieldValue": "1.0", "fieldName": "local_version"},
                          {"appId": 222, "fieldValue": "2.0", "fieldName": "local_version"}]
            return SimpleNamespace(json=lambda: values)
        kind = next((k for k, spec in REPORTS.items() if url.endswith(spec["path"])), "logs")
        return SimpleNamespace(text=page(kind))

    def report(self, kind, query):
        self.calls.append((kind, query.copy()))
        day = int(query["startDate"])
        if kind == "logs":
            return {"aaData": [{"eventId": 10000, "userPseudoId": "user-test", "eventTime": 1704067200000,
                                "clientTime": 1704067200000, "userType": 0,
                                "params": '{"message":"<img src=x onerror=alert(1)>"}'}], "iTotalRecords": 1}
        if kind == "ad":
            row = {"dateTime": day, "request": 100, "matched": 50, "impression": 20, "click": 2,
                   "estEarning": 1.5, "dau": 10, "userCount": 10}
            if "ad_union" in query["visibles"]:
                return {"aaData": [{**row, "dateTime": 0, "dau": 20}, {**row, "adUnionId": "12"}]}
            return {"aaData": [row]}
        if kind == "events":
            if not query.get("eventIds"):
                return {"aaData": []}
            row = {"eventDate": day, "userCount": 3, "eventCount": 6, "ecpm": 2000, "useTime": 30}
            if "event_id" in query["group"]:
                row["eventId"] = 10000
            return {"aaData": [row]}
        row = {"eventDate": day, "dau": 10, "dnu": 3, "revenue": 10, "adsCost": 5, "amount": 1,
               "nuERevenue": 4, "cumRevenue": 7, "adConversion": 5, "adShow": 100, "nuAdShow": 20,
               "retain": {"1": {"rate": 50, "innerRate": 25}}, "retainRevenue": {"3": 8}, "retainCost": {"3": 10}, "retainRoi": {"3": .4}}
        if "country" in query["group"]:
            return {"aaData": [{**row, "eventDate": 0, "dau": 14},
                               {**row, "country": "US", "dau": 7},
                               {**row, "country": "IN", "dau": 7, "revenue": 0}]}
        return {"aaData": [row]}


class NativeClient(FakeClient):
    """Two products, two countries, and explicit platform online/all totals."""

    def report(self, kind, query):
        if kind != "overview" or "userIds" not in query:
            return super().report(kind, query)
        self.calls.append((kind, query.copy()))
        records = []
        day = datetime.strptime(query["startDate"], "%Y%m%d")
        end = datetime.strptime(query["endDate"], "%Y%m%d")
        while day <= end:
            for product in (1113, 222):
                if query["productIds"] and product not in query["productIds"]:
                    continue
                for country in ("US", "IN"):
                    if query["countries"] and country not in query["countries"]:
                        continue
                    records.append(dict(eventDate=int(day.strftime("%Y%m%d")), productId=product, country=country,
                                        revenue=10 if product == 1113 else 2, adsCost=5, amount=1, dau=10, dnu=3,
                                        nuERevenue=4, adConversion=5, adShow=100, nuAdShow=20, ecpm=3000, nEcpm=1000,
                                        cumRevenue=7, ruRevenue=6, nuRevenue=2))
            day += timedelta(days=1)
        fields = {"event_date": "eventDate", "product_id": "productId", "country": "country"}
        groups = query["group"]
        buckets = defaultdict(list)
        for record in records:
            buckets[tuple(record.get(fields.get(g, g)) for g in groups)].append(record)

        def summary(items):
            summed = {k: sum(r[k] for r in items) for k in ("revenue", "adsCost", "amount", "dau", "dnu", "nuERevenue",
                      "adConversion", "adShow", "nuAdShow", "ecpm", "nEcpm", "cumRevenue", "ruRevenue", "nuRevenue")}
            return {**summed, "retain": {"1": {"rate": 55.172414, "innerRate": 15.517241}, "3": {"rate": 0, "innerRate": 0}},
                    "retainRevenue": {"3": 8}, "retainCost": {"3": 10}, "retainRoi": {"3": .4}, "lt": 1.23456, "ltv": .12345}
        details = []
        for key, items in buckets.items():
            row = summary(items)
            row.update({fields.get(g, g): v for g, v in zip(groups, key)})
            if "product_id" in groups:
                row["rowShow"] = "show" if row["productId"] == 1113 else "hide"
            details.append(row)
        if not groups:
            return {"aaData": [summary(records)] if records else []}
        if "product_id" in groups and details:
            totals = [{**summary(records), "rowShow": "total"},
                      {**summary([r for r in records if r["productId"] == 1113]), "rowShow": "onTotal"}]
        else:
            totals = [summary(records)] if len(details) > 1 else []
        return {"aaData": totals + details}
