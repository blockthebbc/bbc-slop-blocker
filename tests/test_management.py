import asyncio
import base64
import contextlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright

import directory as first_list
from bbc_slop_blocker import accounts, ledger
from bbc_slop_blocker.__main__ import Panel
from bbc_slop_blocker.dashboard import category
from bbc_slop_blocker.engine import perform
from bbc_slop_blocker.management import Manager, Notice, current, insert, read_paste

DOT = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class ListTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        first_list.use(self)
        tmp = tempfile.TemporaryDirectory()
        self.root = tmp.name
        self.addCleanup(tmp.cleanup)
        self.open_shell()

    def open_shell(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        with contextlib.redirect_stdout(io.StringIO()):
            self.db, self.key = self.stack.enter_context(ledger.shell(self.root))
        self.manager = Manager(self.db, None)

    def test_messy_paste(self):
        found, unread, words = read_paste(
            "1. @BBCnews\n- https://www.tiktok.com/@BBC?lang=en\n"
            "[One](https://www.tiktok.com/@one1)\nGary, @some_one\n"
            "https://www.tiktok.com/@abc/video/123 lol\nwww.tiktok.com/@d.d_ m.tiktok.com/@e2/#x\n"
            "youtube.com/@nope https://instagram.com/@nah\nhttps://vm.tiktok.com/ZMabc/\n"
            'First Person\nme@gmail.com\n"@quoted","x"\n@bad-name\nPresenters\n'
            "follow @hello, @world. and tiktok.com/@zed!\n@bbcNEWS\n"
            "https://www.tiktok.com.invalid/@evil\nhttps://user@www.tiktok.com/@evil2\n"
            "https://www.tiktok.com@other.org/@evil3\nhttps://www.tiktok.com/%40evil4\n"
            "name\t@tab_one\tnotes\n@" + 25 * "x"
        )
        self.assertEqual(
            set(found),
            set("bbcnews bbc one1 some_one abc d.d_ e2 quoted hello world zed tab_one".split()),
        )
        self.assertEqual(words, ["Presenters"])
        self.assertEqual(len(unread), 10)
        self.assertEqual(
            read_paste("bbcnews\nbbcsport, cbeebies"), (["bbcnews", "bbcsport", "cbeebies"], [], [])
        )
        for bad in ("", " ", None, "x" * 2_000_001):
            with self.assertRaises(Notice):
                read_paste(bad)

    async def edit(self, action, *handles, **more):
        return await self.manager.request({"action": action, "handles": list(handles), **more})

    async def add(self, text, **more):
        return await self.manager.request({"action": "add", "text": text, **more})

    def waiting(self):
        return {r["locator"] for r in ledger.targets(self.db, None, 1, "all")}

    def shown(self):
        return {p["handle"]: p for p in self.manager.profiles()}

    async def test_changes_survive_a_restart_and_can_be_undone(self):
        r = await self.add(
            "@bbcnewsbrasil @Protected_Person @sample.person", kind="brands", reason="Mine"
        )
        self.assertEqual(
            (r["added"], r["there"], r["refused"]),
            (["sample.person"], ["bbcnewsbrasil"], ["protected_person"]),
        )
        await self.edit("remove", "bbc", "bbcnews")
        await self.edit("change", "sample.person11", kind="news", level="optional")
        self.stack.close()
        self.open_shell()
        shown = self.shown()
        self.assertTrue(shown["sample.person"]["mine"])
        self.assertEqual(shown["sample.person"]["reason"], "Mine")
        self.assertEqual(shown["sample.person"]["kind"], "brands")
        self.assertEqual(
            (shown["sample.person11"]["kind"], shown["sample.person11"]["optional"]), ("news", True)
        )
        self.assertNotIn("bbc", shown)
        self.assertIn("bbc", self.manager.state()["off"])
        self.assertFalse({"bbc", "bbcnews"} & self.waiting())
        self.assertEqual(ledger.reason_for("sample.person"), "Mine")
        await self.add("@bbc")
        self.assertIn("bbc", self.waiting())
        await self.add("@one @two")
        for _ in range(2):
            await self.edit("undo")
        self.assertFalse({"one", "two", "bbc"} & self.waiting())
        self.assertNotIn("one", self.shown())
        with self.assertRaises(Notice):
            await self.edit("undo")
        await self.add("@one")
        self.assertIn("one", self.waiting())
        self.assertFalse(self.db.execute("SELECT * FROM v_quality_issues").fetchall())
        for bad in ({"handles": ["nobody"]}, {"handles": []}, {"handles": "bbc"}, {}):
            with self.assertRaises(Notice):
                await self.manager.request({"action": "remove", **bad})
        with self.assertRaises(Notice):
            await self.edit("change", "bbc", kind="nonsense")

    async def test_five_thousand_at_once(self):
        began = time.monotonic()
        r = await self.add(
            "\n".join(f"{i}. https://www.tiktok.com/@storm_{i}?lang=en" for i in range(5000))
        )
        self.assertEqual(len(r["added"]), 5000)
        self.assertLess(time.monotonic() - began, 10)
        await self.edit("remove", *r["added"])
        self.assertEqual(len(self.waiting()), 69)
        await self.edit("undo")
        self.assertEqual(len(self.waiting()), 5069)

    async def test_a_damaged_list_opens_nothing(self):
        self.stack.close()
        (Path(self.root) / "my_list.json").write_text("{oops")
        with self.assertRaises(ledger.Halt), ledger.shell(self.root):
            pass

    async def test_a_list_update_keeps_the_owners_changes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            accounts.sync(self.db, Path(self.root))
        await self.add("@taken.off")
        await self.edit("remove", "bbcearth")
        self.stack.close()
        self.open_shell()
        with contextlib.redirect_stdout(io.StringIO()):
            accounts.sync(self.db, Path(self.root))
        self.assertIn("taken.off", self.waiting())
        self.assertNotIn("bbcearth", self.waiting())

    async def test_profiles_added_in_an_earlier_version_stay(self):
        insert(self.db, [("older_one", "Older", "people")])
        with contextlib.redirect_stdout(io.StringIO()):
            accounts.sync(self.db, Path(self.root))
        self.assertTrue(self.shown()["older_one"]["mine"])
        self.assertIn("older_one", self.waiting())

    async def test_name_badge_self_and_native_id(self):
        insert(
            self.db,
            [("sample", "Sample Name", "people"), ("sample2", "Sample Name", "propaganda")],
        )
        row, other = current(self.db, "sample"), current(self.db, "sample2")
        self.assertEqual(category(other), "propaganda")
        actor = ledger.Profile("owner", "123", "Owner", False)

        def check(name="Sample Name", uid="111", badge=True, handle="sample"):
            return ledger.validate_target(
                self.db, row, ledger.Profile(handle, uid, name, badge), actor, 1
            )

        for kw in (
            {"badge": False},
            {"uid": "123"},
            {"name": "Protected Person"},
            {"name": "Different Name"},
            {"handle": "other"},
            {"uid": "0"},
        ):
            with self.subTest(kw=kw), self.assertRaises(ledger.Skip):
                check(**kw)
        await asyncio.sleep(0.01)
        row = check()
        self.assertEqual(row["native_id"], "111")
        for kw in ({"uid": "456"}, {"badge": False}, {"name": "Protected Person"}):
            with self.subTest(kw=kw), self.assertRaises(ledger.Skip):
                check(**kw)
        self.assertEqual(check()["next_step"], "CHECK_BLUE_TICK")

    async def test_owned_block_survives_removal_and_additions_need_no_tick(self):
        from test_worker import SimulatedSite, discard

        site = SimulatedSite()
        site.profiles = {
            h: ledger.Profile(h, uid, h.title(), False)
            for h, uid in (("extra", "456"), ("spare", "457"))
        }
        await self.add("@extra @spare")
        for handle in self.waiting() - set(site.profiles):
            ledger.MINE.data["removed"].append(handle)

        async def run(op, **more):
            await asyncio.sleep(0.01)
            return await perform(self.db, self.key, site, op, "all", discard, None, **more)

        self.assertEqual((await run(1))["changed_count"], 2)
        self.assertEqual(self.shown()["extra"]["name"], "Extra")
        self.assertEqual(set(self.manager.blocked(self.manager.last_owner())), {"extra", "spare"})
        await self.edit("remove", "extra")
        self.assertEqual(site.blocked, {"extra", "spare"})
        undone = await run(2, only=["extra"])
        self.assertEqual((undone["requested"], undone["changed_count"]), (1, 1))
        self.assertEqual(site.blocked, {"spare"})
        await run(1)
        self.assertEqual(site.blocked, {"spare"})
        await self.edit("restore", "extra")
        await run(1)
        self.assertEqual(site.blocked, {"extra", "spare"})
        self.assertFalse(self.db.execute("SELECT * FROM v_quality_issues").fetchall())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_removal_during_a_run_spares_whoever_is_not_open_yet(self):
        from test_worker import SimulatedSite

        site = SimulatedSite()
        site.profiles = {
            f"p{i}": ledger.Profile(f"p{i}", str(500 + i), f"P{i}", True) for i in range(6)
        }
        await self.add(" ".join("@" + h for h in site.profiles))
        for handle in self.waiting() - set(site.profiles):
            ledger.MINE.data["removed"].append(handle)
        done = False

        async def emit(message):
            nonlocal done
            if "Checking @p0" in message and not done:
                done = True
                await self.edit("remove", "p5")

        r = await perform(self.db, self.key, site, 1, "all", emit, None, batch_size=1)
        self.assertEqual((r["changed_count"], r["skipped"]), (5, 1))
        self.assertNotIn("p5", site.blocked)


class BrowserManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        first_list.use(self)
        asyncio.get_running_loop().set_debug(False)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        with contextlib.redirect_stdout(io.StringIO()):
            self.db, _ = stack.enter_context(ledger.shell(directory))
        pw = await async_playwright().start()
        self.addAsyncCleanup(pw.stop)
        self.browser = await pw.chromium.launch(
            headless=True, executable_path=os.getenv("TEST_CHROMIUM")
        )
        self.addAsyncCleanup(self.browser.close)
        self.queries = []
        self.panel = await Panel.open(self.browser, db=self.db, search_setup=self.setup_search)
        self.addAsyncCleanup(self.panel.context.close)
        await self.panel.page.evaluate("ending.ask = false")
        self.page = self.panel.page
        self.page.set_default_timeout(6000)
        self.errors = []
        self.page.on("pageerror", lambda err: self.errors.append(str(err)))
        self.panel.session = SimpleNamespace(site=SimpleNamespace(opening=asyncio.Lock()))
        self.addCleanup(setattr, self.panel, "session", None)
        await self.page.click("#managementTab")

    async def setup_search(self, context):
        await context.route("**/*", self.fixture)

    async def fixture(self, route):
        url = urlsplit(route.request.url)
        if url.path == "/face.png":
            return await route.fulfill(content_type="image/png", body=DOT)
        if url.hostname != "www.tiktok.com" or url.path != "/search/user":
            return await route.abort()
        query = parse_qs(url.query)["q"][0]
        self.queries.append(query)
        if query == "verification":
            html = """<div id="captcha_container">Check</div>
                <main><a href="/@after_check">After</a></main>"""
        elif query == "signed out":
            html = '<main></main><div data-e2e="login-modal">Log in to search</div>'
        elif query == "changed layout":
            html = "<main><p>Something else</p></main>"
        elif query == "no matches":
            html = "<p>No users found</p>"
        else:
            html = """<main>
                <aside><a href="/@recommendation">Unrelated</a></aside>
                <a href="/@bbcnewsbrasil">Already saved</a>
                <a href="/@protected_person">Excluded</a>
                <a href="/@hidden" hidden>Hidden</a>
                <a href="/@clip/video/123">Clip</a>
                <a href="https://fake.invalid/@fake">Wrong host</a>
                <div data-e2e="search-user-container">
                  <a href="/@different"><span data-e2e="search-user-nickname">Protected Person</span></a>
                </div>
                <section><div><a href="/@new_look"><img src="/face.png" width="40" height="40"></a>
                  <div><a href="/@new_look">New Look</a><svg width="14" height="14"><circle r="7" fill="#20D5EC"/></svg>
                    <p>new_look</p><p>1.2M Followers · 33M Likes</p></div>
                  <button>Follow</button></div>
                <div><a href="/@other_look"><p>other_look</p><p>Other</p><p>907 followers</p></a></div></section>"""
            for i in range(12):
                html += f"""<div data-e2e="search-user-container">
                 <a href="/@sAmple_{i}?lang=en"><span data-e2e="search-user-nickname">Test {i}</span></a>
                 <a href="/@sample_{i}">Duplicate</a></div>"""
            html += """</main><script>addEventListener('scroll', () => setTimeout(() => {
                if (!document.getElementById('late')) document.querySelector('main').insertAdjacentHTML(
                  'beforeend', '<div id=late><a href="/@later_on">Later</a></div>')}, 300), true)</script>
                <style>main{display:block;height:300px;overflow:auto}</style>"""
        await route.fulfill(content_type="text/html", body=html)

    async def said(self, text):
        await self.page.locator("#managerStatus", has_text=text).wait_for()

    async def number(self, kind):
        return int(await self.page.inner_text(f'#chips [data-kind="{kind}"] b'))

    async def test_paste_filter_remove_and_undo(self):
        p = self.page
        self.assertEqual(await self.number("all"), 69)
        await p.fill(
            "#paste", "@aa1 lovely\nhttps://www.tiktok.com/@aa2?x=1\n@bbc\nFirst Person\nPresenters"
        )
        await p.press("#paste", "Enter")
        await self.said("Added 2 accounts. 1 already on the list. 1 line had no handle")
        self.assertEqual(await p.input_value("#paste"), "First Person")
        self.assertEqual(await p.locator(".profileRow").count(), 2)
        await p.click("text=Add it too")
        await self.said("Added @presenters")
        self.assertEqual(await self.number("mine"), 3)
        await p.click("#undoChange")
        await self.said("Undone")
        self.assertEqual(await self.number("all"), 71)
        await p.click('#chips [data-kind="all"]')
        await p.fill("#filter", "@bbcnews")
        self.assertGreater(await p.locator(".profileRow").count(), 1)
        await p.fill("#filter", "aa1")
        await p.click('[data-handle="aa1"] .removeProfile')
        await self.said("@aa1 is off the list")
        self.assertEqual(await p.locator('[data-handle="aa1"]').count(), 0)
        await p.fill("#filter", "")
        await p.click('#chips [data-kind="news"]')
        news = await p.locator(".profileRow").count()
        await p.check("#pickAll")
        await p.click("#bulkRemove")
        await self.said(f"{news} are off the list")
        self.assertEqual(await self.number("all"), 70 - news)
        self.assertEqual(await p.locator(".profileRow").count(), 0)
        await p.click("#undoChange")
        await self.said("Undone")
        self.assertEqual(await self.number("news"), news)
        await p.locator('[data-handle="bbcnews"] .kind select').focus()
        await p.locator('[data-handle="bbcnews"] .kind select').select_option("other")
        await self.said("@bbcnews moved to Everyone else")
        await p.check("#pickAll")
        await p.select_option("#bulkLevel", "optional")
        await self.said("changed")
        self.assertTrue(
            all(q["optional"] for q in self.panel.manager.profiles() if q["kind"] == "news")
        )
        await p.click("#blockerTab")
        self.assertEqual(await p.inner_text("#toBlock"), str(70 - news + 1))
        self.assertIsNone(await p.evaluate("window.requested"))
        self.assertFalse(self.queries)
        self.assertFalse(self.errors)

    async def test_still_blocked_accounts_offer_an_unblock(self):
        p = self.page
        await p.evaluate("lastBlocked=new Set(['bbc','bbcnews']);renderList()")
        self.assertEqual(await p.text_content('[data-handle="bbc"] .state'), "Blocked")
        await p.click('[data-handle="bbc"] .removeProfile')
        await self.said("@bbc is off the list. It stays blocked on TikTok.")
        self.assertIsNone(await p.evaluate("window.requested"))
        await p.click("text=Unblock it too")
        asked = await p.evaluate("window.requested")
        self.assertEqual((asked["op"], asked["only"]), (2, ["bbc"]))

    async def test_tiktok_search_shows_real_profiles_to_add(self):
        p = self.page
        await p.fill("#seek", "News & radio")
        await p.press("#seek", "Enter")
        await p.locator('[data-handle="sample_0"]').wait_for()
        self.assertEqual(self.queries, ["News & radio"])
        self.assertFalse(await p.is_visible("#filter"))
        for other in ("different", "protected_person", "recommendation", "hidden", "fake", "clip"):
            self.assertEqual(await p.locator(f'[data-handle="{other}"]').count(), 0, other)
        self.assertEqual(await p.inner_text('[data-handle="bbcnewsbrasil"] button'), "On the list")
        row = p.locator('[data-handle="new_look"]')
        self.assertEqual(await row.locator(".fans").inner_text(), "1.2M followers")
        self.assertEqual(await row.locator(".blueTick").count(), 1)
        self.assertTrue(
            (await row.locator("img").get_attribute("src")).startswith("data:image/png")
        )
        other = p.locator('[data-handle="other_look"]')
        self.assertEqual(await other.locator("strong").inner_text(), "Other")
        self.assertEqual(await other.locator(".blueTick").count(), 0)
        await row.locator("button").click()
        await self.said("Added @new_look")
        await row.get_by_role("button", name="On the list").wait_for()
        entry = ledger.MINE.data["added"]["new_look"]
        self.assertEqual((entry["name"], entry["tick"]), ("New Look", True))
        await p.click("text=Show more")
        await p.locator('[data-handle="later_on"]').wait_for()
        self.assertEqual(len(self.queries), 1)
        await p.click("text=Back to my list")
        self.assertEqual(await self.number("mine"), 1)
        self.assertTrue(await p.is_visible("#filter"))
        self.assertFalse(self.errors)

    async def test_tiktok_search_problems_are_explained(self):
        p = self.page

        async def seek(query):
            await p.fill("#seek", query)
            await p.click("#seekButton")

        await seek("verification")
        await self.said("TikTok wants a quick check")
        await p.fill("#paste", "@meanwhile")
        await p.click("#addButton")
        await self.page.locator('[data-handle="meanwhile"]').wait_for()
        await self.panel.search.page.evaluate(
            "document.querySelector('#captcha_container').remove()"
        )
        await p.locator('[data-handle="after_check"]').wait_for()
        await seek("no matches")
        await self.said("TikTok found nobody")
        with mock.patch("bbc_slop_blocker.search.PATIENCE", 1):
            await seek("changed layout")
            await self.said("did not load")
        self.assertEqual(self.panel.search.layout.strip(), "p")
        self.assertTrue((ledger.MINE.path.parent / "tiktok_search_page.txt").exists())
        self.assertNotIn("Something", self.panel.search.layout)
        await seek("signed out")
        await self.said("TikTok wants you to sign in")
        self.panel.session = None
        asked = len(self.queries)
        await seek("anyone")
        await self.said("only shows search results once you are signed in")
        self.assertEqual(len(self.queries), asked)
        await p.click("text=Sign in to TikTok")
        self.assertEqual(await p.evaluate("window.requested"), {"op": "signin"})
        self.assertTrue(await p.is_visible("#management"))
        self.panel.session = SimpleNamespace(site=SimpleNamespace(opening=asyncio.Lock()))
        await p.evaluate("signedIn({handle:'me',blocked:['sample_1']})")
        await p.locator('[data-handle="sample_1"]').wait_for()
        self.assertEqual(await p.inner_text('[data-handle="sample_1"] .state'), "Blocked")
        self.assertFalse(self.errors)

    async def test_page_never_scrolls_and_a_storm_stays_quick(self):
        p = self.page
        for width, height in ((1346, 720), (1366, 620), (1093, 600), (1920, 1000)):
            await p.set_viewport_size({"width": width, "height": height})
            size = await p.evaluate(
                "[document.documentElement.scrollHeight,document.documentElement.scrollWidth]"
            )
            self.assertLessEqual(size[0], height)
            self.assertLessEqual(size[1], width)
        began = time.monotonic()
        await p.evaluate(
            """text => {
              const clipboardData = new DataTransfer()
              clipboardData.setData('text/plain', text)
              document.getElementById('paste').dispatchEvent(
                new ClipboardEvent('paste', {clipboardData, cancelable: true}))
            }""",
            "\n".join(f"@storm_{i}" for i in range(2000)),
        )
        await p.click("#addButton")
        await self.said("Added 2000 accounts.")
        self.assertLess(time.monotonic() - began, 6)
        self.assertEqual(await p.locator(".profileRow").count(), 2000)

    async def test_failed_save_changes_nothing(self):
        p = self.page
        self.db.execute(
            "CREATE TEMP TRIGGER deny BEFORE INSERT ON dim_target BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
        await p.fill("#paste", "@aa1")
        await p.click("#addButton")
        await p.locator("#managerNotice.error").wait_for()
        self.assertEqual(await p.input_value("#paste"), "@aa1")
        self.assertEqual(await self.number("all"), 69)
        self.db.execute("DROP TRIGGER deny")
        await p.click("#addButton")
        await self.said("Added @aa1")

    async def test_start_page_fits_one_screen_and_counts_what_is_left(self):
        p = self.page
        await p.click("#blockerTab")
        self.assertEqual(await p.inner_text("#toBlock"), "69")
        self.assertEqual(await p.locator("#start select:visible, #start [type=radio]").count(), 0)
        await p.evaluate("setBlocked(['bbc','bbcnews'])")
        self.assertEqual(await p.inner_text("#toBlock"), "67")
        await p.evaluate("document.getElementById('signOut').hidden=false")
        await p.evaluate("rememberLog('earlier run')")
        for width, height in ((1346, 720), (1366, 620), (1093, 600)):
            await p.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(await p.evaluate("document.documentElement.scrollHeight"), height)

    async def test_paste_browser_selection_is_local(self):
        p = self.page
        await p.evaluate("""() => {
          const clipboardData = new DataTransfer()
          clipboardData.setData('text/html',
            '<a href="https://www.tiktok.com/@sample_a?x=123">A</a>'+
            '<a href="https://www.tiktok.com/@sample_A/">Duplicate</a>'+
            '<a href="https://example.invalid/@sample_b">B</a>'+
            '<a href="https://www.tiktok.com/@sample_c/video/99">Video</a>'+
            '<img src=x onerror="window.injected=true">'+
            '<a href="https://m.tiktok.com/@sample_d">D</a>')
          document.getElementById('paste').dispatchEvent(new ClipboardEvent('paste',{clipboardData,cancelable:true}))
        }""")
        self.assertEqual(await p.input_value("#paste"), "@sample_a\n@sample_c\n@sample_d\n")
        await p.click("#addButton")
        await self.said("Added 3 accounts.")
        self.assertFalse(await p.evaluate("window.injected"))
        self.assertFalse(self.queries)
        self.assertFalse(self.errors)

    async def test_controller_only_and_snapshot_during_run(self):
        p = self.page
        await p.click("#blockerTab")
        await p.click("#block")
        work = ledger.targets(self.db, None, 1, "all")
        self.panel.dashboard.progress.plan(work, 1, 20)
        await p.click("#managementTab")
        await p.fill("#paste", "@new_candidate")
        await p.click("#addButton")
        await self.said("Added @new_candidate. They go in the next run.")
        self.assertEqual(self.panel.dashboard.progress.snapshot()["total"], 69)
        self.assertEqual(len(ledger.targets(self.db, None, 1, "all")), 70)
        viewer = await self.browser.new_page()
        await viewer.goto(self.panel.dashboard.url)
        self.assertFalse(await viewer.locator("#mainNav").is_visible())
        self.assertEqual(await viewer.evaluate("typeof window.manageProfiles"), "undefined")
        self.assertNotIn("new_candidate", await viewer.content())
        self.assertNotIn(
            "new_candidate",
            await viewer.evaluate("fetch('progress').then(r=>r.text())"),
        )
        await viewer.close()
        await p.click("#blockerTab")
        self.assertTrue(await p.is_visible("#stop"))
        self.assertFalse(self.errors)
