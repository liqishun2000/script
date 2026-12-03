"""Resumable page capture. Only a verified adapter may assert exhaustion."""

import gzip
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class IncompleteCollection(RuntimeError):
    pass


@dataclass
class Page:
    records: list[dict]
    next_cursor: Any = None
    total: int | None = None
    exhausted: bool = False
    exhaustion_evidence: str = ""


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def collect(fetch_page, directory, scope, page_size=5000, progress=None):
    """fetch_page(cursor, page_size) must honor the entire declared query scope."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "manifest.json"
    identity = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    manifest = {"scope": scope, "scope_hash": identity, "complete": False, "pages": [], "records": 0,
                "next_cursor": None, "expected_total": None, "page_size": page_size}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest["scope_hash"] != identity or manifest["page_size"] != page_size:
            raise IncompleteCollection("The query scope changed. Use a different data directory.")
        for page in manifest["pages"]:
            path = directory / page["file"]
            if path.parent.resolve() != directory.resolve():
                raise IncompleteCollection("Invalid page path in manifest.")
            if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != page["sha256"]:
                raise IncompleteCollection("A saved page is missing or changed; resume cannot be trusted.")
        if manifest["complete"]:
            return manifest
    fingerprints = {p["records_hash"] for p in manifest["pages"]}
    seen_cursors = {json.dumps(p["cursor"], sort_keys=True) for p in manifest["pages"]}
    try:
        while True:
            cursor = manifest["next_cursor"]
            if json.dumps(cursor, sort_keys=True) in seen_cursors:
                raise IncompleteCollection("The query cursor repeated; pagination may not be supported.")
            page = fetch_page(cursor, page_size)
            if not isinstance(page, Page) or not isinstance(page.records, list) or any(not isinstance(r,dict) for r in page.records):
                raise IncompleteCollection("Unexpected log-page schema.")
            if page.total is not None:
                if page.total < 0:
                    raise IncompleteCollection("Invalid total count.")
                if manifest["expected_total"] is not None and manifest["expected_total"] != page.total:
                    raise IncompleteCollection("Total count changed during capture; a stable snapshot is required.")
                manifest["expected_total"] = page.total
            raw_hash = hashlib.sha256(json.dumps(page.records, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            if page.records and raw_hash in fingerprints:
                raise IncompleteCollection("The server returned the same page again; collection is incomplete.")
            if not page.exhausted and (page.next_cursor is None or not page.records):
                raise IncompleteCollection("No verified end condition or usable continuation was returned.")
            if page.exhausted and not page.exhaustion_evidence:
                raise IncompleteCollection("Exhaustion requires evidence from the real query contract.")
            new_total = manifest["records"] + len(page.records)
            expected = manifest["expected_total"]
            if expected is not None and (new_total > expected or page.exhausted and new_total != expected):
                raise IncompleteCollection("Fetched count does not match the authoritative total.")
            filename = f"page-{len(manifest['pages']):05d}.jsonl.gz"
            destination = directory / filename
            temporary = destination.with_suffix(".tmp")
            with gzip.open(temporary, "wt", encoding="utf-8") as stream:
                for record in page.records:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            temporary.replace(destination)
            manifest["pages"].append({"file": filename, "cursor": cursor, "rows": len(page.records),
                                      "records_hash": raw_hash, "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()})
            manifest["records"] = new_total
            manifest["next_cursor"] = page.next_cursor
            manifest["complete"] = page.exhausted
            manifest["completion_evidence"] = page.exhaustion_evidence
            manifest.pop("error", None)
            write_json(manifest_path, manifest)
            if progress:
                progress(manifest["records"], len(manifest["pages"]))
            if page.exhausted:
                return manifest
            fingerprints.add(raw_hash)
            seen_cursors.add(json.dumps(cursor, sort_keys=True))
    except Exception as exc:
        manifest["complete"] = False
        manifest["error"] = type(exc).__name__
        write_json(manifest_path, manifest)
        raise


def verify_inputs(directory):
    directory = Path(directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    identity = hashlib.sha256(json.dumps(manifest["scope"], sort_keys=True).encode()).hexdigest()
    if manifest.get("scope_hash") != identity:
        raise IncompleteCollection("The manifest scope checksum does not match.")
    if sum(page["rows"] for page in manifest["pages"]) != manifest["records"]:
        raise IncompleteCollection("The manifest page counts do not match its record count.")
    if manifest.get("complete") and (not manifest.get("completion_evidence") or
                                    manifest.get("expected_total") not in {None, manifest["records"]}):
        raise IncompleteCollection("The manifest does not establish complete collection.")
    paths = []
    for page in manifest["pages"]:
        path = directory / page["file"]
        if path.parent.resolve() != directory.resolve():
            raise IncompleteCollection("Invalid page path in manifest.")
        if hashlib.sha256(path.read_bytes()).hexdigest() != page["sha256"]:
            raise IncompleteCollection("Input page checksum mismatch.")
        paths.append(path)
    return paths, manifest
