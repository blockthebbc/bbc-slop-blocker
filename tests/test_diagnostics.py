import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import directory
from bbc_slop_blocker import diagnostics as diag
from bbc_slop_blocker import ledger
from bbc_slop_blocker.dashboard import Progress
from bbc_slop_blocker.mylist import KINDS


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory.use(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shell = ledger.shell(self.root)
        with contextlib.redirect_stdout(io.StringIO()):
            self.db, self.secret = shell.__enter__()
        self.addCleanup(shell.__exit__, None, None, None)
        self.request = {"op": 1, "scope": "all"}
        self.result = {
            "status": "OPEN",
            "error": "Readback failed for @bbcradio2.",
            "logout": "Logout not verified.",
            "requested": 69,
            "changed_count": 9,
            "skipped": 1,
            "unresolved_count": 1,
        }

    def test_pre_upgrade_ledger_read_only(self):
        actor = ledger.Profile("private.operator", "111111111111", "Tester", False)
        owner = ledger.bind(self.db, self.secret, actor)
        run = ledger.start(self.db, owner, ledger.BLOCK)
        for i, row in enumerate(ledger.targets(self.db, owner, ledger.BLOCK, "all")[:11]):
            if row["locator"] == "bbciplayer":
                continue
            seen = ledger.Profile(row["locator"], str(900000000000 + i), row["display_name"], True)
            target = ledger.validate_target(self.db, row, seen, actor, ledger.BLOCK)
            key = ledger.reserve(self.db, run, owner, ledger.BLOCK, target, seen, False)
            ledger.resolve(self.db, key, None if row["locator"] == "bbcradio2" else True)
        before = (self.root / "ledger.db").read_bytes()
        report = diag.latest(self.root)
        self.assertIn("Confirmed 9", report)
        self.assertIn("Unconfirmed  @bbcradio2", report)
        self.assertIn("Status OPEN", report)
        self.assertIn("did not record skips", report)
        self.assertNotIn("bbciplayer", report)
        self.assertNotIn(actor.uid, report)
        self.assertNotIn("private.operator", report)
        result = subprocess.run(
            [sys.executable, "-m", "bbc_slop_blocker.diagnostics", "--state", str(self.root)],
            capture_output=True,
            check=True,
            text=True,
            encoding="utf-8",
            cwd=Path(__file__).resolve().parents[1],
        )
        self.assertEqual(result.stdout.strip(), report)
        self.assertEqual((self.root / "ledger.db").read_bytes(), before)
        self.assertFalse((self.root / "diagnostics.db").exists())

    def test_committed_events_survive_interruption_and_no_secrets(self):
        with contextlib.closing(diag.RunLog(self.db, self.request)) as log:
            log.add("11/69 Checking @bbcradio2")
            log.add("Signed in as @private.operator")
            log.add("https://example.invalid/secret")
            log.add("12345678901234567")
        text = diag.latest(self.root)
        self.assertIn("interrupted", text)
        self.assertIn("11/69 Checking @bbcradio2", text)
        for value in ("private.operator", "secret", "12345678901234567"):
            self.assertNotIn(value, text)
            self.assertNotIn(value.encode(), (self.root / "diagnostics.db").read_bytes())

    def test_retention_separate_from_undo_history(self):
        for i in range(diag.KEEP + 2):
            log = diag.RunLog(self.db, self.request)
            log.add(f"Run {i}")
            report, saved = log.finish(self.result)
            self.assertTrue(saved)
        self.assertEqual(report, diag.latest(self.root))
        with contextlib.closing(diag.readonly(self.root / "diagnostics.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempt").fetchone()[0], diag.KEEP)
            self.assertEqual(db.execute("SELECT count(*) FROM event").fetchone()[0], diag.KEEP * 4)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)

    def test_no_storage_still_returns_copyable_log(self):
        (self.root / "diagnostics.db").mkdir()
        log = diag.RunLog(self.db, self.request)
        log.add("Skipped @bbciplayer")
        text, saved = log.finish(self.result)
        self.assertFalse(saved)
        self.assertIn("Skipped @bbciplayer", text)
        self.assertIn("Unconfirmed 1", text)
        self.assertIn("Logout not verified", text)
        self.assertIn("ERROR", text)

    def test_live_denominator_counts_unique_profiles(self):
        items = ledger.targets(self.db, None, ledger.BLOCK, "all")
        meter = Progress()
        meter.plan(items, 1, 20)
        kinds = {kind for kind, _ in meter.entries.values()}
        meter.begin(1, 20)
        self.assertIsNone(meter.snapshot()["eta"])
        for row in items[:20]:
            meter.update(row, "working")
        for row in items[:11]:
            meter.update(row, "changed")
        meter.update(items[3], "skipped")
        meter.update(items[10], "uncertain")
        meter.started -= 9
        data = meter.snapshot()
        self.assertEqual(
            (
                data["total"],
                data["done"],
                data["changed"],
                data["skipped"],
                data["uncertain"],
            ),
            (69, 11, 9, 1, 1),
        )
        self.assertEqual(sum(g["total"] for g in data["groups"]), 69)
        self.assertEqual([g["code"] for g in data["groups"]], [k for k in KINDS if k in kinds])
        self.assertGreater(data["eta"], 0)
        self.assertEqual(data["batches"], 4)
        meter.finish("OPEN")
        self.assertIsNone(meter.snapshot()["eta"])
        self.assertNotIn("bbcradio2", str(data))
