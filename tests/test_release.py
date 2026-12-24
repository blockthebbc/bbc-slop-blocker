from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import directory

from bbc_slop_blocker.build import AS_OF, build, validate
from bbc_slop_blocker.catalogue import connect, revise_target

DB = directory.database()


class Release(unittest.TestCase):
    def test_version_conflict_rolls_back_and_file_reopens(self):
        with tempfile.TemporaryDirectory() as root:
            work = Path(root) / "test.db"
            work.write_bytes(DB.read_bytes())
            with connect(work) as db:
                old = db.execute("SELECT * FROM v_catalogue WHERE target_uid='T-0001'").fetchone()
                args = dict(
                    locator=old["locator"],
                    native_id="123",
                    review_status="APPROVED",
                    evidence_url="https://example.invalid/test",
                    at_ms=AS_OF + 5000,
                )
                key = revise_target(db, old["target_key"], **args)
                with self.assertRaises(ValueError):
                    revise_target(db, old["target_key"], **args)
                args.update(native_id="456", at_ms=AS_OF + 6000)
                with self.assertRaises(sqlite3.IntegrityError):
                    revise_target(db, key, **args)
            with connect(work) as db:
                row = db.execute(
                    "SELECT * FROM v_block_candidates WHERE target_uid='T-0001'"
                ).fetchone()
                self.assertEqual((row["target_key"], row["native_id"]), (key, "123"))
                self.assertFalse(db.execute("SELECT * FROM v_quality_issues").fetchall())
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_rebuild_will_not_overwrite_history(self):
        with self.assertRaises(FileExistsError):
            build(DB)
        with closing(sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            validate(db)
            self.assertEqual(db.execute("SELECT count(*) FROM dim_profile").fetchone()[0], 0)
