import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import directory
from bbc_slop_blocker import diagnostics, ledger, management, storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory.use(self)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.old = self.root / "old"
        self.live = self.root / "BBC_SLOP" / "db"
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(
            patch.dict(
                os.environ,
                {"BBC_STATE": str(self.live), "BBC_LEGACY_STATE": str(self.old)},
            )
        )

    def test_shared_history_unfinished_run_and_undo(self):
        actor = ledger.Profile("owner", "123", "Owner", False)
        with ledger.shell(self.old) as (db, key):
            owner = ledger.bind(db, key, actor)
            run = ledger.start(db, owner, ledger.BLOCK)
            for row in ledger.targets(db, owner, ledger.BLOCK, "all")[:11]:
                if row["locator"] == "bbciplayer":
                    continue
                seen = ledger.Profile(
                    row["locator"],
                    str(50000 + row["target_key"]),
                    row["display_name"],
                    True,
                )
                bound = ledger.validate_target(db, row, seen, actor, ledger.BLOCK)
                action = ledger.reserve(db, run, owner, ledger.BLOCK, bound, seen, False)
                ledger.resolve(db, action, None if seen.handle == "bbcradio2" else True)
            management.insert(db, [("added_here", "Custom Test", "news")])
            with contextlib.closing(diagnostics.RunLog(db, {"scope": "all", "op": 1})) as report:
                report.add("11/69 Checking @bbcradio2")
                report.finish({"status": "OPEN", "logout": "Logout not verified.", "run_id": run})
            with self.assertRaises(ledger.Halt), ledger.shell(self.live):
                self.fail("Migration must respect the running legacy worker")
        before = {p.name: p.read_bytes() for p in self.old.iterdir() if p.name != "running.lock"}
        self.assertEqual(storage.report_directory(self.live), self.old)
        self.assertEqual(diagnostics.state_dir(), self.live)
        with ledger.shell(self.live) as (new, new_key):
            self.assertEqual(new_key, key)
            self.assertEqual(ledger.bind(new, new_key, actor), owner)
            self.assertEqual(len(ledger.targets(new, owner, ledger.UNDO, "all", everyone=True)), 9)
            run_id, pending = ledger.interrupted(new, owner)
            self.assertEqual(run_id, run)
            self.assertEqual([p["locator"] for p in pending], ["bbcradio2"])
            self.assertEqual(len(ledger.targets(new, owner, 1, "all", everyone=True)), 70)
            self.assertIn("@bbcradio2", diagnostics.latest(self.live))
            management.insert(new, [("next_version", "Another test", "shows")])
        self.assertEqual(storage.report_directory(self.live), self.live)
        self.assertEqual(
            before,
            {p.name: p.read_bytes() for p in self.old.iterdir() if p.name != "running.lock"},
        )
        self.old.rename(self.root / "archived")
        with ledger.shell(self.live) as (again, again_key):
            self.assertEqual(again_key, key)
            self.assertEqual(len(ledger.targets(again, owner, 1, "all", everyone=True)), 71)
            self.assertEqual(ledger.interrupted(again, owner)[0], run)
            self.assertFalse(again.execute("PRAGMA foreign_key_check").fetchall())

    def test_different_account_stays_separate(self):
        with ledger.shell(self.old) as (db, key):
            management.insert(db, [("added_here", "Custom Test", "news")])
        separate = self.root / "second-shell"
        with ledger.shell(separate) as (db2, key2):
            self.assertNotEqual(key2, key)
            self.assertEqual(len(ledger.targets(db2, None, 1, "all")), 69)
        self.assertFalse(self.live.exists())

    def test_wrong_pair_and_partial_history_stop_without_overwriting(self):
        with ledger.shell(self.old) as (db, key):
            ledger.bind(db, key, ledger.Profile("owner", "123", "Owner", False))
        (self.old / "shell.key").write_bytes(os.urandom(32))
        with (
            self.assertRaisesRegex(ledger.Halt, "does not match"),
            ledger.shell(self.live),
        ):
            self.fail("Mismatched import")
        self.assertFalse((self.live / "ledger.db").exists())
        self.assertFalse((self.live / "shell.key").exists())
        (self.old / "shell.key").write_bytes(key)
        (self.live / "ledger.db").write_bytes(b"preserve")
        with self.assertRaisesRegex(ledger.Halt, "Incomplete"), ledger.shell(self.live):
            self.fail("Overwrote partial destination")
        self.assertEqual((self.live / "ledger.db").read_bytes(), b"preserve")
        (self.live / "ledger.db").unlink()
        (self.old / "shell.key").unlink()
        with self.assertRaisesRegex(ledger.Halt, "Incomplete"), ledger.shell(self.live):
            self.fail("Started fresh despite missing old key")

    def test_bad_backup_does_not_publish(self):
        with ledger.shell(self.old):
            pass
        (self.old / "diagnostics.db").write_bytes(b"invalid sqlite")
        with self.assertRaises(sqlite3.DatabaseError), ledger.shell(self.live):
            self.fail("Accepted broken log")
        self.assertEqual([f.name for f in self.live.iterdir()], ["running.lock"])
        self.assertEqual((self.old / "diagnostics.db").read_bytes(), b"invalid sqlite")

    def test_new_files_only_and_recovery_on_collision(self):
        stage = self.root / "stage"
        stage.mkdir()
        self.live.mkdir(parents=True)
        (stage / "ledger.db").write_bytes(b"candidate")
        (stage / "shell.key").write_bytes(b"key")
        (self.live / "ledger.db").write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            storage.publish(stage, self.live)
        self.assertFalse((self.live / "shell.key").exists())
        self.assertEqual((self.live / "ledger.db").read_bytes(), b"original")

    def test_shared_folder_from_clean_start(self):
        with ledger.shell(self.live) as (db, key):
            self.assertEqual(len(ledger.targets(db, None, 1, "all")), 69)
            self.assertEqual(db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                Path(db.execute("PRAGMA database_list").fetchone()[2]).parent, self.live
            )
        shutil.copytree(self.live, self.old)
        (self.old / "shell.key").write_bytes(b"bad")
        with ledger.shell(self.live) as (_, second):
            self.assertEqual(second, key)
