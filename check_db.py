import sqlite3
from pathlib import Path

conn = sqlite3.connect("data/projects.db")
rows = conn.execute("SELECT folder_path, status FROM projects WHERE status='done' LIMIT 10").fetchall()
print("done rows:", len(rows))
for r in rows[:5]:
    print(repr(r))

all_rows = conn.execute("SELECT COUNT(*), status FROM projects GROUP BY status").fetchall()
print("\nAll counts by status:")
for r in all_rows:
    print(r)

# Check parent paths of done projects
done_rows = conn.execute("SELECT folder_path FROM projects WHERE status='done' LIMIT 5").fetchall()
print("\nParent paths of done projects:")
for r in done_rows:
    print(repr(str(Path(r[0]).parent)))

conn.close()
print("\ndownload_root from settings:", open("data/settings.json").read())
