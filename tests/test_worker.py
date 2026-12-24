import asyncio
import contextlib
import io
import json
import os
import random
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

import directory
from bbc_slop_blocker import __main__ as main
from bbc_slop_blocker import accounts, diagnostics, engine, management, settings, storage, tiktok
from bbc_slop_blocker import ledger as log
from bbc_slop_blocker.__main__ import Panel, connect, execute, sign_out
from bbc_slop_blocker.dashboard import Progress, sections
from bbc_slop_blocker.engine import perform
from bbc_slop_blocker.finish import Finish
from bbc_slop_blocker.ledger import Fatal, Halt, Limit, Profile, Skip
from bbc_slop_blocker.mylist import KINDS
from bbc_slop_blocker.profile_view import ProfileView
from bbc_slop_blocker.tiktok import VerificationGate, title_matches

OWNER = Profile("tester", "9999999999999999999", "Tester", False)
BBC = Profile("bbc", "7000000000000000001", "BBC", True)
ALEX = Profile("sample.person11", "7000000000000000002", "Sample Person 11", True)


async def discard(message):
    pass


class SimulatedSite:
    def __init__(self):
        self.profiles = {p.handle: p for p in [OWNER, BBC, ALEX]}
        self.actor = OWNER
        self.blocked = set()
        self.writes = []
        self.interrupt = False
        self.unsure = False
        self.troubles = {}
        self.loads = []

    async def new_tab(self):
        return self

    async def check_original(self):
        pass

    async def show_dashboard(self):
        pass

    async def close_tab(self):
        pass

    def is_open(self):
        return True

    async def ready(self):
        pass

    def halt_batch(self):
        pass

    async def load(self, handle):
        self.loads.append(handle)
        if self.troubles.get(handle):
            raise self.troubles[handle].pop(0)
        if handle not in self.profiles:
            raise Skip("Absent fixture.")
        return self.profiles[handle]

    async def control(self, observed):
        return observed.handle in self.blocked, object()

    async def apply(self, observed, blocked, button):
        self.writes.append((observed.handle, blocked))
        if blocked:
            self.blocked.add(observed.handle)
        else:
            self.blocked.remove(observed.handle)
        if self.interrupt:
            raise Fatal("Connection lost during post-check.")
        if self.unsure:
            raise Halt("The page did not confirm it.")
        return blocked


PUZZLE = """<!doctype html><body><div class="captcha-verify-container">
<p>Drag the slider to fit the puzzle</p>
<div style="width:300px;height:40px;background:#ddd;position:relative">
<div id="knob" style="width:40px;height:40px;background:#f25;position:absolute;left:0"></div></div></div>
<script>
let from = null
const knob = document.querySelector('#knob')
knob.onmousedown = e => { from = e.clientX }
onmousemove = e => { if (from !== null) knob.style.left = Math.max(0, e.clientX - from) + 'px' }
onmouseup = () => {
  if (parseInt(knob.style.left) > 120) document.querySelector('.captcha-verify-container').remove()
  from = null
}
</script>"""


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory.use(self)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.site = SimulatedSite()
        self.state = log.shell(self.root)
        with contextlib.redirect_stdout(io.StringIO()):
            self.db, self.secret = self.state.__enter__()
        self.addCleanup(self.state.__exit__, None, None, None)

    async def work(self, op=1, allow=True, pilot=True):
        async def confirm(who):
            return allow

        return await perform(
            self.db,
            self.secret,
            self.site,
            op,
            "pilot" if pilot else "all",
            discard,
            confirm,
            batch_size=1 if pilot else 20,
        )

    async def test_review_never_sends_a_stale_change(self):
        async def changed_during_review(actor, op):
            self.site.blocked.add("bbc")
            return True

        result = await perform(
            self.db,
            self.secret,
            self.site,
            1,
            "first",
            discard,
            None,
            changed_during_review,
        )
        self.assertIn("changed during review", result["error"])
        self.assertFalse(self.site.writes)
        self.assertEqual((await self.work(2))["requested"], 0)

    async def test_first_cannot_recover_an_unrelated_interruption(self):
        self.site.blocked.add("bbc")
        self.site.interrupt = True
        self.assertEqual((await self.work())["status"], "OPEN")
        self.assertEqual(self.site.writes, [("sample.person11", True)])
        with self.assertRaisesRegex(Halt, "original scope"):
            await perform(self.db, self.secret, self.site, 2, "first", discard, None)
        self.assertEqual(self.site.writes, [("sample.person11", True)])

    async def test_repeated_runs_and_unchanged_existing_block(self):
        self.site.blocked.add("bbc")
        r = await self.work()
        self.assertEqual((r["changed_count"], r["already_count"]), (1, 1))
        self.assertEqual((await self.work())["already_count"], 2)
        self.assertEqual((await self.work(2))["changed_count"], 1)
        self.assertEqual((await self.work(2))["requested"], 0)
        self.assertEqual(self.site.writes, [("sample.person11", True), ("sample.person11", False)])
        self.assertEqual(self.site.blocked, {"bbc"})

    async def test_all_69_and_full_undo(self):
        for index, (identity, subject) in enumerate(log.ROSTER.values()):
            h = identity["locator"]
            self.site.profiles[h] = Profile(h, str(100000 + index), subject["display_name"], True)
        self.assertEqual((await self.work(pilot=False))["changed_count"], 69)
        self.assertEqual((await self.work(2, pilot=False))["changed_count"], 69)
        self.assertEqual(self.site.blocked, set())
        self.assertEqual(list(self.db.execute("PRAGMA foreign_key_check")), [])
        self.assertEqual(list(self.db.execute("SELECT * FROM v_quality_issues")), [])

    async def test_badge_or_name_changed(self):
        self.site.profiles["sample.person11"] = Profile(
            "sample.person11", ALEX.uid, "Sample Person 11", False
        )
        self.site.profiles["bbc"] = Profile("bbc", BBC.uid, "BBC Clips", True)
        self.assertEqual((await self.work())["skipped"], 1)
        self.assertEqual(self.site.writes, [("sample.person11", True)])

    async def test_added_people_need_a_tick_and_known_ids_must_match(self):
        self.site.profiles["sample.person11"] = Profile(
            "sample.person11", ALEX.uid, "Sample Person 11", False
        )
        with mock.patch.dict(log.LISTED):
            log.LISTED.pop("sample.person11", None)
            self.assertEqual((await self.work())["skipped"], 1)
        self.assertEqual(self.site.writes, [("bbc", True)])
        self.site.blocked.clear()
        self.site.writes.clear()
        await self.work(2)
        self.site.profiles["bbc"] = Profile("bbc", "123", "BBC", True)
        self.assertGreaterEqual((await self.work())["skipped"], 1)
        self.assertNotIn(("bbc", True), self.site.writes)

    async def test_an_untuned_run_keeps_to_the_tabs_that_worked_live(self):
        now = 0.0
        tuner = engine.Tuner(lambda: now)
        self.assertEqual(tuner.width, 5)

        def measure(seconds, count):
            nonlocal now
            now += seconds
            tuner.done += count
            return tuner.step(), tuner.width

        for _ in range(4):
            self.assertEqual(measure(15, 40)[1], 5)
        measure(15, 10)
        self.assertEqual(measure(15, 10)[1], 3)
        self.assertGreaterEqual(tuner.gap, tuner.LEAST_GAP)

    async def test_an_untuned_run_finishes_on_five_tabs(self):
        self.add_all()
        self.enterContext(mock.patch.multiple(engine.Tuner, WINDOW=0.3, GAP=0.01, LEAST_GAP=0.01))
        meter = Progress()
        widths, begin = [], meter.begin
        meter.begin = lambda batch, tabs: (widths.append(tabs), begin(batch, tabs))
        result, _ = await self.run_all(meter=meter)
        self.assertEqual((result["status"], result["changed_count"]), ("COMPLETE", 69))
        self.assertEqual(max(widths), 5)

    async def test_a_refused_tab_is_swapped_for_a_clean_one_without_waiting(self):
        self.add_all()
        load, refused, opened, new = self.site.load, [], [], self.site.new_tab

        async def now_and_then(handle):
            await asyncio.sleep(0.01)
            if len(self.site.loads) in (7, 20, 40) and len(refused) < 3 and handle not in refused:
                if not refused or len(self.site.loads) - refused[-1][1] > 5:
                    refused.append((handle, len(self.site.loads)))
                    raise Limit("HTTP 403.")
            return await load(handle)

        async def counted():
            opened.append(1)
            return await new()

        async def never(why, seconds):
            self.fail("It waited.")

        self.site.load, self.site.new_tab = now_and_then, counted
        began = time.monotonic()
        result, messages = await self.run_all(never, batch_size=4)
        self.assertEqual((result["status"], result["changed_count"]), ("COMPLETE", 69), messages)
        self.assertEqual(len(refused), 3)
        self.assertLessEqual(len(opened), 4 + 3 + 3)
        self.assertLess(time.monotonic() - began, 8)
        self.assertFalse([m for m in messages if "Waiting" in m])

    async def test_three_refusals_in_a_row_stop_the_run_with_a_reason(self):
        self.add_all()
        load, tried = self.site.load, []

        async def shut_after_ten(handle):
            await asyncio.sleep(0.01)
            if len(self.site.writes) >= 10:
                tried.append(handle)
                raise Limit("HTTP 403.")
            return await load(handle)

        self.site.load = shut_after_ten
        result, messages = await self.run_all(batch_size=4)
        self.assertIn("TikTok refused 3 profiles in a row", result["error"])
        self.assertIn("HTTP 403", result["error"])
        self.assertFalse(result["lost"])
        self.assertLessEqual(len(tried), 3 + 3)
        self.assertFalse([m for m in messages if "Waiting" in m])
        self.site.load = load
        result, _ = await self.run_all(batch_size=4, skip_done=True)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(len(self.site.blocked), 69)

    def add_all(self):
        for index, (row, subject) in enumerate(log.ROSTER.values()):
            h = row["locator"]
            self.site.profiles[h] = Profile(h, str(55000 + index), subject["display_name"], True)

    async def run_all(self, hold=None, **options):
        messages = []

        async def emit(message):
            messages.append(message)

        result = await perform(
            self.db, self.secret, self.site, 1, "all", emit, None, hold=hold, **options
        )
        return result, messages

    async def test_lost_session_stops_at_once_and_keeps_the_uncertain_write(self):
        self.add_all()
        self.site.interrupt = True
        result, _ = await self.run_all(batch_size=2)
        sent = len(self.site.writes)
        self.assertIn(sent, (1, 2))
        self.assertEqual((result["status"], result["unresolved_count"]), ("OPEN", sent))
        self.assertTrue(result["lost"])
        self.site.interrupt = False
        undone = await self.work(2, pilot=False)
        self.assertEqual(undone["changed_count"], sent)
        self.assertFalse(self.site.blocked)
        self.assertFalse(self.db.execute("SELECT * FROM v_quality_issues").fetchall())

    async def test_unconfirmed_changes_are_read_again_and_never_clicked_twice(self):
        self.add_all()
        self.site.unsure = True
        with mock.patch.object(engine, "BREATHER", 0):
            result, messages = await self.run_all(batch_size=3)
        self.assertTrue(any("in a row" in m for m in messages))
        self.assertEqual((result["error"], result["changed_count"]), ("", 69))
        self.assertEqual(len(self.site.writes), len(set(self.site.writes)))

    async def test_one_page_that_never_answers_does_not_hold_the_run(self):
        self.add_all()
        load = self.site.load

        async def hang(handle):
            if handle == "bbcnews":
                await asyncio.Event().wait()
            return await load(handle)

        self.site.load = hang
        with mock.patch.object(engine, "PATIENCE", 1):
            result, messages = await self.run_all(batch_size=5)
        self.assertEqual((result["changed_count"], result["failed"]), (68, 1))
        self.assertIn("Gave up on @bbcnews · The page stopped responding.", messages)

    async def test_a_dropped_connection_waits_and_loses_nobody(self):
        self.add_all()
        load, asked, down = self.site.load, [], [6]

        async def drop(handle):
            if len(self.site.loads) > 20 and down[0]:
                down[0] -= 1
                raise BrowserError("Page.goto: net::ERR_INTERNET_DISCONNECTED at x")
            return await load(handle)

        async def carry_on(why, seconds):
            asked.append(why)
            return True

        self.site.load = drop
        result, _ = await self.run_all(carry_on, batch_size=5)
        self.assertIn("internet connection", asked[0])
        self.assertEqual((result["status"], result["changed_count"]), ("COMPLETE", 69))

    async def test_an_unexpected_fault_still_gives_a_reason(self):
        self.add_all()
        with mock.patch.object(log, "resolve", side_effect=sqlite3.OperationalError("disk")):
            result, _ = await self.run_all(batch_size=1)
        self.assertIn("Ledger check failed", result["error"])

    async def test_a_problem_profile_gets_one_more_try_at_the_end(self):
        self.add_all()
        self.site.troubles = {
            "bbcnews": [Halt("Did not load.")],
            "bbcsport": [Halt("Did not load."), Halt("Did not load.")],
        }
        result, messages = await self.run_all(batch_size=5)
        self.assertEqual(
            (result["status"], result["changed_count"], result["failed"]),
            ("PARTIAL", 68, 1),
        )
        self.assertEqual(self.site.loads[-2:], ["bbcnews", "bbcsport"])
        self.assertIn("Gave up on @bbcsport · Did not load.", messages)

    async def test_a_slow_profile_holds_nobody_up_and_blocked_ones_cost_one_load(self):
        self.add_all()
        self.site.blocked = {"bbcnews", "bbcsport"}
        release = asyncio.Event()
        load, apply = self.site.load, self.site.apply
        open_now = peak = 0

        async def slow_load(handle):
            nonlocal open_now, peak
            open_now += 1
            peak = max(peak, open_now)
            try:
                if handle == "bbc":
                    await release.wait()
                await asyncio.sleep(0)
                return await load(handle)
            finally:
                open_now -= 1

        async def note(*args):
            result = await apply(*args)
            if len(self.site.writes) == 66:
                release.set()
            return result

        self.site.load, self.site.apply = slow_load, note
        result, _ = await asyncio.wait_for(self.run_all(batch_size=5), 20)
        self.assertEqual((result["changed_count"], result["already_count"]), (67, 2))
        self.assertEqual(self.site.writes[-1], ("bbc", True))
        self.assertEqual(peak, 5)
        self.assertEqual(self.site.loads.count("bbcnews"), 1)
        self.assertNotIn(("bbcnews", True), self.site.writes)

    async def test_a_change_under_way_is_confirmed_before_a_lost_session_ends_the_run(self):
        self.add_all()
        first = [r["locator"] for r in log.targets(self.db, None, 1, "all")[:2]]
        apply, clicked = self.site.apply, asyncio.Event()
        load, halted = self.site.load, []

        async def slow_apply(*args):
            clicked.set()
            await asyncio.sleep(0.05)
            self.assertFalse(halted)
            return await apply(*args)

        async def lost(handle):
            if handle == first[1]:
                await clicked.wait()
                raise Fatal("Signed out.")
            return await load(handle)

        self.site.apply, self.site.load = slow_apply, lost
        self.site.halt_batch = lambda: halted.append(1)
        result, _ = await self.run_all(batch_size=2)
        self.assertEqual((result["unresolved_count"], result["changed_count"]), (0, 1))
        self.assertTrue(result["lost"] and halted)

    async def test_full_block_first_optional_only_when_chosen_and_done_left_out(self):
        self.add_all()
        extra = {"bbc", "sample.person07", "sample.person28"}
        levels = {h: {"handle": h, "name": "", "level": "optional"} for h in extra}
        patch = mock.patch.dict(log.LISTED, levels)
        patch.start()
        self.addCleanup(patch.stop)
        result, _ = await self.run_all(optional=False)
        self.assertEqual(result["changed_count"], 69 - len(extra))
        self.assertFalse(extra & self.site.blocked)
        self.site.loads.clear()
        result, _ = await self.run_all(skip_done=True)
        self.assertEqual(result["requested"], len(extra))
        self.assertEqual(set(self.site.loads), extra)

    async def test_bbc_list_is_added_once_with_a_backup(self):
        added = accounts.sync(self.db, self.root)
        listed = {r["locator"] for r, _ in log.ROSTER.values()} | set(log.LISTED)
        self.assertGreater(added, 0)
        self.assertEqual(added, len(listed) - 69)
        self.assertEqual(accounts.sync(self.db, self.root), 0)
        self.assertEqual(len(list((self.root / "backups").glob("*.db"))), 1)
        rows = log.targets(self.db, None, 1, "all")
        self.assertEqual({r["locator"] for r in rows}, listed)
        self.assertTrue(all(log.managed(r) for r in rows if r["target_uid"][0] == "U"))

    async def test_removed_profile_leaves_the_list_once(self):
        handle = "taken.off"
        patch = mock.patch.object(log, "REMOVED", {handle})
        patch.start()
        self.addCleanup(patch.stop)
        self.assertFalse(set(log.REMOVED) & set(log.LISTED))
        entry = {"handle": handle, "name": "X", "group": "people", "level": "optional"}
        with mock.patch.dict(log.LISTED, {handle: entry}), mock.patch.object(log, "REMOVED", []):
            accounts.sync(self.db, self.root)
            waiting = lambda: {r["locator"] for r in log.targets(self.db, None, 1, "all")}
            self.assertIn(handle, waiting())
        accounts.sync(self.db, self.root)
        self.assertNotIn(handle, waiting())
        management.revise(self.db, management.current(self.db, handle), "REVIEW")
        accounts.sync(self.db, self.root)
        self.assertNotIn(handle, waiting())
        log.MINE.edit(lambda data: data["added"].update({handle: {"name": "X"}}))
        self.addCleanup(log.MINE.clear)
        accounts.sync(self.db, self.root)
        self.assertIn(handle, waiting())

    async def test_the_shipped_list_is_the_bbc_itself(self):
        shipped = log.read_listed()
        self.assertFalse([h for h, r in shipped.items() if not r["reason"]])
        self.assertFalse([h for h, r in shipped.items() if r["group"] == "shows"])
        self.assertFalse([h for h, r in shipped.items() if r["group"] == "people"])
        self.add_all()
        with (
            mock.patch.dict(log.LISTED, shipped, clear=True),
            mock.patch.object(log, "LEFT_OUT", {"PERSON", "PROGRAMME", "SERVICE"}),
        ):
            accounts.sync(self.db, self.root)
            left = {r["locator"] for r in log.targets(self.db, None, 1, "all")}
            self.assertEqual(left, set(shipped))
            self.assertFalse({"sample.person07", "bbcstrictly", "bbcgladiators"} & left)

    async def test_invalid_tab_count_never_starts_a_run(self):
        for invalid in (0, 21, True, 1.5):
            with self.assertRaises(Halt):
                await perform(
                    self.db,
                    self.secret,
                    self.site,
                    1,
                    "all",
                    discard,
                    None,
                    batch_size=invalid,
                )
        self.assertFalse(self.site.writes)
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)

    async def test_start_at_uses_a_live_handle_and_never_expands_on_mismatch(self):
        for op, scope, start_at in [
            (1, "all", "removed"),
            (1, "pilot", "bbc"),
            (2, "all", "bbc"),
            (1, "all", ""),
            (1, "all", 13),
        ]:
            with self.assertRaises(Halt):
                await perform(
                    self.db,
                    self.secret,
                    self.site,
                    op,
                    scope,
                    discard,
                    None,
                    start_at=start_at,
                )
        self.assertFalse(self.site.writes)
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)

    async def test_explicit_pass_and_protected_alias_both_skip(self):
        self.site.profiles["sample.person11"] = Profile(
            "sample.person11", ALEX.uid, "Protected Person", True
        )
        self.db.execute(
            "INSERT INTO policy_exemption SELECT subject_key,'test',20261222 FROM dim_subject WHERE subject_code='BBC'"
        )
        self.db.commit()
        r = await self.work()
        self.assertEqual((r["skipped"], r["changed_count"], self.site.writes), (1, 0, []))

    async def test_each_account_keeps_its_own_blocks_recovery_and_undo(self):
        second = Profile("other", "101", "Other", False)
        self.site.blocked.add("bbc")
        self.site.interrupt = True
        self.assertEqual((await self.work())["status"], "OPEN")
        self.site.interrupt = False
        first_owner = log.find(self.db, self.secret, OWNER)
        self.assertIn("1 to confirm", log.standing(self.db, first_owner))
        first_blocks, self.site.blocked = self.site.blocked, set()
        self.site.actor = second
        self.assertIsNone(log.find(self.db, self.secret, second))
        self.assertEqual((await self.work(2))["requested"], 0)
        self.assertEqual((await self.work())["changed_count"], 2)
        owner = log.find(self.db, self.secret, second)
        self.assertNotEqual(owner, first_owner)
        self.assertIn("2 already blocked", log.standing(self.db, owner))
        self.site.actor, other_blocks = OWNER, self.site.blocked
        self.site.blocked = first_blocks
        self.assertEqual(len(log.interrupted(self.db, first_owner)[1]), 1)
        self.assertEqual((await self.work(2))["changed_count"], 1)
        self.assertEqual(self.site.blocked, {"bbc"})
        self.assertEqual(other_blocks, {"bbc", "sample.person11"})
        self.assertEqual(len(log.settled(self.db, owner)), 2)
        self.assertFalse(self.db.execute("SELECT * FROM v_quality_issues").fetchall())
        storage.validate(self.db, self.secret)
        with self.assertRaisesRegex(Halt, "does not match"):
            log.bind(self.db, b"x" * 32, OWNER)

    async def test_reassigned_handle_is_never_undone(self):
        await self.work()
        self.site.actor = OWNER
        self.site.profiles["bbc"] = Profile("bbc", "123", "BBC", True)
        self.assertEqual((await self.work(2))["skipped"], 1)
        self.assertEqual(self.site.blocked, {"bbc"})

    async def test_interrupted_block_reconcile_without_second_click(self):
        self.site.interrupt = True
        r = await self.work()
        self.assertEqual((r["status"], r["changed_count"], r["unresolved_count"]), ("OPEN", 0, 1))
        self.site.interrupt = False
        self.assertEqual((await self.work(2, allow=True))["changed_count"], 1)
        self.assertEqual(self.site.writes, [("bbc", True), ("bbc", False)])

    async def test_full_run_recovers_without_asking_and_reads_a_slow_page_again(self):
        self.site.blocked.add("bbc")
        self.site.interrupt = True
        self.assertEqual((await self.work())["status"], "OPEN")
        self.site.interrupt = False
        self.site.troubles = {"sample.person11": [Halt("No menu.")]}
        self.site.loads.clear()
        result, messages = await self.run_all(batch_size=1)
        self.assertEqual(self.site.loads.count("sample.person11"), 2)
        self.assertIn("Confirmed block · @sample.person11 · found done", messages)
        self.assertEqual(result["error"], "")
        self.assertEqual(self.site.writes, [("sample.person11", True)])

    async def test_leftover_run_is_continued(self):
        self.add_all()
        rows = log.targets(self.db, None, 1, "all")[:6]
        owner = log.bind(self.db, self.secret, OWNER)
        run = log.start(self.db, owner, 1)
        for row in rows:
            seen = self.site.profiles[row["locator"]]
            row = log.validate_target(self.db, row, seen, OWNER, 1)
            log.resolve(self.db, log.reserve(self.db, run, owner, 1, row, seen, False), None)
        really = {r["locator"] for r in rows[:4]}
        self.site.blocked |= really
        self.site.troubles = {rows[1]["locator"]: [Limit("HTTP 403.")]}

        async def carry_on(why, seconds):
            return True

        result, messages = await self.run_all(carry_on, batch_size=3, skip_done=True)
        self.assertEqual((result["error"], result["changed_count"]), ("", 69), messages)
        self.assertNotIn(self.site.loads[0], {r["locator"] for r in rows})
        self.assertEqual(len(self.site.blocked), 69)
        self.assertFalse(really & {h for h, _ in self.site.writes})
        self.assertEqual(len(self.site.writes), 65)
        self.assertEqual(log.interrupted(self.db, owner), (None, []))
        self.assertFalse(self.db.execute("SELECT * FROM v_quality_issues").fetchall())

    async def test_unclaimed_manual_change_stays_protected(self):
        self.site.interrupt = True
        await self.work()
        self.site.interrupt = False
        self.assertEqual((await self.work(2, allow=False))["requested"], 0)
        self.assertEqual(self.site.blocked, {"bbc"})
        observed = self.db.execute(
            "SELECT outcome_key,after_blocked,changed_count FROM fact_target_action"
        ).fetchone()
        self.assertEqual(tuple(observed), (log.UNATTRIBUTED, 1, 0))

    async def test_concurrent_process_cannot_start(self):
        with self.assertRaises(Halt), log.shell(self.root):
            self.fail("lock escaped")

    async def test_exact_handle_on_confirmation(self):
        self.assertTrue(title_matches("Block @bbc (BBC)?", "Block", BBC))
        self.assertTrue(title_matches("Unblock BBC (@bbc)?", "Unblock", BBC))
        for title in [
            "Block @bbcnews?",
            "Block @bbc.fake?",
            "Unblock @bbc?",
            "Report @bbc?",
        ]:
            self.assertFalse(title_matches(title, "Block", BBC))


class WebFixture:
    def __init__(self):
        self.blocked = set()
        self.posts = []
        self.first_action_tabs = None
        self.wrong_title = False
        self.ignore_commit = False
        self.stale_reads = 0
        self.prompts = set()
        self.refusals = {}
        self.puzzled = {}
        self.refuse_once = set()
        self.shut = None
        self.login_popups = set()
        self.slow_menus = set()
        self.visits = []
        self.switch = False
        self.no_confirm_undo = False
        self.nav = "tester"
        self.contexts = []
        self.profiles = {p.handle: p for p in (OWNER, BBC, ALEX)}
        self.seen_tabs = {}
        self.auth_page = None
        self.sizes = []
        self.missing_login = None
        self.account_ends = None
        self.no_menu = False
        self.answer = None
        self.seen = []
        self.delays = {}
        self.slow_once = set()
        self.wrong_name_once = set()
        self.quiet = set()
        self.follows = []
        self.dead_follow = False

    async def attach(self, context):
        self.contexts.append(context)
        if len(self.contexts) > 1:
            return
        context.on("page", lambda p: self.observe(p, context))
        await context.route("**/*", self.route)

    def observe(self, page, context):
        self.sizes.append(len(context.pages) - 1)
        page.on("close", lambda *_: self.sizes.append(len(context.pages) - 1))

    async def route(self, route):
        url = urlsplit(route.request.url)
        self.visits.append((url.netloc, url.path))
        if url.netloc != "www.tiktok.com":
            return await route.abort()
        if url.path in ("/__fixture_effect", "/api/user/block/"):
            handle, blocked = route.request.post_data_json
            if self.first_action_tabs is None:
                self.first_action_tabs = {
                    urlsplit(p.url).path for p in route.request.frame.page.context.pages
                }
            self.posts.append((handle, blocked))
            if not self.ignore_commit:
                if blocked:
                    self.blocked.add(handle)
                else:
                    self.blocked.discard(handle)
            if self.answer is not None:
                return await route.fulfill(json={"status_code": self.answer})
            return await route.fulfill(status=200, body="ok")
        if url.path == "/__fixture_follow":
            self.follows.append(route.request.post_data)
            return await route.fulfill(status=200, body="ok")
        if url.path == "/login":
            self.auth_page = route.request.frame.page
            return await route.fulfill(
                content_type="text/html",
                body='<script>localStorage.setItem("mock-account", "tester")</script><a href="/@tester" data-e2e="nav-profile">Profile</a>',
            )
        if url.path == "/logout":
            return await route.fulfill(content_type="text/html", body="<button>Log in</button>")
        handle = url.path.removeprefix("/@")
        page = route.request.frame.page
        self.seen_tabs.setdefault(handle, set()).add(page)
        if handle != "tester":
            self.seen.append((handle, len(page.context.pages) - 1, self.auth_page.url))
        if self.account_ends and handle == self.account_ends[0]:
            self.nav = self.account_ends[1]
        if self.shut and handle not in self.shut[1]:
            return await route.fulfill(status=self.shut[0], body="refused")
        if handle in self.refusals:
            return await route.fulfill(status=self.refusals[handle], body="refused")
        if self.puzzled.get(handle):
            self.puzzled[handle] -= 1
            return await route.fulfill(status=403, content_type="text/html", body=PUZZLE)
        if handle in self.refuse_once:
            self.refuse_once.remove(handle)
            return await route.fulfill(status=403, body="refused")
        if handle in self.wrong_name_once:
            self.wrong_name_once.remove(handle)
            nav = "other"
        else:
            nav = "other" if handle == self.missing_login else self.nav
        delay = self.delays.get(handle, 0)
        if handle in self.slow_once:
            self.slow_once.remove(handle)
            delay = 60000
        user = self.profiles.get(handle)
        if not user:
            return await route.fulfill(status=404, body="absent")
        data = {
            "__DEFAULT_SCOPE__": {
                "webapp.user-detail": {
                    "userInfo": {
                        "user": {
                            "id": user.uid,
                            "verified": user.badge,
                            "uniqueId": user.handle,
                            "nickname": user.name,
                            "relation": 4 if user.handle in self.blocked else 0,
                        }
                    }
                }
            }
        }
        is_blocked = handle in self.blocked
        if self.stale_reads and self.posts and self.posts[-1][0] == handle:
            self.stale_reads -= 1
            is_blocked = not is_blocked
        verb = "Unblock" if is_blocked else "Block"
        button = f'<button onclick="promptUser()">{verb}</button>'
        cue = (
            """<svg width="14" height="14"><circle fill="#20D5EC" cx="7" cy="7" r="7"/>
               <path fill="white" d="M1 2L4 7"/></svg>"""
            if user.badge
            else ""
        )
        follow = (
            '<button data-e2e="follow-button">Following</button>'
            if handle in self.follows
            else f'<button data-e2e="follow-button" aria-label="Follow {user.name}" onclick="follow(this)">Follow</button>'
        )
        suggested = (
            """<div><button data-e2e="follow-button" aria-label="Follow Someone Else"
            onclick="fetch('/__fixture_follow',{method:'POST',body:'wrong'})">Follow</button></div>"""
            if handle == "theblocker"
            else ""
        )
        visit = sum(h == handle for h, _, _ in self.seen)
        prompt = ""
        if (handle, visit) in self.prompts:
            prompt = """<div id="captcha_container">Security verification
            <button id="finish-fixture" onclick="this.parentElement.remove()">End fixture prompt</button></div>"""
        if handle in self.login_popups:
            self.login_popups.remove(handle)
            prompt = """<div data-e2e="login-modal">Log in to TikTok
            <button id="close-login" onclick="this.parentElement.remove()">Close</button></div>"""
        markup = f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
        <script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(data)}</script>
        {f'<a data-e2e="nav-profile" href="/@{nav}">Profile</a>' if self.nav else "<a></a><button>Log in</button>"}
        <script>if(localStorage.getItem("mock-account")!=="tester")document.querySelector("a").remove()</script>
        <button {"hidden" if self.no_menu else ""} data-e2e="nav-more-menu" onclick="document.querySelector('#log').hidden=false">More</button>
        <button hidden id="log" onclick="document.body.innerHTML='<button>Log in</button>'">Log out</button>
        <main id="main-content-others_homepage"><section><div><h1 data-e2e="user-title">{user.name}</h1>
        <h2 data-e2e="user-subtitle">{handle}</h2>{cue}</div>
        {prompt}
        <button aria-label="Actions" data-e2e="user-more" aria-expanded="false"
        onclick="if(performance.now()<{2500 if handle in self.slow_menus else 0})return;this.setAttribute('aria-expanded','true');document.querySelector('#options').hidden=false">...</button>
        <button aria-label="Actions" onclick="throw Error('wrong actions')">...</button>
        {button.replace("<button", '<button aria-label="Following"', 1).replace("Unblock<", "Unblock <svg></svg><") if verb == "Unblock" else follow}</section>
        {suggested}
        <div data-e2e="user-more" id="options" role="dialog" hidden><button>Report</button>{button}</div>
        <div data-e2e="block-popup" hidden id="confirm"><span data-e2e="block-popup-title">
        {verb} @{"bbcnews" if self.wrong_title else handle} ({user.name})?</span>
        <button data-e2e="block-popup-cancel-btn">Cancel</button>
        <button data-e2e="block-popup-block-btn" onclick="sendChange()">{verb}</button></div></main>
        <script>
        function promptUser() {{
          document.querySelector('#options').hidden=true;
          if ({json.dumps(self.switch)}) document.querySelector('a').href='/@other';
          if ({json.dumps(self.no_confirm_undo and verb == "Unblock")}) return sendChange();
          document.querySelector('#confirm').hidden=false;
        }}
        async function follow(button) {{
          if ({json.dumps(self.dead_follow)}) return;
          await fetch('/__fixture_follow', {{method:'POST', body:'{handle}'}});
          button.textContent='';button.ariaLabel='Following';
        }}
        async function sendChange() {{
          await fetch('{"/api/user/block/" if self.answer is not None else "/__fixture_effect"}',{{method:'POST',headers:{{'content-type':'application/json'}},
            body:JSON.stringify(['{handle}',{json.dumps(verb == "Block")}])}});
          document.querySelector('#confirm').hidden=true;
          if ({json.dumps(self.answer is not None and handle not in self.quiet)}) {{
            document.querySelector('[data-e2e="follow-button"]').outerHTML='<button>Unblock</button>';return}}
          document.querySelector('main').innerHTML='<button data-e2e="user-more">Actions</button><button data-e2e="follow-button">Follow</button>';
          document.body.insertAdjacentHTML('beforeend','<p>Success!</p>');
        }}
        </script></body></html>"""
        if delay:
            head, rest = markup.split("</script>", 1)
            markup = (
                f"{head}</script><template>{rest.replace('</body></html>', '')}</template><script>"
                "setTimeout(()=>document.body.append(document.querySelector('template')"
                f".content.cloneNode(true)),{delay})</script></body></html>"
            )
        return await route.fulfill(content_type="text/html", body=markup)


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory.use(self)
        asyncio.get_running_loop().set_debug(False)
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        options = {"headless": True}
        if os.getenv("TEST_CHROMIUM"):
            options["executable_path"] = os.environ["TEST_CHROMIUM"]
        self.browser = await self.pw.chromium.launch(**options)
        self.addAsyncCleanup(self.browser.close)
        self.enterContext(mock.patch.object(tiktok, "TIMEOUT", 6000))
        self.fixture = WebFixture()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state_dir = d.name
        self.state = log.shell(d.name)
        with contextlib.redirect_stdout(io.StringIO()):
            self.db, self.secret = self.state.__enter__()
        self.addCleanup(self.state.__exit__, None, None, None)
        self.panel = await Panel.open(self.browser, db=self.db)
        self.addAsyncCleanup(self.panel.context.close)
        await self.panel.page.evaluate("ending.ask = false")

    async def operate(
        self,
        verb,
        scope="pilot",
        decision=None,
        batch=1,
        start_at=None,
        keep=False,
        carry_on=False,
    ):
        page = self.panel.page
        if await page.locator("#done").is_visible():
            await page.locator("#done").click()
        await page.locator("#" + verb).click()
        if self.opt_in is not None and await page.locator("#optIn").is_visible():
            self.assertFalse(await page.locator("#follow").is_checked())
            await page.locator("#follow").set_checked(self.opt_in)
            await page.click("text=Start blocking")
        request = await self.panel.wait()
        self.assertEqual(request["scope"], "all")
        self.assertNotIn("batch", request)
        if scope == "all":
            request.update(batch=batch, pace=0.5)
        else:
            request = {"op": request["op"], "scope": scope, "batch": 2}
        if start_at and verb == "block":
            request.update(startAt=start_at)
        if scope == "first":
            await page.evaluate(
                """choice => {
              window.sawReview = null
              const poll = setInterval(() => {
                if (document.getElementById('review').hidden) return
                clearInterval(poll)
                window.sawReview = document.getElementById('account').textContent
                document.getElementById(choice === true ? 'approve' : 'stop').click()
              }, 15)
              window.endPoll = () => clearInterval(poll)
            }""",
                decision,
            )
        waiter = asyncio.create_task(self.answer_holds(carry_on))
        self.addCleanup(waiter.cancel)
        with contextlib.redirect_stdout(io.StringIO()):
            result = await execute(
                self.browser,
                self.db,
                self.secret,
                self.panel,
                request,
                self.fixture.attach,
                keep=keep,
            )
        waiter.cancel()
        await page.evaluate("s=>result(s)", result)
        if scope == "first":
            await page.evaluate("endPoll()")
            self.assertEqual(await page.locator("#account").text_content(), "")
        if not result["signedIn"]:
            self.assertEqual(self.panel.context.pages, [self.panel.page])
            self.assertFalse(await self.panel.context.cookies())
        self.assertEqual({host for host, _ in self.fixture.visits}, {"www.tiktok.com"})
        return result

    async def counter(self):
        table = Path(self.state_dir) / "count.csv"
        table.write_text("User,Count,Status,Direction\n")
        replies = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                code = replies.pop(0) if replies else 200
                if code == 200:
                    row = dict(parse_qsl(body))
                    with table.open("a") as f:
                        f.write(",".join(row.values()) + "\n")
                self.send_response(code)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/count"
        return url, replies, lambda: table.read_text().splitlines()[1:]

    @property
    def last(self):
        return log.targets(self.db, None, 1, "all")[-1]["locator"]

    async def finishing(self, url="", account="theblocker"):
        self.enterContext(mock.patch.object(settings, "FOLLOW", account))
        self.enterContext(mock.patch.object(settings, "REPORT_URL", url))
        self.fixture.profiles["theblocker"] = Profile("theblocker", "987654", "Blocker", False)
        self.fixture.profiles[self.last] = Profile(
            self.last, "123456", log.targets(self.db, None, 1, "all")[-1]["display_name"], True
        )
        self.enterContext(mock.patch.object(self, "opt_in", True))
        await self.panel.page.evaluate("e=>setEnding(e)", self.panel.ending.choices())

    opt_in = False

    async def test_nothing_is_offered_or_sent_until_the_settings_are_filled(self):
        self.enterContext(mock.patch.multiple(settings, FOLLOW="", REPORT_URL=""))
        await self.panel.page.evaluate("e=>setEnding(e)", self.panel.ending.choices())
        page = self.panel.page
        self.assertFalse(await page.locator("#reportLine").is_visible())
        self.assertIn("NO UPLOADS", await page.inner_text("#uploads"))
        with mock.patch("bbc_slop_blocker.finish.send") as send:
            r = await self.operate("block", "all", start_at=self.last)
        self.assertEqual(r["error"], "", r["report"])
        send.assert_not_called()
        self.assertFalse(self.fixture.follows)
        self.assertFalse(await page.locator("#optIn").is_visible())

    async def test_finished_block_follows_and_counts_once(self):
        url, replies, rows = await self.counter()
        await self.finishing(url)
        page = self.panel.page
        await page.click("#block")
        self.assertFalse(await page.locator("#follow").is_checked())
        await page.locator("#follow").check()
        await page.click("#optIn >> text=Cancel")
        self.assertIsNone(await page.evaluate("window.requested"))
        self.assertTrue(await page.locator("#report").is_checked())
        self.assertIn("ANONYMOUS COUNT ONLY", await page.inner_text("#uploads"))
        replies.append(500)
        r = await self.operate("block", "all", start_at=self.last)
        self.assertEqual(r["error"], "", r["report"])
        self.assertEqual(self.fixture.follows, ["theblocker"], r["report"])
        self.assertIn("Now following [private account]", r["report"])
        self.assertIn("could not be reached", r["report"])
        self.assertEqual(rows(), [])
        self.fixture.follows.clear()
        for _ in range(2):
            r = await self.operate("block", "all", start_at=self.last)
            self.assertEqual(r["error"], "", r["report"])
            self.assertEqual(rows(), ["anon,1,success,block"], r["report"])
        self.assertFalse(self.fixture.follows)
        for _ in range(2):
            r = await self.operate("undo", "all")
            self.assertEqual(rows(), ["anon,1,success,block", "anon,1,success,unblock"])
        self.assertFalse(self.fixture.follows)

    async def test_both_can_be_refused_and_the_answer_is_kept(self):
        url, _, rows = await self.counter()
        await self.finishing(url)
        page = self.panel.page
        self.opt_in = False
        await page.locator("#report").uncheck()
        r = await self.operate("block", "all", start_at=self.last)
        self.assertEqual(r["error"], "", r["report"])
        self.assertFalse(self.fixture.follows)
        self.assertEqual(rows(), [])
        again = Finish(Path(self.state_dir)).choices()
        self.assertEqual((again["ask"], again["follow"], again["report"]), (False,) * 3)
        await self.operate("undo", "all")
        await page.locator("#done").click()
        await page.click("#block")
        self.assertFalse(await page.locator("#optIn").is_visible())
        self.assertIs((await self.panel.wait())["follow"], False)

    async def test_an_older_ticked_setting_is_not_an_opt_in(self):
        path = Path(self.state_dir) / "finish.json"
        path.write_text('{"follow": true, "report": false, "followed": ["x"], "reported": []}')
        saved = Finish(Path(self.state_dir))
        self.assertTrue(saved.choices()["ask"])
        self.assertFalse(saved.choices()["follow"] or saved.choices()["report"])
        self.assertEqual(saved.data["followed"], ["x"])

    async def test_a_stopped_run_neither_follows_nor_counts(self):
        url, _, rows = await self.counter()
        await self.finishing(url)
        self.fixture.account_ends = (self.last, "other")
        r = await self.operate("block", "all", start_at=self.last)
        self.assertTrue(r["error"], r["report"])
        self.assertFalse(self.fixture.follows)
        self.assertEqual(rows(), [])

    async def test_a_follow_that_fails_leaves_the_result_alone(self):
        await self.finishing()
        self.fixture.dead_follow = True
        self.enterContext(mock.patch.object(tiktok, "TIMEOUT", 2500))
        r = await self.operate("block", "all", start_at=self.last)
        self.assertEqual(r["error"], "", r["report"])
        self.assertIn("Could not follow [private account]", r["report"])
        self.assertEqual(self.panel.ending.data["followed"], [])

    async def test_default_login_preview_cancel_no_binding(self):
        page = self.panel.page
        self.assertEqual(await page.locator("#block").inner_text(), "Block them all")
        r = await self.operate("block", "first", False)
        self.assertEqual(await page.evaluate("window.sawReview"), "Signed in as @tester")
        self.assertEqual(r["status"], "CANCELLED", r)
        self.assertIn("Signed out of TikTok and confirmed", r["logout"])
        self.assertFalse(self.fixture.posts)
        self.assertEqual(self.db.execute("SELECT count(*) FROM dim_profile").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)
        self.assertNotIn(("www.tiktok.com", "/@sample.person11"), self.fixture.visits)

    async def test_profile_view_blocks_downloads_and_preserves_controls(self):
        page = await self.browser.new_page()
        self.addAsyncCleanup(page.context.close)
        received, rejected = set(), set()
        page.on("requestfailed", lambda request: rejected.add(urlsplit(request.url).path))

        async def offline(route):
            path = urlsplit(route.request.url).path
            received.add(path)
            if path == "/@demo":
                return await route.fulfill(
                    content_type="text/html",
                    body="""
                <style>@font-face{font-family:test;src:url('/type.woff2')} h1{font-family:test}</style>
                <main id="main-content-others_homepage">
                <h1 data-e2e="user-title">Demo</h1>
                <button data-e2e="user-more">Actions</button>
                <section data-e2e="user-post-item-list">Feed</section>
                <img src="/poster.png"><img src="/verification/prompt.png">
                <audio src="/sound.wav" preload="auto"></audio>
                <video src="/clip.webm" preload="auto"></video>
                <script>fetch('/video.mp4').catch(()=>{});fetch('/details')</script>
                </main>""",
                )
            return await route.fulfill(status=200, body="fixture")

        await page.context.route("**/*", offline)
        view = ProfileView(page)
        await view.install()
        await page.goto("https://profiles.invalid/@demo", wait_until="networkidle")
        await view.compact()
        ordinary = {
            "/poster.png",
            "/sound.wav",
            "/clip.webm",
            "/video.mp4",
            "/type.woff2",
        }
        self.assertFalse(ordinary & received, received)
        self.assertTrue(ordinary <= rejected, rejected)
        self.assertGreaterEqual(view.filtered, 5)
        self.assertTrue({"/verification/prompt.png", "/details"} <= received)
        self.assertFalse(await page.locator("section").is_visible())
        self.assertTrue(await page.get_by_text("Demo").is_visible())
        self.assertTrue(await page.get_by_role("button", name="Actions").is_visible())
        await view.show_prompt()
        self.assertTrue(await page.locator("section").is_visible())
        await page.evaluate("""()=>new Promise(done=>{
          const image=new Image()
          image.onload=image.onerror=()=>done()
          image.src='/manual.png'
        })""")
        self.assertIn("/manual.png", received)

    async def test_default_one_profile_round_trip(self):
        self.assertEqual((await self.operate("block", "first", True))["changed_count"], 1)
        self.assertEqual(self.fixture.blocked, {"bbc"})
        self.assertEqual((await self.operate("undo", "first", False))["status"], "CANCELLED")
        self.assertEqual(self.fixture.blocked, {"bbc"})
        self.assertEqual((await self.operate("undo", "first", True))["changed_count"], 1)
        self.assertEqual(self.fixture.posts, [("bbc", True), ("bbc", False)])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 3)
        self.assertNotIn(("www.tiktok.com", "/@sample.person11"), self.fixture.visits)

    async def test_first_preserves_preexisting_block(self):
        self.fixture.blocked.add("bbc")
        self.assertEqual((await self.operate("block", "first"))["already_count"], 1)
        self.assertIsNone(await self.panel.page.evaluate("window.sawReview"))
        self.assertEqual((await self.operate("undo", "first"))["requested"], 0)
        self.assertFalse(self.fixture.posts)
        self.assertEqual(self.fixture.blocked, {"bbc"})

    async def test_ui_round_trip(self):
        self.fixture.blocked.add("sample.person11")
        r = await self.operate("block")
        self.assertEqual(r["status"], "COMPLETE", r)
        self.assertEqual((r["changed_count"], r["already_count"]), (1, 1))
        self.assertIn("Signed out of TikTok and confirmed", r["logout"])
        self.assertEqual(self.fixture.blocked, {"sample.person11", "bbc"})
        u = await self.operate("undo")
        self.assertEqual(u["changed_count"], 1, u)
        self.assertEqual(self.fixture.blocked, {"sample.person11"})
        self.assertEqual(self.fixture.posts, [("bbc", True), ("bbc", False)])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 2)
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/@bbc")), 4)

    async def test_direct_undo_no_second_prompt(self):
        self.fixture.blocked.add("sample.person11")
        self.assertEqual((await self.operate("block"))["changed_count"], 1)
        self.fixture.no_confirm_undo = True
        r = await self.operate("undo")
        self.assertEqual(r["changed_count"], 1, r)
        self.assertEqual(self.fixture.posts, [("bbc", True), ("bbc", False)])
        self.assertEqual(self.fixture.blocked, {"sample.person11"})

    async def test_unrelated_confirmation(self):
        self.fixture.blocked.add("sample.person11")
        self.fixture.wrong_title = True
        r = await self.operate("block")
        self.assertEqual(self.fixture.posts, [])
        self.assertEqual((r["status"], r["changed_count"]), ("PARTIAL", 0), r)

    async def test_fake_toast_does_not_count(self):
        self.fixture.blocked.add("sample.person11")
        self.fixture.ignore_commit = True
        r = await self.operate("block")
        self.assertEqual((r["status"], r["changed_count"], r["failed"]), ("PARTIAL", 0, 1), r)
        self.assertEqual(self.fixture.posts, [("bbc", True)] * 2)
        self.assertTrue(r["saved"])
        self.assertEqual(r["report"], diagnostics.latest(diagnostics.directory(self.db)))
        self.assertIn("No change made on @bbc yet", r["report"])
        self.assertIn("Gave up on @bbc", r["report"])
        self.assertIn(r["logout"], r["report"])
        self.assertNotIn("tester", r["report"])
        self.assertNotIn(OWNER.uid, r["report"])
        self.assertNotIn(BBC.uid, r["report"])

    async def test_block_shown_on_the_page_needs_no_reload(self):
        self.fixture.answer = 0
        r = await self.operate("block")
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 2), r["report"])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/@bbc")), 1)
        self.assertIn("shown on the page, answer seen", r["report"])

    async def test_page_is_not_believed_when_tiktok_refused_the_block(self):
        self.fixture.answer, self.fixture.ignore_commit = 8, True
        r = await self.operate("block")
        self.assertEqual((r["changed_count"], r["failed"]), (0, 2), r["report"])

    async def test_late_confirmation_has_one_write_and_two_reads(self):
        self.fixture.stale_reads = 1
        self.fixture.blocked.add("sample.person11")
        r = await self.operate("block")
        self.assertEqual(r["changed_count"], 1, r)
        self.assertEqual(r["status"], "COMPLETE")
        self.assertIn("found done", r["report"])
        self.assertEqual(self.fixture.posts, [("bbc", True)])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/@bbc")), 3)

    async def test_copy_error_report_reopen_and_manual_fallback(self):
        self.fixture.shut = (403, {"tester"})
        r = await self.operate("block")
        page = self.panel.page
        self.assertEqual(r["status"], "PARTIAL")
        self.assertIn("HTTP 403", r["error"])
        self.assertNotIn("Waiting for you", r["report"])
        self.assertFalse(self.fixture.posts)
        await page.evaluate("""Object.defineProperty(navigator, 'clipboard', {configurable:true,
          value:{writeText: async value => { window.sent=value }}})""")
        await page.locator("#copy").click()
        self.assertEqual(await page.evaluate("window.sent"), r["report"])
        self.assertIn(r["error"], r["report"])
        self.assertIn("1/2 Checking @bbc", r["report"])
        await page.locator("#done").click()
        await page.locator("#history summary").click()
        self.assertEqual(await page.locator("#lastReport").input_value(), r["report"])
        await self.panel.context.close()
        previous = diagnostics.latest(diagnostics.directory(self.db))
        other = await Panel.open(self.browser, previous)
        self.addAsyncCleanup(other.context.close)
        page = other.page
        await page.locator("#history summary").click()
        await page.evaluate("""() => {
          Object.defineProperty(navigator, 'clipboard', {value:undefined})
          document.execCommand = () => false
        }""")
        await page.locator("#copyLast").click()
        self.assertTrue(await page.locator("#manualCopy").is_visible())
        self.assertEqual(
            await page.locator("#manualCopy").evaluate(
                "e=>e.value.slice(e.selectionStart,e.selectionEnd)"
            ),
            r["report"],
        )
        self.assertIn("Ctrl+C", await page.locator("#copyStatus").inner_text())
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 1)

    async def test_login_failure_before_any_fact_and_no_raw_error_in_log(self):
        async def fail(context):
            raise OSError("sensitive login failure content")

        page = self.panel.page
        await page.locator("#block").click()
        with contextlib.redirect_stdout(io.StringIO()):
            result = await execute(
                self.browser,
                self.db,
                self.secret,
                self.panel,
                await self.panel.wait(),
                fail,
            )
        await page.evaluate("s=>result(s)", result)
        self.assertEqual(result["status"], "FAILED")
        self.assertTrue(result["saved"])
        self.assertTrue(await page.locator("#copy").is_visible())
        self.assertIn("OSError", result["report"])
        self.assertNotIn("sensitive", result["report"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 0)

    async def test_actor_switch_before_confirm(self):
        self.fixture.blocked.add("sample.person11")
        self.fixture.switch = True
        r = await self.operate("block")
        self.assertEqual(self.fixture.posts, [])
        self.assertEqual(r["changed_count"], 0)
        self.assertIn("showed a different account", r["report"])

    async def test_signing_in_for_a_search_is_reused_by_the_next_run(self):
        with contextlib.redirect_stdout(io.StringIO()):
            answer = await connect(self.panel, self.fixture.attach)
        self.assertNotIn("error", answer)
        self.assertEqual(answer["handle"], self.panel.session.site.actor.handle)
        site = self.panel.session.site
        await self.panel.page.evaluate("a=>signedIn(a)", {**answer, "blocked": []})
        self.assertTrue(await self.panel.page.locator("#signOut").is_visible())
        result = await self.operate("block", "pilot")
        self.assertEqual(result["status"], "COMPLETE")
        self.assertIn("already signed in", result["report"])
        self.assertIsNot(site, None)

    async def test_searching_during_a_run_leaves_the_run_alone(self):
        async def results(route):
            await route.fulfill(
                content_type="text/html",
                body='<main><li><a href="/@someone_new">Someone</a></li></main>',
            )

        handles = self.add_roster(9)
        run = asyncio.create_task(self.operate("block", "all", batch=5, start_at=handles[0]))
        while not (self.panel.session and self.panel.dashboard.progress.profiles_open > 1):
            await asyncio.sleep(0.05)
        await self.panel.context.route("**/search/user*", results)
        found = []
        for _ in range(3):
            found.append(await self.panel.manager.find("someone"))
            self.assertFalse(run.done())
        self.assertEqual([[h["handle"] for h in f["hits"]] for f in found], 3 * [["someone_new"]])
        result = await run
        self.assertEqual(result["status"], "COMPLETE", result["report"])
        self.assertLessEqual(self.panel.dashboard.progress.peak, 7)

    async def test_the_log_opens_one_category_at_a_time(self):
        meter, page = self.panel.dashboard.progress, self.panel.page
        await page.locator("#block").click()
        await self.panel.wait()
        work = log.targets(self.db, None, log.BLOCK, "all")
        kinds = sections(work)
        work.sort(key=lambda row: list(KINDS).index(kinds[row["target_uid"]]))
        groups = list(dict.fromkeys(kinds[row["target_uid"]] for row in work))
        first = [row for row in work if kinds[row["target_uid"]] == groups[0]]
        meter.plan(work, 1, 5)
        meter.begin(1, 5)
        for row in first:
            meter.update(row, "changed")
        meter.update(first[0], "pending", "The page did not load.")
        meter.update(work[len(first)], "changed")
        await self.panel.emit("Working")
        title = f"Currently scrubbing: {KINDS[groups[1]]}"
        await page.locator("#logNow", has_text=title).wait_for()
        self.assertEqual(await page.locator("#logList .result").count(), 1)
        done = page.locator(f"#done-{groups[0]}")
        self.assertIn(f"{len(first) - 1} done", await done.inner_text())
        self.assertFalse(await done.locator(".result").first.is_visible())
        await done.locator("summary").click()
        self.assertEqual(await done.locator(".result:visible").count(), len(first) - 1)
        self.assertIn("0 / 1", await page.locator("#done-retry").inner_text())
        self.panel.request = {"op": 1, "scope": "all"}
        await page.reload()
        await page.locator("#logNow", has_text=title).wait_for()
        await self.panel.emit("Still working")
        await page.locator("#done-retry .result").wait_for(state="attached")
        await page.locator("#logList .result").wait_for()
        self.assertEqual(await page.locator(".result").count(), len(first) + 1)

    async def test_read_only_http_viewer_and_live_dashboard(self):
        meter = self.panel.dashboard.progress
        work = log.targets(self.db, None, log.BLOCK, "all")
        page = self.panel.page
        await page.locator("#block").click()
        self.assertTrue((await self.panel.wait())["skipDone"])
        meter.plan(work, 1, 19)
        meter.begin(1, 19)
        for row in work[:19]:
            meter.update(row, "working")
        meter.update(work[0], "changed")
        await page.locator("#count").get_by_text("1", exact=True).wait_for(timeout=5000)
        self.assertEqual(await page.locator("#activeCount").inner_text(), "18 active")
        self.assertEqual(await page.locator("#of").inner_text(), "/ 69")
        self.assertIn("Currently scrubbing", await page.locator("#logNow").inner_text())
        self.assertTrue(await page.locator("#stop").is_visible())
        url = self.panel.dashboard.url
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        viewer = await self.browser.new_page()
        self.addAsyncCleanup(viewer.context.close)
        await viewer.goto(url)
        await viewer.locator("#meter").wait_for(state="visible")
        self.assertEqual(await viewer.locator("button:visible").count(), 0)
        self.assertFalse(await viewer.evaluate("window.controller"))
        response = await viewer.request.get(url + "progress")
        self.assertNotIn("@", await response.text())
        self.assertEqual((await response.json())["done"], 1)
        self.assertEqual((await viewer.request.post(url + "progress")).status, 404)
        self.assertEqual((await viewer.request.get(url + "ledger.db")).status, 404)
        meter.update(work[1], "skipped")
        await viewer.locator("#count").get_by_text("2", exact=True).wait_for(timeout=5000)
        self.assertEqual(
            await viewer.locator("#totals b").all_text_contents(), ["1", "0", "1", "0"]
        )
        await page.locator("#stop").click()
        self.assertTrue(await self.panel.stop())

    async def wait_for_prompt(self, handle):
        page = self.panel.page
        await page.locator("#verifyBox").wait_for(state="visible", timeout=12000)
        self.assertIn("Puzzle challenge - click to solve", await page.inner_text("#verifyText"))
        self.assertTrue(await page.locator("#stop").is_enabled())
        return next(p for p in self.fixture.seen_tabs[handle] if not p.is_closed())

    async def test_stop_during_verification_leaves_that_profile_alone(self):
        self.fixture.prompts.add(("bbc", 1))
        job = asyncio.create_task(self.operate("block"))
        await self.wait_for_prompt("bbc")
        self.assertNotIn(("bbc", True), self.fixture.posts)
        await self.panel.page.click("#stop")
        r = await asyncio.wait_for(job, 10)
        self.assertNotIn(("bbc", True), self.fixture.posts)
        self.assertIn(r["status"], ("CANCELLED", "OPEN"), r)
        self.assertTrue(
            all(page.is_closed() for pages in self.fixture.seen_tabs.values() for page in pages)
        )

    async def test_prompt_waits_in_a_queue_while_other_tabs_carry_on(self):
        self.fixture.prompts.add(("sample.person11", 1))
        with mock.patch.object(
            VerificationGate, "open", autospec=True, side_effect=VerificationGate.open
        ) as show:
            job = asyncio.create_task(self.operate("block"))
            tab = await self.wait_for_prompt("sample.person11")
            for _ in range(100):
                if self.fixture.posts:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(self.fixture.posts, [("bbc", True)])
            show.assert_not_called()
            await self.panel.page.click("#showTikTok")
            for _ in range(40):
                if show.call_count:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(show.call_count, 1)
            info = await self.panel.page.request.get(self.panel.dashboard.url + "progress")
            self.assertNotIn("sample.person11", await info.text())
            await tab.click("#finish-fixture")
            await tab.click("#blocker-dock-close")
            result = await asyncio.wait_for(job, 15)
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertEqual(self.fixture.posts, [("bbc", True), ("sample.person11", True)])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 1)
        self.assertEqual(len(self.fixture.seen_tabs["sample.person11"]), 1)
        self.assertIn("Check cleared", result["report"])
        self.assertFalse(await self.panel.page.locator("#verifyBox").is_visible())

    async def test_only_one_puzzle_is_shown_and_solving_it_can_clear_the_rest(self):
        handles = self.add_roster(7)
        self.fixture.puzzled = {handles[0]: 1, handles[1]: 1, handles[2]: 2}
        job = asyncio.create_task(self.operate("block", "all", batch=4, start_at=handles[0]))
        panel = self.panel.page
        tile = panel.locator(".tile.needs")
        for behind in (2, 0):
            await tile.wait_for(timeout=15000)
            await asyncio.sleep(1)
            self.assertEqual(await tile.count(), 1)
            self.assertIn("Puzzle challenge - click to solve", await tile.inner_text())
            waiting = panel.locator(".tile", has_text="Waiting for the puzzle in the other")
            self.assertEqual(await waiting.count(), behind)
            handle = (await tile.locator("b").inner_text()).lstrip("@")
            loads = [h for h, _, _ in self.fixture.seen]
            if behind:
                for _ in range(200):
                    if len(self.fixture.posts) == 4:
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual({h for h, _ in self.fixture.posts}, set(handles[3:]))
                self.assertTrue(all(loads.count(h) == 1 for h in handles[:3]))
            else:
                self.assertEqual(handle, handles[2])
                self.assertEqual(loads.count(handles[1]), 2)
                self.assertEqual(loads.count(handles[2]), 2)
            await tile.click()
            tab = next(p for p in self.fixture.seen_tabs[handle] if not p.is_closed())
            await tab.locator("#blocker-dock-close").wait_for()
            await self.solve(tab)
            await tab.click("#blocker-dock-close")
            await panel.locator(".tile.needs", has_text=handle).wait_for(state="detached")
        result = await asyncio.wait_for(job, 30)
        self.assertEqual(result["changed_count"], 7, result["report"])

    async def test_signing_out_clears_what_tiktok_stored(self):
        await self.operate("block")
        page = await self.panel.context.new_page()
        await page.goto("https://www.tiktok.com/logout")
        self.assertIsNone(await page.evaluate("localStorage.getItem('mock-account')"))
        await page.close()

    async def test_scripts_are_not_downloaded_again_for_each_profile(self):
        hits = []

        async def answer(reader, writer):
            path = (await reader.readline()).split()[1].decode()
            while (await reader.readline()).strip():
                pass
            hits.append(path)
            body = b"window.ran=1" if path == "/app.js" else b"<script src='/app.js'></script>"
            kind = b"text/javascript" if path == "/app.js" else b"text/html"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: "
                + kind
                + b"\r\nCache-Control: max-age=600\r\nConnection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        page = await self.browser.new_page()
        self.addAsyncCleanup(page.context.close)
        await ProfileView(page).install()
        for name in ("/@one", "/@two", "/@three"):
            await page.goto(f"http://127.0.0.1:{port}{name}", wait_until="load")
            self.assertEqual(await page.evaluate("window.ran"), 1)
        self.assertEqual(hits.count("/app.js"), 1, hits)

    async def test_verification_after_click_does_not_repeat_it(self):
        self.fixture.prompts.add(("sample.person11", 2))
        self.fixture.blocked.add("bbc")
        job = asyncio.create_task(self.operate("block"))
        tab = await self.wait_for_prompt("sample.person11")
        self.assertEqual(self.fixture.posts, [("sample.person11", True)])
        await tab.click("#finish-fixture")
        result = await asyncio.wait_for(job, 10)
        self.assertEqual((result["status"], result["changed_count"]), ("COMPLETE", 1))
        self.assertEqual(self.fixture.posts, [("sample.person11", True)])
        self.assertEqual(result["unresolved_count"], 0)
        self.assertEqual((await self.operate("undo"))["changed_count"], 1)
        self.assertEqual(self.fixture.blocked, {"bbc"})

    async def test_wrong_name_after_a_prompt_costs_one_tab_not_the_run(self):
        self.fixture.prompts.add(("bbc", 1))
        job = asyncio.create_task(self.operate("block"))
        tab = await self.wait_for_prompt("bbc")
        await tab.evaluate("document.querySelector('a').href='/@different'")
        await tab.click("#finish-fixture")
        result = await asyncio.wait_for(job, 45)
        self.assertEqual((result["error"], result["changed_count"]), ("", 2))
        self.assertEqual(len(self.fixture.seen_tabs["bbc"]), 2)

    async def test_prompt_can_finish_with_a_site_reload_in_the_same_tab(self):
        self.fixture.blocked.add("bbc")
        self.fixture.prompts.add(("sample.person11", 1))
        job = asyncio.create_task(self.operate("block"))
        tab = await self.wait_for_prompt("sample.person11")
        await tab.reload()
        result = await asyncio.wait_for(job, 15)
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertEqual(self.fixture.posts, [("sample.person11", True)])
        self.assertEqual(len(self.fixture.seen_tabs["sample.person11"]), 1)
        self.assertEqual(len(self.fixture.contexts), 1)

    async def solve(self, page):
        box = await page.locator("#knob").bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        await page.mouse.move(x, y)
        await page.mouse.down()
        await page.mouse.move(x + 160, y, steps=8)
        await page.mouse.up()

    async def test_a_refused_page_with_a_puzzle_is_solved_by_the_owner(self):
        self.fixture.puzzled["bbc"] = 1
        job = asyncio.create_task(self.operate("block"))
        panel = self.panel.page
        tile = panel.locator(".tile", has_text="@bbc")
        needs = panel.locator(".tile.needs", has_text="Puzzle challenge - click to solve")
        await needs.wait_for(timeout=12000)
        fronts = []
        with mock.patch.object(
            self.panel.page, "bring_to_front", lambda: fronts.append(1) or asyncio.sleep(0)
        ):
            tab = next(p for p in self.fixture.seen_tabs["bbc"] if not p.is_closed())
            self.assertEqual(await tab.locator("#blocker-dock").count(), 0)
            await needs.click()
            await tab.click("#blocker-dock-close")
            await tab.locator("#blocker-dock").wait_for(state="detached")
            await asyncio.sleep(0.5)
            self.assertEqual((await needs.count(), len(fronts)), (1, 1))
            await needs.click()
            await tab.locator("#blocker-dock-close").wait_for()
            await self.solve(tab)
            await tile.get_by_text("Solved - press X to dock it").wait_for(timeout=5000)
            await asyncio.sleep(1)
            self.assertFalse([h for h, _ in self.fixture.posts if h == "bbc"])
            self.assertEqual(len(fronts), 1)
            await tab.click("#blocker-dock-close")
            r = await asyncio.wait_for(job, 15)
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 2), r["report"])
        self.assertIn("HTTP 403 · it has a puzzle", r["report"])
        self.assertNotIn("Waiting", r["report"])
        self.assertEqual(getattr(self, "holds", 0), 0)

    async def test_any_window_can_be_used_and_waits_until_it_is_docked(self):
        handles = self.add_roster(4)
        self.fixture.delays[handles[0]] = 1500
        job = asyncio.create_task(self.operate("block", "all", batch=2, start_at=handles[0]))
        panel = self.panel.page
        await panel.locator(".tile", has_text="@" + handles[0]).click(timeout=12000)
        tab = next(iter(self.fixture.seen_tabs[handles[0]]))
        await tab.locator("#blocker-dock-close").wait_for(timeout=8000)
        await panel.get_by_text("Yours - press X to dock it").wait_for(timeout=12000)
        await asyncio.sleep(1)
        self.assertEqual(len(self.fixture.posts), 4)
        self.assertFalse(tab.is_closed() or job.done())
        self.assertIn(handles[0], tab.url)
        await tab.click("#blocker-dock-close")
        r = await asyncio.wait_for(job, 20)
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 4), r["report"])

    async def test_do_not_resume_if_site_returns_a_refusal_during_prompt(self):
        self.fixture.prompts.add(("bbc", 1))
        job = asyncio.create_task(self.operate("block"))
        tab = await self.wait_for_prompt("bbc")
        self.fixture.refusals["bbc"] = 403
        await tab.reload()
        result = await asyncio.wait_for(job, 30)
        self.assertEqual((result["status"], result["failed"]), ("PARTIAL", 1))
        self.assertIn("HTTP 403", result["report"])
        self.assertNotIn("Check cleared", result["report"])
        self.assertNotIn(("bbc", True), self.fixture.posts)

    async def test_resume_at_profile_13_and_keep_previous_blocks(self):
        self.fixture.blocked.add("bbcradio4")
        self.fixture.profiles.update(
            {
                "bbc1xtra": Profile("bbc1xtra", "80001", "BBC 1Xtra", True),
                "bbc5livesport": Profile("bbc5livesport", "80002", "BBC 5 Live Sport", True),
            }
        )
        self.fixture.prompts.add(("bbc1xtra", 1))
        self.fixture.shut = (429, {"tester", "bbc1xtra", "bbc5livesport"})
        job = asyncio.create_task(self.operate("block", "all", start_at="bbc1xtra"))
        tab = await self.wait_for_prompt("bbc1xtra")
        self.assertEqual(await self.panel.page.inner_text("#of"), "/ 57")
        self.assertEqual([h for h, *_ in self.fixture.seen], ["bbc1xtra"])
        self.assertFalse(self.fixture.posts)
        await tab.click("#finish-fixture")
        result = await asyncio.wait_for(job, 40)
        self.assertEqual(result["requested"], 57)
        self.assertIn("HTTP 429", result["error"])
        self.assertEqual(self.fixture.posts, [("bbc1xtra", True), ("bbc5livesport", True)])
        self.assertEqual(result["progress"]["checked"], 2)
        self.assertEqual(result["progress"]["peakTabs"], 2)
        self.assertEqual(result["progress"]["tabs"], 0)
        self.assertIn("bbcradio4", self.fixture.blocked)
        self.assertNotIn("bbcradio4", self.fixture.seen_tabs)
        self.assertEqual(len(self.fixture.contexts), 1)
        self.assertEqual(len(self.fixture.seen_tabs["bbc1xtra"]), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM fact_run").fetchone()[0], 1)

    def add_roster(self, count):
        handles = []
        roster = list(log.ROSTER.values())[-count:]
        for index, (row, subject) in enumerate(roster):
            h = row["locator"]
            handles.append(h)
            self.fixture.profiles[h] = Profile(h, str(5000 + index), subject["display_name"], True)
        return handles

    async def answer_holds(self, choice):
        count = 0
        while True:
            box = self.panel.page.locator("#holdBox")
            if await box.is_visible():
                count += 1
                self.holds = count
                if not choice:
                    await self.panel.page.click("#stop")
                await box.wait_for(state="hidden")
            await asyncio.sleep(0.05)

    async def test_tabs_roll_on_to_the_next_profile(self):
        handles = self.add_roster(5)
        r = await self.operate("block", "all", batch=2, start_at=handles[0])
        self.assertEqual(r["status"], "COMPLETE", r["report"])
        self.assertCountEqual(self.fixture.posts, [(h, True) for h in handles])
        self.assertEqual(r["progress"]["peakTabs"], 3)
        self.assertEqual(self.fixture.sizes[-2:], [1, 0])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 1)

    async def test_one_bad_profile_is_retried_and_the_rest_carry_on(self):
        handles = self.add_roster(4)
        self.fixture.refusals[handles[1]] = 500
        r = await self.operate("block", "all", batch=5, start_at=handles[0])
        self.assertEqual((r["status"], r["changed_count"], r["failed"]), ("PARTIAL", 3, 1), r)
        self.assertCountEqual(self.fixture.posts, [(h, True) for h in handles if h != handles[1]])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/@" + handles[1])), 2)
        self.assertIn("Trying again at the end", r["report"])
        self.assertIn("Gave up on @" + handles[1], r["report"])

    async def test_a_refused_window_is_replaced_without_waiting(self):
        handles = self.add_roster(5)
        self.fixture.refuse_once.add(handles[1])
        r = await self.operate("block", "all", batch=5, start_at=handles[0])
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 5), r["report"])
        self.assertEqual(getattr(self, "holds", 0), 0)
        self.assertCountEqual(self.fixture.posts, [(h, True) for h in handles])
        self.assertEqual(self.fixture.posts[-1][0], handles[1])
        self.assertIn("no puzzle on it", r["report"])
        self.assertTrue(all(p.is_closed() for p in self.fixture.seen_tabs[handles[1]]))

    async def test_stopping_at_a_refusal_leaves_the_rest_and_stays_signed_in(self):
        handles = self.add_roster(3)
        self.fixture.shut = (403, {"tester"})
        r = await self.operate("block", "all", batch=5, start_at=handles[0], keep=True)
        self.assertNotIn((handles[0], True), self.fixture.posts)
        self.assertIn("HTTP 403", r["report"])
        self.assertEqual(r["status"], "FAILED")
        self.assertIn("refused 3 profiles in a row", r["error"])
        self.assertTrue(r["signedIn"])
        self.assertIn("Still signed in", r["logout"])
        await self.panel.page.locator("#done").click()
        self.assertTrue(await self.panel.page.locator("#signOut").is_visible())
        self.fixture.shut = None
        r = await self.operate("block", "all", batch=5, start_at=handles[0], keep=True)
        self.assertCountEqual(self.fixture.posts, [(h, True) for h in handles])
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 1)
        self.assertFalse(r["signedIn"])
        self.assertIn("Signed out of TikTok and confirmed", r["logout"])
        self.assertIn("Returning account", r["report"])
        self.assertIn("@tester · Returning", await self.panel.page.inner_text("#accountNote"))
        self.assertEqual(await sign_out(self.panel), "Not signed in.")
        self.assertEqual(self.panel.context.pages, [self.panel.page])

    async def test_ended_sign_in_is_noticed_and_dropped_before_the_next_run(self):
        self.fixture.shut = (403, {"tester"})
        r = await self.operate("block", keep=True)
        self.assertTrue(r["signedIn"])
        self.assertNotIn("tester", r["report"])
        self.fixture.nav = "other"
        r = await self.operate("block", keep=True)
        self.assertEqual(r["status"], "FAILED")
        self.assertFalse(r["signedIn"])
        self.assertEqual(self.panel.context.pages, [self.panel.page])

    async def test_second_account_is_new_and_the_ledger_is_copied_first(self):
        with self.db:
            self.db.execute(
                "INSERT INTO dim_profile(shell_ref,profile_ref) VALUES(?,?)",
                log.references(self.secret, Profile("first", "5", "First", False)),
            )
        r = await self.operate("block", keep=True)
        self.assertIn("New account", r["report"])
        self.assertEqual(r["changed_count"], 2)
        folder = main.state_folder(self.db)
        self.assertTrue((folder / "backups/ledger-before-second-account.db").exists())

    async def test_sign_out_uses_the_official_address_if_the_menu_is_missing(self):
        self.fixture.no_menu = True
        r = await self.operate("block", keep=True)
        self.assertIn("Signed out of TikTok and confirmed", r["logout"])
        self.assertIn(("www.tiktok.com", "/logout"), self.fixture.visits)
        self.assertEqual(self.panel.context.pages, [self.panel.page])

    async def test_login_popup_waits_for_the_owner(self):
        self.fixture.login_popups.add("sample.person11")
        job = asyncio.create_task(self.operate("block"))
        page = None
        for _ in range(200):
            pages = self.fixture.contexts[0].pages if self.fixture.contexts else []
            page = next((p for p in pages if p.url.endswith("/@sample.person11")), None)
            if page and await self.panel.page.locator("#verifyBox").is_visible():
                break
            await asyncio.sleep(0.05)
        self.assertTrue(await self.panel.page.locator("#verifyBox").is_visible())
        self.assertNotIn(("sample.person11", True), self.fixture.posts)
        await page.click("#close-login")
        r = await asyncio.wait_for(job, 20)
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 2), r)

    async def test_menu_that_ignores_an_early_click_is_opened_again(self):
        self.fixture.slow_menus.add("sample.person11")
        r = await self.operate("block")
        self.assertEqual((r["status"], r["changed_count"]), ("COMPLETE", 2), r["report"])
        self.assertNotIn("Problem", r["report"])
        self.assertCountEqual(self.fixture.posts, [("bbc", True), ("sample.person11", True)])

    async def test_live_view_shows_working_tabs_but_never_the_sign_in_tab(self):
        job = asyncio.create_task(self.operate("block"))
        page = self.panel.page
        pictures = page.locator('.tile img[src^="data:image/jpeg"]')
        for _ in range(300):
            if await pictures.count() == 2:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(await pictures.count(), 2)
        names = await page.locator(".tile b").all_inner_texts()
        self.assertEqual(names, ["@bbc", "@sample.person11"])
        self.assertEqual((await asyncio.wait_for(job, 20))["changed_count"], 2)

    async def test_one_tab_showing_another_account_is_left_alone(self):
        self.fixture.missing_login = "sample.person11"
        r = await self.operate("block", keep=True)
        self.assertEqual(self.fixture.posts, [("bbc", True)])
        self.assertEqual((r["status"], r["failed"]), ("PARTIAL", 1), r)
        self.assertFalse(r["signedIn"])
        self.assertIn(
            "working page showed a different account · sign-in tab showed your account", r["report"]
        )

    async def test_sign_out_is_named_and_ends_the_run(self):
        self.fixture.account_ends = ("sample.person11", None)
        r = await self.operate("block")
        self.assertIn("TikTok signed you out", r["error"])
        self.assertIn("working page showed no account · sign-in tab showed signed out", r["report"])
        self.assertNotIn(("sample.person11", True), self.fixture.posts)
        self.assertFalse(r["signedIn"])

    async def test_changed_account_ends_the_run_and_the_session(self):
        self.fixture.account_ends = ("sample.person11", "other")
        r = await self.operate("block")
        self.assertNotIn(("sample.person11", True), self.fixture.posts)
        self.assertIn(r["status"], ("FAILED", "PARTIAL", "OPEN"), r)
        self.assertIn("a different account", r["error"])
        self.assertEqual(max(self.fixture.sizes), 3)
        self.assertEqual(self.fixture.sizes[-2:], [1, 0])

    async def stopped(self, expected, result):
        page = self.panel.page
        await page.locator("#stopped").wait_for(timeout=3000)
        self.assertIn("STOPPED", await page.inner_text("#stopped"))
        self.assertIn(expected, await page.inner_text("#stopWhy"))
        self.assertTrue(await page.locator("#carryOn").is_visible())
        self.assertEqual(await page.locator(".tile.busy, .tile.needs").count(), 0)
        self.assertEqual(await page.inner_text("#heading"), "Stopped")
        self.assertIn(expected, result["report"])

    async def test_every_way_of_stopping_says_so_on_screen(self):
        self.enterContext(mock.patch.object(engine, "WAITS", (0.5,)))
        self.enterContext(mock.patch.object(main, "WAITS", (0.5,)))
        fixture, page = self.fixture, self.panel.page

        async def fresh():
            if self.panel.session:
                await sign_out(self.panel)
            fixture.refusals.clear()
            fixture.shut = None
            fixture.account_ends, fixture.nav = None, "tester"
            fixture.blocked.clear()

        fixture.shut = (403, {"tester"})
        r = await self.operate("block", keep=True)
        await self.stopped("HTTP 403", r)
        self.assertIn("still signed in", await page.inner_text("#stopNote"))
        await fresh()
        fixture.refusals["tester"] = 403
        await self.stopped("HTTP 403", await self.operate("block", carry_on=True))
        await fresh()
        fixture.account_ends = ("sample.person11", None)
        await self.stopped("TikTok signed you out", await self.operate("block"))
        await fresh()
        fixture.account_ends = ("sample.person11", "other")
        await self.stopped("a different account", await self.operate("block"))
        await fresh()
        fixture.prompts.add(("bbc", sum(h == "bbc" for h, *_ in fixture.seen) + 1))
        job = asyncio.create_task(self.operate("block"))
        await self.wait_for_prompt("bbc")
        await page.click("#stop")
        await self.stopped("You pressed Stop", await asyncio.wait_for(job, 15))
        await fresh()
        with mock.patch.object(log, "reserve", side_effect=sqlite3.OperationalError("x")):
            await self.stopped("Ledger check failed", await self.operate("block"))
        await fresh()
        with mock.patch.object(main, "perform", side_effect=KeyError("surprise")):
            await self.stopped("unexpected went wrong (KeyError)", await self.operate("block"))
        await page.click("#carryOn")
        self.assertFalse(await page.locator("#stopped").is_visible())
        self.assertEqual((await self.panel.wait())["op"], 1)
        self.assertTrue(await page.locator("#meter").is_visible())

    async def test_profile_unblocked_by_hand_is_blocked_again(self):
        await self.operate("block")
        self.fixture.blocked.clear()
        self.fixture.posts.clear()
        r = await self.operate("block")
        self.assertEqual((r["changed_count"], r["skipped"]), (2, 0), r["report"])
        self.assertEqual(self.fixture.blocked, {"bbc", "sample.person11"})
        undone = await self.operate("undo")
        self.assertEqual((undone["changed_count"], undone["error"]), (2, ""))
        self.assertFalse(self.fixture.blocked)

    async def test_silent_app_is_reported_by_the_page_itself(self):
        page = self.panel.page
        await page.click("#block")
        self.panel.dashboard.server.close()
        await page.locator("#stopped").wait_for(timeout=15000)
        self.assertIn("stopped answering", await page.inner_text("#stopWhy"))

    @unittest.skipUnless(os.getenv("TEST_ALL_TABS") == "1", "optional large local browser test")
    async def test_full_list_against_everything_seen_live(self):
        self.enterContext(mock.patch.object(engine, "WAITS", (1, 2, 3)))
        self.enterContext(mock.patch.object(main, "WAITS", (1, 2, 3)))
        self.enterContext(mock.patch.object(engine, "BREATHER", 1))
        self.enterContext(mock.patch.object(engine.Tuner, "WINDOW", 5))
        accounts.sync(self.db, main.state_folder(self.db))
        rows = [r for r in log.targets(self.db, None, 1, "all") if not log.optional(r)]
        fixture, dice = self.fixture, random.Random(7)
        for index, row in enumerate(rows):
            h = row["locator"].lower()
            name = (log.LISTED.get(h) or {}).get("name") or row["display_name"]
            tick = h not in log.LISTED or index % 9 != 0
            fixture.profiles[h] = Profile(h, str(700000 + index), name, tick)
            fixture.delays[h] = dice.randint(200, 900)
        handles = [r["locator"].lower() for r in rows]
        dice.shuffle(handles)
        take = iter(handles)
        some = lambda n: {next(take) for _ in range(n)}
        gone, taken, already = some(2), some(2), some(35)
        for h in gone:
            del fixture.profiles[h]
        for h in taken:
            fixture.profiles[h] = Profile(h, "1" + fixture.profiles[h].uid, "Somebody", True)
        fixture.blocked |= already
        fixture.answer = 0
        fixture.quiet = some(12)
        fixture.refuse_once = some(3) | {"tester"}
        fixture.slow_once = some(5)
        fixture.wrong_name_once = some(4)
        fixture.slow_menus = some(10)
        fixture.prompts = {(h, 1) for h in some(6)}
        stop = asyncio.Event()

        async def person():
            page, solved, closed, reloaded, dropped = self.panel.page, 0, False, False, False
            while not stop.is_set():
                await asyncio.sleep(0.3)
                with contextlib.suppress(BrowserError):
                    if await page.locator("#verifyBox").is_visible():
                        await page.click("#showTikTok", timeout=1000)
                        for tab in self.panel.context.pages:
                            button = tab.locator("#finish-fixture")
                            if tab is not page and await button.count():
                                await button.click(timeout=1000)
                                solved += 1
                                await tab.locator("#blocker-dock-close").click(timeout=1000)
                                break
                    done = len(fixture.posts)
                    if done > 30 and not closed:
                        closed = True
                        await self.panel.session.site.page.close()
                    if done > 50 and not dropped:
                        dropped = True
                        tabs = [t for t in self.panel.session.site.working if t.is_open()]
                        await tabs[0].page.close()
                    if done > 70 and not reloaded:
                        reloaded = True
                        await page.reload()
            return solved, closed, reloaded, dropped

        helper = asyncio.create_task(person())
        page = self.panel.page
        await page.click("#block")
        self.assertTrue(await page.locator("#meter").is_visible())
        began = time.monotonic()
        waiter = asyncio.create_task(self.answer_holds(True))
        self.addCleanup(waiter.cancel)
        with contextlib.redirect_stdout(io.StringIO()):
            r = await execute(
                self.browser,
                self.db,
                self.secret,
                self.panel,
                await self.panel.wait(),
                fixture.attach,
                keep=True,
            )
        stop.set()
        solved, *careless = await helper
        await page.evaluate("s=>result(s)", r)
        print("\nFull list:", round(time.monotonic() - began), "s", r["report"][-700:])
        if out := os.getenv("SOAK_LOG"):
            Path(out).write_text(r["report"], encoding="utf-8")
        self.assertEqual(r["error"], "", r["report"][-3000:])
        self.assertTrue(all(careless), careless)
        self.assertGreaterEqual(solved, 6)
        self.assertEqual((r["skipped"], r["failed"], r["unresolved_count"]), (4, 0, 0))
        wanted = set(handles) - gone - taken
        self.assertEqual(fixture.blocked, wanted)
        self.assertCountEqual(fixture.posts, [(h, True) for h in wanted - already])
        self.assertEqual(r["changed_count"] + r["already_count"], len(wanted))
        self.assertEqual(await page.inner_text("#heading"), "Finished")
        self.assertFalse(await page.locator("#stopped").is_visible())

    @unittest.skipUnless(os.getenv("TEST_ALL_TABS") == "1", "optional large local browser test")
    async def test_all_tabs_live_dom_with_mock_site(self):
        handles = []
        for index, (row, subject) in enumerate(log.ROSTER.values()):
            h = row["locator"]
            handles.append(h)
            self.fixture.profiles[h] = Profile(
                h, str(100000 + index), subject["display_name"], True
            )
        r = await self.operate("block", "all", batch=20)
        self.assertEqual(r["status"], "COMPLETE", r["report"])
        self.assertEqual(r["changed_count"], 69)
        self.assertEqual(self.fixture.visits.count(("www.tiktok.com", "/login")), 1)
        self.assertCountEqual(self.fixture.posts, [(h, True) for h in handles])
        self.assertEqual(max(self.fixture.sizes), 21)
        self.assertEqual(r["progress"]["peakTabs"], 21)
        self.assertEqual(r["progress"]["tabs"], 0)
        self.assertEqual(self.fixture.sizes[-1], 0)
        self.assertIn("Working through 69 profiles · 20 tabs open", r["report"])
        self.assertIn("30/69 Checking @bbcnewsbrasil", r["report"])
        self.assertEqual(self.fixture.seen_tabs["tester"], {self.fixture.auth_page})
        pages = set().union(*(self.fixture.seen_tabs[h] for h in handles))
        self.assertLessEqual(len(pages), 20)
        self.assertNotIn(self.fixture.auth_page, pages)
        for _, count, url in self.fixture.seen:
            self.assertLessEqual(count, 21)
            self.assertEqual(url, "https://www.tiktok.com/@tester")


if __name__ == "__main__":
    unittest.main()
