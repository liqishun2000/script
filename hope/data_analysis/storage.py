"""Lossless imports with separate server-day and client-ordering timestamps."""

import gzip
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .catalog import event_id
from .project import AD_EVENTS

COLUMNS = (
    "source", "source_row", "record_id", "event_id", "user_id", "app_id", "package", "version",
    "os_version", "country", "server_time", "client_time", "server_ts", "client_ts", "event_ts",
    "unit_id", "ad_type", "scene", "business_scene", "aggregation", "platform", "type", "type1",
    "type2", "time1", "error_code", "error_msg", "ad_instance_id", "params_json", "raw_json", "issues_json",
)


def key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def lookup(mapping, *names):
    for name in names:
        value = mapping.get(key(name))
        if value is not None and value != "":
            return value
    return None


def text(value):
    if value is None or value == "/":
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_time(value, utc_offset=-8):
    if value is None or value == "":
        return None
    tz = timezone(timedelta(hours=utc_offset))
    if isinstance(value, (int, float)) or re.fullmatch(r"\d{10}|\d{13}", str(value)):
        stamp = float(value)
        return stamp / 1000 if stamp > 100_000_000_000 else stamp
    candidate = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        dt = None
        for pattern in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f", "%Y%m%d%H%M%S"):
            try:
                dt = datetime.strptime(candidate, pattern)
                break
            except ValueError:
                pass
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.timestamp()


def day_bounds(date, utc_offset=-8):
    start = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone(timedelta(hours=utc_offset)))
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def normalize(record, source="", source_row=0, utc_offset=-8):
    if not isinstance(record, dict):
        raise ValueError("Each log record must be an object.")
    original = record
    record = record.get("record", record)
    if not isinstance(record, dict):
        raise ValueError("The record envelope must contain an object.")
    fields = {key(k): v for k, v in record.items()}
    params, issues = {}, []
    for name in ("params", "parameters", "eventParams", "eventParam", "properties", "eventValue"):
        raw = fields.get(key(name))
        if raw is None or raw == "":
            continue
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                issues.append(f"invalid_{name}_json")
                continue
        if isinstance(raw, dict):
            params.update(raw)
        elif isinstance(raw, list) and all(isinstance(x, dict) and "key" in x for x in raw):
            params.update({x["key"]: x.get("value") for x in raw})
        else:
            issues.append(f"unsupported_{name}_shape")
    merged = fields | {key(k): v for k, v in params.items()}
    eid = event_id(lookup(fields, "event_id", "eventId", "eventName"))
    if not eid:
        issues.append("missing_event_id")
    server = lookup(fields, "server_time", "eventTime", "dateTime", "serverTime", "createTime")
    client = lookup(fields, "client_time", "clientTime")
    server_ts, client_ts = parse_time(server, utc_offset), parse_time(client, utc_offset)
    if server_ts is None:
        issues.append("missing_or_invalid_server_time")
    if client_ts is None:
        issues.append("missing_or_invalid_client_time")
    if server_ts is not None and client_ts is not None and abs(server_ts - client_ts) > 86400:
        issues.append("client_server_clock_difference_over_24h")
    user_id = text(lookup(fields, "user_id", "userPseudoId", "userId", "uid"))
    if not user_id:
        issues.append("missing_user_id")
    scene = text(lookup(merged, "scene"))
    get = lambda *names: text(lookup(merged, *names))
    return dict(zip(COLUMNS, (
        source, source_row, text(lookup(fields, "record_id", "logId", "id")), eid, user_id,
        text(lookup(fields, "app_id", "appId", "app")),
        text(lookup(fields, "package", "appPackageName", "appPackage", "packageName")),
        text(lookup(fields, "version", "appVersionName", "appVersion", "versionName")),
        text(lookup(fields, "os_version", "osVersionName", "osVersion")), text(lookup(fields, "country", "countryName")),
        text(server), text(client), server_ts, client_ts, client_ts if client_ts is not None else server_ts,
        get("unit_id", "unitId"), get("ad_type", "adType"), scene if eid in AD_EVENTS else "",
        scene if eid not in AD_EVENTS else "", get("type1") if eid in AD_EVENTS else "",
        get("platform", "ad_platform"), get("type"), get("type1"), get("type2"), get("time1"),
        get("error_code", "errorCode"), get("error_msg", "errorMsg"),
        # Only an explicitly verified ad-instance field can establish a strong link.
        get("ad_instance_id"), json.dumps(params, ensure_ascii=False),
        json.dumps(original, ensure_ascii=False, sort_keys=True), json.dumps(issues),
    )))


def iter_records(path):
    path = Path(path)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig") as stream:
        if path.suffix == ".json":
            value = json.load(stream)
            if not isinstance(value, list):
                raise ValueError("JSON imports must contain an array; use JSONL for streaming records.")
            yield from enumerate(value, 1)
        else:
            for line_no, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        yield line_no, json.loads(line)
                    except ValueError as exc:
                        raise ValueError(f"Invalid JSONL at line {line_no} in {path.name}") from exc


def import_logs(paths, database, utc_offset=-8):
    """Rebuild a disposable analysis database; raw inputs always remain untouched."""
    database = Path(database)
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    try:
        connection.execute("DROP TABLE IF EXISTS events")
        schema = ", ".join(f'"{c}" {"REAL" if c.endswith("_ts") else "INTEGER" if c == "source_row" else "TEXT"}' for c in COLUMNS)
        connection.execute(f"CREATE TABLE events (row_no INTEGER PRIMARY KEY, {schema})")
        sql = f'INSERT INTO events ({", ".join(chr(34) + c + chr(34) for c in COLUMNS)}) VALUES ({", ".join("?" for _ in COLUMNS)})'
        total = 0
        # Preserve identical events: eventId is an event TYPE, not a record identity.
        for path in dict.fromkeys(Path(p).resolve() for p in paths):
            batch = []
            for line_no, record in iter_records(path):
                value = normalize(record, str(path), line_no, utc_offset)
                batch.append(tuple(value[c] for c in COLUMNS))
                total += 1
                if len(batch) >= 2000:
                    connection.executemany(sql, batch)
                    batch.clear()
            if batch:
                connection.executemany(sql, batch)
        connection.execute("CREATE INDEX event_type ON events(event_id)")
        connection.execute("CREATE INDEX user_time ON events(user_id, event_ts)")
        connection.execute("CREATE INDEX server_time ON events(server_ts)")
        connection.commit()
        return total
    finally:
        connection.close()
