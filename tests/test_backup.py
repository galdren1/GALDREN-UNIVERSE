import sqlite3
import tempfile
import unittest
from pathlib import Path

from backup import backup_database


class BackupTests(unittest.TestCase):
    def test_backup_is_valid_and_preserves_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.sqlite3"
            destination = Path(temp_dir) / "backup.sqlite3"
            db = sqlite3.connect(source)
            try:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('test-only')")
                db.commit()
            finally:
                db.close()

            backup_database(source, destination)

            db = sqlite3.connect(destination)
            try:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 1)
            finally:
                db.close()

    def test_refuses_source_as_destination(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.sqlite3"
            sqlite3.connect(source).close()
            with self.assertRaises(ValueError):
                backup_database(source, source)

    def test_refuses_to_overwrite_existing_backup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.sqlite3"
            destination = Path(temp_dir) / "backup.sqlite3"
            sqlite3.connect(source).close()
            destination.write_text("keep", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                backup_database(source, destination)
            self.assertEqual(destination.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
