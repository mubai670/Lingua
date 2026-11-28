import errno
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from issue_reader import storage


class ReaderStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.original = self.folder / "default" / storage.DATABASE_NAME
        self.config = self.folder / "config" / "storage.json"
        settings = patch.multiple(storage, DEFAULT_DIRECTORY=self.original.parent, CONFIG_PATH=self.config)
        settings.start()
        self.addCleanup(settings.stop)

    def open_store(self):
        store = storage.ReaderStore()
        self.addCleanup(lambda: store.db.close())
        return store

    def seed_store(self):
        store = self.open_store()
        store.set_setting("appearance", {"bodyZoom": 110})
        store.set_translation("paragraph", "第一版")
        store.set_candidate("paragraph", "第二版")
        store.choose_translation("paragraph", "candidate", "第二版")
        store.set_candidate("paragraph", "第三版")
        return store

    def test_schema_upgrade_preserves_existing_translations_and_settings(self):
        self.original.parent.mkdir()
        with closing(sqlite3.connect(self.original)) as legacy:
            legacy.executescript("""
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE translations (key TEXT PRIMARY KEY, text TEXT);
                INSERT INTO settings VALUES ('auto', 'false');
                INSERT INTO translations VALUES ('legacy', '旧译文');
            """)
        store = self.open_store()
        self.assertFalse(store.setting("auto"))
        self.assertEqual(store.translation("legacy"), "旧译文")
        self.assertEqual(store.translation_versions("legacy"), {"previous": "", "candidate": ""})
        self.assertTrue(store.set_candidate("legacy", "新译文"))

    def test_candidates_require_current_expected_value_and_previous_can_be_restored(self):
        store = self.open_store()
        store.set_translation("paragraph", "第一版")
        self.assertTrue(store.set_candidate("paragraph", "第二版"))
        self.assertFalse(store.set_candidate("paragraph", "第一版"))
        self.assertEqual(store.translation("paragraph"), "第一版")
        self.assertFalse(store.choose_translation("paragraph", "candidate", "过期候选"))
        self.assertEqual(store.translation_versions("paragraph")["candidate"], "第二版")
        self.assertTrue(store.choose_translation("paragraph", "candidate", "第二版"))
        store.set_translation("paragraph", "迟到的译文")
        self.assertEqual(store.translation("paragraph"), "第二版")
        self.assertTrue(store.choose_translation("paragraph", "previous", "第一版"))
        self.assertEqual(store.translation("paragraph"), "第一版")
        self.assertEqual(store.translation_versions("paragraph"), {"previous": "第二版", "candidate": ""})

    def test_move_removes_idle_source_and_reopens_all_data_at_new_location(self):
        store = self.seed_store()
        destination = self.folder / "新位置"
        self.assertTrue(store.move_to(destination))
        self.assertEqual(store.directory, destination)
        self.assertFalse(any(self.original.parent.iterdir()))
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), {"directory": str(destination)})
        store.db.close()

        reopened = self.open_store()
        self.assertEqual(reopened.path, destination / storage.DATABASE_NAME)
        self.assertEqual(reopened.setting("appearance"), {"bodyZoom": 110})
        self.assertEqual(reopened.translation("paragraph"), "第二版")
        self.assertEqual(reopened.translation_versions("paragraph"), {"previous": "第一版", "candidate": "第三版"})
        self.assertEqual(reopened.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_move_without_hard_links(self):
        store = self.seed_store()
        destination = self.folder / "removable-drive"
        with patch.object(storage.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")):
            self.assertTrue(store.move_to(destination))
        self.assertEqual(store.path, destination / storage.DATABASE_NAME)
        self.assertEqual(store.translation("paragraph"), "第二版")
        self.assertFalse(self.original.exists())

    def test_existing_destination_is_not_replaced(self):
        store = self.seed_store()
        destination = self.folder / "occupied"
        destination.mkdir()
        existing = destination / storage.DATABASE_NAME
        existing.write_bytes(b"existing user file")
        with self.assertRaises(storage.StorageError):
            store.move_to(destination)
        self.assertEqual(existing.read_bytes(), b"existing user file")
        self.assertTrue(self.original.is_file())
        self.assertFalse(self.config.exists())
        self.assertEqual(store.translation("paragraph"), "第二版")

    def test_failed_config_write_keeps_source_live_and_removes_staged_destination(self):
        store = self.seed_store()
        destination = self.folder / "failed-move"
        with patch.object(storage, "_write_pointer", side_effect=OSError(errno.ENOSPC, "test")):
            with self.assertRaises(storage.StorageError):
                store.move_to(destination)
        self.assertEqual(store.path, self.original)
        self.assertTrue(self.original.is_file())
        self.assertFalse(self.config.exists())
        self.assertFalse(any(destination.iterdir()))
        store.set_setting("after-failed-move", True)
        self.assertTrue(self.open_store().setting("after-failed-move"))
