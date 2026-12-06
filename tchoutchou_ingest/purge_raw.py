#!/usr/bin/env python3
"""
Deletes raw-layer rows older than --retention-days -- but ONLY for (trip_id, start_date)
trips that aggregate.py has already folded into the permanent stats tables (tracked in
aggregation_state). Refuses to delete raw data for a trip that isn't in there yet, so
you can never lose data that hasn't been turned into a permanent statistic -- run
aggregate.py first, then this.

service_alerts aren't part of the aggregation pipeline (see README), so they're purged
by age alone, independent of aggregation_state.

NOTE on the platform layer (platform_journeys, platform_calls): these tables used to be
append-only raw poll history and were purged here on the same "only if already
aggregated" schedule. They were redesigned (2026-08-18) to UPSERT to final state instead
-- one row per (train_number, calendar_date) / per stop, holding only the latest/settled
value, never per-poll history. There is nothing left to purge: a row already IS the
compact final answer, not a growing log. So this script no longer touches them at all.
They stay in the db permanently (small, bounded by trains x days, like the permanent
layer) until you decide you no longer need a given day's platform detail, at which point
a simple age-based DELETE on calendar_date would do it -- no aggregation-state gate
needed since there's no "unaggregated data" risk anymore.

Usage:
    python purge_raw.py --db tchoutchou.db --dry-run           # preview only, deletes nothing
    python purge_raw.py --db tchoutchou.db --retention-days 60
    python purge_raw.py --db tchoutchou.db --vacuum            # also reclaim disk space (slower)
    python purge_raw.py --db tchoutchou.db --retention-days 2 --require-archived

--require-archived (2026-10-16): additionally refuse to delete anything from a UTC day
that archive_to_r2.py hasn't uploaded and verified yet (see archive_gate.py). This is
what makes a short local retention window safe: the full history lives in R2.

Deletes are committed in small batches with a WAL checkpoint every few batches
(2026-12-06). The original version deleted everything in ONE transaction: fine for a
5-day window, but after a 5-week backlog (72M stop_time_updates rows) that single
transaction pushed every changed page into the -wal file, which grew by several GB,
filled the disk and rolled the whole purge back. Batching keeps the WAL at tens of MB
no matter how much is deleted, and an interrupted run keeps everything it already did.
"""

import argparse
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone


BATCH = 2000            # trip_updates (or snapshots) per committed batch
CHECKPOINT_EVERY = 10   # batches between WAL checkpoints


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def checkpoint(conn):
    """Fold the WAL back into the db and truncate it, so it can't grow with the purge.
    If the collector is mid-write the checkpoint may be partial -- that's fine, the next
    one catches up; never fail the purge over it."""
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as exc:
        print(f"  (checkpoint skipped: {exc})")


def delete_in_batches(conn, ids, statements, label):
    """Run each 'DELETE ... WHERE col IN ({ph})' statement per batch of ids, committing
    after every batch. Returns total rows deleted per statement."""
    totals = [0] * len(statements)
    t0 = time.time()
    n_batches = (len(ids) + BATCH - 1) // BATCH
    for b, chunk in enumerate(chunks(ids, BATCH), 1):
        ph = ",".join("?" for _ in chunk)
        for i, sql in enumerate(statements):
            cur = conn.execute(sql.format(ph=ph), chunk)
            totals[i] += cur.rowcount
        conn.commit()
        if b % CHECKPOINT_EVERY == 0 or b == n_batches:
            checkpoint(conn)
        if b % 100 == 0 or b == n_batches:
            print(f"  {label}: batch {b}/{n_batches} ({time.time() - t0:.0f}s)", flush=True)
    return totals


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="tchoutchou.db")
    ap.add_argument("--retention-days", type=int, default=90)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--vacuum", action="store_true",
                     help="Reclaim disk space after deleting (can take a while and briefly needs ~2x disk space)")
    ap.add_argument("--require-archived", action="store_true",
                     help="only delete data from days already archived to R2 (archive_to_r2.py)")
    args = ap.parse_args()

    # timeout: the collector writes every 2 minutes; wait for its lock instead of failing.
    conn = sqlite3.connect(args.db, timeout=120)
    cur = conn.cursor()

    cutoff_date = (datetime.now(timezone.utc).date() - timedelta(days=args.retention_days)).strftime("%Y%m%d")
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=args.retention_days)).isoformat()
    print(f"Retention: {args.retention_days} days -- cutoff_date={cutoff_date}, cutoff_ts={cutoff_ts}")

    # Snapshot ids below this belong to days with a verified copy in R2.
    snap_limit = sys.maxsize
    if args.require_archived:
        import archive_gate
        snap_limit = archive_gate.raw_snapshot_id_limit(cur.connection)
        print(f"--require-archived: only snapshots with id < {snap_limit} (archived days) are eligible")
    print()

    # --- safety check: anything old but NOT yet aggregated? ---
    cur.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT DISTINCT tu.trip_id, tu.start_date FROM trip_updates tu "
        "  LEFT JOIN aggregation_state ags ON ags.trip_id=tu.trip_id AND ags.start_date=tu.start_date "
        "  WHERE tu.start_date < ? AND ags.trip_id IS NULL"
        ")",
        (cutoff_date,),
    )
    unaggregated_old = cur.fetchone()[0]
    if unaggregated_old:
        print(f"WARNING: {unaggregated_old} trip(s) older than the retention window have NOT been "
              f"aggregated yet. Their raw data will be SKIPPED (not deleted) this run.")
        print("         Run aggregate.py first if you want them folded into permanent stats before purging.\n")

    # --- trip_updates / stop_time_updates eligible for deletion: aggregated + past cutoff ---
    cur.execute(
        "SELECT tu.id FROM trip_updates tu "
        "JOIN aggregation_state ags ON ags.trip_id=tu.trip_id AND ags.start_date=tu.start_date "
        "WHERE tu.start_date < ? AND tu.snapshot_id < ?",
        (cutoff_date, snap_limit),
    )
    tu_ids = [r[0] for r in cur.fetchall()]

    stu_count = 0
    if tu_ids:
        for chunk in chunks(tu_ids, BATCH):
            placeholders = ",".join("?" for _ in chunk)
            cur.execute(f"SELECT COUNT(*) FROM stop_time_updates WHERE trip_update_id IN ({placeholders})", chunk)
            stu_count += cur.fetchone()[0]

    cur.execute(
        "SELECT COUNT(*) FROM service_alerts sa JOIN snapshots s ON s.id = sa.snapshot_id "
        "WHERE s.fetched_at_utc < ? AND s.id < ?",
        (cutoff_ts, snap_limit),
    )
    sa_count = cur.fetchone()[0]

    print(f"trip_updates rows eligible for deletion:      {len(tu_ids)}")
    print(f"stop_time_updates rows eligible for deletion:  {stu_count}")
    print(f"service_alerts rows eligible for deletion:     {sa_count}")
    print("platform_journeys / platform_calls: not purged -- upsert-to-final-state "
          "tables now, no per-poll history to age out (see module docstring).")

    if args.dry_run:
        print("\nDry run -- nothing deleted.")
        return

    # Each trip_update's stop_time_updates go in the same batch/transaction as the
    # trip_update itself, so an interrupted run never leaves orphans.
    stu_deleted, tu_deleted = delete_in_batches(
        conn, tu_ids,
        ["DELETE FROM stop_time_updates WHERE trip_update_id IN ({ph})",
         "DELETE FROM trip_updates WHERE id IN ({ph})"],
        "trip_updates",
    )

    old_snaps = [r[0] for r in cur.execute(
        "SELECT id FROM snapshots WHERE fetched_at_utc < ? AND id < ? ORDER BY id",
        (cutoff_ts, snap_limit),
    ).fetchall()]
    (sa_deleted,) = delete_in_batches(
        conn, old_snaps, ["DELETE FROM service_alerts WHERE snapshot_id IN ({ph})"], "service_alerts")

    # --- snapshots: only ones with zero remaining trip_updates/service_alerts referencing them.
    # platform_journeys/platform_calls no longer have a per-row snapshot_id (they're
    # upserted final-state, not one row per poll) -- first_seen_snapshot_id/
    # last_seen_snapshot_id are informational only and don't gate snapshot cleanup.
    (snapshots_deleted,) = delete_in_batches(
        conn, old_snaps,
        ["DELETE FROM snapshots WHERE id IN ({ph}) "
         "AND NOT EXISTS (SELECT 1 FROM trip_updates tu WHERE tu.snapshot_id = snapshots.id) "
         "AND NOT EXISTS (SELECT 1 FROM service_alerts sa WHERE sa.snapshot_id = snapshots.id)"],
        "snapshots",
    )

    print(f"\nDeleted: {tu_deleted} trip_updates, {stu_deleted} stop_time_updates, "
          f"{sa_deleted} service_alerts, {snapshots_deleted} snapshots.")

    if args.vacuum:
        print("Running VACUUM...")
        conn.execute("VACUUM")
        print("VACUUM done.")

    conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
