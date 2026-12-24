import argparse
import asyncio
import base64
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

from . import accounts, diagnostics, install, ledger
from .dashboard import Dashboard, Progress
from .engine import WAITS, offline, perform, reason
from .finish import Finish
from .update import List, upgrade_app
from .ledger import Fatal, Halt, Stopped
from .management import Manager
from .search import Notice, Search
from .tiktok import TikTok, VerificationGate


PICTURES = 2


class Panel:
    session = manager = search = ending = public = None

    @classmethod
    async def open(cls, browser, previous="", *, db=None, search_setup=None, public=None):
        self = cls()
        self.public = public
        self.origins = set()
        self.request = None
        self.checked = (0.0, False)
        self.context = await browser.new_context(
            locale="en-GB",
            accept_downloads=False,
            service_workers="block",
            no_viewport=True,
        )
        self.page = await self.context.new_page()
        self.dashboard = Dashboard()
        url = await self.dashboard.start()

        async def local_only(route):
            if route.request.url in (url, url + "progress"):
                await route.continue_()
            else:
                await route.abort()

        await self.page.route("**/*", local_only)
        self.context.on("page", self.remember)
        self.page.on("close", self.dashboard.close)
        self.context.on("close", self.dashboard.close)
        config = None
        if db is not None:
            self.search = Search(self, search_setup)
            self.manager = Manager(db, self.search)
            self.ending = Finish(state_folder(db))
            config = self.snapshot()
            await self.page.expose_binding("manageProfiles", self.manage)
        await self.page.goto(url, wait_until="domcontentloaded")
        count = len(config["profiles"]) if config else len(ledger.ROSTER)
        await self.page.evaluate("args=>activateController(...args)", [count, config])
        self.page.on("domcontentloaded", lambda _: asyncio.ensure_future(self.restore(count)))
        if previous:
            await self.page.evaluate("text=>rememberLog(text)", previous)

        return self

    def snapshot(self):
        return {
            **self.manager.snapshot(),
            "ending": self.ending.choices(),
            "list": self.public.snapshot() if self.public else None,
        }

    async def manage(self, source, message):
        try:
            if (
                source["page"] is not self.page
                or source["frame"] is not self.page.main_frame
                or self.page.url != self.dashboard.url
                or not await self.page.evaluate("window.controller === true")
            ):
                raise Notice("Open Management in the original control window.")
            return await self.manager.request(message)
        except (Notice, Halt) as exc:
            return {"error": str(exc)}
        except (BrowserError, asyncio.TimeoutError, OSError):
            return {"error": "Could not reach TikTok. Try again in a moment."}
        except (sqlite3.Error, ValueError, RuntimeError):
            return {"error": "Could not update the local list. Check the ledger and try again."}

    def remember(self, page):

        def moved(frame):
            url = urlsplit(frame.url)
            if url.scheme == "https":
                self.origins.add(f"https://{url.netloc}")

        page.on("framenavigated", moved)

    async def forget(self):
        await self.context.clear_cookies()
        try:
            session = await self.context.new_cdp_session(self.page)
            for origin in self.origins:
                await session.send(
                    "Storage.clearDataForOrigin",
                    {"origin": origin, "storageTypes": "all"},
                )
            await session.send("Network.clearBrowserCache")
            await session.detach()
        except BrowserError:
            return False
        self.origins.clear()
        return not await self.context.cookies()

    async def restore(self, count):
        with suppress(BrowserError):
            config = self.snapshot() if self.manager else None
            await self.page.evaluate("args=>activateController(...args)", [count, config])
            if self.request:
                await self.page.evaluate("r=>resumeView(r)", self.request)
                await self.send_log()

    async def stop(self):
        if self.page.is_closed():
            return True
        now = time.monotonic()
        if self.checked[1] or now - self.checked[0] > 0.15:
            pressed = self.checked[1]
            with suppress(BrowserError):
                pressed = await self.page.evaluate("window.cancelled === true")
            self.checked = (now, pressed)
        return self.checked[1]

    async def emit(self, message):
        print(message, flush=True)
        with suppress(BrowserError):
            await self.page.evaluate("msg=>note(msg)", message)
            await self.send_log()

    async def send_log(self):
        feed = self.dashboard.progress.feed
        have = await self.page.evaluate("logged")
        if have < len(feed):
            await self.page.evaluate("args=>logResults(...args)", [have, feed[have:]])

    async def hold(self, why, seconds):
        meter = self.dashboard.progress
        meter.pause()
        try:
            with suppress(BrowserError):
                await self.page.evaluate("args=>holdRun(...args)", [why, seconds, meter.snapshot()])
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if await self.stop():
                    return False
                await asyncio.sleep(0.2)
            return True
        finally:
            meter.resume()
            with suppress(BrowserError):
                await self.page.evaluate("s=>endHold(s)", meter.snapshot())

    async def watch(self, site):
        group, count = None, 0

        async def show(tabs, index, wanted):
            tab = tabs[index]
            if getattr(tab, "shown", None) is None:
                return
            picture = ""
            busy = tab in site.gate.opened
            if wanted and not busy and tab.is_open() and tab.page.url != "about:blank":
                with suppress(BrowserError):
                    picture = base64.b64encode(await tab.picture()).decode()
            if site.working is tabs and tabs[index] is tab:
                await self.page.evaluate(
                    "args=>paintTile(...args)",
                    [index, *tab.shown, picture, self.reason(tab)],
                )

        turn = 0
        while not self.page.is_closed():
            tabs = getattr(site, "working", [])
            fresh = tabs is not group or len(tabs) < count
            grown = len(tabs) > count
            group, count = tabs, len(tabs)
            with suppress(BrowserError):
                if fresh or grown:
                    await self.page.evaluate("args=>startTiles(...args)", [count, not fresh])
                start = turn * PICTURES % max(1, len(tabs))
                due = {(start + i) % max(1, len(tabs)) for i in range(PICTURES)}
                await asyncio.gather(*(show(tabs, i, i in due) for i in range(len(tabs))))
                await asyncio.sleep(0.7)
            turn += 1
            await asyncio.sleep(0.1)

    def reason(self, tab):
        undoing = self.request and self.request.get("op") == ledger.UNDO
        return "" if undoing else ledger.reason_for(tab.shown[0])

    async def last_look(self, site):
        with suppress(BrowserError):
            for index, tab in enumerate(getattr(site, "working", [])):
                if shown := getattr(tab, "shown", None):
                    await self.page.evaluate(
                        "args=>paintTile(...args)",
                        [index, *shown, "", self.reason(tab)],
                    )
            await self.page.evaluate("stopTiles()")

    async def attend(self, site):
        gate, told = site.gate, None
        while not self.page.is_closed():
            waiting = [bool(gate.asking), len(gate.queue) - bool(gate.asking)]
            with suppress(BrowserError):
                if waiting != told:
                    await self.page.evaluate("args=>needsYou(...args)", waiting)
                    told = waiting
                wanted, here = await self.page.evaluate("takeWanted()")
                await gate.attend(here)
                tabs = getattr(site, "working", [])
                if wanted == "next" and gate.asking:
                    await gate.open(gate.asking)
                elif type(wanted) is int and 0 <= wanted < len(tabs):
                    if not await gate.open(tabs[wanted]):
                        await self.page.evaluate("i=>tileClosed(i)", wanted)
            await asyncio.sleep(0.15)

    async def confirm(self, handle):
        await self.page.bring_to_front()
        await self.page.evaluate("v=>ask(v)", handle)
        while not await self.stop():
            choice = await self.page.evaluate("window.recovery")
            if isinstance(choice, bool):
                return choice
            await self.page.wait_for_timeout(200)
        return None

    async def approve(self, handle, op):
        await self.page.bring_to_front()
        await self.page.evaluate("args=>review(...args)", [handle, op])
        deadline = time.monotonic() + 180
        while not await self.stop() and time.monotonic() < deadline:
            if await self.page.evaluate("window.approved === true"):
                return True
            await self.page.wait_for_timeout(150)
        if not self.page.is_closed():
            await self.page.evaluate("clearReview()")
        return False

    async def wait(self):
        while not self.page.is_closed():
            request = None
            with suppress(BrowserError):
                request = await self.page.evaluate("window.requested")
            if request is not None:
                self.request = request
                self.checked = (0.0, False)
                return request
            await asyncio.sleep(0.2)
        return None

    async def finish(self, summary):
        if self.page.is_closed():
            return
        self.request = None
        with suppress(BrowserError):
            await self.send_log()
        await self.page.evaluate("s=>result(s)", summary)
        while not self.page.is_closed():
            with suppress(BrowserError):
                if not await self.page.evaluate("!!window.requested"):
                    return
            await asyncio.sleep(0.25)


@dataclass
class Session:
    site: TikTok


async def clear(panel):
    try:
        for page in panel.context.pages:
            if page is not panel.page:
                await page.close()
        if await panel.forget():
            return "TikTok's tabs were closed and its session was cleared."
    except BrowserError:
        pass
    return "Could not confirm that TikTok's session was cleared. Close this window."


async def sign_out(panel):
    session, panel.session = panel.session, None
    if session is None:
        return "Not signed in."
    verified = False
    with suppress(BrowserError, Halt):
        verified = await session.site.logout()
    closed = await clear(panel)
    return (
        "Signed out of TikTok and confirmed. "
        if verified
        else "TikTok did not confirm the sign-out. "
    ) + closed


def state_folder(db):
    return Path(db.execute("PRAGMA database_list").fetchone()["file"]).parent


async def connect(panel, setup=None):

    async def say(message):
        print(message, flush=True)

    async def back():
        await panel.page.bring_to_front()

    await sign_out(panel)
    try:
        if setup:
            await setup(panel.context)
        page = await panel.context.new_page()
        site = TikTok(page, panel.stop, emit=say, gate=VerificationGate(back))
        await site.open_login()
        site.actor = await site.load(await site.login())
    except (Halt, ledger.Skip, BrowserError) as exc:
        await clear(panel)
        return {"error": reason(exc)}
    panel.session = Session(site)
    await back()
    return {"handle": site.actor.handle}


async def execute(browser, db, key, panel, request, setup=None, *, keep=False):

    with closing(diagnostics.RunLog(db, request)) as report:
        return await run_session(browser, db, key, panel, request, report, setup, keep=keep)


async def run_session(browser, db, key, panel, request, report, setup, *, keep=False):
    async def progress(message):
        report.add(message)
        await panel.emit(message)

    async def patiently(action):
        waits, tries = list(WAITS), 3
        while True:
            try:
                return await action()
            except (Fatal, Stopped):
                raise
            except (Halt, BrowserError) as exc:
                if offline(exc):
                    if not waits:
                        raise
                    why = reason(exc)
                    await progress(f"Waiting {waits[0]} seconds · {why}")
                    if not await panel.hold(why, waits.pop(0)):
                        raise Stopped("You pressed Stop.") from exc
                else:
                    tries -= 1
                    if isinstance(exc, ledger.Limit):
                        tries = min(tries, 1)
                    if not tries or site.page.is_closed():
                        raise
                    await progress(f"Trying that again · {reason(exc)}")

    result = {"status": "FAILED", "error": "The run stopped before it began."}
    login_page = site = None
    watchers = []
    lost = False
    meter = panel.dashboard.progress = Progress()
    meter.op = request["op"]
    meter.status = "LOGIN"
    reused = panel.session
    if reused and reused.site.page.is_closed():
        await sign_out(panel)
        reused = None
    report.add(
        "Using the TikTok session that is already signed in."
        if reused
        else "Opening TikTok in a tab beside this page."
    )
    try:
        if reused:
            login_page = reused.site.page
        else:
            if setup:
                await setup(panel.context)
            login_page = await panel.context.new_page()
        meter.watch_tabs(
            panel.page,
            login_page,
            lambda: (panel.search.page,) if panel.search else (),
        )

        async def show_dashboard():
            if not panel.page.is_closed() and panel.page.url == panel.dashboard.url:
                await panel.page.bring_to_front()

        gate = VerificationGate(show_dashboard)
        if reused:
            site = reused.site
            site.emit, site.gate = progress, gate
            watchers.append(asyncio.create_task(panel.attend(site)))
            real = await patiently(site.reread_account)
            if real == "signed out":
                raise Fatal("TikTok signed you out since the last run. Sign in again.")
            if real == "a different account":
                raise Fatal("TikTok is now signed in to a different account. Sign in again.")
            report.add("Still signed in.")
        else:
            site = TikTok(
                login_page,
                panel.stop,
                emit=progress,
                gate=gate,
            )
            watchers.append(asyncio.create_task(panel.attend(site)))
            await patiently(site.open_login)
            handle = await site.login()
            site.actor = await patiently(lambda: site.load(handle))
            report.add("Sign-in detected.")
        site.working = []
        panel.session = Session(site)
        watchers.append(asyncio.create_task(panel.watch(site)))
        owner = ledger.find(db, key, site.actor)
        standing = ledger.standing(db, owner)
        if owner is None and db.execute("SELECT 1 FROM dim_profile").fetchone():
            accounts.back_up(state_folder(db), "second-account")
        await progress(standing)
        with suppress(BrowserError):
            await panel.page.evaluate("args=>showAccount(...args)", [site.actor.handle, standing])
            await panel.page.evaluate("running()")
            await show_dashboard()
        meter.status = "CHECKING"
        result = await perform(
            db,
            key,
            site,
            request["op"],
            request["scope"],
            progress,
            panel.confirm,
            panel.approve,
            batch_size=request.get("batch"),
            start_at=request.get("startAt"),
            meter=meter,
            pace=request.get("pace", 0),
            optional=request.get("optional", False),
            skip_done=request.get("skipDone", False),
            only=request.get("only"),
            hold=panel.hold,
        )
        lost = bool(result.pop("lost", False))
        if (
            panel.ending
            and not result.get("error")
            and request["scope"] == "all"
            and request.get("only") is None
        ):
            panel.ending.choose(request)
            owner = ledger.find(db, key, site.actor)
            if request["op"] == ledger.UNDO:
                finished = result["changed_count"] > 0
            else:
                finished = bool(ledger.settled(db, owner))
            if finished:
                await panel.ending.after(site, owner, request, progress)
    except (Halt, ledger.Skip) as exc:
        lost = isinstance(exc, Fatal)
        result = {
            "status": "CANCELLED" if isinstance(exc, Stopped) else "FAILED",
            "error": str(exc),
        }
    except Exception as exc:
        result = {"status": "FAILED", "error": reason(exc)}
    finally:
        meter.finish(result["status"])
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        if site:
            await panel.last_look(site)
        if site and site.view:
            report.add(f"Media and font requests prevented locally · {site.view.filtered}")
        if login_page is None:
            result["logout"] = "The TikTok tab could not be opened."
        elif keep and panel.session and not lost and result.get("error"):
            result["logout"] = (
                "Still signed in, because this run stopped early. "
                "Start again to carry on, or use Sign out."
            )
        else:
            if panel.session is None and site and site.actor:
                panel.session = Session(site)
            if panel.session:
                result["logout"] = await sign_out(panel)
            else:
                result["logout"] = "No sign-in was completed. " + await clear(panel)
    visible = {
        "run_id",
        "status",
        "error",
        "logout",
        "changed_count",
        "already_count",
        "unresolved_count",
        "skipped",
        "failed",
        "requested",
    }
    filtered = {k: v for k, v in result.items() if k in visible}
    print(filtered, flush=True)
    filtered["report"], filtered["saved"] = report.finish(filtered)
    filtered["progress"] = meter.snapshot()
    filtered["signedIn"] = panel.session is not None
    return filtered


CRASHES = 3
UPDATE = 4
EXPLAINED = 3


def supervise(arguments=()):
    crashes = 0
    while True:
        env = {**os.environ, "BBC_CHILD": "1", "BBC_CRASHED": str(crashes)}
        child = subprocess.Popen([sys.executable, "-m", __package__, *arguments], env=env)
        while True:
            try:
                code = child.wait()
                break
            except KeyboardInterrupt:
                continue
        if code == UPDATE:
            if not upgrade_app():
                print("The new version did not install. Opening the one you have.", flush=True)
            continue
        if code in (0, 2, EXPLAINED, 130) or crashes >= CRASHES:
            return 1 if code == EXPLAINED else code
        crashes += 1
        print("The app crashed. Starting it again.", flush=True)


async def main():
    parser = argparse.ArgumentParser(
        description="Run with bbc-slop-blocker. All sign-in happens directly on TikTok."
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=diagnostics.state_dir(),
        help="One private folder per TikTok account",
    )
    parser.add_argument(
        "--browser",
        choices=["msedge", "chrome", "chromium", "firefox"],
        default=os.environ.get("BBC_BROWSER", "msedge" if os.name == "nt" else "chromium"),
    )
    testing = parser.add_argument_group("testing", "Leave these out for normal use.")
    testing.add_argument("--scope", choices=list(ledger.SCOPES))
    testing.add_argument("--tabs", type=int, help="Fix the number of tabs")
    testing.add_argument("--pace", type=float, help="Seconds between page loads")
    testing.add_argument("--start-at", help="Handle to start from")
    args = parser.parse_args()
    choices = {
        "scope": args.scope,
        "batch": args.tabs,
        "pace": args.pace,
        "startAt": args.start_at,
    }
    choices = {name: value for name, value in choices.items() if value is not None}
    if os.name != "nt":
        os.umask(0o077)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        print("A local desktop display is required for direct TikTok sign-in. Check WSLg or X11.")
        return EXPLAINED
    with ledger.shell(args.state) as (db, key):
        public = List(args.state)
        await asyncio.to_thread(public.open)
        accounts.upgrade(db, args.state)
        added = accounts.sync(db, args.state)
        if added:
            print(f"Added {added} profiles from the BBC list. Earlier ledger backed up.")
        async with async_playwright() as pw:
            if args.browser == "firefox":
                browser = await pw.firefox.launch(headless=False)
            else:
                channel = None if args.browser == "chromium" else args.browser
                browser = await pw.chromium.launch(
                    channel=channel, headless=False, chromium_sandbox=True
                )
            try:
                panel = await Panel.open(
                    browser, diagnostics.latest(args.state), db=db, public=public
                )
                if os.environ.get("BBC_CRASHED", "0") != "0":
                    await panel.page.evaluate("crashed()")
                print(f"Read-only local progress  {panel.dashboard.url}", flush=True)
                while not panel.page.is_closed():
                    request = await panel.wait()
                    if request is None:
                        break
                    if request.get("op") == "signout":
                        await panel.page.evaluate(
                            "text=>{signedOut(text);setBlocked([])}", await sign_out(panel)
                        )
                        continue
                    if request.get("op") == "signin":
                        panel.request = None
                        answer = await connect(panel)
                        if panel.session:
                            answer["blocked"] = panel.manager.blocked(
                                ledger.find(db, key, panel.session.site.actor)
                            )
                        with suppress(BrowserError):
                            await panel.page.evaluate("a=>signedIn(a)", answer)
                        continue
                    if request.get("op") == "update":
                        return UPDATE
                    await panel.search.close()
                    if (
                        request.get("op") not in (ledger.BLOCK, ledger.UNDO)
                        or request.get("scope") not in ledger.SCOPES
                    ):
                        raise Halt("Invalid operation.")
                    if request["op"] == ledger.BLOCK and request.get("only") is None:
                        public.shown()
                    request.update(choices)
                    result = await execute(browser, db, key, panel, request, keep=True)
                    result["blocked"] = panel.manager.blocked(
                        ledger.find(db, key, panel.session.site.actor) if panel.session else None
                    )
                    result["lastBlocked"] = panel.manager.blocked(panel.manager.last_owner())
                    await panel.finish(result)
            finally:
                if browser.is_connected():
                    print(await sign_out(panel), flush=True)
                    await browser.close()
    return 0


def start():
    try:
        return asyncio.run(main())
    except Halt as exc:
        print(str(exc))
        return EXPLAINED
    except KeyboardInterrupt:
        print("Stopped. Start it again to check an interrupted action.")
        return 130
    except (BrowserError, OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        print(
            f"Stopped ({type(exc).__name__}). Check your browser installation, display and private state folder."
        )
        if sys.platform.startswith("linux"):
            print("If the browser will not open, run: playwright install-deps chromium")
        return EXPLAINED


def run():
    if "BBC_CHILD" in os.environ:
        return start()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--disk")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--last-log", action="store_true")
    chosen, rest = parser.parse_known_args()
    if {"-h", "--help"} & set(rest):
        print(
            "bbc-slop-blocker              Set up on the first start, then open the app\n"
            "bbc-slop-blocker --disk D:    Set up on that disk or in that folder\n"
            "bbc-slop-blocker --setup      Set up and stop there\n"
            "bbc-slop-blocker --last-log   Print the log of the last run\n"
        )
        return 0
    if chosen.last_log:
        sys.argv[1:] = rest
        diagnostics.main()
        return 0
    try:
        if chosen.setup and not chosen.disk:
            install.set_up()
        else:
            install.prepare(chosen.disk)
    except install.Refused as exc:
        print(exc)
        return EXPLAINED
    except (KeyboardInterrupt, EOFError):
        print("\nNothing was set up.")
        return 130
    if chosen.setup:
        return 0
    return supervise(rest)


if __name__ == "__main__":
    sys.exit(run())
