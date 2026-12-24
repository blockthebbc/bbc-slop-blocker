import sqlite3
import unittest

import directory

DB = directory.database()
DAY, T = 20261222, 1797897600000


class Database(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        src = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            src.backup(self.db)
        finally:
            src.close()
        self.db.row_factory = sqlite3.Row
        self.q = self.db.execute
        self.q("PRAGMA foreign_keys=ON")
        self.q("PRAGMA recursive_triggers=ON")
        self.idx = 0
        for k in [1, 2]:
            self.q("INSERT INTO dim_profile VALUES(?,?,?)", (k, str(k) * 32, str(k) * 64))

    def scalar(self, sql, args=()):
        return self.q(sql, args).fetchone()[0]

    def subject(self, code):
        return self.scalar("SELECT subject_key FROM dim_subject WHERE subject_code=?", (code,))

    def target(self, code, uid, native, locator, version=1, status="APPROVED", platform=1):
        time = T + version
        self.q("SAVEPOINT catalogue_change")
        try:
            self.q(
                "UPDATE dim_target SET valid_to_ms=? WHERE target_uid=? AND is_current=1",
                (time, uid),
            )
            key = self.q(
                """INSERT INTO dim_target(target_uid,locator,native_id,review_status,evidence_url,valid_from_ms)
                      VALUES(?,?,?,?,'https://example.invalid/fixture',?)""",
                (uid, locator, native, status, time),
            ).lastrowid
            self.q(
                "INSERT INTO fact_catalogue VALUES(?,?,?,?)",
                (key, self.subject(code), platform, DAY),
            )
        except sqlite3.IntegrityError:
            self.q("ROLLBACK TO catalogue_change")
            raise
        finally:
            self.q("RELEASE catalogue_change")
        return self.q("SELECT * FROM v_catalogue WHERE target_key=?", (key,)).fetchone()

    def item(self, code="BBC", native="1000"):
        return self.target(code, "TEST-" + native, native, "test_" + native)

    def start(self, op=1, profile=1, share=0, platform=1):
        self.idx += 1
        self.time = T + 100 * self.idx
        self.run_id = f"{self.idx:032x}"
        self.profile, self.op, self.platform = profile, op, platform
        self.q(
            """INSERT INTO fact_run(run_id,profile_key,platform_key,operation_key,started_ms,share_counts)
             VALUES(?,?,?,?,?,?)""",
            (self.run_id, profile, platform, op, self.time, share),
        )

    def finish(self, status="COMPLETE"):
        self.q(
            "UPDATE fact_run SET finished_ms=?,status=? WHERE run_id=?",
            (self.time + 20, status, self.run_id),
        )

    def reserve(self, row, before=0, tick=None, undo=None, native=None, outcome=1, after=None):
        resolved = None if outcome == 1 else self.time + 2
        return self.q(
            """INSERT INTO fact_target_action(run_id,profile_key,platform_key,operation_key,subject_key,
           target_key,outcome_key,checked_ms,resolved_ms,observed_native_id,blue_tick_observed,
           before_blocked,after_blocked,reverses_action_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                self.run_id,
                self.profile,
                self.platform,
                self.op,
                row["subject_key"],
                row["target_key"],
                outcome,
                self.time + 1,
                resolved,
                native or row["native_id"],
                tick,
                before,
                after,
                undo,
            ),
        ).lastrowid

    def resolve(self, key, after, outcome=2):
        self.q(
            "UPDATE fact_target_action SET after_blocked=?,outcome_key=?,resolved_ms=? WHERE action_key=?",
            (after, outcome, None if outcome == 5 else self.time + 10, key),
        )

    def test_inventory_is_clean(self):
        self.assertEqual(self.scalar("PRAGMA integrity_check"), "ok")
        self.assertEqual(list(self.q("PRAGMA foreign_key_check")), [])
        self.assertEqual(list(self.q("SELECT * FROM v_quality_issues")), [])
        self.assertEqual(self.scalar("SELECT count(*) FROM v_exemptions"), 1)
        self.assertEqual(
            self.scalar("SELECT pass_name FROM v_exemptions WHERE display_name='Protected Person'"),
            "Protected",
        )
        self.assertEqual(self.scalar("SELECT count(*) FROM v_catalogue"), 129)
        self.assertEqual(
            self.scalar("SELECT count(*) FROM v_catalogue WHERE requires_blue_tick=1"), 28
        )
        for obj in [
            "fact_run",
            "fact_global_run",
            "fact_target_action",
            "v_undo_candidates",
            "v_export_run",
        ]:
            self.assertEqual(self.scalar("SELECT count(*) FROM " + obj), 0)
        self.assertEqual(
            self.scalar("SELECT count(*) FROM v_block_candidates WHERE native_id IS NULL"), 0
        )
        self.assertEqual(self.scalar("SELECT count(*) FROM v_hosts_entries"), 5)
        self.assertEqual(
            self.scalar("SELECT iso_week_year FROM dim_date WHERE date_key=20210101"), 2020
        )
        self.assertEqual(self.scalar("SELECT is_weekend FROM dim_date WHERE date_key=20240229"), 0)

    def test_protected_person_cross_platform_and_rename(self):
        for plat, native in [(1, "1111"), (2, "UC" + "x" * 22)]:
            uid = "FIX-" + str(plat)
            self.target("PROTECTED_PERSON", uid, native, "old_alias", platform=plat)
            row = self.target("PROTECTED_PERSON", uid, native, "new_alias", 2, platform=plat)
            self.start(platform=plat)
            self.assertEqual(row["next_step"], "EXEMPT")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "protected subject"):
                self.reserve(row, tick=1)
            self.finish()
        self.assertEqual(self.scalar("SELECT current_targets FROM v_exemptions"), 2)
        self.assertEqual(
            self.scalar(
                "SELECT count(*) FROM v_block_candidates WHERE subject_code='PROTECTED_PERSON'"
            ),
            0,
        )
        for sql in [
            "DELETE FROM policy_exemption",
            "UPDATE policy_exemption SET pass_name='lost'",
            "UPDATE dim_subject SET display_name='someone else' WHERE subject_code='PROTECTED_PERSON'",
            "INSERT OR REPLACE INTO policy_exemption SELECT subject_key,'lost',20261222 FROM policy_exemption",
        ]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.q(sql)

    def test_live_personal_id_badge_and_review_gates(self):
        row = self.item("SAMPLE_01", "1200")
        self.start()
        for badge in (None,):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "blue tick"):
                self.reserve(row, tick=badge)
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(row, tick=1, native="9999")
        rev = self.target("BBC", "FIX-A", "1212", "candidate", status="REVIEW")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(rev)
        self.resolve(self.reserve(row, tick=1), 1)
        self.finish()

    def test_owned_undo_after_rename_never_undo_preexisting_or_other_profile(self):
        a, b = self.item(), self.item("BBCNEWS", "2000")
        self.start()
        k = self.reserve(a)
        self.resolve(k, 1)
        noop = self.reserve(b, before=1, outcome=3, after=1)
        self.finish()
        self.assertEqual(
            tuple(
                self.q(
                    "SELECT press_count,checked_count,changed_count,already_count FROM v_run_stats"
                ).fetchone()
            ),
            (1, 2, 1, 1),
        )
        self.assertEqual(self.scalar("SELECT count(*) FROM v_undo_candidates"), 1)
        renamed = self.target("BBC", "TEST-1000", "1000", "renamed", 150, status="RETIRED")
        self.assertEqual(self.scalar("SELECT locator FROM v_undo_candidates"), "renamed")
        self.assertEqual(
            self.scalar(
                "SELECT locator FROM fact_target_action JOIN dim_target USING(target_key) WHERE action_key=?",
                (k,),
            ),
            "test_1000",
        )
        self.start(2, profile=2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(renamed, 1, undo=k)
        self.finish()
        self.start(2)
        for target, ref in [(b, noop), (a, k), (b, k)]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.reserve(target, 1, undo=ref)
        self.resolve(self.reserve(renamed, 1, undo=k), 0)
        self.finish()
        self.assertEqual(self.scalar("SELECT count(*) FROM v_undo_candidates"), 0)
        self.assertEqual(self.scalar("SELECT sum(net_change) FROM fact_target_action"), 0)
        self.start(2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(renamed, 1, undo=k)

    def test_interruption_and_idempotency(self):
        a = self.item()
        self.start(share=1)
        k = self.reserve(a)
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(a)
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish()
        self.resolve(k, None, 5)
        self.assertEqual(self.scalar("SELECT unresolved_count FROM v_run_stats"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM v_export_run"), 0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish("CANCELLED")
        with self.assertRaises(sqlite3.IntegrityError):
            self.q(
                """INSERT INTO fact_run(run_id,profile_key,platform_key,operation_key,started_ms)
                     VALUES(?,1,1,1,?)""",
                ("a" * 32, T + 105),
            )
        self.resolve(k, 1)
        self.finish()
        with self.assertRaises(sqlite3.IntegrityError):
            self.resolve(k, 0, 4)
        self.assertEqual(self.scalar("SELECT count(*) FROM v_export_run"), 1)

    def test_failed_undo_retry_and_already_clear(self):
        a = self.item()
        self.start()
        k = self.reserve(a)
        self.resolve(k, 1)
        self.finish()
        self.start(2)
        self.resolve(self.reserve(a, 1, undo=k), 1, 4)
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish()
        self.finish("FAILED")
        self.assertEqual(self.scalar("SELECT count(*) FROM v_undo_candidates"), 1)
        self.start(2)
        self.reserve(a, 0, undo=k, outcome=3, after=0)
        self.finish()
        self.assertEqual(self.scalar("SELECT count(*) FROM v_undo_candidates"), 0)
        self.assertEqual(self.scalar("SELECT sum(changed_count) FROM v_run_stats"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM v_export_run"), 0)

    def test_reporting_counts_consent_and_receipt_replay(self):
        self.start(share=0)
        self.finish()
        self.start(share=1)
        for i in range(3):
            self.resolve(self.reserve(self.item(native=str(1000 + i))), 1)
        self.finish()
        self.start(share=1)
        self.finish("CANCELLED")
        fields = [col[0] for col in self.q("SELECT * FROM v_export_run").description]
        self.assertEqual(
            fields,
            [
                "receipt_id",
                "date_key",
                "platform_key",
                "operation_key",
                "status",
                "checked_count",
                "changed_count",
                "already_count",
                "failed_count",
            ],
        )
        for _ in range(2):
            self.q("INSERT INTO fact_global_run SELECT * FROM v_export_run")
        stats = self.q("SELECT * FROM v_global_daily").fetchone()
        self.assertEqual(
            (stats["button_presses"], stats["changed_count"], stats["cancelled_runs"]), (2, 3, 1)
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.q("""INSERT INTO fact_global_run SELECT receipt_id,date_key,platform_key,operation_key,
                      status,0,0,0,0 FROM v_export_run WHERE checked_count>0""")

    def test_history_immutability_and_overlap(self):
        a = self.item()
        for sql in [
            "UPDATE dim_target SET locator='bad'",
            "DELETE FROM fact_catalogue",
            "UPDATE dim_profile SET profile_ref=lower(hex(randomblob(32)))",
        ]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.q(sql)
        for params in [
            ("BBC", "TEST-1000", "1000", "new", 1),
            ("BBC", "TEST-1000", "9999", "new", 2),
            ("BBCNEWS", "TEST-1000", "1000", "new", 2),
            ("BBC", "X", "1000", "new", 3),
            ("BBC", "X", "2000", a["locator"].upper(), 3),
        ]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.target(*params)
        self.assertEqual(list(self.q("SELECT * FROM v_quality_issues")), [])

    def test_wrong_state_and_ledger_edits_rejected(self):
        a = self.item()
        self.start()
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(a, before=1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(a, before=0, outcome=2, after=1)
        k = self.reserve(a)
        with self.assertRaises(sqlite3.IntegrityError):
            self.resolve(k, 0)
        self.resolve(k, 1)
        self.finish()
        for sql in [
            "UPDATE fact_run SET status='OPEN',finished_ms=NULL",
            "DELETE FROM fact_run",
            "DELETE FROM fact_target_action",
            "UPDATE fact_target_action SET observed_native_id='123'",
        ]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.q(sql)
        self.assertEqual(self.scalar("PRAGMA integrity_check"), "ok")
        self.assertEqual(list(self.q("PRAGMA foreign_key_check")), [])


if __name__ == "__main__":
    unittest.main()
