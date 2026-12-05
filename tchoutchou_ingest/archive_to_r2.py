#!/usr/bin/env python3
"""
Nightly archive of TchouTchou data to Cloudflare R2, as daily Parquet files (2026-10-16).

Why: the VPS disk is finite and has run out four times since August. The app only
needs the small permanent stats layer (train_stats, station_stats, platform stats...),
which stays in SQLite on the VPS. Everything that grows forever -- the raw feed data,
trip_finals, the per-day platform detail -- gets a verified copy in R2 (unlimited,
pay-per-GB, free egress), after which the VPS only needs to keep a short local window.

What gets archived, one set of Parquet files per UTC day:

  raw/          snapshots (incl. raw_gzip blobs), trip_updates, stop_time_updates,
                service_alerts, ingestion_log   -- by snapshots.fetched_at_utc day
  platform/     platform_journeys, platform_calls -- by calendar_date, once the day is
                at least 2 days old (late-running trains have settled)
  trip_finals/  trip_finals                      -- by created_at_utc day
  permanent/    full copy of the small stats tables every night (latest/), plus one
                dated copy per ISO week (weekly/YYYY-Www/) -- a backup, not a gate

Object layout (Hive-style, so DuckDB can query whole datasets with one glob -- see
query_archive.py):

  <prefix>/raw/stop_time_updates/day=2026-10-15/stop_time_updates_2026-10-15.parquet

Safety: a day is recorded in archive_state only after EVERY file for it has been
uploaded and checked (size + MD5 against what R2 reports back). The purge scripts,
run with --require-archived, never delete local data for a day that isn't recorded
there (see archive_gate.py). If this script fails one night, nothing is deleted that
shouldn't be, and the next run catches up on the missed days.

Configuration: R2 credentials come from environment variables, or from an r2.env file
next to this script (KEY=VALUE per line, git-ignored -- see r2.env.example):
  R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET
  optional: R2_PREFIX (default "tchoutchou"), R2_ENDPOINT (overrides the account URL)

Usage:
  python archive_to_r2.py --db tchoutchou.db --dry-run            # measure only, no upload
  python archive_to_r2.py --db tchoutchou.db --dry-run --only-day 2026-10-15
  python archive_to_r2.py --db tchoutchou.db                      # archive everything pending
  python archive_to_r2.py --db tchoutchou.db --datasets raw,platform
"""

import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

import archive_gate

HERE = Path(__file__).resolve().parent
BATCH_ROWS = 200_000
SINGLE_PUT_LIMIT = 4 * 1024 ** 3  # below this, one PUT -> R2's ETag is the plain MD5

PERMANENT_TABLES = [
    "trains", "train_route_variants", "train_station_stats", "train_stats", "station_stats",
    "platform_variants", "platform_lead_time_stats", "stations",
    "aggregation_state", "platform_aggregation_state", "archive_state",
]
ALL_DATASETS = ["raw", "platform", "trip_finals", "permanent"]


# ---------------------------------------------------------------- config / client

def load_env_file():
    path = HERE / "r2.env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def make_client():
    import boto3
    from botocore.config import Config

    missing = [k for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
               if not os.environ.get(k)]
    endpoint = os.environ.get("R2_ENDPOINT")
    if not endpoint:
        if not os.environ.get("R2_ACCOUNT_ID"):
            missing.append("R2_ACCOUNT_ID")
        else:
            endpoint = f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    if missing:
        sys.exit(f"Missing R2 settings: {', '.join(missing)} -- set them in r2.env (see r2.env.example).")
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(retries={"max_attempts": 5, "mode": "standard"}),
    )


# ---------------------------------------------------------------- parquet export

def arrow_type(decl: str):
    d = (decl or "").upper()
    if "INT" in d:
        return pa.int64()
    if any(x in d for x in ("REAL", "FLOA", "DOUB")):
        return pa.float64()
    if "BLOB" in d:
        return pa.binary()
    return pa.string()


def coerce(values, typ):
    """SQLite is dynamically typed: a TEXT column can hold an int, etc. Coerce
    stragglers to the declared type instead of failing the whole night's archive."""
    if typ == pa.string():
        return [v if v is None or isinstance(v, str) else
                (v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)) for v in values]
    if typ == pa.int64():
        out = []
        for v in values:
            if v is None or isinstance(v, int):
                out.append(v)
            elif isinstance(v, float) and v.is_integer():
                out.append(int(v))
            elif isinstance(v, str) and v.strip().lstrip("-").isdigit():
                out.append(int(v))
            else:
                raise ValueError(f"cannot store {v!r} in an INTEGER column")
        return out
    if typ == pa.float64():
        return [None if v is None else float(v) for v in values]
    return [v if v is None or isinstance(v, bytes) else str(v).encode() for v in values]


def export(conn, table, where_sql, params, out_path) -> int:
    """Stream SELECT * FROM table WHERE ... into a zstd Parquet file. Returns row count."""
    cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
    names = [c[1] for c in cols]
    types = [arrow_type(c[2]) for c in cols]
    schema = pa.schema([pa.field(n, t) for n, t in zip(names, types)])
    # No ORDER BY on purpose: it can make SQLite walk a whole multi-GB table in rowid
    # order instead of using the WHERE clause's index.
    sql = f"SELECT {', '.join(names)} FROM {table}" + (f" WHERE {where_sql}" if where_sql else "")

    rows_total = 0
    cur = conn.execute(sql, params)
    with pq.ParquetWriter(out_path, schema, compression="zstd", compression_level=6) as w:
        while True:
            batch = cur.fetchmany(BATCH_ROWS)
            if not batch:
                break
            columns = list(zip(*batch))
            arrays = []
            for vals, t in zip(columns, types):
                try:
                    arrays.append(pa.array(vals, type=t))
                except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, OverflowError):
                    arrays.append(pa.array(coerce(vals, t), type=t))
            w.write_table(pa.Table.from_arrays(arrays, schema=schema))
            rows_total += len(batch)
    return rows_total


# ---------------------------------------------------------------- upload + verify

def md5_of(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_verified(s3, bucket, path: Path, key: str, rows: int) -> int:
    from boto3.s3.transfer import TransferConfig

    size = path.stat().st_size
    digest = md5_of(path)
    cfg = TransferConfig(multipart_threshold=SINGLE_PUT_LIMIT, multipart_chunksize=256 * 1024 ** 2)
    s3.upload_file(str(path), bucket, key, Config=cfg,
                   ExtraArgs={"Metadata": {"rows": str(rows), "md5": digest}})
    head = s3.head_object(Bucket=bucket, Key=key)
    if head["ContentLength"] != size:
        raise RuntimeError(f"verify failed for {key}: R2 has {head['ContentLength']} bytes, local {size}")
    etag = head.get("ETag", "").strip('"')
    if size < SINGLE_PUT_LIMIT and etag != digest:
        raise RuntimeError(f"verify failed for {key}: ETag {etag} != local MD5 {digest}")
    if head.get("Metadata", {}).get("rows") != str(rows):
        raise RuntimeError(f"verify failed for {key}: row-count metadata missing or wrong")
    return size


# ---------------------------------------------------------------- day planning

def utc_today():
    return datetime.now(timezone.utc).date()


def next_day(d: str) -> str:
    return (datetime.strptime(d, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()


def raw_plan(conn, day):
    """(table, where, params) list for one UTC day of the raw layer, or None if empty."""
    a, b = conn.execute(
        "SELECT MIN(id), MAX(id) FROM snapshots WHERE fetched_at_utc >= ? AND fetched_at_utc < ?",
        (day, next_day(day)),
    ).fetchone()
    if a is None:
        return None
    # trip_update ids grow with snapshot ids (single writer), so this id range is exactly
    # the day's trip_updates -- lets stop_time_updates use its trip_update_id index.
    c, d = conn.execute(
        "SELECT MIN(id), MAX(id) FROM trip_updates WHERE snapshot_id BETWEEN ? AND ?", (a, b)
    ).fetchone()
    plan = [
        ("snapshots", "id BETWEEN ? AND ?", (a, b)),
        ("trip_updates", "snapshot_id BETWEEN ? AND ?", (a, b)),
        ("stop_time_updates", "trip_update_id BETWEEN ? AND ?", (c if c is not None else 0, d if d is not None else -1)),
        ("service_alerts", "snapshot_id BETWEEN ? AND ?", (a, b)),
        ("ingestion_log", "run_at_utc >= ? AND run_at_utc < ?", (day, next_day(day))),
    ]
    return plan


def pending_days(conn, dataset, local_days, newest_allowed):
    done = archive_gate.archived_days(conn, dataset)
    return [d for d in sorted(set(local_days)) if d not in done and d <= newest_allowed]


# ---------------------------------------------------------------- main work

def run_day(conn, s3, bucket, prefix, tmp: Path, dataset, day, plan, dry_run, oldest_local):
    t0 = time.time()
    total_rows = total_bytes = 0
    if day == oldest_local and dataset == "raw":
        print(f"  note: {day} is the oldest day still on the VPS -- part of it may already have "
              f"been purged before archiving existed; archiving what's left.")
    for table, where, params in plan:
        out = tmp / f"{table}_{day}.parquet"
        try:
            rows = export(conn, table, where, params, out)
            size = out.stat().st_size
            key = f"{prefix}/{dataset}/{table}/day={day}/{table}_{day}.parquet"
            if dry_run:
                print(f"  {table:<20}{rows:>12,} rows {size / 1e6:>10.1f} MB  (dry run, not uploaded)")
            else:
                upload_verified(s3, bucket, out, key, rows)
                print(f"  {table:<20}{rows:>12,} rows {size / 1e6:>10.1f} MB  -> {key}")
            total_rows += rows
            total_bytes += size
        finally:
            if out.exists():
                out.unlink()
    if not dry_run:
        conn.execute(
            "INSERT OR REPLACE INTO archive_state (dataset, day, object_count, row_count, bytes, archived_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (dataset, day, len(plan), total_rows, total_bytes, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    print(f"  {dataset} {day}: {total_rows:,} rows, {total_bytes / 1e6:.1f} MB in {time.time() - t0:.0f}s"
          + ("" if dry_run else " -- recorded in archive_state"))
    return total_bytes


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="tchoutchou.db")
    ap.add_argument("--datasets", default=",".join(ALL_DATASETS),
                    help=f"comma-separated subset of {ALL_DATASETS}")
    ap.add_argument("--tmp-dir", default=str(HERE / "archive_tmp"),
                    help="where each Parquet file is written before upload (deleted right after)")
    ap.add_argument("--max-days", type=int, default=60, help="max days per dataset per run")
    ap.add_argument("--only-day", help="just this UTC day (YYYY-MM-DD), mainly for --dry-run tests")
    ap.add_argument("--min-free-gb", type=float, default=2.0,
                    help="refuse to start if the temp folder's disk has less free space than this")
    ap.add_argument("--dry-run", action="store_true",
                    help="export and measure, but upload nothing and record nothing")
    args = ap.parse_args()

    datasets = [d.strip() for d in args.datasets.split(",") if d.strip()]
    bad = set(datasets) - set(ALL_DATASETS)
    if bad:
        sys.exit(f"unknown dataset(s): {', '.join(sorted(bad))}")

    tmp = Path(args.tmp_dir)
    tmp.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(tmp).free / 1e9
    if free_gb < args.min_free_gb:
        sys.exit(f"Only {free_gb:.1f} GB free where temp files go ({tmp}) -- need {args.min_free_gb} GB. "
                 f"Nothing archived (and the purges will keep these days, so nothing is lost).")

    load_env_file()
    s3 = bucket = None
    if not args.dry_run:
        s3 = make_client()
        bucket = os.environ["R2_BUCKET"]
        try:  # fail fast on bad credentials / wrong bucket instead of failing every file
            s3.head_bucket(Bucket=bucket)
        except Exception as exc:
            sys.exit(f"Can't reach R2 bucket '{bucket}': {exc!r} -- check r2.env. Nothing archived "
                     f"(the purges will keep un-archived days, so nothing is lost).")
    prefix = os.environ.get("R2_PREFIX", "tchoutchou").strip("/")

    conn = sqlite3.connect(args.db, timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    archive_gate.ensure_table(conn)

    today = utc_today()
    yesterday = (today - timedelta(days=1)).isoformat()
    failures = 0
    grand_total = 0
    print(f"{datetime.now(timezone.utc).isoformat()} archive_to_r2 start "
          f"({'DRY RUN' if args.dry_run else f'bucket={bucket} prefix={prefix}'})")

    def days_for(dataset, local_days, newest_allowed):
        if args.only_day:
            return [args.only_day] if args.only_day in set(local_days) and args.only_day <= newest_allowed else []
        return pending_days(conn, dataset, local_days, newest_allowed)[: args.max_days]

    # --- raw ---
    if "raw" in datasets:
        local = archive_gate.local_raw_days(conn)
        oldest = min(local) if local else None
        for day in days_for("raw", local, yesterday):
            print(f"\n[raw] {day}")
            try:
                plan = raw_plan(conn, day)
                if plan:
                    grand_total += run_day(conn, s3, bucket, prefix, tmp, "raw", day, plan, args.dry_run, oldest)
            except Exception as exc:  # keep going with other days/datasets; gate keeps data safe
                failures += 1
                print(f"  FAILED: {exc!r} -- {day} stays on the VPS and will be retried next run")

    # --- platform (by calendar_date, settled after 2 days) ---
    if "platform" in datasets:
        local = [f"{r[0][:4]}-{r[0][4:6]}-{r[0][6:8]}" for r in
                 conn.execute("SELECT DISTINCT calendar_date FROM platform_journeys").fetchall()
                 if r[0] and len(r[0]) == 8]
        newest = (today - timedelta(days=2)).isoformat()
        for day in days_for("platform", local, newest):
            print(f"\n[platform] {day}")
            cd = day.replace("-", "")
            plan = [("platform_journeys", "calendar_date = ?", (cd,)),
                    ("platform_calls", "calendar_date = ?", (cd,))]
            try:
                grand_total += run_day(conn, s3, bucket, prefix, tmp, "platform", day, plan, args.dry_run, None)
            except Exception as exc:
                failures += 1
                print(f"  FAILED: {exc!r}")

    # --- trip_finals (by created_at_utc day) ---
    if "trip_finals" in datasets:
        local = [r[0] for r in conn.execute(
            "SELECT DISTINCT substr(created_at_utc, 1, 10) FROM trip_finals").fetchall() if r[0]]
        for day in days_for("trip_finals", local, yesterday):
            print(f"\n[trip_finals] {day}")
            plan = [("trip_finals", "created_at_utc >= ? AND created_at_utc < ?", (day, next_day(day)))]
            try:
                grand_total += run_day(conn, s3, bucket, prefix, tmp, "trip_finals", day, plan, args.dry_run, None)
            except Exception as exc:
                failures += 1
                print(f"  FAILED: {exc!r}")

    # --- permanent stats: nightly 'latest' + one dated copy per ISO week ---
    if "permanent" in datasets and not args.only_day:
        iso = today.isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        print(f"\n[permanent] latest + weekly/{week}")
        existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in PERMANENT_TABLES:
            if table not in existing:
                continue
            out = tmp / f"{table}.parquet"
            try:
                rows = export(conn, table, None, (), out)
                size = out.stat().st_size
                if args.dry_run:
                    print(f"  {table:<28}{rows:>12,} rows {size / 1e6:>10.1f} MB  (dry run)")
                else:
                    upload_verified(s3, bucket, out, f"{prefix}/permanent/latest/{table}.parquet", rows)
                    weekly_key = f"{prefix}/permanent/weekly/{week}/{table}.parquet"
                    try:
                        s3.head_object(Bucket=bucket, Key=weekly_key)
                    except Exception:
                        upload_verified(s3, bucket, out, weekly_key, rows)
                    print(f"  {table:<28}{rows:>12,} rows {size / 1e6:>10.1f} MB")
                grand_total += size
            except Exception as exc:
                failures += 1
                print(f"  FAILED {table}: {exc!r}")
            finally:
                if out.exists():
                    out.unlink()

    conn.close()
    print(f"\n{datetime.now(timezone.utc).isoformat()} archive_to_r2 done: "
          f"{grand_total / 1e9:.2f} GB {'measured' if args.dry_run else 'uploaded'}, {failures} failure(s)")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
