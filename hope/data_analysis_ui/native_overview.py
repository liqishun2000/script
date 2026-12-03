"""Main columns and row visibility verified against Local Overview Report."""

from hope.data_analysis.platform import PlatformError
from hope.data_analysis.toolkit_support import ratio


KIND = "overview_original"
DIMENSIONS = [
    ("event_date", "eventDate", "Date"), ("product_id", "productId", "App"),
    ("platform", "platform", "System"), ("country", "country", "Country"),
    ("app_version_name", "appVersionName", "Version"), ("brand", "brand", "Brand"),
    ("device_category", "deviceCategory", "Device"), ("user_id", "userId", "Buyer"),
    ("source", "source", "Source"), ("account_id", "accountId", "Account"),
    ("campaign_id", "campaignId2", "Campaign"), ("ad_group_id", "adGroupId2", "AdGroup"),
    ("channel", "channel", "Channel"),
]


def metric(key, label, digits=2, formula="", *, percent=False, visible=True, event=False):
    return dict(key=key, label=label, digits=digits, formula=formula or key,
                format="percent" if percent else "decimal", visible=visible, event=event)


MAIN = [
    metric("dau", "DAU", 0), metric("dnu", "DNU", 0),
    metric("revenue", "Revenue"), metric("nuERevenue", "DNU Revenue"),
    metric("calc_event_revenue", "Event Revenue", formula="ecpm / 1000", visible=False, event=True),
    metric("calc_event_dnu_revenue", "Event DNU Revenue", formula="nEcpm / 1000", visible=False, event=True),
    metric("cumRevenue", "CUM Revenue"), metric("dataCost", "Recharge Cost", visible=False),
    metric("amount", "Withdraw Cost", visible=False), metric("adsCost", "Cost"),
    metric("adConversion", "CDNU", 0), metric("calc_cpi", "CPI", 3, "adsCost / adConversion"),
    metric("calc_dnu_cpi", "DNU CPI", 3, "adsCost / dnu"),
    metric("calc_profit", "Profit", formula="revenue - adsCost - amount"),
    metric("calc_roas", "ROAS", formula="revenue / (adsCost + amount)", percent=True),
    metric("calc_event_roas", "E ROAS", formula="ecpm / 1000 / (adsCost + amount)", percent=True, visible=False, event=True),
    metric("calc_cum_roi", "CUM ROI", formula="cumRevenue / (adsCost + amount)", percent=True),
    metric("calc_roi_d0", "ROI D0", formula="nuERevenue / (adsCost + amount)", percent=True),
    metric("calc_event_roi_d0", "E ROI D0", formula="nEcpm / 1000 / (adsCost + amount)", percent=True, visible=False, event=True),
    metric("calc_roi_d3", "ROI D3", formula="明细 retainRoi[3]；总计 retainRevenue[3] / retainCost[3]", percent=True),
    metric("calc_roi_d7", "ROI D7", formula="明细 retainRoi[7]；总计 retainRevenue[7] / retainCost[7]", percent=True),
    metric("calc_aipu", "AIPU", formula="adShow / dau"),
    metric("calc_aipu_d0", "AIPU D0", formula="nuAdShow / dnu"),
    *[metric(f"calc_rr_d{d}", f"RR D{d}", formula=f"retain[{d}].rate / 100", percent=True) for d in (1, 3, 7)],
    *[metric(f"calc_in_rr_d{d}", f"IN-RR D{d}", formula=f"retain[{d}].innerRate / 100", percent=True) for d in (1, 3, 7)],
    metric("calc_darpu", "DARPU", 4, "revenue / dau"),
    metric("calc_rau_darpu", "RAU DARPU", 4, "ruRevenue / (dau - dnu)", visible=False),
    metric("calc_arpu_d0", "ARPU D0", 4, "nuERevenue / dnu"),
    metric("calc_dnu_ecpm", "DNU ECPM", formula="nuRevenue * 1000 / nuAdShow", visible=False),
    metric("calc_ecpm", "ECPM", formula="revenue * 1000 / adShow"),
    metric("calc_ecpm_d0", "ECPM D0", formula="nuERevenue * 1000 / nuAdShow"),
    metric("calc_ecpm_cpi_ratio_d0", "ECPM CPI Ratio D0", 0, "ECPM D0 / DNU CPI"),
    metric("lt", "LT", 3), metric("ltv", "LTV", 3),
]


def extra_metrics(row, cost):
    rau = None if row.get("dau") is None or row.get("dnu") is None else row["dau"] - row["dnu"]
    event_revenue, event_dnu = ratio(row.get("ecpm"), 1000), ratio(row.get("nEcpm"), 1000)
    ecpm_d0, dnu_cpi = ratio(row.get("nuERevenue"), row.get("nuAdShow"), 1000), ratio(row.get("adsCost"), row.get("dnu"))
    values = dict(calc_event_revenue=event_revenue, calc_event_dnu_revenue=event_dnu,
                  calc_event_roas=ratio(event_revenue, cost), calc_event_roi_d0=ratio(event_dnu, cost),
                  calc_darpu=ratio(row.get("revenue"), row.get("dau")), calc_rau_darpu=ratio(row.get("ruRevenue"), rau),
                  calc_dnu_ecpm=ratio(row.get("nuRevenue"), row.get("nuAdShow"), 1000), calc_ecpm_d0=ecpm_d0,
                  calc_ecpm_cpi_ratio_d0=ratio(ecpm_d0, dnu_cpi))
    # The platform's ECPM/CPI helper explicitly requires positive inputs.
    if any(not isinstance(row.get(k), (int, float)) or row[k] <= 0 for k in ("nuERevenue", "nuAdShow", "adsCost", "dnu")):
        values["calc_ecpm_cpi_ratio_d0"] = None
    return values


def columns(rows, groups):
    result = [dict(key=key, label=label, format="auto", visible=group in groups, formula=key)
              for group, key, label in DIMENSIONS]
    result.extend(dict(c) for c in MAIN)
    known = {c["key"] for c in result}
    result.extend(dict(key=k, label=k, format="auto", visible=False, formula=k)
                  for k in dict.fromkeys(k for r in rows for k in r) if k not in known)
    return result


def aggregate(row, groups):
    if row.get("rowShow") in ("total", "onTotal") or row.get("total") is True:
        return True
    if row.get("rowShow") in ("show", "hide"):
        return False
    fields = {group: key for group, key, _ in DIMENSIONS}
    for group in groups:
        key = fields[group]
        if group in ("event_date", "product_id"):
            if row.get(key) not in (None, "", 0, "0", "Total", "total"):
                return False
        elif key in row or (group == "campaign_id" and "campaignId" in row) or (group == "ad_group_id" and "adGroupId" in row):
            # An unknown country/version is still a legitimate detail bucket.
            return False
    return True


def view(rows, groups, row_view="online"):
    """Use the platform's actual online/all totals, never sum grouped UVs."""
    wanted = "onTotal" if row_view == "online" else "total"
    has_marked_totals = any(r.get("rowShow") in ("total", "onTotal") for r in rows)
    allowed = (None, "", "show", "hide") if row_view == "all" else (None, "", "show")
    details, totals = [], []
    for row in rows:
        if aggregate(row, groups):
            if row.get("rowShow") == wanted or (not has_marked_totals and row.get("rowShow") in allowed):
                totals.append(row)
        elif row.get("rowShow") in allowed:
            details.append(row)
    if len(totals) > 1:
        raise PlatformError("Ambiguous overview totals for the selected row view.")
    return details, totals[0] if totals else None


METRIC_DEFINITIONS = {"overview." + c["key"]: {"formula": c["formula"], "unit": "ratio" if c["format"] == "percent" else "platform unit"} for c in MAIN}
