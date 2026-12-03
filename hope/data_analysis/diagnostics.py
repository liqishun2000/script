"""Evidence around ordinary-interstitial opportunities, not invented failure callbacks."""

import itertools
import sqlite3
from collections import Counter

import pandas as pd

from .project import INTERSTITIAL_SCENES


def opportunity_evidence(connection, version, bounds, show_window_seconds=120):
    connection.row_factory = sqlite3.Row
    rows = [dict(row) for row in connection.execute("""
        SELECT row_no,user_id,app_id,version,event_id,event_ts,server_ts,scene,ad_type,unit_id,
               error_code,error_msg,type,type1,type2,time1,country,issues_json
        FROM events WHERE version=? AND event_ts IS NOT NULL AND
          (event_id BETWEEN '40101' AND '40609' OR
           event_id IN ('10001','100101','100103','100505','100506','100501','100301','100302'))
        ORDER BY app_id,user_id,event_ts,row_no
        """, [version])]
    connection.row_factory = None
    ordinary_units = {r["unit_id"] for r in rows if r["event_id"] == "40101" and r["ad_type"] == "1"
                      and r["scene"] in INTERSTITIAL_SCENES | {"52"} and r["unit_id"]}
    results, timeline = [], []
    for (_, user), group in itertools.groupby(rows, lambda r: (r["app_id"], r["user_id"])):
        events = list(group)
        triggers = [r for r in events if r["event_id"] == "40300" and r["ad_type"] == "1"
                    and r["scene"] in INTERSTITIAL_SCENES]
        for index, trigger in enumerate(triggers):
            if trigger["server_ts"] is None or not bounds[0] <= trigger["server_ts"] < bounds[1]:
                continue
            start = trigger["event_ts"]
            next_trigger = triggers[index + 1]["event_ts"] if index + 1 < len(triggers) else float("inf")
            end = min(start + show_window_seconds, next_trigger)
            window = [r for r in events if start <= r["event_ts"] < end and r["row_no"] != trigger["row_no"]]
            shows = [r for r in window if r["event_id"] == "40301" and r["scene"] == trigger["scene"] and r["ad_type"] == "1"]
            detail = next((r for r in window if r["event_id"] == "100505"), None) if trigger["scene"] == "7" else None
            # A scene-7 opportunity ends when navigation reaches day details. Subsequent
            # scene-52 preloads on that page must not become evidence for the earlier wait.
            wait_end = min(start + 10, detail["event_ts"] if detail else float("inf"), next_trigger)
            wait = [r for r in window if r["event_ts"] <= wait_end and r["unit_id"] in ordinary_units]
            errors = [r for r in wait if r["event_id"] in {"40202", "40406"}]
            no_fill = [r for r in errors if r["error_code"] == "3" and "no fill" in r["error_msg"].lower()]
            filled = [r for r in wait if r["event_id"] == "40201"]
            late = [r for r in window if r["event_id"] == "40201" and r["unit_id"] in ordinary_units
                    and 10 < r["event_ts"] - start <= 30]
            clock_ok = "client_server_clock_difference_over_24h" not in trigger["issues_json"]
            state = "shown_time_candidate" if len(shows) == 1 else "ambiguous_show_candidates" if shows else "no_show_observed_in_window"
            if not user or not clock_ok:
                state = "insufficient_identity_or_clock"
            delta = detail["event_ts"] - start if detail else None
            result = {"trigger_row": trigger["row_no"], "user_id": user, "version": version,
                      "scene": trigger["scene"], "country": trigger["country"], "state": state,
                      "show_rows": ",".join(str(r["row_no"]) for r in shows),
                      "show_delay_seconds": shows[0]["event_ts"] - start if len(shows) == 1 else None,
                      "load_errors_in_10s": len(errors), "no_fill_in_10s": bool(no_fill),
                      "fills_in_10s": len(filled), "late_fill_candidates_10_30s": len(late),
                      "detail_delay_seconds": delta,
                      "detail_after_about_10s": delta is not None and 9.5 <= delta <= 12,
                      "error_rows": ",".join(str(r["row_no"]) for r in errors),
                      "fill_rows": ",".join(str(r["row_no"]) for r in filled),
                      "detail_row": detail["row_no"] if detail else None,
                      "window_seconds": end - start}
            results.append(result)
            if trigger["scene"] == "7":
                for row in [trigger] + window:
                    if row["event_id"] not in {"40300", "40301", "40101", "40201", "40202", "40406", "40302", "40404", "100505"}:
                        continue
                    timeline.append({"trigger_row": trigger["row_no"], "row_no": row["row_no"],
                                     "delta_seconds": row["event_ts"] - start, "event_id": row["event_id"],
                                     "scene": row["scene"], "ad_type": row["ad_type"], "unit_id": row["unit_id"],
                                     "error_code": row["error_code"], "error_msg": row["error_msg"], "time1": row["time1"]})
    columns = ["trigger_row","user_id","version","scene","country","state","show_rows","show_delay_seconds",
               "load_errors_in_10s","no_fill_in_10s","fills_in_10s","late_fill_candidates_10_30s",
               "detail_delay_seconds","detail_after_about_10s","error_rows","fill_rows","detail_row","window_seconds"]
    ledger = pd.DataFrame(results, columns=columns)
    overview = []
    for scene, part in ledger.groupby("scene"):
        missing = part[part["state"] == "no_show_observed_in_window"]
        overview.append({"scene": scene, "triggers": len(part),
                         "shown_time_candidates": int((part["state"] == "shown_time_candidate").sum()),
                         "no_show_in_window": len(missing),
                         "missing_with_load_errors_10s": int((missing["load_errors_in_10s"] > 0).sum()),
                         "missing_with_no_fill_10s": int(missing["no_fill_in_10s"].sum()),
                         "missing_with_fill_10s": int((missing["fills_in_10s"] > 0).sum()),
                         "missing_with_late_fill_10_30s": int((missing["late_fill_candidates_10_30s"] > 0).sum()),
                         "missing_detail_after_10s": int(missing["detail_after_about_10s"].sum())})
    return ledger, pd.DataFrame(overview), pd.DataFrame(timeline)
