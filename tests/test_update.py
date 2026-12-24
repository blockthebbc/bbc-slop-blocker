import contextlib
import http.server
import json
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path
from unittest import mock

from bbc_slop_blocker import __version__, ledger, public, publish, settings, update
from bbc_slop_blocker.search import Notice

PERSON = {
    "handle": "new.person",
    "name": "New Person",
    "group": "people",
    "level": "full",
    "reason": "Presents a BBC show",
    "kind": "PRESENTER",
    "since": "2027-02-01",
    "source": "https://example.com/news",
}


def brand(handle, **more):
    return {
        **PERSON,
        "handle": handle,
        "name": handle,
        "group": "other",
        "kind": "BRAND",
        "since": "",
        "source": "",
        **more,
    }


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.repo = self.root / "repo"
        (self.repo / "db").mkdir(parents=True)
        (self.repo / "bbc_slop_blocker").mkdir()
        self.state.mkdir()
        self.shipped = ledger.read_listed()
        stack.enter_context(mock.patch.dict(ledger.LISTED, self.shipped, clear=True))
        ledger.MINE.open(self.state)
        self.addCleanup(ledger.MINE.clear)
        self.offer(self.shipped.values())
        (self.repo / update.VERSION).write_text(__version__)

    def offer(self, rows):
        (self.repo / update.LIST).write_text(public.write(rows), encoding="utf-8")


class ListRules(unittest.TestCase):
    def test_a_person_needs_a_date_from_2027_and_a_source(self):
        self.assertEqual(public.problem(PERSON), "")
        self.assertEqual(public.problem(brand("bbc")), "")
        for change in (
            {"since": ""},
            {"since": "2026-12-31"},
            {"since": "next year"},
            {"source": ""},
            {"source": "http://example.com"},
            {"source": "javascript:alert(1)"},
            {"reason": " "},
            {"handle": "Bad Handle"},
            {"handle": "../up"},
            {"level": "everything"},
            {"name": "x\x00y"},
            {"name": "x" * 400},
            {"kind": "BRAND", "since": ""},
            {"group": "other", "since": ""},
        ):
            with self.subTest(change=change):
                self.assertTrue(public.problem({**PERSON, **change}))

    def test_bad_rows_are_left_out_and_bad_files_refused(self):
        rows = [brand("one"), {**PERSON, "since": "2026-01-01"}, PERSON | {"handle": "two"}]
        good, bad = public.read(public.write(rows))
        self.assertEqual((set(good), bad), ({"one", "two"}, ["new.person"]))
        self.assertEqual(public.read("\ufeff" + public.write(rows))[0], good)
        for text in ("", "<html>", "handle,name\nx,y\n", public.write([])):
            with self.subTest(text=text), self.assertRaises(public.Unreadable):
                public.read(text)

    def test_the_shipped_list_has_no_people(self):
        text = (ledger.build.SHIPPED / "bbc_accounts.csv").read_text(encoding="utf-8")
        shipped, bad = public.read(text)
        self.assertEqual(bad, [])
        self.assertFalse([h for h, row in shipped.items() if public.is_person(row)])


class UpdateTests(Base):
    def setUp(self):
        super().setUp()
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(Quiet, directory=str(self.repo))
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/"
        for patch in (
            mock.patch.object(settings, "REPO", "someone/something"),
            mock.patch.object(update, "address", lambda path: base + path),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def open(self):
        ledger.LISTED.clear()
        ledger.LISTED.update(self.shipped)
        found = update.List(self.state)
        found.open()
        return found

    def test_new_rows_arrive_and_are_shown_until_a_block(self):
        self.assertEqual(
            self.open().snapshot(), {"note": "Your list is up to date.", "newer": "", "new": []}
        )
        self.offer([*self.shipped.values(), PERSON])
        for _ in range(2):
            found = self.open()
            self.assertEqual([p["handle"] for p in found.new()], ["new.person"])
            self.assertEqual(found.new()[0]["reason"], PERSON["reason"])
            self.assertIn("new.person", ledger.LISTED)
        found.shown()
        self.assertEqual(self.open().new(), [])

    def test_owner_choices_win_and_repo_removals_follow(self):
        self.open()
        ledger.MINE.edit(lambda data: data["removed"].append("bbc"))
        rows = {h: r for h, r in self.shipped.items() if h != "bbciplayer"}
        self.offer(rows.values())
        found = self.open()
        self.assertTrue(ledger.MINE.removed("bbc"))
        self.assertNotIn("bbciplayer", ledger.LISTED)
        self.assertIn("1 account has come off it", found.note)

    def test_offline_and_damaged_files_keep_the_last_good_list(self):
        self.open()
        self.offer([*self.shipped.values(), PERSON])
        self.open()
        path = self.repo / update.LIST
        for text in ("<html>gone</html>", public.write([brand("only")]), None):
            path.write_text(text) if text else path.unlink()
            found = self.open()
            self.assertIn("new.person", ledger.LISTED)
            self.assertIn("last good", found.note)

    def test_nothing_is_fetched_without_a_repo_and_a_newer_app_wins(self):
        self.offer([*self.shipped.values(), PERSON])
        self.open()
        saved = self.state / update.NAME
        data = json.loads(saved.read_text(encoding="utf-8"))
        saved.write_text(json.dumps({**data, "app": "0.1"}), encoding="utf-8")
        with (
            mock.patch.object(settings, "REPO", ""),
            mock.patch.object(update, "fetch", side_effect=AssertionError),
        ):
            self.assertEqual(self.open().note, "")
        self.assertEqual(set(ledger.LISTED), set(self.shipped))

    def test_newer_app_is_offered(self):
        path = self.repo / update.VERSION
        for text, newer in (("0.9", ""), (__version__, ""), ("99.0\r\n", "99.0"), ("99; rm", "")):
            path.write_text(text)
            self.assertEqual(self.open().newer, newer)


class PublishTests(Base):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git(
            "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "start"
        )
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, self.remote], check=True)
        self.git("remote", "add", "origin", str(self.remote))
        self.git("fetch", "-q")
        self.git("branch", "-q", "-u", "origin/main")

    def git(self, *words):
        return subprocess.run(
            ["git", "-C", self.repo, *words], check=True, capture_output=True, text=True
        ).stdout

    def published(self):
        out = subprocess.run(
            ["git", "-C", self.remote, "show", "main:db/bbc_accounts.csv"],
            check=True,
            capture_output=True,
        ).stdout.decode()
        return public.read(out)[0]

    def link(self):
        (self.state / publish.NAME).write_text(str(self.repo), encoding="utf-8")

    def test_only_the_publisher_can_publish(self):
        self.assertIsNone(publish.checkout())
        with self.assertRaises(Notice):
            publish.publish([])

    def test_changes_reach_the_repo_and_private_ones_stay_home(self):
        self.link()

        def mine(data):
            data["removed"].append("bbciplayer")
            data["changed"]["bbc"] = {"level": "optional"}
            data["added"]["private.one"] = {"name": "Private", "kind": "other"}
            data["added"]["new.person"] = {
                "name": "New Person",
                "kind": "presenters",
                "reason": "Presents",
            }
            data["added"]["new.brand"] = {
                "name": "New Brand",
                "kind": "brands",
                "reason": "BBC official",
            }

        ledger.MINE.edit(mine)
        plan = publish.plan()
        self.assertEqual(
            (plan["removed"], plan["altered"], plan["online"]), (["bbciplayer"], ["bbc"], True)
        )
        self.assertEqual(
            {p["handle"]: p["person"] for p in plan["own"]},
            {"private.one": True, "new.person": True, "new.brand": False},
        )
        person = {
            "handle": "new.person",
            "reason": "Presents a BBC show",
            "source": PERSON["source"],
        }
        for since in ("", "2026-12-31"):
            with self.assertRaisesRegex(Notice, "can't be public yet"):
                publish.publish([{**person, "since": since}])
        self.assertEqual(self.published(), self.shipped)
        done = publish.publish([{**person, "since": "2027-01-05"}, {"handle": "new.brand"}])
        self.assertIn("2 added, 1 removed, 1 changed", done["done"])
        rows = self.published()
        self.assertEqual(set(rows) - set(self.shipped), {"new.person", "new.brand"})
        self.assertNotIn("bbciplayer", rows)
        self.assertEqual(rows["bbc"]["level"], "optional")
        self.assertEqual(
            self.git("log", "-1", "--format=%an %ae %cn").strip(),
            "BBC-SLOP-BLOCKER noreply@example.invalid BBC-SLOP-BLOCKER",
        )
        with self.assertRaisesRegex(Notice, "already matches"):
            publish.publish([])

    def test_a_refused_push_can_be_tried_again(self):
        self.link()
        ledger.MINE.edit(lambda data: data["removed"].append("bbciplayer"))
        self.git("remote", "set-url", "--push", "origin", str(self.root / "nowhere"))
        with self.assertRaisesRegex(Notice, "push was refused"):
            publish.publish([])
        self.git("remote", "set-url", "--push", "origin", str(self.remote))
        self.assertIn("Published", publish.publish([])["done"])
        self.assertNotIn("bbciplayer", self.published())


if __name__ == "__main__":
    unittest.main()
