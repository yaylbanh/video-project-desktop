from pathlib import Path
from contextlib import closing
import os
import sqlite3
import tempfile
import unittest

from release_backup import backup_portable


class ReleaseBackupTests(unittest.TestCase):
    def test_live_wal_database_and_locked_runtime_file_produce_consistent_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, destination = root / "portable", root / "backup"
            data = source / "data/hongguo"
            data.mkdir(parents=True)
            (source / "app.exe").write_bytes(b"original binary")
            profile = data / "search-browser-cache/active-profile"
            profile.mkdir(parents=True)
            (profile / "cache").write_bytes(b"temporary")
            with closing(sqlite3.connect(data / "hongguo.sqlite3")) as live:
                live.execute("PRAGMA journal_mode=WAL")
                live.execute("CREATE TABLE updates(title TEXT)")
                live.execute("INSERT INTO updates VALUES('saved alert')")
                live.commit()
                live.execute("INSERT INTO updates VALUES('uncommitted alert')")
                with (data / "hongguo-scan.lock").open("w+b") as lock:
                    lock.write(b"0")
                    lock.flush()
                    lock.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    try:
                        backup_portable(source, destination)
                    finally:
                        if os.name == "nt":
                            lock.seek(0)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                live.rollback()
            snapshot = destination / "data/hongguo/hongguo.sqlite3"
            with closing(sqlite3.connect(snapshot)) as restored:
                self.assertEqual(restored.execute("SELECT title FROM updates").fetchall(), [('saved alert',)])
                self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual((destination / "app.exe").read_bytes(), b"original binary")
            self.assertFalse((destination / "data/hongguo/hongguo-scan.lock").exists())
            self.assertFalse((destination / "data/hongguo/search-browser-cache").exists())

    def test_existing_backup_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, destination = root / "portable", root / "backup"
            source.mkdir()
            destination.mkdir()
            marker = destination / "keep"
            marker.write_text("existing", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                backup_portable(source, destination)
            self.assertEqual(marker.read_text(encoding="utf-8"), "existing")
