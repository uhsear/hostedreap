#!/usr/bin/env python3
"""hostedreap - delete hosted feature layer rows that no longer exist in your source.

The Append REST operation has no delete semantics: `upsert` inserts and updates,
`skipDeletes` only honours delete records already carried inside a sync/PBF payload,
and nothing in the parameter list infers "this row vanished from the source".
So after an upsert-append your hosted layer keeps every row the source dropped.

This tool does the delete half only. It never adds and never updates - keep using
`FeatureLayer.append(upsert=True, upsert_matching_field=...)` for that.

It also refuses to run when truncate-and-reload is the better answer, and prints
that two-line alternative instead.

Everything network-facing routes through one function (`_HTTP`), and every decision
(diff, chunking, refusals) is a pure function over plain lists and dicts, so
`--self-test` runs fully offline with no credentials.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

__version__ = "1.0.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 3

ARCGIS_MISSING = (
    "The 'arcgis' package is not importable by this interpreter.\n"
    "Either export a token instead (no arcgis package needed):\n"
    "    set ARCGIS_TOKEN=<token>      # Windows\n"
    "    export ARCGIS_TOKEN=<token>   # POSIX\n"
    "or re-run with the ArcGIS Pro interpreter, which ships it:\n"
    r'    "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" hostedreap.py ...'
)


# --------------------------------------------------------------------------------------
# The single network seam. --self-test replaces this module global; nothing else does I/O.
# --------------------------------------------------------------------------------------

def http_json(url, params=None, method="GET", timeout=180, retries=3):
    """POST/GET form-encoded params, return parsed JSON. The only socket in this file."""
    body = urllib.parse.urlencode(dict(params or {}), doseq=True)
    last = None
    for attempt in range(1, retries + 1):
        try:
            if method.upper() == "GET":
                sep = "&" if "?" in url else "?"
                req = urllib.request.Request(url + sep + body, method="GET")
            else:
                req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST")
            req.add_header("User-Agent", "hostedreap/" + __version__)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - retry anything transient
            last = exc
            if attempt == retries:
                break
            time.sleep(2 * attempt)
    raise RuntimeError("HTTP call failed after %d attempt(s): %s (%s)" % (retries, url, last))


_HTTP = http_json


def call(url, params=None, method="GET", token=None):
    """Every REST call in this tool goes through here. Never logs params (they hold the token)."""
    payload = dict(params or {})
    if token:
        payload["token"] = token
    payload.setdefault("f", "json")
    resp = _HTTP(url, payload, method)
    if isinstance(resp, dict) and "error" in resp:
        err = resp.get("error") or {}
        raise RuntimeError(
            "ArcGIS REST error %s: %s %s"
            % (err.get("code"), err.get("message") or err.get("description"), err.get("details") or "")
        )
    return resp


# --------------------------------------------------------------------------------------
# Pure helpers - no I/O, no globals. These are what --self-test actually pins down.
# --------------------------------------------------------------------------------------

def chunk_iter(values, chunk_size):
    """Yield successive chunk_size-length slices. Keeps a single request under the size limit."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    for i in range(0, len(values), chunk_size):
        yield values[i:i + chunk_size]


def oid_windows(min_oid, max_oid, size):
    """(low, high] windows covering min_oid..max_oid inclusive.

    Walking OID ranges beats resultOffset paging (which drifts and repeats on large
    layers) and beats a single where=1=1 sweep (which times out).
    """
    if size < 1:
        raise ValueError("size must be >= 1")
    if min_oid is None or max_oid is None or max_oid < min_oid:
        return []
    out = []
    low = min_oid - 1
    while low < max_oid:
        high = min(low + size, max_oid)
        out.append((low, high))
        low = high
    return out


def split_window(low, high):
    """Halve a (low, high] window. Raises when it can no longer be split."""
    if high - low < 2:
        raise ValueError("cannot split window (%s, %s]: already a single OID" % (low, high))
    mid = low + (high - low) // 2
    return [(low, mid), (mid, high)]


def norm_key(value, case_insensitive=False):
    """Normalise a join key. None for null/blank.

    Layers hand back ints and floats where a CSV hands back strings; comparing raw
    values deletes every row whose key is numeric on one side. 5, 5.0, "5.0" and " 5 "
    are all the same key here.

    The string case matters most: an Esri Double read back through /query is 5.0, and
    the same id exported to CSV is the text "5.0". Collapsing only the float would
    still nominate every such row for deletion.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, float):
        text = str(int(value)) if value.is_integer() else repr(value)
    elif isinstance(value, int):
        text = str(value)
    else:
        text = str(value)
    text = text.strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+\.\d+", text):
        # deliberately narrow: "A5.0", "1.2.3" and "007" stay literal, only a pure
        # decimal folds onto the float form. Idempotent for the float branch above.
        number = float(text)
        text = str(int(number)) if number.is_integer() else repr(number)
    return text.casefold() if case_insensitive else text


def build_delete_plan(layer_pairs, source_keys, oid_field="OBJECTID", key_field="KEY",
                      case_insensitive=False):
    """Rows present in the layer but absent from the source. Pure set difference, plus bookkeeping."""
    src = set()
    for key in source_keys:
        norm = norm_key(key, case_insensitive)
        if norm is not None:
            src.add(norm)

    delete_oids, null_key_oids, seen = [], [], set()
    matched = 0
    for row in layer_pairs:
        oid = row.get(oid_field)
        if oid is None:
            continue
        oid = int(oid)
        key = norm_key(row.get(key_field), case_insensitive)
        if key is None:
            null_key_oids.append(oid)
            continue
        seen.add(key)
        if key in src:
            matched += 1
        else:
            delete_oids.append(oid)

    return {
        "oid_field": oid_field,
        "key_field": key_field,
        "layer_rows": len(layer_pairs),
        "source_keys": len(src),
        "matched": matched,
        "delete_oids": sorted(delete_oids),
        "null_key_oids": sorted(null_key_oids),
        "missing_from_layer": sorted(src - seen),
    }


def matchable_rows(plan):
    """Layer rows that could actually be deleted - null-key rows never can be."""
    return (plan.get("layer_rows") or 0) - len(plan.get("null_key_oids") or [])


def delete_fraction(plan):
    """Share of the MATCHABLE rows this diff would delete.

    Null-key rows are excluded from the denominator: they are quarantined, never
    deletable, and counting them dilutes the one guard whose job is "not more than X%".
    """
    rows = matchable_rows(plan)
    if rows <= 0:
        return 0.0
    return len(plan.get("delete_oids") or []) / float(rows)


def is_easy_case(props, easy_case_max_rows):
    """True when plain truncate-and-reload is strictly simpler and loses nothing."""
    if not props.get("supportsTruncate"):
        return False
    if props.get("syncEnabled") or props.get("isView"):
        return False
    if props.get("hasAttachments"):
        return False
    if props.get("relationships"):
        return False
    return int(props.get("rowCount") or 0) <= int(easy_case_max_rows)


TRUNCATE_ALTERNATIVE = (
    "    layer.manager.truncate()\n"
    "    layer.append(item_id=<uploaded item>, upload_format='filegdb', "
    "source_table_name=<name>)"
)


def refusal_reasons(props, plan, max_delete_fraction=0.20, easy_case_max_rows=50000,
                    ignore_easy_case=False, allow_null_keys=False):
    """Every reason to stop, as plain strings. Empty list means proceed."""
    reasons = []

    if plan.get("source_keys", 0) == 0:
        reasons.append(
            "Source produced 0 usable keys. That would delete every row in the layer. "
            "Check --source / --source-field before re-running."
        )

    fraction = delete_fraction(plan)
    if fraction > max_delete_fraction:
        reasons.append(
            "Diff would delete %d of %d matchable rows (%.1f%%), over the "
            "--max-delete-fraction limit of %.1f%%. Raise the limit deliberately if the "
            "source really shrank."
            % (len(plan["delete_oids"]), matchable_rows(plan), fraction * 100.0,
               max_delete_fraction * 100.0)
        )

    nulls = plan.get("null_key_oids") or []
    if nulls and not allow_null_keys:
        reasons.append(
            "%d layer row(s) have a null/blank '%s' and cannot be matched to the source "
            "(OIDs %s%s). They are excluded from the delete set. Pass --allow-null-keys to "
            "proceed anyway." % (len(nulls), plan.get("key_field"),
                                 ", ".join(str(o) for o in nulls[:10]),
                                 ", ..." if len(nulls) > 10 else "")
        )

    if not ignore_easy_case and is_easy_case(props, easy_case_max_rows):
        reasons.append(
            "This layer is the easy case: %s rows, truncate supported, no attachments, no "
            "relationships, no sync. Diff-delete buys you nothing here - truncate and reload "
            "instead, it is one atomic step:\n%s\nPass --ignore-easy-case if you are keeping "
            "OBJECTIDs or editor tracking on purpose."
            % (props.get("rowCount"), TRUNCATE_ALTERNATIVE)
        )

    return reasons


def sync_teardown_plan(props, replicas, allow_unregister):
    """(steps, refusals) for a sync-enabled service. Bulk deletes bloat the delta tables."""
    steps, refusals = [], []
    if not props.get("syncEnabled"):
        return steps, refusals
    if replicas:
        if not allow_unregister:
            refusals.append(
                "Layer is sync-enabled with %d registered replica(s). A bulk delete against it "
                "will bloat the delta tables and can fail mid-run. Re-run with "
                "--unregister-replicas to unregister them first - that breaks every offline map "
                "already checked out - or disable sync yourself." % len(replicas)
            )
            return steps, refusals
        steps.append("unregister_replicas")
    steps.append("disable_sync")
    return steps, refusals


def summarize_delete_results(chunk_oids, response):
    """(deleted, failed, errors) for one delete chunk.

    An empty results list is a FULL-CHUNK FAILURE, not a success. So is an OID the
    server silently omitted. Counting either as deleted is how a sync job reports
    'done' while the rows are still there.
    """
    errors = []
    if not isinstance(response, dict):
        return [], list(chunk_oids), ["non-dict response: %r" % (response,)]
    if "error" in response:
        err = response.get("error") or {}
        return [], list(chunk_oids), ["chunk error %s: %s" % (err.get("code"), err.get("message"))]

    results = response.get("deleteResults")
    if not results:
        return [], list(chunk_oids), ["chunk returned no deleteResults"]

    ok, seen = [], set()
    by_oid = {}
    for item in results:
        if not isinstance(item, dict):
            continue
        oid = item.get("objectId")
        if oid is None:
            continue
        by_oid[int(oid)] = item

    for oid in chunk_oids:
        item = by_oid.get(int(oid))
        if item is None:
            errors.append("OID %s missing from deleteResults" % oid)
            continue
        seen.add(int(oid))
        if item.get("success"):
            ok.append(int(oid))
        else:
            err = item.get("error") or {}
            errors.append("OID %s failed: code=%s %s" % (oid, err.get("code"), err.get("description")))

    failed = [int(o) for o in chunk_oids if int(o) not in set(ok)]
    return ok, failed, errors


def service_url_from_layer(layer_url):
    url = layer_url.rstrip("/")
    head, sep, tail = url.rpartition("/")
    return head if sep and tail.isdigit() else url


def admin_service_url(service_url):
    if "/rest/services/" not in service_url:
        raise ValueError("cannot derive admin URL from %r (no /rest/services/ segment)" % service_url)
    return service_url.replace("/rest/services/", "/rest/admin/services/", 1)


def read_source_keys(path, field=None):
    """Read keys from .csv (needs --source-field), .json (list of scalars or dicts), or one-per-line."""
    lower = path.lower()
    if lower.endswith(".csv"):
        if not field:
            raise ValueError("--source-field is required for a CSV source")
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None or field not in reader.fieldnames:
                raise ValueError("column %r not in CSV header %r" % (field, reader.fieldnames))
            return [row.get(field) for row in reader]
    if lower.endswith(".json"):
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            data = data.get("features", data.get("keys", []))
        if not isinstance(data, list):
            raise ValueError("JSON source must be a list (or {'keys': [...]})")
        out = []
        for entry in data:
            if isinstance(entry, dict):
                if not field:
                    raise ValueError("--source-field is required for a JSON list of objects")
                out.append(entry.get("attributes", entry).get(field))
            else:
                out.append(entry)
        return out
    with open(path, "r", encoding="utf-8") as handle:
        return [line.strip() for line in handle if line.strip()]


def load_progress(progress_path):
    """OIDs already confirmed deleted by an earlier run. Missing file means none."""
    done = set()
    if not progress_path or not os.path.exists(progress_path):
        return done
    with open(progress_path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                done.update(int(o) for o in json.loads(line).get("deleted", []))
            except (ValueError, AttributeError):
                continue
    return done


def append_progress(progress_path, oids):
    if not progress_path or not oids:
        return
    with open(progress_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"deleted": [int(o) for o in oids],
                                 "at": datetime.now().isoformat(timespec="seconds")}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write_backup(path, payload, expected=None):
    """Atomic write + read-back verify. Returns feature count. Raises if the backup is not real.

    `expected` is the caller's independent count (rows scheduled for deletion). A backup
    holding fewer rows than the delete set is not a backup, so it raises rather than
    letting the delete proceed.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    with open(path, "r", encoding="utf-8") as handle:
        back = json.load(handle)
    written = len(payload.get("features") or [])
    actual = len(back.get("features") or [])
    want = written if expected is None else expected
    if actual != want:
        raise RuntimeError("backup holds %d row(s) but %d were scheduled for deletion" % (actual, want))
    return actual


# --------------------------------------------------------------------------------------
# REST layer - thin wrappers over call()
# --------------------------------------------------------------------------------------

def fetch_layer_props(layer_url, token):
    props = call(layer_url, {}, "GET", token)
    if not isinstance(props, dict):
        raise RuntimeError("layer metadata was not a JSON object")
    return props


def fetch_row_count(layer_url, token, where="1=1"):
    resp = call(layer_url + "/query", {"where": where, "returnCountOnly": "true"}, "GET", token)
    return int(resp.get("count") or 0)


def fetch_oid_bounds(layer_url, oid_field, token):
    stats = [
        {"statisticType": "MIN", "onStatisticField": oid_field, "outStatisticFieldName": "MIN_OID"},
        {"statisticType": "MAX", "onStatisticField": oid_field, "outStatisticFieldName": "MAX_OID"},
    ]
    resp = call(layer_url + "/query",
                {"where": "1=1", "outStatistics": json.dumps(stats), "returnGeometry": "false"},
                "GET", token)
    features = resp.get("features") or []
    if not features:
        return None, None
    attrs = features[0].get("attributes") or {}
    lo, hi = attrs.get("MIN_OID"), attrs.get("MAX_OID")
    return (None, None) if lo is None or hi is None else (int(lo), int(hi))


def _query_window(layer_url, oid_field, key_field, token, low, high, page_size, depth=0):
    where = "%s > %d AND %s <= %d" % (oid_field, low, oid_field, high)
    resp = call(layer_url + "/query",
                {"where": where, "outFields": "%s,%s" % (oid_field, key_field),
                 "returnGeometry": "false", "resultRecordCount": page_size,
                 "orderByFields": oid_field},
                "GET", token)
    features = resp.get("features") or []
    if resp.get("exceededTransferLimit") and high - low > 1:
        if depth > 24:
            raise RuntimeError("window (%d, %d] still truncated after 24 splits" % (low, high))
        out = []
        for sub_low, sub_high in split_window(low, high):
            out.extend(_query_window(layer_url, oid_field, key_field, token,
                                     sub_low, sub_high, page_size, depth + 1))
        return out
    return [dict(feat.get("attributes") or {}) for feat in features]


def fetch_key_pairs(layer_url, oid_field, key_field, token, page_size, expected_count, log=print):
    """Page (oid, key) out of the layer by OID window, then reconcile against the row count.

    maxRecordCount lies: some layers truncate without setting exceededTransferLimit.
    The final count reconciliation is what actually makes a delete diff trustworthy.
    """
    low_bound, high_bound = fetch_oid_bounds(layer_url, oid_field, token)
    windows = oid_windows(low_bound, high_bound, page_size)
    pairs = []
    for index, (low, high) in enumerate(windows, start=1):
        pairs.extend(_query_window(layer_url, oid_field, key_field, token, low, high, page_size))
        if index % 25 == 0 or index == len(windows):
            log("  read window %d/%d - %d rows so far" % (index, len(windows), len(pairs)))
    if len(pairs) != expected_count:
        raise RuntimeError(
            "read %d rows but the layer reports %d. Either the layer is being edited right now "
            "or a page was silently truncated - refusing to diff against an incomplete read."
            % (len(pairs), expected_count))
    return pairs


def fetch_full_rows(layer_url, oid_field, token, oids, chunk_size):
    """Full attributes + geometry for the doomed rows. This is the backup."""
    out = []
    for chunk in chunk_iter(list(oids), chunk_size):
        resp = call(layer_url + "/query",
                    {"objectIds": ",".join(str(int(o)) for o in chunk),
                     "outFields": "*", "returnGeometry": "true"}, "GET", token)
        out.extend(resp.get("features") or [])
    return out


def delete_oids(layer_url, token, oids, chunk_size, progress_path=None, log=print):
    deleted, failed, errors = [], [], []
    chunks = list(chunk_iter(list(oids), chunk_size))  # materialised so a bad size raises here
    for index, chunk in enumerate(chunks, start=1):
        resp = call(layer_url + "/deleteFeatures",
                    {"objectIds": ",".join(str(int(o)) for o in chunk),
                     "rollbackOnFailure": "true"}, "POST", token)
        ok, bad, errs = summarize_delete_results(chunk, resp)
        deleted.extend(ok)
        failed.extend(bad)
        errors.extend(errs)
        append_progress(progress_path, ok)
        log("  delete chunk %d/%d: %d ok, %d failed" % (index, len(chunks), len(ok), len(bad)))
        for message in errs[:5]:
            log("    ! " + message)
    return deleted, failed, errors


def list_replicas(service_url, token):
    resp = call(service_url + "/replicas", {}, "GET", token)
    return resp if isinstance(resp, list) else (resp.get("replicas") or [])


def unregister_replicas(service_url, replicas, token, log=print):
    for replica in replicas:
        rid = replica.get("replicaID") or replica.get("replicaId") or replica.get("id")
        if not rid:
            continue
        call(service_url + "/unRegisterReplica", {"replicaID": rid}, "POST", token)
        log("  unregistered replica %s" % rid)


def set_sync_enabled(service_url, enabled, token, log=print):
    admin = admin_service_url(service_url)
    call(admin + "/updateDefinition",
         {"updateDefinition": json.dumps({"syncEnabled": bool(enabled)})}, "POST", token)
    log("  syncEnabled -> %s" % bool(enabled))


# --------------------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------------------

def get_token(args):
    token = (os.environ.get(args.token_env) or "").strip()
    if token:
        return token
    if not args.username:
        raise SystemExit(
            "No token found in $%s and no --username given. Set a token:\n"
            "    set %s=<token>   (Windows)  /  export %s=<token>   (POSIX)"
            % (args.token_env, args.token_env, args.token_env))
    password = os.environ.get(args.password_env) or getpass.getpass("Password for %s: " % args.username)
    try:
        from arcgis.gis import GIS  # imported here so --self-test and --dry-run never need it
    except ModuleNotFoundError as exc:
        raise SystemExit(ARCGIS_MISSING) from exc
    gis = GIS(args.portal, args.username, password)
    token = getattr(getattr(gis, "_con", None), "token", None)
    if not token:
        raise SystemExit("Signed in but could not read a token from the GIS session; "
                         "export one into $%s instead." % args.token_env)
    return token


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="hostedreap",
        description="Delete hosted feature layer rows that no longer exist in your source, backup first.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Dry run by default. Nothing is deleted without --apply.",
        allow_abbrev=False,
    )
    parser.add_argument("--layer-url", help="https://.../FeatureServer/0")
    parser.add_argument("--key-field", help="field in the layer that joins to the source")
    parser.add_argument("--source", help="csv / json / one-key-per-line file of keys that still exist")
    parser.add_argument("--source-field", help="column name inside a csv/json source")
    parser.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    parser.add_argument("--max-delete-fraction", type=float, default=0.20,
                        help="refuse if the diff deletes more than this share of the layer (default 0.20)")
    parser.add_argument("--easy-case-max-rows", type=int, default=50000)
    parser.add_argument("--ignore-easy-case", action="store_true",
                        help="proceed even when truncate-and-reload would be simpler")
    parser.add_argument("--allow-null-keys", action="store_true")
    parser.add_argument("--case-insensitive", action="store_true")
    parser.add_argument("--page-size", type=int, default=2000)
    parser.add_argument("--delete-chunk-size", type=int, default=500)
    parser.add_argument("--backup-dir", default="hostedreap_backups")
    parser.add_argument("--resume", metavar="BACKUP.json",
                        help="finish an interrupted run from its backup file")
    parser.add_argument("--unregister-replicas", action="store_true",
                        help="unregister sync replicas before deleting (breaks offline maps)")
    parser.add_argument("--oid-field", default=None, help="override the OBJECTID field name")
    parser.add_argument("--portal", default="https://www.arcgis.com")
    parser.add_argument("--token-env", default="ARCGIS_TOKEN")
    parser.add_argument("--username")
    parser.add_argument("--password-env", default="ARCGIS_PASSWORD")
    parser.add_argument("--self-test", action="store_true", help="offline assertions, no network")
    parser.add_argument("--version", action="version", version="hostedreap " + __version__)
    return parser


def _stamp():
    # microseconds: two runs in the same second must never clobber each other's backup
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def run(args, log=print):
    if args.resume:
        return run_resume(args, log)

    for required in ("layer_url", "key_field", "source"):
        if not getattr(args, required):
            raise SystemExit("--%s is required" % required.replace("_", "-"))

    token = get_token(args)
    layer_url = args.layer_url.rstrip("/")
    service_url = service_url_from_layer(layer_url)

    props = fetch_layer_props(layer_url, token)
    oid_field = args.oid_field or props.get("objectIdField") or "OBJECTID"
    field_names = {str(f.get("name")) for f in (props.get("fields") or [])}
    if field_names and args.key_field not in field_names:
        raise SystemExit("key field %r is not in the layer. Fields: %s"
                         % (args.key_field, ", ".join(sorted(field_names))))

    row_count = fetch_row_count(layer_url, token)
    props["rowCount"] = row_count
    log("Layer: %s" % layer_url)
    log("  %d rows, oid field %s, key field %s" % (row_count, oid_field, args.key_field))

    page_size = args.page_size
    max_record = int(props.get("maxRecordCount") or 0)
    if max_record:
        page_size = min(page_size, max_record)

    source_keys = read_source_keys(args.source, args.source_field)
    log("  source: %d key(s) from %s" % (len(source_keys), args.source))

    pairs = fetch_key_pairs(layer_url, oid_field, args.key_field, token, page_size, row_count, log)
    plan = build_delete_plan(pairs, source_keys, oid_field, args.key_field, args.case_insensitive)

    log("")
    log("Diff: %d in layer / %d in source -> %d matched, %d to delete (%.2f%%), "
        "%d source key(s) not yet in layer"
        % (plan["layer_rows"], plan["source_keys"], plan["matched"], len(plan["delete_oids"]),
           delete_fraction(plan) * 100.0, len(plan["missing_from_layer"])))
    if plan["null_key_oids"]:
        log("  %d row(s) with a null/blank key are excluded from the delete set" % len(plan["null_key_oids"]))

    reasons = refusal_reasons(props, plan, args.max_delete_fraction, args.easy_case_max_rows,
                              args.ignore_easy_case, args.allow_null_keys)
    replicas = list_replicas(service_url, token) if props.get("syncEnabled") else []
    steps, sync_refusals = sync_teardown_plan(props, replicas, args.unregister_replicas)
    reasons.extend(sync_refusals)

    if reasons:
        log("")
        log("REFUSING TO RUN:")
        for reason in reasons:
            log("  - " + reason)
        return EXIT_REFUSED

    if not plan["delete_oids"]:
        log("\nNothing to delete. Layer already matches source.")
        return EXIT_OK

    backup_path = os.path.join(args.backup_dir, "hostedreap-%s.json" % _stamp())
    if not args.apply:
        report = dict(plan)
        report["delete_oids_preview"] = plan["delete_oids"][:50]
        try:
            write_backup(backup_path.replace(".json", "-dryrun.json"),
                         {"dryRun": True, "layerUrl": layer_url, "plan": report, "features": []})
        except OSError as exc:
            log("\nWARNING: backup directory is not writable (%s). --apply would refuse." % exc)
            return EXIT_REFUSED
        log("\nDRY RUN - nothing deleted. Re-run with --apply to delete %d row(s)."
            % len(plan["delete_oids"]))
        return EXIT_OK

    log("\nBacking up %d row(s) with geometry before deleting..." % len(plan["delete_oids"]))
    features = fetch_full_rows(layer_url, oid_field, token, plan["delete_oids"], args.delete_chunk_size)
    payload = {
        "hostedreap": __version__,
        "createdAt": datetime.now().isoformat(timespec="seconds"),
        "layerUrl": layer_url,
        "objectIdField": oid_field,
        "keyField": args.key_field,
        "features": features,
    }
    try:
        written = write_backup(backup_path, payload, expected=len(plan["delete_oids"]))
    except (OSError, RuntimeError) as exc:
        log("\nREFUSING TO DELETE: backup is not trustworthy (%s)." % exc)
        return EXIT_REFUSED
    log("  backup: %s (%d features)" % (backup_path, written))

    progress_path = backup_path + ".progress"
    restore_sync = False
    try:
        if "unregister_replicas" in steps:
            unregister_replicas(service_url, replicas, token, log)
        if "disable_sync" in steps:
            set_sync_enabled(service_url, False, token, log)
            restore_sync = True
        deleted, failed, errors = delete_oids(layer_url, token, plan["delete_oids"],
                                              args.delete_chunk_size, progress_path, log)
    finally:
        if restore_sync:
            set_sync_enabled(service_url, True, token, log)

    log("\nDeleted %d, failed %d." % (len(deleted), len(failed)))
    if failed:
        log("Resume with:  --resume %s --apply" % backup_path)
        return EXIT_ERROR
    return EXIT_OK


def run_resume(args, log=print):
    if not args.apply:
        raise SystemExit("--resume requires --apply")
    with open(args.resume, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    layer_url = payload["layerUrl"]
    oid_field = payload.get("objectIdField", "OBJECTID")
    all_oids = [int(f["attributes"][oid_field]) for f in payload.get("features") or []]
    done = load_progress(args.resume + ".progress")
    remaining = [o for o in all_oids if o not in done]
    log("Resume %s: %d of %d row(s) left to delete." % (args.resume, len(remaining), len(all_oids)))
    if not remaining:
        return EXIT_OK
    token = get_token(args)
    deleted, failed, _ = delete_oids(layer_url, token, remaining, args.delete_chunk_size,
                                     args.resume + ".progress", log)
    log("\nDeleted %d, failed %d." % (len(deleted), len(failed)))
    return EXIT_ERROR if failed else EXIT_OK


# ======================================================================================
# Self-test - offline, no network, no credentials
# ======================================================================================

class _FakeService(object):
    """In-memory feature layer. Replaces _HTTP, so the self-test opens no socket."""

    def __init__(self, rows, props=None, oid_field="OBJECTID", truncate_at=None,
                 empty_delete_chunks=(), lie_about_truncation=False, drop_backup_rows=0):
        self.oid_field = oid_field
        self.drop_backup_rows = drop_backup_rows
        self.rows = {int(r[oid_field]): dict(r) for r in rows}
        self.props = {
            "objectIdField": oid_field,
            "maxRecordCount": 1000,
            "supportsTruncate": False,
            "hasAttachments": False,
            "syncEnabled": False,
            "relationships": [],
            "fields": [{"name": oid_field}, {"name": "ASSET_ID"}, {"name": "NOTE"}],
        }
        self.props.update(props or {})
        self.truncate_at = truncate_at
        self.lie_about_truncation = lie_about_truncation
        self.empty_delete_chunks = set(empty_delete_chunks)
        self.delete_calls = 0
        self.definition_updates = []
        self.unregistered = []
        self.replicas = []

    def __call__(self, url, params=None, method="GET"):
        params = dict(params or {})
        assert "f" in params, "call() must always set f=json"
        if url.endswith("/query"):
            return self._query(params)
        if url.endswith("/deleteFeatures"):
            return self._delete(params)
        if url.endswith("/replicas"):
            return list(self.replicas)
        if url.endswith("/unRegisterReplica"):
            self.unregistered.append(params.get("replicaID"))
            self.replicas = [r for r in self.replicas if r.get("replicaID") != params.get("replicaID")]
            return {"success": True}
        if url.endswith("/updateDefinition"):
            assert "/rest/admin/services/" in url, "updateDefinition must hit the admin endpoint"
            self.definition_updates.append(json.loads(params["updateDefinition"]))
            self.props.update(self.definition_updates[-1])
            return {"success": True}
        return dict(self.props)

    def _query(self, params):
        if params.get("returnCountOnly") == "true":
            return {"count": len(self.rows)}
        if params.get("outStatistics"):
            if not self.rows:
                return {"features": []}
            return {"features": [{"attributes": {"MIN_OID": min(self.rows), "MAX_OID": max(self.rows)}}]}
        if params.get("objectIds"):
            wanted = [int(o) for o in str(params["objectIds"]).split(",")]
            feats = [{"attributes": dict(self.rows[o]), "geometry": {"x": o, "y": -o}}
                     for o in wanted if o in self.rows]
            return {"features": feats[self.drop_backup_rows:]}
        match = re.search(r">\s*(-?\d+)\s+AND\s+\S+\s*<=\s*(-?\d+)", params.get("where", ""))
        assert match, "window query must use an OID range, got %r" % params.get("where")
        low, high = int(match.group(1)), int(match.group(2))
        hits = sorted(o for o in self.rows if low < o <= high)
        limit = self.truncate_at or len(hits) + 1
        out = {"features": [{"attributes": dict(self.rows[o])} for o in hits[:limit]]}
        if len(hits) > limit and not self.lie_about_truncation:
            out["exceededTransferLimit"] = True
        return out

    def _delete(self, params):
        self.delete_calls += 1
        oids = [int(o) for o in str(params["objectIds"]).split(",")]
        if self.delete_calls in self.empty_delete_chunks:
            return {"deleteResults": []}
        results = []
        for oid in oids:
            if oid in self.rows:
                del self.rows[oid]
                results.append({"objectId": oid, "success": True})
            else:
                results.append({"objectId": oid, "success": False,
                                "error": {"code": 400, "description": "not found"}})
        return {"deleteResults": results}


class _Counter(object):
    def __init__(self):
        self.n = 0

    def __call__(self, condition, label):
        self.n += 1
        if not condition:
            raise AssertionError("FAILED [%d]: %s" % (self.n, label))


def _args(**overrides):
    parser = build_parser()
    defaults = parser.parse_args([])
    for key, value in overrides.items():
        setattr(defaults, key, value)
    return defaults


def self_test():
    global _HTTP
    import tempfile

    ok = _Counter()
    quiet = lambda *a, **k: None  # noqa: E731

    # --- chunk_iter -------------------------------------------------------------------
    ok(list(chunk_iter([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]], "chunk_iter splits evenly + remainder")
    ok(list(chunk_iter([], 10)) == [], "chunk_iter of empty is empty")
    ok(sum(len(c) for c in chunk_iter(list(range(1000)), 7)) == 1000, "chunk_iter loses nothing")
    ok(all(len(c) <= 7 for c in chunk_iter(list(range(1000)), 7)), "chunk_iter never exceeds the size limit")
    try:
        list(chunk_iter([1], 0))
        ok(False, "chunk_iter(0) must raise")
    except ValueError:
        ok(True, "chunk_iter rejects size 0")

    # --- oid_windows ------------------------------------------------------------------
    ok(oid_windows(1, 10, 5) == [(0, 5), (5, 10)], "oid_windows tiles (low, high]")
    ok(oid_windows(1, 1, 100) == [(0, 1)], "oid_windows single row")
    ok(oid_windows(None, None, 10) == [], "oid_windows on an empty layer is empty")
    ok(oid_windows(5, 1, 10) == [], "oid_windows with max < min is empty")
    wins = oid_windows(1, 97, 10)
    covered = [o for low, high in wins for o in range(low + 1, high + 1)]
    ok(covered == list(range(1, 98)), "oid_windows cover every OID exactly once, no gaps or overlap")
    ok(len(wins) == math.ceil(97 / 10.0), "oid_windows count is ceil(rows/size)")
    ok(oid_windows(101, 105, 2) == [(100, 102), (102, 104), (104, 105)], "oid_windows honour a non-1 minimum")

    # --- split_window -----------------------------------------------------------------
    ok(split_window(0, 4) == [(0, 2), (2, 4)], "split_window halves")
    ok(split_window(0, 3) == [(0, 1), (1, 3)], "split_window handles odd spans")
    try:
        split_window(4, 5)
        ok(False, "split_window(single) must raise")
    except ValueError:
        ok(True, "split_window refuses to split a single OID")

    # --- norm_key ---------------------------------------------------------------------
    ok(norm_key(5) == norm_key("5") == norm_key(5.0) == norm_key(" 5 ") == "5",
       "norm_key makes int/float/str/padded keys compare equal")
    ok(norm_key(None) is None and norm_key("") is None and norm_key("   ") is None,
       "norm_key treats null/blank/whitespace as no key")
    ok(norm_key("AB") != norm_key("ab"), "norm_key is case sensitive by default")
    ok(norm_key("AB", True) == norm_key("ab", True), "norm_key --case-insensitive folds")
    ok(norm_key(5.5) == "5.5", "norm_key keeps real decimals")
    ok(norm_key("5.0") == norm_key(5.0) == "5",
       'a CSV cell of "5.0" is the same key as the layer\'s float 5.0 (else every such row is deleted)')
    ok(norm_key("5.50") == norm_key(5.5) == "5.5", "trailing-zero decimal strings fold onto the float form")
    ok(norm_key("-5.0") == norm_key(-5.0) == "-5", "negative decimal strings fold too")
    ok(norm_key("A5.0") == "A5.0" and norm_key("1.2.3") == "1.2.3" and norm_key("007") == "007",
       "non-numeric and zero-padded strings are left literal")

    # --- build_delete_plan ------------------------------------------------------------
    pairs = [{"OBJECTID": 1, "ASSET_ID": "A"}, {"OBJECTID": 2, "ASSET_ID": "B"},
             {"OBJECTID": 3, "ASSET_ID": "C"}, {"OBJECTID": 4, "ASSET_ID": None}]
    plan = build_delete_plan(pairs, ["A", "C", "Z"], "OBJECTID", "ASSET_ID")
    ok(plan["delete_oids"] == [2], "diff deletes only the key absent from source")
    ok(plan["matched"] == 2, "diff counts matches")
    ok(plan["null_key_oids"] == [4], "diff quarantines null-key rows instead of deleting them")
    ok(plan["missing_from_layer"] == ["Z"], "diff reports source keys not yet in the layer")
    ok(4 not in plan["delete_oids"], "a null key is never a delete candidate")

    numeric = build_delete_plan([{"OBJECTID": 1, "ASSET_ID": 100}], ["100"], "OBJECTID", "ASSET_ID")
    ok(numeric["delete_oids"] == [], "int layer key matches string source key (naive == would delete it)")

    doubles = build_delete_plan([{"OBJECTID": 1, "ASSET_ID": 5.0}, {"OBJECTID": 2, "ASSET_ID": 6.0}],
                                ["5.0", "6"], "OBJECTID", "ASSET_ID")
    ok(doubles["delete_oids"] == [],
       'Double layer field vs Excel-exported "5.0" source: both rows survive, neither is deleted')

    dupes = build_delete_plan([{"OBJECTID": 1, "ASSET_ID": "A"}, {"OBJECTID": 2, "ASSET_ID": "A"}],
                              ["A"], "OBJECTID", "ASSET_ID")
    ok(dupes["delete_oids"] == [], "duplicate layer keys both survive when the key is in source")

    cased = [{"OBJECTID": 1, "ASSET_ID": "abc"}]
    ok(build_delete_plan(cased, ["ABC"], "OBJECTID", "ASSET_ID")["delete_oids"] == [1],
       "case difference is a real difference by default")
    ok(build_delete_plan(cased, ["ABC"], "OBJECTID", "ASSET_ID", True)["delete_oids"] == [],
       "--case-insensitive matches across case")
    ok(build_delete_plan(cased, ["abcd"], "OBJECTID", "ASSET_ID")["delete_oids"] == [1],
       "a prefix is not a match")
    shuffled = [{"OBJECTID": o, "ASSET_ID": "x%d" % o} for o in (9, 2, 7, 1)]
    ok(build_delete_plan(shuffled, [], "OBJECTID", "ASSET_ID")["delete_oids"] == [1, 2, 7, 9],
       "delete OIDs come back sorted, so chunks and resume are deterministic")

    wipe = build_delete_plan(pairs, [], "OBJECTID", "ASSET_ID")
    ok(wipe["delete_oids"] == [1, 2, 3], "an empty source would target every keyed row")
    ok(abs(delete_fraction(wipe) - 1.0) < 1e-9,
       "delete_fraction is deletes/matchable rows - 3 of 3 keyed rows is 100%, not 75% of 4")
    ok(delete_fraction({"layer_rows": 0, "delete_oids": []}) == 0.0, "delete_fraction of an empty layer is 0")
    diluted = build_delete_plan(
        [{"OBJECTID": i, "ASSET_ID": str(i)} for i in range(1, 11)]
        + [{"OBJECTID": 100 + i, "ASSET_ID": None} for i in range(90)],
        [str(i) for i in range(1, 8)], "OBJECTID", "ASSET_ID")
    ok(len(diluted["delete_oids"]) == 3 and len(diluted["null_key_oids"]) == 90, "diluted plan built")
    ok(abs(delete_fraction(diluted) - 0.30) < 1e-9,
       "90 undeletable null-key rows do NOT dilute the fraction guard (3/10, not 3/100)")
    ok(len(refusal_reasons({}, diluted, allow_null_keys=True)) == 1,
       "with --allow-null-keys the 30% real diff still trips the 20% guard")

    # --- refusal_reasons --------------------------------------------------------------
    hard = {"supportsTruncate": False, "hasAttachments": True, "rowCount": 100}
    clean = build_delete_plan([{"OBJECTID": i, "ASSET_ID": str(i)} for i in range(1, 101)],
                              [str(i) for i in range(1, 100)], "OBJECTID", "ASSET_ID")
    ok(clean["delete_oids"] == [100], "clean plan targets one row of a hundred")
    ok(refusal_reasons(hard, clean) == [], "a clean 1% diff on a hard-case layer proceeds")
    ok(len(refusal_reasons(hard, wipe)) >= 2, "empty source trips both the source and fraction guards")
    ok(any("0 usable keys" in r for r in refusal_reasons(hard, wipe)), "empty source is named explicitly")
    ok(any("max-delete-fraction" in r for r in refusal_reasons(hard, wipe)), "fraction guard names its flag")
    ok(refusal_reasons(hard, wipe, max_delete_fraction=1.0)[0].startswith("Source produced 0"),
       "raising the fraction limit does not silence the empty-source guard")
    big = build_delete_plan([{"OBJECTID": i, "ASSET_ID": str(i)} for i in range(1, 101)],
                            [str(i) for i in range(1, 76)], "OBJECTID", "ASSET_ID")
    ok(len(refusal_reasons(hard, big)) == 1, "25% deletion is refused at the 20% default")
    ok(refusal_reasons(hard, big, max_delete_fraction=0.30) == [], "raising the limit allows 25%")
    null_plan = build_delete_plan([{"OBJECTID": i, "ASSET_ID": str(i)} for i in range(1, 101)]
                                  + [{"OBJECTID": 101, "ASSET_ID": ""}],
                                  [str(i) for i in range(1, 101)], "OBJECTID", "ASSET_ID")
    ok(null_plan["delete_oids"] == [], "a blank-key row is not a delete candidate")
    ok(len(refusal_reasons(hard, null_plan)) == 1, "null keys refuse by default")
    ok(refusal_reasons(hard, null_plan, allow_null_keys=True) == [], "--allow-null-keys clears it")

    easy = {"supportsTruncate": True, "hasAttachments": False, "relationships": [], "rowCount": 100}
    ok(is_easy_case(easy, 50000), "easy case detected")
    ok(not is_easy_case(dict(easy, hasAttachments=True), 50000), "attachments make it not easy")
    ok(not is_easy_case(dict(easy, relationships=[{"id": 0}]), 50000), "relationships make it not easy")
    ok(not is_easy_case(dict(easy, syncEnabled=True), 50000), "sync makes it not easy")
    ok(not is_easy_case(dict(easy, supportsTruncate=False), 50000), "no truncate support makes it not easy")
    ok(not is_easy_case(dict(easy, rowCount=500000), 50000), "volume makes it not easy")
    easy_reasons = refusal_reasons(easy, clean)
    ok(len(easy_reasons) == 1 and "truncate" in easy_reasons[0], "easy case refuses and says truncate")
    ok("layer.append(" in easy_reasons[0] and "layer.manager.truncate()" in easy_reasons[0],
       "easy-case refusal prints the two-line alternative")
    ok(refusal_reasons(easy, clean, ignore_easy_case=True) == [], "--ignore-easy-case overrides it")

    # --- sync_teardown_plan -----------------------------------------------------------
    ok(sync_teardown_plan({"syncEnabled": False}, [], False) == ([], []), "no sync, no teardown")
    steps, refs = sync_teardown_plan({"syncEnabled": True}, [], False)
    ok(steps == ["disable_sync"] and refs == [], "sync with no replicas just disables sync")
    steps, refs = sync_teardown_plan({"syncEnabled": True}, [{"replicaID": "r1"}], False)
    ok(steps == [] and len(refs) == 1, "sync with replicas refuses without the flag")
    steps, refs = sync_teardown_plan({"syncEnabled": True}, [{"replicaID": "r1"}], True)
    ok(steps == ["unregister_replicas", "disable_sync"] and refs == [],
       "--unregister-replicas orders unregister before disable")

    # --- summarize_delete_results -----------------------------------------------------
    good = {"deleteResults": [{"objectId": 1, "success": True}, {"objectId": 2, "success": True}]}
    ok(summarize_delete_results([1, 2], good)[0] == [1, 2], "successful chunk counted")
    ok(summarize_delete_results([1, 2], {"deleteResults": []}) == ([], [1, 2], ["chunk returned no deleteResults"]),
       "EMPTY deleteResults is a full-chunk FAILURE, never a success")
    ok(summarize_delete_results([1, 2], {})[1] == [1, 2], "missing deleteResults key fails the chunk")
    ok(summarize_delete_results([1, 2], None)[1] == [1, 2], "non-dict response fails the chunk")
    ok(summarize_delete_results([1, 2], {"error": {"code": 500}})[1] == [1, 2], "error response fails the chunk")
    partial = {"deleteResults": [{"objectId": 1, "success": True}]}
    ok(summarize_delete_results([1, 2], partial) [1] == [2], "an OID the server omitted counts as failed")
    failing = {"deleteResults": [{"objectId": 1, "success": False, "error": {"code": 400}}]}
    ok(summarize_delete_results([1], failing)[0] == [], "success:false is not a deletion")

    # --- URL helpers ------------------------------------------------------------------
    lyr = "https://services1.arcgis.com/abc/arcgis/rest/services/Widgets/FeatureServer/0"
    ok(service_url_from_layer(lyr).endswith("/FeatureServer"), "service URL strips the layer index")
    ok(service_url_from_layer(lyr + "/") == service_url_from_layer(lyr), "trailing slash tolerated")
    ok(admin_service_url(service_url_from_layer(lyr)).endswith("/rest/admin/services/Widgets/FeatureServer"),
       "admin URL swaps /rest/services/ for /rest/admin/services/")
    try:
        admin_service_url("https://example.com/nope")
        ok(False, "admin_service_url must raise on a bad URL")
    except ValueError:
        ok(True, "admin_service_url rejects a non-REST URL")

    with tempfile.TemporaryDirectory() as tmp:
        # --- source readers -----------------------------------------------------------
        csv_path = os.path.join(tmp, "src.csv")
        with open(csv_path, "w", encoding="utf-8", newline="") as fh:
            fh.write("ASSET_ID,other\nA,1\nC,2\n")
        ok(read_source_keys(csv_path, "ASSET_ID") == ["A", "C"], "CSV source read by column")
        try:
            read_source_keys(csv_path, "NOPE")
            ok(False, "missing CSV column must raise")
        except ValueError:
            ok(True, "missing CSV column raises instead of yielding zero keys silently")
        txt_path = os.path.join(tmp, "src.txt")
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write("A\n\nC\n")
        ok(read_source_keys(txt_path) == ["A", "C"], "line source skips blanks")
        json_path = os.path.join(tmp, "src.json")
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(["A", "C"], fh)
        ok(read_source_keys(json_path) == ["A", "C"], "JSON scalar list source")

        # --- backup + progress --------------------------------------------------------
        bpath = os.path.join(tmp, "bk", "backup.json")
        ok(write_backup(bpath, {"features": [{"attributes": {"OBJECTID": 1}}]}) == 1,
           "write_backup creates the dir and verifies by reading back")
        ok(not os.path.exists(bpath + ".part"), "write_backup leaves no .part file behind")
        ok(write_backup(bpath, {"features": [{"a": 1}, {"a": 2}]}, expected=2) == 2,
           "write_backup accepts a backup matching the expected count")
        try:
            write_backup(bpath, {"features": [{"a": 1}]}, expected=2)
            ok(False, "short backup must raise")
        except RuntimeError as exc:
            ok("scheduled for deletion" in str(exc),
               "a backup holding fewer rows than the delete set raises")
        blocked = os.path.join(tmp, "afile")
        with open(blocked, "w", encoding="utf-8") as fh:
            fh.write("x")
        try:
            write_backup(os.path.join(blocked, "b.json"), {"features": []})
            ok(False, "unwritable backup path must raise")
        except OSError:
            ok(True, "unwritable backup path raises (the delete then refuses)")
        prog = os.path.join(tmp, "p.progress")
        ok(load_progress(prog) == set(), "missing progress file means nothing done")
        append_progress(prog, [1, 2])
        append_progress(prog, [3])
        ok(load_progress(prog) == {1, 2, 3}, "progress accumulates across chunks for --resume")

        # --- end to end, offline ------------------------------------------------------
        rows = [{"OBJECTID": i, "ASSET_ID": "A%03d" % i, "NOTE": "n"} for i in range(1, 21)]
        keep = ["A%03d" % i for i in range(1, 19)]  # drop A019, A020 -> 10%
        src = os.path.join(tmp, "keep.csv")
        with open(src, "w", encoding="utf-8", newline="") as fh:
            fh.write("ASSET_ID\n" + "\n".join(keep) + "\n")

        base = dict(layer_url="https://services1.arcgis.com/a/arcgis/rest/services/W/FeatureServer/0",
                    key_field="ASSET_ID", source=src, source_field="ASSET_ID",
                    backup_dir=os.path.join(tmp, "bk2"), page_size=4, delete_chunk_size=3,
                    token_env="HOSTEDREAP_FAKE_TOKEN")
        os.environ["HOSTEDREAP_FAKE_TOKEN"] = "not-a-real-token"

        fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
        _HTTP = fake
        try:
            code = run(_args(**base), quiet)
            ok(code == EXIT_OK, "dry run exits 0")
            ok(fake.delete_calls == 0, "dry run issues zero deleteFeatures calls")
            ok(len(fake.rows) == 20, "dry run leaves every row in place")

            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            code = run(_args(apply=True, **base), quiet)
            ok(code == EXIT_OK, "--apply exits 0")
            ok(sorted(fake.rows) == list(range(1, 19)), "--apply deleted exactly the two orphans")
            ok(fake.delete_calls == 1, "2 deletes at chunk size 3 is one request")
            backups = [f for f in os.listdir(base["backup_dir"])
                       if f.endswith(".json") and "dryrun" not in f]
            ok(len(backups) == 1, "one backup file written")
            with open(os.path.join(base["backup_dir"], backups[0]), "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            ok(len(saved["features"]) == 2, "backup holds both doomed rows")
            ok(all("geometry" in f for f in saved["features"]), "backup keeps geometry, so a restore is possible")

            # truncated paging must still see every row
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=1)
            _HTTP = fake
            pairs = fetch_key_pairs(base["layer_url"], "OBJECTID", "ASSET_ID", "t", 8, 20, quiet)
            ok(len(pairs) == 20, "window splitting recovers every row from a truncating server")
            ok(sorted(p["OBJECTID"] for p in pairs) == list(range(1, 21)), "no OID read twice or skipped")

            # a server that truncates without saying so must hard-fail, not under-report
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=1, lie_about_truncation=True)
            _HTTP = fake
            try:
                fetch_key_pairs(base["layer_url"], "OBJECTID", "ASSET_ID", "t", 8, 20, quiet)
                ok(False, "silent truncation must raise")
            except RuntimeError as exc:
                ok("incomplete read" in str(exc), "silent truncation refuses to diff (would delete live rows)")

            # easy case refuses
            fake = _FakeService(rows, {"supportsTruncate": True}, truncate_at=2)
            _HTTP = fake
            ok(run(_args(**base), quiet) == EXIT_REFUSED, "easy case refuses even on a dry run")
            ok(fake.delete_calls == 0, "refusal issues no deletes")

            # too-large diff refuses
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            tiny = os.path.join(tmp, "tiny.csv")
            with open(tiny, "w", encoding="utf-8", newline="") as fh:
                fh.write("ASSET_ID\nA001\n")
            ok(run(_args(apply=True, **dict(base, source=tiny)), quiet) == EXIT_REFUSED,
               "95% deletion refuses")
            ok(len(fake.rows) == 20, "refused run deleted nothing")

            # unwritable backup dir refuses before any delete
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            ok(run(_args(apply=True, **dict(base, backup_dir=blocked)), quiet) == EXIT_REFUSED,
               "unwritable backup dir refuses to delete")
            ok(fake.delete_calls == 0, "no delete is attempted when the backup fails")
            ok(len(fake.rows) == 20, "layer untouched when the backup fails")

            # a backup that came back short refuses before any delete
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2, drop_backup_rows=1)
            _HTTP = fake
            ok(run(_args(apply=True, **base), quiet) == EXIT_REFUSED,
               "a short backup refuses the delete")
            ok(fake.delete_calls == 0, "no delete is attempted when the backup is short")
            ok(len(fake.rows) == 20, "layer untouched when the backup is short")

            # sync-enabled: replicas block, then teardown and restore
            fake = _FakeService(rows, {"hasAttachments": True, "syncEnabled": True}, truncate_at=2)
            fake.replicas = [{"replicaID": "r1"}]
            _HTTP = fake
            ok(run(_args(apply=True, **base), quiet) == EXIT_REFUSED, "registered replicas block the run")
            ok(fake.unregistered == [] and fake.delete_calls == 0, "nothing touched while blocked")

            fake = _FakeService(rows, {"hasAttachments": True, "syncEnabled": True}, truncate_at=2)
            fake.replicas = [{"replicaID": "r1"}]
            _HTTP = fake
            ok(run(_args(apply=True, unregister_replicas=True, **base), quiet) == EXIT_OK,
               "--unregister-replicas lets the sync-enabled run proceed")
            ok(fake.unregistered == ["r1"], "replica unregistered before deleting")
            ok(fake.definition_updates == [{"syncEnabled": False}, {"syncEnabled": True}],
               "sync disabled before deletes and restored after")

            # a chunk returning [] must be reported failed and be resumable
            fake = _FakeService(rows, {"hasAttachments": True, "syncEnabled": True},
                                truncate_at=2, empty_delete_chunks=(1,))
            _HTTP = fake
            code = run(_args(apply=True, **dict(base, source=src, delete_chunk_size=1)), quiet)
            ok(code == EXIT_ERROR, "a chunk with no deleteResults makes the run exit non-zero")
            ok(fake.definition_updates[-1] == {"syncEnabled": True},
               "sync is restored in finally even when deletes fail")

            # resume finishes the leftovers
            bk_dir = base["backup_dir"]
            newest = sorted(f for f in os.listdir(bk_dir)
                            if f.endswith(".json") and "dryrun" not in f)[-1]
            bk = os.path.join(bk_dir, newest)
            before = len(fake.rows)
            code = run(_args(apply=True, resume=bk, **dict(base, delete_chunk_size=1)), quiet)
            ok(code == EXIT_OK, "resume finishes cleanly")
            ok(len(fake.rows) == before - 1, "resume deleted only the OID the failed chunk left behind")

            # nothing to delete
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            allkeys = os.path.join(tmp, "all.csv")
            with open(allkeys, "w", encoding="utf-8", newline="") as fh:
                fh.write("ASSET_ID\n" + "\n".join("A%03d" % i for i in range(1, 21)) + "\n")
            ok(run(_args(apply=True, **dict(base, source=allkeys)), quiet) == EXIT_OK, "no-op run exits 0")
            ok(fake.delete_calls == 0, "no-op run issues no deletes")

            # a nonsense chunk size refuses cleanly instead of dividing by zero
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            try:
                delete_oids(base["layer_url"], "t", [1, 2], 0, None, quiet)
                ok(False, "delete chunk size 0 must raise")
            except ValueError:
                ok(True, "delete_oids rejects chunk size 0 with a ValueError, not ZeroDivisionError")
            ok(fake.delete_calls == 0, "a bad chunk size issues no deleteFeatures call")

            # bad key field is caught before anything else happens
            fake = _FakeService(rows, {"hasAttachments": True}, truncate_at=2)
            _HTTP = fake
            try:
                run(_args(apply=True, **dict(base, key_field="NOPE")), quiet)
                ok(False, "unknown key field must exit")
            except SystemExit:
                ok(True, "unknown key field exits before any delete")
            ok(fake.delete_calls == 0, "unknown key field deletes nothing")
        finally:
            _HTTP = http_json
            os.environ.pop("HOSTEDREAP_FAKE_TOKEN", None)

    # --- CLI ----------------------------------------------------------------------------
    # With abbreviations on, "--ap" resolves to --apply and the tool would delete.
    cli_ns, cli_extra = build_parser().parse_known_args(["--ap", "--layer-url", "x"])
    ok(cli_ns.apply is False and "--ap" in cli_extra,
       "a unique prefix of --apply (--ap) is refused, not expanded to --apply  <-- pinned defect")

    print("self-test OK: %d assertions passed, 0 network calls, 0 credentials." % ok.n)
    return EXIT_OK


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        return run(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print("ERROR: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
