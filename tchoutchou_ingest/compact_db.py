#!/usr/bin/env python3
"""
One-off compaction of tchoutchou.db into a new, smaller file (2026-10-16).

Deleting rows never shrinks a SQLite file: freed pages stay inside it for reuse. After
lowering local retention (see ARCHIVE_R2.md), this writes a compacted copy that holds
only the live data. It needs free disk >= live data (file size minus free pages), not
2x the file like an in-place VACUUM. It refuses to start if that space isn't there.

Stop the collector first so no rows are written to the old file during the copy:
    Stop-Service TchouTchouIngest
    .venv\\Scripts\\python.exe compact_db.py --db tchoutchou.db
    # then follow the swap steps it prints, and Start-Service TchouTchouIngest
"""
import argparse
import shutil
import sqlite3
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="tchoutchou.db")
    ap.add_argument("--out", default="tchoutchou_compact.db")
    args = ap.parse_args()

    src, out = Path(args.db), Path(args.out)
    if out.exists():
        sys.exit(f"{out} already exists -- delete or rename it first.")
    conn = sqlite3.connect(src, timeout=60)
    ps = conn.execute("PRAGMA page_size").fetchone()[0]
    total = conn.execute("PRAGMA page_count").fetchone()[0] * ps
    free_inside = conn.execute("PRAGMA freelist_count").fetchone()[0] * ps
    live = total - free_inside
    disk_free = shutil.disk_usage(out.resolve().parent).free
    print(f"file {total/1e9:.2f} GB, free inside {free_inside/1e9:.2f} GB, live data {live/1e9:.2f} GB, "
          f"disk free {disk_free/1e9:.2f} GB")
    if disk_free < live * 1.1 + 1e9:
        sys.exit("Not enough free disk for the compacted copy (need live data + 10% + 1 GB). Nothing changed.")

    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"Writing {out} ... (can take a while)")
    conn.execute("VACUUM INTO ?", (str(out),))
    conn.close()

    new = sqlite3.connect(out)
    check = new.execute("PRAGMA quick_check").fetchone()[0]
    new.execute("PRAGMA journal_mode=WAL")
    new.close()
    if check != "ok":
        sys.exit(f"quick_check on {out} returned {check!r} -- do NOT swap; keep using {src}.")
    print(f"\nDone: {out} is {out.stat().st_size/1e9:.2f} GB and passed quick_check.")
    print("To swap (collector still stopped):")
    print(f"  Rename-Item {src} {src.stem}_old.db")
    print(f"  Remove-Item {src.name}-wal, {src.name}-shm -ErrorAction SilentlyContinue")
    print(f"  Rename-Item {out} {src.name}")
    print("  Start-Service TchouTchouIngest")
    print(f"  # once the collector is running fine again: Remove-Item {src.stem}_old.db")


if __name__ == "__main__":
    main()
