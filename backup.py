#!/usr/bin/env python3
"""Online SQLite backup; keep the last seven daily snapshots."""
import datetime
import sqlite3
from pathlib import Path

directory = Path('/var/lib/defense-booking/backups')
directory.mkdir(mode=0o700, exist_ok=True)
target = directory / (datetime.date.today().isoformat() + '.sqlite3')
with sqlite3.connect('/var/lib/defense-booking/booking.sqlite3') as source, sqlite3.connect(target) as dest:
    source.backup(dest)
for old in sorted(directory.glob('*.sqlite3'))[:-7]:
    old.unlink()
print('SQLite backup completed')
