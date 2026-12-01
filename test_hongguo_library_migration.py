import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import unittest
from unittest.mock import patch

import hongguo_library_migration as migration
from hongguo_download_library import DATABASE, MARKER, DownloadLibrary


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root, self.data = self.base / "films", self.base / "data"
        self.root.mkdir(); self.data.mkdir()
        (self.data / "hongguo").mkdir()
        self.old = self.root / "100.1 原电影"
        self.new = self.root / "200.1 原电影"
        self.old.mkdir()
        (self.old / "01.mp4").write_bytes(b"exact original bytes\x00\xff")
        (self.old / "sub").mkdir()
        (self.old / "sub" / "cover.jpg").write_bytes(b"cover unchanged")
        self.journal = self.base / "migration-backup"
        self.plan = {"root": str(self.root)}
        self.inventory = [{"folder": str(self.old), "title": "原电影", "family_key": "原电影", "number": 200, "season": 1,
                           "episode_count": 88, "directory_identity": migration._identity(self.old)}]
        self.mapping = [self.move(self.old, self.new)]
        payload = {"watch_entries": [{"folder_path": str(self.old), "folder_name": self.old.name,
                    "metadata_path": str(self.old / "简介.txt")}], "local_titles": [self.old.name],
                   "watch_links": {str(self.old): "1234567890123456789"},
                   "unrelated": str(self.root / (self.old.name+" longer"))}
        with closing(sqlite3.connect(self.data / "hongguo/hongguo.sqlite3")) as db, db:
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("CREATE TABLE watch_updates(event_key TEXT PRIMARY KEY,payload_json TEXT NOT NULL)")
            db.execute("INSERT INTO meta VALUES ('watch',?)", (json.dumps(payload),))
            db.execute("INSERT INTO watch_updates VALUES ('event',?)", (json.dumps({"local_folders": [str(self.old)]}),))
        with closing(sqlite3.connect(self.data / "projects.db")) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE projects(folder_path TEXT PRIMARY KEY,folder_name TEXT,cover_path TEXT)")
            db.execute("CREATE TABLE project_texts(folder_path TEXT REFERENCES projects(folder_path),original_text TEXT)")
            db.execute("INSERT INTO projects VALUES (?,?,?)", (str(self.old), self.old.name, str(self.old / "sub/cover.jpg")))
            db.execute("INSERT INTO project_texts VALUES (?,?)", (str(self.old), "original text preserved"))
        (self.data / "settings.json").write_text(json.dumps({"library_root": str(self.root)}), encoding="utf-8")
        (self.data / "hongguo/download-queue.json").write_text('{"version":1,"tasks":[]}', encoding="utf-8")

    def move(self, old, new):
        return {"old_path": str(old), "new_path": str(new), "directory_identity": migration._identity(old),
                "directory_mtime_ns": old.stat().st_mtime_ns}

    def run_migration(self, **kwargs):
        return migration.migrate_library(self.plan, self.data, approved_mapping=self.mapping,
            inventory_records=self.inventory, journal_dir=self.journal, **kwargs)

    def meta(self):
        with closing(sqlite3.connect(self.data / "hongguo/hongguo.sqlite3")) as db:
            return json.loads(db.execute("SELECT value FROM meta WHERE key='watch'").fetchone()[0])

    def test_dry_run_is_read_only_and_apply_needs_closed_app(self):
        report = self.run_migration()
        self.assertEqual((report["applied"], report["rename_count"], report["inventory_count"]), (False, 1, 1))
        self.assertTrue(self.old.is_dir())
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.data / "hongguo" / DATABASE).exists())
        with self.assertRaises(migration.MigrationError):
            self.run_migration(apply=True)
        self.assertFalse(self.journal.exists())

    def test_apply_preserves_all_contents_updates_paths_and_imports_unverified_inventory(self):
        original = {str(path.relative_to(self.old)): path.read_bytes() for path in self.old.rglob("*") if path.is_file()}
        report = self.run_migration(apply=True, app_closed=True)
        self.assertTrue(report["applied"])
        self.assertFalse(self.old.exists())
        self.assertEqual({str(path.relative_to(self.new)): path.read_bytes() for path in self.new.rglob("*") if path.is_file()}, original)
        metadata = self.meta()
        self.assertEqual(metadata["watch_entries"][0]["folder_name"], self.new.name)
        self.assertEqual(metadata["watch_entries"][0]["metadata_path"], str(self.new / "简介.txt"))
        self.assertEqual(metadata["local_titles"], [self.new.name])
        self.assertIn(str(self.new), metadata["watch_links"])
        self.assertEqual(metadata["unrelated"], str(self.root / (self.old.name+" longer")))
        with closing(sqlite3.connect(self.data / "projects.db")) as db:
            self.assertEqual(db.execute("SELECT folder_path,folder_name,cover_path FROM projects").fetchone(),
                (str(self.new), self.new.name, str(self.new / "sub/cover.jpg")))
            self.assertEqual(db.execute("SELECT * FROM project_texts").fetchone(), (str(self.new), "original text preserved"))
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
        with closing(sqlite3.connect(self.data / "hongguo" / DATABASE)) as db:
            self.assertEqual(db.execute("SELECT folder,number,episode_count FROM legacy_folders").fetchone(), (str(self.new), 200, 88))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM verified_episodes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT old_folder,new_folder FROM folder_renames").fetchone(), (str(self.old), str(self.new)))
        self.assertEqual(json.loads(Path(report["journal"]).read_text(encoding="utf-8"))["state"], "applied")

    def test_rejects_escape_collision_identity_change_and_parent_child_overlap(self):
        other = self.root / "outside-target"
        other.mkdir()
        cases = [[{**self.mapping[0], "new_path": str(self.base / "outside")}],
                 [{**self.mapping[0], "new_path": str(other)}],
                 [{**self.mapping[0], "directory_identity": [0, 0]}],
                 self.mapping+[self.move(self.old / "sub", self.old / "renamed-sub")]]
        for moves in cases:
            with self.subTest(moves=moves), self.assertRaises(migration.MigrationError):
                migration.migrate_library(self.plan, self.data, approved_mapping=moves,
                    inventory_records=self.inventory, journal_dir=self.journal, apply=True, app_closed=True)
            self.assertTrue(self.old.is_dir())
            self.assertFalse(self.journal.exists())

    def test_rejects_queue_or_central_provenance_impacted_by_rename(self):
        queue = self.data / "hongguo/download-queue.json"
        queue.write_text(json.dumps({"tasks": [{"target_folder": str(self.old)}]}), encoding="utf-8")
        with self.assertRaises(migration.MigrationError):
            self.run_migration()
        queue.write_text(json.dumps({"tasks": [{"base": str(self.root), "series": {"title": self.old.name}}]}), encoding="utf-8")
        with self.assertRaises(migration.MigrationError):
            self.run_migration()
        queue.write_text('{"tasks":[]}', encoding="utf-8")
        key = hashlib.sha256(migration._key(self.old / "sub").encode("utf-8")).hexdigest()
        (self.data / "hongguo/download-state" / key).mkdir(parents=True)
        with self.assertRaises(migration.MigrationError):
            self.run_migration()
        self.assertFalse(self.journal.exists())

    def test_database_failure_restores_directories_and_previous_database_rows(self):
        before = self.meta()
        original = migration._rewrite_databases
        def failure(*args):
            original(*args)
            raise OSError("simulated database failure after commit")
        with patch.object(migration, "_rewrite_databases", side_effect=failure), self.assertRaises(migration.MigrationError):
            self.run_migration(apply=True, app_closed=True)
        self.assertEqual(self.meta(), before)
        self.assertTrue(self.old.is_dir())
        self.assertFalse(self.new.exists())
        self.assertEqual((self.old / "01.mp4").read_bytes(), b"exact original bytes\x00\xff")
        self.assertEqual(json.loads((self.journal / "journal.json").read_text(encoding="utf-8"))["state"], "rolled-back")

    def test_registry_import_failure_restores_marker_and_database_together(self):
        with patch.object(DownloadLibrary, "import_legacy", side_effect=OSError("cannot import")), self.assertRaises(migration.MigrationError):
            self.run_migration(apply=True, app_closed=True)
        self.assertTrue(self.old.exists())
        self.assertFalse((self.data / "hongguo" / DATABASE).exists())
        self.assertFalse((self.data / "hongguo" / MARKER).exists())

    def test_rename_failure_rolls_back_every_sibling_without_overwriting(self):
        second = self.root / "101.1 second"
        second.mkdir(); (second / "keep.txt").write_text("keep")
        self.mapping.append(self.move(second, self.root / "201.1 second"))
        original = migration._rename
        def fail_persistently(*args):
            if Path(args[0]) == second:
                raise PermissionError("this untouched source stays locked")
            return original(*args)
        with patch.object(migration, "_rename", side_effect=fail_persistently), self.assertRaises(migration.MigrationError):
            self.run_migration(apply=True, app_closed=True)
        self.assertTrue(self.old.is_dir())
        self.assertEqual((second / "keep.txt").read_text(), "keep")
        self.assertFalse(any(path.name.startswith(".hongguo-migrate-") for path in self.root.iterdir()))

    def test_interrupted_after_rename_recovers_from_identity_not_journal_phase(self):
        original = migration._atomic_json
        def interrupt_write(path, value):
            if value.get("state") == "finalizing" and any(move["phase"] == "new" for move in value["moves"]):
                raise SystemExit("crash after rename but before phase journal write")
            return original(path, value)
        with patch.object(migration, "_atomic_json", side_effect=interrupt_write), self.assertRaises(SystemExit):
            self.run_migration(apply=True, app_closed=True)
        self.assertTrue(self.new.is_dir())
        report = migration.recover_migration(self.journal / "journal.json", root=self.root, data_dir=self.data, app_closed=True)
        self.assertTrue(report["rolled_back"])
        self.assertTrue(self.old.is_dir())
        self.assertEqual(self.meta()["watch_entries"][0]["folder_path"], str(self.old))

    def test_same_parent_nested_move_leaves_container_unchanged(self):
        container = self.root / "526"
        container.mkdir()
        old = container / "526.1 nested"
        old.mkdir(); (old / "film.mp4").write_bytes(b"nested bytes")
        new = container / "544.1 nested"
        self.mapping = [self.move(old, new)]
        self.inventory = [{"folder": str(old), "title": "nested", "number": 544, "season": 1}]
        identity = migration._identity(container)
        self.run_migration(apply=True, app_closed=True)
        self.assertEqual(migration._identity(container), identity)
        self.assertEqual((new / "film.mp4").read_bytes(), b"nested bytes")
        self.assertTrue(self.old.is_dir())

    def test_two_phase_swap_preserves_both_directory_identities(self):
        second = self.root / "200.1 原电影"
        second.mkdir(); (second / "different.mp4").write_bytes(b"second bytes")
        self.mapping = [self.move(self.old, second), self.move(second, self.old)]
        self.inventory = []
        self.run_migration(apply=True, app_closed=True)
        self.assertEqual((self.old / "different.mp4").read_bytes(), b"second bytes")
        self.assertEqual((second / "01.mp4").read_bytes(), b"exact original bytes\x00\xff")

    def test_junction_candidate_is_rejected_without_creating_journal(self):
        def is_junction(path):
            return path == self.old
        with patch.object(Path, "is_junction", autospec=True, side_effect=is_junction), self.assertRaises(migration.MigrationError):
            self.run_migration(apply=True, app_closed=True)
        self.assertFalse(self.journal.exists())

    def test_unresolved_inventory_does_not_create_numbered_family(self):
        self.mapping = []
        self.inventory = [{"folder": str(self.old), "title": self.old.name, "number": None, "family_key": None,
                           "import_classification": "unresolved-container"}]
        self.run_migration(apply=True, app_closed=True)
        with closing(sqlite3.connect(self.data / "hongguo" / DATABASE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM families").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT number FROM legacy_folders").fetchone()[0], None)


if __name__ == "__main__":
    unittest.main()
