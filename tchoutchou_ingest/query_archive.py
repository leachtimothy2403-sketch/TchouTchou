#!/usr/bin/env python3
"""
Query the R2 archive (written by archive_to_r2.py) with DuckDB -- plain SQL over every
archived day at once, without downloading anything first (2026-10-16).

Every archived table is exposed as a view with the same name as in SQLite, plus a `day`
column (UTC day it was archived under): snapshots, trip_updates, stop_time_updates,
service_alerts, ingestion_log, platform_journeys, platform_calls, trip_finals. The
permanent stats tables are exposed with a `perm_` prefix (perm_train_stats, ...),
read from the nightly permanent/latest/ copy.

Needs the same r2.env as archive_to_r2.py. Works from the VPS or your laptop.
The first run downloads DuckDB's httpfs extension automatically (needs internet).

Usage:
  python query_archive.py                       # archive overview + example P50/P90 query
  python query_archive.py "SELECT day, COUNT(*) FROM stop_time_updates GROUP BY day ORDER BY day"
  python query_archive.py --local-dir D:\\archive_copy "SELECT ..."   # a downloaded copy instead of R2

Cost note: R2 egress is free, and DuckDB only fetches the columns/row groups a query
needs -- but a query over all of stop_time_updates still reads a lot of data. Filter
on `day` (e.g. WHERE day >= '2026-10-01') to only touch those days' files.
"""

import argparse
import os
import sys
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent

DATASETS = {
    "raw": ["snapshots", "trip_updates", "stop_time_updates", "service_alerts", "ingestion_log"],
    "platform": ["platform_journeys", "platform_calls"],
    "trip_finals": ["trip_finals"],
}
PERMANENT = ["trains", "train_route_variants", "train_station_stats", "train_stats", "station_stats",
             "platform_variants", "platform_lead_time_stats", "stations"]

EXAMPLES = [
    ("Archived days per dataset",
     """SELECT 'raw' AS dataset, COUNT(DISTINCT day) AS days, MIN(day) AS first_day, MAX(day) AS last_day FROM snapshots
        UNION ALL SELECT 'platform', COUNT(DISTINCT day), MIN(day), MAX(day) FROM platform_journeys
        UNION ALL SELECT 'trip_finals', COUNT(DISTINCT day), MIN(day), MAX(day) FROM trip_finals"""),
    ("Exact arrival-delay percentiles per train type (minutes) -- not possible from the SQLite stats",
     """SELECT train_type, COUNT(*) AS stops,
               ROUND(quantile_cont(final_arrival_delay, 0.5) / 60, 1) AS p50,
               ROUND(quantile_cont(final_arrival_delay, 0.9) / 60, 1) AS p90,
               ROUND(quantile_cont(final_arrival_delay, 0.95) / 60, 1) AS p95
        FROM trip_finals WHERE final_arrival_delay IS NOT NULL
        GROUP BY train_type ORDER BY stops DESC"""),
]


def load_env_file():
    path = HERE / "r2.env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def connect(local_dir):
    con = duckdb.connect()
    if local_dir:
        base = str(Path(local_dir)).replace("\\", "/").rstrip("/")
    else:
        load_env_file()
        need = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
        missing = [k for k in need if not os.environ.get(k)]
        if missing:
            sys.exit(f"Missing {', '.join(missing)} -- fill in r2.env (see r2.env.example).")
        con.execute("INSTALL httpfs; LOAD httpfs;")
        q = lambda v: "'" + v.replace("'", "''") + "'"
        con.execute(f"CREATE SECRET r2 (TYPE r2, KEY_ID {q(os.environ['R2_ACCESS_KEY_ID'])}, "
                    f"SECRET {q(os.environ['R2_SECRET_ACCESS_KEY'])}, ACCOUNT_ID {q(os.environ['R2_ACCOUNT_ID'])})")
        base = f"r2://{os.environ['R2_BUCKET']}"
    prefix = os.environ.get("R2_PREFIX", "tchoutchou").strip("/")
    root = f"{base}/{prefix}"

    for dataset, tables in DATASETS.items():
        for t in tables:
            con.execute(f"CREATE VIEW {t} AS SELECT * FROM read_parquet('{root}/{dataset}/{t}/*/*.parquet', "
                        f"hive_partitioning = true, union_by_name = true)")
    for t in PERMANENT:
        con.execute(f"CREATE VIEW perm_{t} AS SELECT * FROM read_parquet('{root}/permanent/latest/{t}.parquet')")
    return con


def show(con, title, sql):
    print(f"\n== {title}")
    try:
        con.sql(sql).show(max_rows=60, max_width=200)
    except duckdb.Error as exc:
        print(f"  (query failed: {exc})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sql", nargs="?", help="SQL to run; omit for the overview + examples")
    ap.add_argument("--local-dir", help="query a downloaded copy of the bucket instead of R2 "
                                        "(the folder that contains the prefix folder, e.g. 'tchoutchou/')")
    args = ap.parse_args()
    con = connect(args.local_dir)
    if args.sql:
        show(con, "result", args.sql)
    else:
        for title, sql in EXAMPLES:
            show(con, title, sql)


if __name__ == "__main__":
    main()
