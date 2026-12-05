"""
Shared "has this day been archived to R2 yet?" helper (2026-10-16).

archive_to_r2.py records every day it has uploaded AND verified in the archive_state
table. The purge scripts (purge_raw.py, purge_platform.py, strip_raw_blobs.py) call
into here when run with --require-archived, so they never delete local data for a day
that doesn't yet have a verified copy in R2. If the archive step fails one night (R2
down, bad credentials, disk too tight for the temp files), nothing is lost: the purges
simply skip those days, and the next successful archive run catches up.

Safety valve (grace_days): if archiving keeps failing for longer than grace_days, the
gate stops protecting days older than that and lets the purges delete them anyway, with a
loud warning. Otherwise a broken archive (expired token, R2 outage) would block every
purge, the disk would fill, and collection itself would stop -- losing more data than
the purge would. Default 7 days, i.e. a week to notice and fix a broken archive.

Days are UTC calendar days, written 'YYYY-MM-DD'.
"""

DEFAULT_GRACE_DAYS = 7

import sqlite3
from datetime import datetime, timedelta, timezone

ARCHIVE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS archive_state (
    dataset           TEXT NOT NULL,     -- 'raw' | 'platform' | 'trip_finals'
    day               TEXT NOT NULL,     -- UTC day, 'YYYY-MM-DD'
    object_count      INTEGER NOT NULL,
    row_count         INTEGER NOT NULL,
    bytes             INTEGER NOT NULL,
    archived_at_utc   TEXT NOT NULL,
    PRIMARY KEY (dataset, day)
);
"""


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.executescript(ARCHIVE_STATE_DDL)
    conn.commit()


def archived_days(conn: sqlite3.Connection, dataset: str) -> set:
    try:
        rows = conn.execute("SELECT day FROM archive_state WHERE dataset = ?", (dataset,)).fetchall()
    except sqlite3.OperationalError:  # table doesn't exist yet -> nothing archived
        return set()
    return {r[0] for r in rows}


def first_unarchived_day(conn: sqlite3.Connection, dataset: str, local_days, grace_days=None) -> str:
    d = _first_unarchived_day(conn, dataset, local_days)
    if grace_days is not None:
        floor = (datetime.now(timezone.utc).date() - timedelta(days=grace_days)).isoformat()
        if d < floor:
            print(f"WARNING: {dataset} data from {d} has still not been archived to R2 after "
                  f"{grace_days} days -- letting the purge delete days before {floor} anyway so the "
                  f"disk doesn't fill. Check the archive_to_r2.py output in daily_maintenance.log.")
            return floor
    return d


def _first_unarchived_day(conn: sqlite3.Connection, dataset: str, local_days) -> str:
    """Earliest day in local_days that is NOT archived. Everything strictly before it
    is safe to delete. If every local day is archived, returns the day after the last
    one (still never 'today', since today is never complete and so never archived)."""
    done = archived_days(conn, dataset)
    days = sorted(set(local_days))
    for d in days:
        if d not in done:
            return d
    if not days:
        return datetime.now(timezone.utc).date().isoformat()
    last = datetime.strptime(days[-1], "%Y-%m-%d").date()
    return (last + timedelta(days=1)).isoformat()


def local_raw_days(conn: sqlite3.Connection) -> list:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT substr(fetched_at_utc, 1, 10) FROM snapshots"
    ).fetchall()]


def raw_snapshot_id_limit(conn: sqlite3.Connection, grace_days=DEFAULT_GRACE_DAYS) -> int:
    """Snapshot ids strictly below this value belong to archived days and may be
    purged/stripped. Snapshot ids grow with fetched_at_utc (single writer), so the
    first snapshot of the first un-archived day is the boundary."""
    boundary_day = first_unarchived_day(conn, "raw", local_raw_days(conn), grace_days)
    row = conn.execute(
        "SELECT MIN(id) FROM snapshots WHERE fetched_at_utc >= ?", (boundary_day,)
    ).fetchone()
    if row[0] is not None:
        return row[0]
    # No snapshot on/after the boundary: everything present is older -> all archived.
    row = conn.execute("SELECT MAX(id) FROM snapshots").fetchone()
    return (row[0] or 0) + 1


def platform_date_limit(conn: sqlite3.Connection, grace_days=DEFAULT_GRACE_DAYS) -> str:
    """platform_journeys/platform_calls rows with calendar_date (YYYYMMDD) strictly
    below this value are archived and may be purged."""
    local = [
        f"{r[0][:4]}-{r[0][4:6]}-{r[0][6:8]}"
        for r in conn.execute("SELECT DISTINCT calendar_date FROM platform_journeys").fetchall()
        if r[0] and len(r[0]) == 8
    ]
    return first_unarchived_day(conn, "platform", local, grace_days).replace("-", "")
