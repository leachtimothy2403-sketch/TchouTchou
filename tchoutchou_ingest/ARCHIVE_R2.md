# R2 archive: keeping all data without filling the VPS

Added 2026-10-16. The VPS disk has run out four times since August. The fix is to stop
treating the VPS as the place where history lives.

## How it works

| Where | What | Size |
|---|---|---|
| **VPS (SQLite)** | Permanent stats the API/app reads (`train_stats`, `station_stats`, platform stats…), plus a short working window of raw + platform detail | Bounded. Stops growing once retention is lowered |
| **Cloudflare R2** | Every complete day of raw data (incl. `raw_gzip` blobs), platform detail and `trip_finals`, as daily Parquet files. Plus a nightly copy of the stats tables | Grows forever, pay per GB ($0.015/GB-month, first 10 GB free, no egress fees) |

Nightly order (`run_daily_maintenance.bat`):

```
aggregate -> repair -> verify -> archive_to_r2 -> purge_raw -> purge_platform -> strip_raw_blobs
```

- `archive_to_r2.py` uploads every complete UTC day not yet archived. It records a day in the
  `archive_state` table only after R2 confirms every file (size + MD5 + row count).
- The three purge scripts run with `--require-archived` (see `archive_gate.py`). They
  **never delete a day that isn't recorded in `archive_state`**. If the archive fails one
  night, those days just stay on the VPS and are retried the next night.
- Safety valve: if archiving has been failing for more than 7 days, the purges delete the
  older days anyway, with a WARNING in `daily_maintenance.log`. Without this, a broken
  archive (expired token, say) would block every purge until the disk filled and
  collection stopped.
- If `r2.env` doesn't exist, the bat skips archiving and purges exactly as before. That
  makes it safe to deploy this before R2 is set up.

Bucket layout (Hive-style partitions, so DuckDB reads a whole dataset with one glob):

```
tchoutchou/raw/{snapshots,trip_updates,stop_time_updates,service_alerts,ingestion_log}/day=YYYY-MM-DD/*.parquet
tchoutchou/platform/{platform_journeys,platform_calls}/day=YYYY-MM-DD/*.parquet   (by calendar_date, archived 2 days late)
tchoutchou/trip_finals/trip_finals/day=YYYY-MM-DD/*.parquet                      (by created_at_utc)
tchoutchou/permanent/latest/<table>.parquet          (overwritten nightly)
tchoutchou/permanent/weekly/YYYY-Www/<table>.parquet (one dated copy per ISO week)
```

## Setup (one time)

1. **Cloudflare dashboard → R2 → Create bucket.** Name it e.g. `tchoutchou-archive` and
   leave the location on Automatic (or pick EU).
2. **R2 → Manage API tokens → Create API token.** Choose "Object Read & Write",
   restricted to that bucket. Keep the Access Key ID and Secret Access Key; the secret is
   only shown once. Your Account ID is on the R2 overview page.
3. On the VPS, after `git pull`:
   ```powershell
   cd C:\TchouTchou\tchoutchou_ingest
   .venv\Scripts\pip.exe install -r requirements.txt
   copy r2.env.example r2.env
   notepad r2.env          # fill in the 4 values
   ```
4. **Measure first (uploads nothing):**
   ```powershell
   .venv\Scripts\python.exe archive_to_r2.py --db tchoutchou.db --dry-run --datasets raw --only-day 2026-10-15
   ```
   This shows the real Parquet size of one day of raw data, i.e. the daily R2 growth.
5. **First real run, by hand** (catches up all days still on the VPS: ~5 raw days,
   ~30 platform days, all `trip_finals` since August):
   ```powershell
   .venv\Scripts\python.exe archive_to_r2.py --db tchoutchou.db
   ```
   It should end with `0 failure(s)`. It needs ~2 GB free for temp files and refuses to
   start otherwise. Each file is deleted as soon as it's uploaded.
6. Check from the VPS (or your laptop, with the same `r2.env`):
   ```powershell
   .venv\Scripts\python.exe query_archive.py
   ```

From then on it runs inside the nightly job.

## Lowering local retention (after a few clean nights)

Once `daily_maintenance.log` shows `archive_to_r2 done: … 0 failure(s)` for a few nights,
edit the top of `run_daily_maintenance.bat`:

```
set RAW_DAYS=2
set PLATFORM_DAYS=7
set BLOB_HOURS=6
```

That frees roughly 3 days × ~2.7 GB of raw data inside the db, plus the older platform
rows. SQLite reuses that space, so the file stops growing. It only shrinks on disk
after a one-off compaction:

```powershell
Stop-Service TchouTchouIngest
.venv\Scripts\python.exe compact_db.py --db tchoutchou.db
```

`compact_db.py` writes a compacted copy, checks it, and prints the swap and restart steps.
It needs free disk ≥ the *live* data (file size minus free space inside), not 2× the
file. It refuses to start if that space isn't there.

## Querying the archive

`query_archive.py` exposes every archived table as a DuckDB view with its SQLite name
plus a `day` column. The stats tables are exposed as `perm_<name>`.

```powershell
.venv\Scripts\python.exe query_archive.py "SELECT day, COUNT(*) FROM stop_time_updates WHERE day >= '2026-10-01' GROUP BY day ORDER BY day"
```

Filter on `day` so DuckDB only opens those days' files. The app should not query R2
per request. Anything the app needs from history gets computed into a small SQLite table
on the VPS, the same pattern as `train_stats`.

## Not done yet

- `trip_finals` is archived but not yet purged locally (~19 MB/day). Add a gated purge
  later if it matters.
- `query_archive.py`'s R2 connection (DuckDB `r2://` secret) was tested only against a
  local copy of the files, not live R2. Step 6 above is its first real test.
