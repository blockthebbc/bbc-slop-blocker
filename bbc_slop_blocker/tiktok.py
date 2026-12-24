import asyncio
import re
import time
from contextlib import nullcontext, suppress
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from .ledger import Fatal, Halt, Limit, Profile, Skip, Stopped, listed, normal
from .profile_view import ProfileView

TIMEOUT = 15000
ORIGIN = "https://www.tiktok.com"
HANDLE = re.compile(r"[a-zA-Z0-9_.]{1,24}")
CHALLENGE = (
    '#captcha_container:visible, [id*="captcha-verify"]:visible, '
    '[id*="captcha_container"]:visible, [class*="captcha-verify"]:visible, '
    '[class*="captcha_verify"]:visible, [class*="secsdk-captcha"]:visible, '
    'iframe[src*="captcha"]:visible, [data-e2e="captcha"]:visible'
)
OWN_FOLLOW = (
    'xpath=//*[@data-e2e="user-title"]/ancestor::*[.//*[@data-e2e="follow-button"]][1]'
    '//*[@data-e2e="follow-button"]'
)
VERIFY_TEXT = re.compile(
    r"^(verify to continue|security verification|drag the (slider|puzzle)|"
    r"select (2|two) objects)\b",
    re.IGNORECASE,
)
LIMIT_TEXT = re.compile(r"^(too many (requests|attempts)|try again later)\b", re.IGNORECASE)
LOGIN_POPUP = '[data-e2e="login-modal"]:visible, #login-modal:visible'
COOKIE_POPUP = "tiktok-cookie-banner button:visible"
REFUSED = (403, 429)
PUZZLES = 5
BLOCK_ANSWER = re.compile(r"/api/[\w/]*block", re.IGNORECASE)
MORE = 'button[data-e2e="user-more"]:visible'
NAV = 'a[data-e2e="nav-profile"][href*="/@"]'
SOURCE = r"""handle => {
 let user;
 try { user = JSON.parse(document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__').textContent)
   .__DEFAULT_SCOPE__['webapp.user-detail'].userInfo.user } catch { return null }
 if (user?.uniqueId?.toLowerCase() !== handle || !/^[1-9][0-9]{0,29}$/.test(String(user.id))) return null;
 if (typeof user.id === 'number' && !Number.isSafeInteger(user.id)) return null;
 return {uid: String(user.id), name: user.nickname || '', badge: user.verified === true,
   relation: user.relation ?? null};
}"""
IDENTITY = r"""handle => {
 const text = sel => document.querySelector(sel)?.innerText?.trim() || '';
 const title = text('[data-e2e="user-title"]'), sub = text('[data-e2e="user-subtitle"]');
 const matches = v => v?.replace(/^@/, '').toLowerCase() === handle;
 if (!matches(sub) && !matches(title)) return null;
 const name = matches(sub) ? title : sub;
 const badge = [...document.querySelectorAll(
   '[data-e2e="user-subtitle"] + svg, [data-e2e="user-title"] + svg, '+
   '[data-e2e="user-title"] svg, [data-e2e="user-subtitle"] svg'
 )].some(e => e.getBoundingClientRect().width > 0 && e.querySelector('circle[fill="#20D5EC" i]') &&
   e.querySelector('path[fill="white" i], path[fill="#fff" i], path[fill="#ffffff" i]'));
 const parse = id => {
   try { return JSON.parse(document.getElementById(id)?.textContent || 'null'); } catch { return null; }
 };
 const detail = parse('__UNIVERSAL_DATA_FOR_REHYDRATION__')?.__DEFAULT_SCOPE__?.['webapp.user-detail']?.userInfo?.user;
 let user = detail;
 if (!user) {
   const users = parse('SIGI_STATE')?.UserModule?.users || {};
   user = Object.values(users).find(u => matches(u.uniqueId));
 }
 if (!user || !matches(user.uniqueId) || !name) return null;
 if (typeof user.id === 'number' && !Number.isSafeInteger(user.id)) return null;
 const uid = String(user.id || '');
 if (!/^[1-9][0-9]{0,29}$/.test(uid)) return null;
 return {uid, name, badge: !!badge && user.verified !== false};
}"""


def official(url):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == "www.tiktok.com"


def handle_for(url):
    if not official(url):
        return None
    match = re.fullmatch(r"/@([a-zA-Z0-9_.]{1,24})/?", urlsplit(url).path)
    return match[1].lower() if match else None


async def only(controls, label):
    count = await controls.count()
    if count > 1:
        raise Halt(f"Ambiguous {label}. Stopped before choosing a control.")
    return controls if count == 1 else None


def text_button(scope, name):
    return scope.get_by_role("button", name=name, exact=True).filter(visible=True)


def header_unblock(page):
    inside = '[role="dialog"],[role="menu"],[role="alertdialog"],[data-e2e="user-more-menu"]'
    return (
        page.locator('#main-content-others_homepage, [data-e2e="user-page"]')
        .locator(f"button:not(:is({inside}) *)")
        .filter(has_text=re.compile(r"^\s*Unblock\s*$"))
        .filter(visible=True)
        .first
    )


def title_matches(title, verb, profile):
    clean = " ".join(title.split())
    match = re.fullmatch(
        re.escape(verb) + r"\s+@?([\w.]+)(?:\s*\([^)]*\))?\s*[?？]?",
        clean,
        re.IGNORECASE,
    )
    if match and match[1].lower() == profile.handle:
        return True
    match = re.fullmatch(
        re.escape(verb) + r"\s+(.+?)\s*\(@([\w.]+)\)\s*[?？]?", clean, re.IGNORECASE
    )
    return bool(
        match and normal(match[1]) == normal(profile.name) and match[2].lower() == profile.handle
    )


async def open_quietly(page):
    context = page.context
    try:
        session = await context.new_cdp_session(page)
        target = (await session.send("Target.getTargetInfo"))["targetInfo"]
        await session.detach()
        control = await context.browser.new_browser_cdp_session()
    except BrowserError:
        return await context.new_page()
    try:
        async with context.expect_page() as opened:
            await control.send(
                "Target.createTarget",
                {
                    "url": "about:blank",
                    "browserContextId": target["browserContextId"],
                    "background": True,
                },
            )
        return await opened.value
    finally:
        await control.detach()


async def needs_verification(page):
    if await page.get_by_text(LIMIT_TEXT).filter(visible=True).count():
        raise Limit("TikTok asked to try again later.")
    return await challenged(page)


async def challenged(page):
    return bool(
        await page.locator(CHALLENGE)
        .or_(page.get_by_text(VERIFY_TEXT).filter(visible=True))
        .count()
    )


async def accepted(response):
    if not response.ok:
        return False
    try:
        body = await response.json()
    except (BrowserError, ValueError):
        return True
    return not isinstance(body, dict) or body.get("status_code") in (None, 0)


DOCK = """text => {
 let host = document.getElementById('blocker-dock');
 if (!host) {
   host = document.createElement('div');
   host.id = 'blocker-dock';
   const bar = document.createElement('div'), says = document.createElement('span');
   const close = document.createElement('button');
   host.style.cssText = 'all:initial;position:fixed;top:12px;right:12px;z-index:2147483647';
   bar.style.cssText = 'display:flex;align-items:center;gap:14px;padding:8px 8px 8px 18px;border-radius:14px;background:#101318;border:2px solid #ffcf8b;box-shadow:0 6px 30px #0009;font:600 15px system-ui,sans-serif;color:#f1f4f4';
   close.style.cssText = 'all:unset;cursor:pointer;font:700 22px system-ui,sans-serif;line-height:1;padding:9px 14px;border-radius:9px;background:#ffcf8b;color:#231b0b';
   close.id = 'blocker-dock-close';
   close.textContent = '\u2715';
   close.title = 'Dock this window';
   close.setAttribute('aria-label', 'Dock this window');
   close.onclick = () => { host.dataset.done = '1' };
   bar.append(says, close);
   host.append(bar);
   document.documentElement.append(host);
 }
 const says = host.querySelector('span');
 if (says.textContent !== text) says.textContent = text;
 return host.dataset.done === '1';
}"""
UNDOCK = "() => document.getElementById('blocker-dock')?.remove()"


class VerificationGate:
    def __init__(self, returned):
        self.returned = returned
        self.queue = []
        self.asking = None
        self.opened = {}
        self.halted = asyncio.Event()

    async def open(self, tab):
        if not tab.is_open():
            return False
        self.opened[tab] = time.monotonic()
        if tab.view:
            await tab.view.show_prompt()
        await tab.page.evaluate(DOCK, self.advice(tab))
        await tab.page.bring_to_front()
        with suppress(BrowserError):
            puzzle = tab.page.locator(CHALLENGE).first
            if await puzzle.count():
                await puzzle.scroll_into_view_if_needed(timeout=1000)
        return True

    def advice(self, tab):
        if tab is self.asking:
            return "Solve the puzzle, then press"
        return "Done. Press to dock it" if tab in self.queue else "Yours. Press to dock it"

    async def dock(self, tab):
        if self.opened.pop(tab, None) is None:
            return
        if tab not in self.queue and tab.view:
            tab.view.manual = False
        if tab.is_open():
            with suppress(BrowserError):
                await tab.page.evaluate(UNDOCK)
        await self.returned()

    async def attend(self, here):
        for tab, since in list(self.opened.items()):
            pressed = not tab.is_open() or (here and time.monotonic() - since > 1.5)
            if not pressed:
                with suppress(BrowserError):
                    pressed = await tab.page.evaluate(DOCK, self.advice(tab))
            if pressed:
                await self.dock(tab)

    async def turn(self, tab, label):
        if self.queue[0] is tab:
            return
        label("queued")
        while self.queue[0] is not tab or tab in self.opened:
            await tab.stop_if_requested()
            if tab.page.is_closed():
                raise Halt("The tab was closed before its check was done.")
            await asyncio.sleep(0.2)
        with suppress(BrowserError):
            if await tab.needs_person():
                await tab.page.reload(wait_until="domcontentloaded")

    async def prompt(self, tab, handle, *, bare=False):
        await tab.stop_if_requested()
        page = tab.page
        if page.is_closed() or not official(page.url):
            raise Halt("The TikTok verification page is no longer available.")
        if tab in self.queue or not await tab.needs_person():
            return None
        denied = landed = None

        def navigation(response):
            nonlocal denied, landed
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                denied = response.status if response.status >= 400 else None
                landed = None if denied else response

        shown = getattr(tab, "shown", None)

        def label(state):
            if shown:
                tab.shown = (shown[0], state, "")

        began = time.monotonic()
        page.on("response", navigation)
        self.queue.append(tab)
        who = f"@{handle}" if handle and tab is not tab.original else "The sign-in tab"
        try:
            if tab.view:
                await tab.view.show_prompt()
            await self.turn(tab, label)
            clear_since = None
            while True:
                await tab.stop_if_requested()
                if page.is_closed():
                    raise Halt("The tab was closed before its check was done.")
                if denied and await tab.puzzle_appears():
                    denied = None
                if denied:
                    kind = Limit if denied in REFUSED else Halt
                    raise kind(f"TikTok responded with HTTP {denied}.")
                if not official(page.url):
                    raise Halt("Verification left the official TikTok site.")
                try:
                    if await tab.needs_person():
                        clear_since = None
                        if self.asking is not tab:
                            self.asking = tab
                            label("puzzle" if await challenged(page) else "person")
                            await tab.emit(f"Needs you · {who} · TikTok is asking for a check.")
                    else:
                        if clear_since is None:
                            clear_since = time.monotonic()
                        elif time.monotonic() - clear_since >= 0.45 and (
                            bare or await tab.same_session(handle)
                        ):
                            if self.asking is tab:
                                self.asking = None
                                label("solved")
                            if tab not in self.opened:
                                break
                except BrowserError:
                    if clear_since is None:
                        clear_since = time.monotonic()
                waited = clear_since is not None and time.monotonic() - clear_since > 15
                if waited and tab not in self.opened:
                    raise Halt("Could not confirm the same account and profile after verification.")
                await asyncio.sleep(0.2)
            if shown:
                tab.shown = shown
            await tab.emit(f"Check cleared · {who} · carrying on.")
        finally:
            tab.waited += time.monotonic() - began
            self.queue.remove(tab)
            if self.asking is tab:
                self.asking = None
            page.remove_listener("response", navigation)
            if tab.view:
                tab.view.manual = False
        if tab.view and tab is not tab.original:
            await tab.view.compact()
        return landed


class TikTok:
    def __init__(self, page, stopping, timeout=None, *, emit, gate, original=None):
        self.gate = gate
        self.original = original or self
        self.view = ProfileView(page) if original else None
        self.page = page
        self.stopping = stopping
        self.emit = emit
        self.timeout = timeout = timeout or TIMEOUT
        self.context = page.context
        self.actor = None
        self.sent = False
        self.trusted = False
        self.evidence = ""
        self.reading = asyncio.Lock()
        self.opening = asyncio.Lock()
        self.waited = 0.0
        self.quick = False
        self.source = {}
        self.signs = {}
        self.unseen = 0
        self.page.set_default_timeout(timeout)
        self.page.set_default_navigation_timeout(30000)

    async def check_original(self):
        if not self.actor:
            raise Fatal("No signed-in account.")
        for _ in range(3):
            try:
                async with self.reading:
                    if self.page.is_closed():
                        real = await self.reread_account()
                        if real == "signed out":
                            raise Fatal("TikTok signed you out. Sign in again to carry on.")
                        if real == "a different account":
                            raise Fatal("TikTok is now signed in to a different account.")
                    await self.check(self.actor.handle)
                    profile = await self.identity(self.actor.handle)
                if profile and profile.uid == self.actor.uid:
                    return
            except (Fatal, Limit, Stopped):
                raise
            except (Halt, BrowserError):
                pass
            await asyncio.sleep(0.5)
            with suppress(BrowserError):
                if not self.page.is_closed():
                    await self.page.goto(
                        ORIGIN + "/@" + self.actor.handle, wait_until="domcontentloaded"
                    )
        await self.emit("The sign-in tab is slow. Each working tab checks the account itself.")

    async def revive(self):
        if not self.page.is_closed():
            return
        await self.emit("The sign-in tab was closed. Opening it again.")
        self.page = await open_quietly(self.context.pages[0])
        self.page.set_default_timeout(self.timeout)
        self.page.set_default_navigation_timeout(30000)
        filtered = self.view.filtered if self.view else 0
        self.view = ProfileView(self.page)
        self.view.filtered = filtered
        await self.view.install()

    async def needs_person(self):
        if await needs_verification(self.page):
            return True
        if self.actor is None:
            return False
        popup = LOGIN_POPUP
        if self is self.original:
            popup += ", " + COOKIE_POPUP
        return bool(await self.page.locator(popup).count())

    async def picture(self):
        return await self.page.screenshot(type="jpeg", quality=35, scale="css", timeout=4000)

    async def new_tab(self):
        if self.actor is None:
            raise Halt("Sign-in is required before opening tabs.")
        async with self.opening:
            page = await open_quietly(self.page)
        tab = TikTok(
            page,
            self.stopping,
            self.timeout,
            emit=self.emit,
            gate=self.gate,
            original=self.original,
        )
        tab.actor = self.actor
        await tab.view.install()
        return tab

    async def close_tab(self):
        if not self.page.is_closed():
            await self.page.close()
        if self.view and self.original.view:
            self.original.view.filtered += self.view.filtered
            self.view.filtered = 0

    def is_open(self):
        return not self.page.is_closed()

    def halt_batch(self):
        self.gate.halted.set()

    async def stop_if_requested(self):
        if self.gate.halted.is_set():
            raise Stopped("A different tab stopped the batch.")
        if await self.stopping():
            raise Stopped("You pressed Stop.")

    async def ready(self):
        await self.stop_if_requested()

    def now(self):
        return time.monotonic() - self.waited

    def parked(self):
        return len(self.gate.queue)

    async def same_session(self, handle):
        if handle is None and self.actor is None:
            return True
        current = await self.signed_in_handle()
        if current and current != (self.actor.handle if self.actor else handle):
            return False
        if not current or handle_for(self.page.url) != handle:
            return False
        if self.actor:
            original = self.original
            if original.page.is_closed():
                return True
            user = await original.signed_in_handle()
            identity = await original.identity(self.actor.handle)
            if not user or not identity:
                return False
            if user != self.actor.handle or identity.uid != self.actor.uid:
                return False
        return not await self.needs_person()

    async def puzzle_appears(self, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self.page.is_closed():
            with suppress(BrowserError):
                if await challenged(self.page):
                    return True
            await asyncio.sleep(0.2)
        return False

    async def visit(self, address, handle, wait_until):
        for _ in range(PUZZLES):
            response = await self.page.goto(address, wait_until=wait_until)
            if not response or response.status not in REFUSED:
                return response
            if self.view:
                self.view.manual = True
            try:
                if not await self.puzzle_appears():
                    await self.emit(f"Refused page · HTTP {response.status} · no puzzle on it.")
                    return response
                await self.emit(f"Refused page · HTTP {response.status} · it has a puzzle.")
                if landed := await self.gate.prompt(self, handle, bare=True):
                    return landed
            finally:
                if self.view:
                    self.view.manual = False
        return response

    async def check_prompt(self, handle):
        if await self.needs_person():
            await self.gate.prompt(self, handle)

    async def check(self, handle=None, *, honour_stop=True):
        if honour_stop:
            await self.ready()
        if self.page.is_closed():
            raise Halt("The TikTok window was closed.")
        if not official(self.page.url):
            raise Halt("Navigation left the official TikTok site.")
        await self.check_prompt(handle)
        if handle and handle_for(self.page.url) != handle:
            raise Halt("Unexpected redirect or expired session.")
        if self.actor:
            current = await self.signed_in_handle()
            if current != self.actor.handle:
                await self.check_account()

    async def check_account(self):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            await self.page.wait_for_timeout(200)
            current = await self.signed_in_handle()
            if current == self.actor.handle:
                return
        original = self.original
        async with nullcontext() if self is original else original.reading:
            real = await original.reread_account()
        saw = "a different account" if current else "no account"
        await self.emit(f"Account check · working page showed {saw} · sign-in tab showed {real}.")
        if real == "signed out":
            raise Fatal("TikTok signed you out. Sign in again to carry on.")
        if real == "a different account":
            raise Fatal("TikTok is now signed in to a different account.")
        if self is not original or real != "your account":
            raise Halt(f"This page showed {saw}. The run did not trust it.")

    async def reread_account(self):
        await self.revive()
        response = await self.visit(
            ORIGIN + "/@" + self.actor.handle, self.actor.handle, "domcontentloaded"
        )
        if response and response.status in REFUSED:
            raise Limit(f"TikTok responded with HTTP {response.status}.")
        end = time.monotonic() + self.timeout / 1000
        current = None
        while time.monotonic() < end:
            if current := await self.signed_in_handle():
                if current == self.actor.handle:
                    return "your account"
            await self.page.wait_for_timeout(200)
        if current:
            return "a different account"
        login = self.page.get_by_role("button", name="Log in", exact=True)
        if urlsplit(self.page.url).path.startswith("/login") or await login.count():
            return "signed out"
        return "no account and no login button"

    async def signed_in_handle(self):
        if not official(self.page.url):
            return None
        links = await self.page.locator(NAV).evaluate_all("nodes => nodes.map(n => n.href)")
        handles = {h for h in map(handle_for, links) if h}
        return handles.pop() if len(handles) == 1 else None

    async def open_login(self):
        response = await self.visit(ORIGIN + "/login", None, "domcontentloaded")
        if response and response.status in REFUSED:
            raise Limit(f"TikTok refused its sign-in page (HTTP {response.status}).")
        if response and response.status >= 400:
            raise Halt(f"TikTok's sign-in page is not working (HTTP {response.status}).")
        await self.page.bring_to_front()

    async def login(self, seconds=300):
        end = self.now() + seconds
        while self.now() < end:
            if await self.stopping():
                raise Stopped("You pressed Stop.")
            if self.page.is_closed():
                raise Halt("The TikTok sign-in tab was closed.")
            if official(self.page.url) and await needs_verification(self.page):
                await self.gate.prompt(self, None)
            try:
                handle = await self.signed_in_handle()
            except BrowserError:
                handle = None
            if handle:
                self.view = ProfileView(self.page)
                await self.view.install()
                return handle
            await self.page.wait_for_timeout(400)
        raise Halt("Nobody signed in to TikTok within five minutes.")

    async def identity(self, handle):
        data = await self.page.evaluate(IDENTITY, handle)
        if data:
            return Profile(handle, data["uid"], data["name"], data["badge"])
        return None

    def learn(self, blocked):
        value = self.source.get("relation")
        if value is None:
            return None
        seen = self.original.signs.setdefault(value, {True: 0, False: 0})
        seen[blocked] += 1
        return value if sum(seen.values()) == 1 else None

    def means_blocked(self):
        seen = self.original.signs.get(self.source.get("relation"))
        return bool(seen and seen[True] >= 2 and not seen[False])

    async def load(self, handle, *, settling=False):
        if not HANDLE.fullmatch(handle):
            raise Halt("Invalid directory handle.")
        handle = handle.lower()
        if not settling:
            await self.ready()
        self.source = {}
        compacted = self is self.original
        response = await self.visit(ORIGIN + "/@" + handle, handle, "commit")
        if response and response.status in (404, 410):
            raise Skip("Profile unavailable.")
        if response and response.status in REFUSED:
            raise Limit(f"TikTok responded with HTTP {response.status}.")
        if response and response.status >= 400:
            raise Halt(f"TikTok responded with HTTP {response.status}.")
        end = self.now() + self.timeout / 1000
        while self.now() < end:
            if not settling:
                await self.ready()
            if not official(self.page.url):
                raise Halt("The page left TikTok.")
            if urlsplit(self.page.url).path.startswith("/login"):
                if self.actor:
                    await self.check_account()
                raise Halt("TikTok sent this page to its sign-in screen.")
            if not self.source and listed(handle):
                self.source = await self.page.evaluate(SOURCE, handle) or {}
                if self.source and self.quick and self.means_blocked():
                    return self.from_source(handle)
            await self.check_prompt(handle)
            if handle_for(self.page.url) != handle:
                raise Skip("Profile redirected to a different handle.")
            if (
                await self.page.get_by_text(
                    re.compile(
                        r"^(couldn.t find this account|account not found|this account doesn.t exist)",
                        re.IGNORECASE,
                    )
                )
                .filter(visible=True)
                .count()
            ):
                raise Skip("No matching account.")
            if await self.signed_in_handle():
                await self.check(handle, honour_stop=not settling)
                if self.source.get("name") and self is not self.original:
                    profile = self.from_source(handle)
                else:
                    profile = await self.identity(handle)
                if profile:
                    if not compacted:
                        await self.view.compact()
                    return profile
            await self.page.wait_for_timeout(100)
        await self.check(handle, honour_stop=not settling)
        raise Halt(
            "TikTok profile identity could not be verified. No ID was inferred from a handle."
        )

    def from_source(self, handle):
        data = self.source
        return Profile(handle, data["uid"], data["name"], data["badge"])

    async def guard(self, profile, *, settling=False):
        await self.check(profile.handle, honour_stop=not settling)
        if self.trusted and self.actor and profile.uid != self.actor.uid:
            return
        if (
            await self.identity(profile.handle) != profile
            or not self.actor
            or profile.uid == self.actor.uid
        ):
            raise Halt("Identity or badge changed while the profile was open.")

    async def control(self, profile, *, settling=False):
        if self.quick and self.source.get("uid") == profile.uid and self.means_blocked():
            return True, None
        blocked, button = await self.offered(profile, settling=settling)
        new = self.learn(blocked)
        if new is not None:
            await self.emit(
                f"Page source · relationship {new} · the page offers "
                + ("Unblock." if blocked else "Block.")
            )
        return blocked, button

    async def offered(self, profile, *, settling=False):
        await self.guard(profile, settling=settling)
        direct = header_unblock(self.page)
        if await direct.count():
            return True, direct
        menu = self.page.locator(MORE)
        deadline = self.now() + self.timeout / 1000
        while not await menu.or_(direct).count():
            await self.check(profile.handle, honour_stop=not settling)
            if self.now() > deadline:
                raise Halt("Profile controls unavailable. Check the English TikTok layout.")
            await asyncio.sleep(0.15)
        if await direct.count():
            return True, direct
        more = await only(menu, "profile Actions")
        if more is None:
            raise Halt("Cannot locate the profile Actions button.")
        popup = self.page.locator(
            '[role="dialog"]:visible, [role="menu"]:visible, [data-e2e="user-more-menu"]:visible'
        )

        async def closed():
            return await more.get_attribute("aria-expanded") != "true" and not await popup.count()

        async def open_menu():
            await self.guard(profile, settling=settling)
            await more.click()

        if await closed():
            await open_menu()
        end = self.now() + self.timeout / 1000
        again = self.now() + 1.5
        while self.now() < end:
            await self.check(profile.handle, honour_stop=not settling)
            if await direct.count():
                return True, direct
            choices = []
            for verb in ("Block", "Unblock"):
                items = text_button(popup, verb).or_(
                    popup.get_by_role("menuitem", name=verb, exact=True)
                )
                if not await items.count() and await more.get_attribute("aria-expanded") == "true":
                    items = text_button(self.page, verb)
                hit = await only(items, verb)
                if hit is not None:
                    choices.append((verb == "Unblock", hit))
            if len(choices) > 1:
                raise Halt("Conflicting profile actions.")
            if choices:
                await self.guard(profile, settling=settling)
                return choices[0]
            if self.now() >= again:
                if await closed():
                    await open_menu()
                again = self.now() + 1.5
            await self.page.wait_for_timeout(125)
        state = "closed" if await closed() else "open"
        raise Halt(
            "TikTok did not offer a recognised Block or Unblock control. "
            f"Menu {state} · {await popup.count()} popups."
        )

    async def apply(self, profile, blocked, button):
        answers = []

        def watch(response):
            if response.request.method == "POST" and BLOCK_ANSWER.search(
                urlsplit(response.url).path
            ):
                answers.append(response)

        self.page.on("response", watch)
        try:
            await self.click_through(profile, blocked, button)
            seen, answered = blocked and await self.shown_blocked(profile, answers), bool(answers)
        finally:
            self.page.remove_listener("response", watch)
        heard = "answer seen" if answered else "no answer seen"
        if seen:
            self.original.unseen = 0
            self.evidence = f"shown on the page, {heard}"
            return True
        self.original.unseen += blocked
        self.evidence = f"page reloaded to check, {heard}"
        return await self.verify_change(profile, blocked)

    async def shown_blocked(self, profile, answers):
        end = self.now() + (0.3 if self.original.unseen >= 5 else 2)
        while self.now() < end:
            await self.check(profile.handle, honour_stop=False)
            if answers and not await accepted(answers[-1]):
                return False
            if await header_unblock(self.page).count():
                if not answers:
                    await self.page.wait_for_timeout(250)
                return not answers or await accepted(answers[-1])
            await self.page.wait_for_timeout(100)
        return False

    async def click_through(self, profile, blocked, button):
        verb = "Block" if blocked else "Unblock"
        self.sent = False
        await self.guard(profile)
        if not await button.is_visible():
            before, button = await self.control(profile)
            if before == blocked:
                raise Halt("Action changed before the click.")
        if (
            not await button.is_visible()
            or (await button.inner_text()).strip().casefold() != verb.lower()
        ):
            raise Halt("Action changed before the click.")
        await self.ready()
        self.sent = not blocked
        await button.click()
        end = self.now() + self.timeout / 1000
        popups = self.page.locator(
            '[data-e2e="block-popup"]:visible, [data-e2e="unblock-popup"]:visible, '
            '[role="alertdialog"]:visible, [role="dialog"]:visible'
        )
        while self.now() < end:
            await self.check(profile.handle)
            for popup in await popups.all():
                cancel = text_button(popup, "Cancel").or_(
                    popup.locator(
                        '[data-e2e="block-popup-cancel-btn"]:visible,[data-e2e="unblock-popup-cancel-btn"]:visible'
                    )
                )
                if await cancel.count() != 1:
                    continue
                btn = await only(
                    text_button(popup, verb).or_(
                        popup.locator(
                            f'[data-e2e="{verb.lower()}-popup-{verb.lower()}-btn"]:visible'
                        )
                    ),
                    "confirmation",
                )
                if btn is None:
                    continue
                labels = popup.locator(
                    '[data-e2e="block-popup-title"],[data-e2e="unblock-popup-title"],h1,h2,h3,[role="heading"]'
                )
                titles = (
                    await labels.all_inner_texts() or (await popup.inner_text()).splitlines()[:1]
                )
                if not any(title_matches(title, verb, profile) for title in titles):
                    raise Halt(
                        f"TikTok's box said {' / '.join(titles)[:120]!r}. It did not name this account."
                    )
                if (await btn.inner_text()).strip().casefold() != verb.lower():
                    raise Halt("Confirmation action changed.")
                await self.guard(profile)
                await self.ready()
                self.sent = True
                await btn.click()
                with suppress(BrowserTimeout):
                    await btn.wait_for(state="hidden", timeout=min(self.timeout, 3000))
                break
            else:
                if (
                    not blocked
                    and await self.page.locator(MORE).count()
                    and not await text_button(self.page, "Unblock").count()
                    and await self.page.locator('[data-e2e="follow-button"]:visible').count()
                ):
                    break
                await self.page.wait_for_timeout(150)
                continue
            break
        else:
            raise Halt("No matching TikTok confirmation. The result needs reconciliation.")

    async def verify_change(self, profile, blocked):
        await self.page.wait_for_timeout(300)
        await self.check(profile.handle, honour_stop=False)
        fresh = await self.load(profile.handle, settling=True)
        if fresh.uid != profile.uid:
            raise Halt("Profile changed while verifying the result.")
        actual, _ = await self.control(fresh, settling=True)
        if actual != blocked:
            raise Halt("TikTok does not show the change yet.")
        return actual

    async def follow(self, handle):
        profile = await self.load(handle)
        buttons = self.page.locator(OWN_FOLLOW).filter(visible=True)
        clicked, end = False, self.now() + self.timeout / 1000
        while self.now() < end:
            await self.check(profile.handle)
            button = await only(buttons, "Follow")
            text = label = ""
            if button:
                label = " ".join((await button.get_attribute("aria-label") or "").split())
                text = " ".join((await button.inner_text()).split()).casefold()
                text = text or label.casefold()
            if text.startswith(("following", "friends", "requested")):
                return clicked
            if text in ("follow", "follow back") and not clicked:
                named = re.sub(r"^follow( back)?\b", "", label, flags=re.IGNORECASE)
                if named and normal(named) not in (normal(profile.name), profile.handle):
                    raise Halt("The Follow button names a different account.")
                await self.guard(profile)
                await self.ready()
                await button.click()
                clicked = True
            await self.page.wait_for_timeout(150)
        raise Halt("TikTok did not show the follow." if clicked else "No Follow button was found.")

    async def logout(self):
        with suppress(BrowserError):
            if await self.logout_from_menu():
                return True
        if self.page.is_closed():
            return False
        await self.page.goto(ORIGIN + "/logout", wait_until="domcontentloaded")
        end = time.monotonic() + self.timeout / 1000
        while time.monotonic() < end:
            if (
                official(self.page.url)
                and not await self.signed_in_handle()
                and await self.page.get_by_role("button", name="Log in", exact=True)
                .or_(self.page.get_by_role("link", name="Log in", exact=True))
                .count()
            ):
                return True
            await self.page.wait_for_timeout(200)
        return False

    async def logout_from_menu(self):
        if (
            self.page.is_closed()
            or not official(self.page.url)
            or await needs_verification(self.page)
        ):
            return False
        if not self.actor or await self.signed_in_handle() != self.actor.handle:
            return False
        await self.page.keyboard.press("Escape")
        more = self.page.locator('button[data-e2e="nav-more-menu"]:visible')
        if await more.count() != 1:
            return False
        await more.click(timeout=2500)
        item = self.page.get_by_text(re.compile(r"^Log out$", re.IGNORECASE)).filter(visible=True)
        await item.first.wait_for(timeout=2500)
        if await item.count() != 1:
            return False
        await item.click(timeout=2500)
        dialog = self.page.locator('[role="dialog"],[role="alertdialog"],[data-e2e="logout-popup"]')
        confirm = text_button(dialog, "Log out")
        login = self.page.get_by_role("button", name="Log in", exact=True).first
        with suppress(BrowserTimeout):
            await confirm.or_(login).first.wait_for(timeout=2200)
            if await confirm.count() == 1:
                await confirm.click(timeout=2200)
        await login.wait_for(timeout=4000)
        return not await self.signed_in_handle()
