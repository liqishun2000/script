"""Read the team's multi-row Excel event definitions without losing parameter ownership."""

import re
import warnings
from pathlib import Path

import openpyxl

EVENT_PATTERN = re.compile(r"Mobi_\s*(\d+)", re.IGNORECASE)


def event_id(value):
    text = str(value or "").strip()
    match = EVENT_PATTERN.search(text)
    if match:
        return match.group(1)
    return text.removesuffix(".0") if re.fullmatch(r"\d+\.0", text) else text


def read_catalog(path):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    events, scenes = {}, {}
    try:
        for sheet in workbook:
            current = None
            if sheet.title == "广告场景":
                for row_no, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    if row[0] is not None and str(row[0]).isdigit():
                        scenes[str(row[0])] = {"name": str(row[1] or ""), "row": row_no}
                continue
            if sheet.title not in {"广告打点", "行为打点", "风控", "VPN监控"}:
                continue
            id_col = 1 if sheet.title == "行为打点" else 0
            for row_no, row in enumerate(sheet.iter_rows(values_only=True), 1):
                match = EVENT_PATTERN.search(str(row[id_col] or ""))
                if match:
                    eid = match.group(1)
                    current = events.setdefault(eid, {"name": "", "parameters": [], "sources": []})
                    current["name"] = str(row[id_col + 1] or current["name"])
                    current["sources"].append({"sheet": sheet.title, "row": row_no})
                if current is None:
                    continue
                parameter_col = 4 if sheet.title == "风控" else id_col + 2
                if len(row) > parameter_col and row[parameter_col] is not None:
                    parameter = str(row[parameter_col]).strip()
                    if parameter in {"参数", "参数含义"}:
                        current = None
                        continue
                    detail = " | ".join(str(x) for x in row[parameter_col + 1:] if x is not None)
                    current["parameters"].append({"parameter": parameter, "description": detail, "row": row_no})
    finally:
        workbook.close()
    return {"source": str(Path(path).resolve()), "events": events, "scenes": scenes}
