import asyncio
import base64
import re
import time
from contextlib import suppress
from urllib.parse import urlencode, urlsplit

from playwright.async_api import Error as BrowserError

from .tiktok import HANDLE, LOGIN_POPUP, ORIGIN, REFUSED, needs_verification, official, open_quietly

MOST = 300
PATIENCE = 20
CHECK = 300


class Notice(Exception):
    pass


class SignIn(Notice):
    pass


RESULTS = r"""() => {
 const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
 const scope = document.querySelector('#main-content-search_user, main, [role=main], [data-e2e="search-user-list"]');
 if (!scope) return [];
 const profile = a => {
   const url = new URL(a.href, location.href);
   return url.origin === 'https://www.tiktok.com' && !url.username && !url.password &&
     url.pathname.match(/^\/@([a-z0-9_.]{1,24})\/?$/i)?.[1].toLowerCase();
 };
 const links = [...scope.querySelectorAll('a[href*="/@"]')].filter(a =>
   visible(a) && !a.closest('aside,header,footer,nav,[role=navigation],[role=dialog]') && profile(a));
 const found = new Map();
 for (const a of links) {
   const handle = profile(a);
   if (found.get(handle)?.name) continue;
   let card = a.closest('[data-e2e="search-user-container"],[data-e2e="search-user-item"],[role=listitem],li');
   if (!card) {
     card = a;
     while (card.parentElement && card.parentElement !== scope &&
       links.every(b => profile(b) === handle || !card.parentElement.contains(b))) card = card.parentElement;
   }
   const lines = card.innerText.split('\n').map(s => s.trim()).filter(Boolean);
   const text = sel => { const n = card.querySelector(sel); return n && visible(n) ? n.innerText.split('\n')[0].trim() : ''; };
   const count = /(?:^|\s)([\d.,]+\s?[KMB]?)\s*followers?\b/i;
   const plain = s => s.replace(/^@/, '').toLowerCase();
   const name = text('[data-e2e="search-user-nickname"],[data-e2e="search-user-name"]') ||
     lines.find(s => plain(s) !== handle && !count.test(s) && !/^(follow|following|followers|friends|follow back|message|live|·|[\d.,]+\s?[KMB]?)$/i.test(s)) || '';
   const joined = lines.join(' ');
   const picture = [...card.querySelectorAll('img')].find(visible);
   found.set(handle, {
     handle, name: name.slice(0, 96),
     followers: joined.match(count)?.[1].replace(/\s/g, '') || '',
     tick: [...card.querySelectorAll('svg')].some(s => s.querySelector('circle[fill="#20D5EC" i], path[fill="#20D5EC" i]')),
     picture: picture?.currentSrc || picture?.src || '',
   });
   if (found.size >= 300) break;
 }
 return [...found.values()];
}"""
OUTLINE = r"""() => {
 const scope = document.querySelector('#main-content-search_user, main, [role=main]') || document.body;
 return [...scope.querySelectorAll('*')].slice(0, 160).map(n => {
   let depth = 0; for (let p = n; p !== scope; p = p.parentElement) depth++;
   return ' '.repeat(depth) + n.tagName.toLowerCase() + (n.dataset?.e2e ? '[' + n.dataset.e2e + ']' : '') +
     (n.tagName === 'A' ? ' link' : '');
 }).join('\n');
}"""
NOBODY = re.compile(r"^(?:No (?:users|accounts|results)\b|Couldn['’]t find)", re.IGNORECASE)


class Search:
    def __init__(self, panel, setup=None):
        self.panel, self.setup = panel, setup
        self.page = None
        self.seen, self.pictures = {}, {}
        self.layout = ""
        self.lock = asyncio.Lock()

    async def close(self):
        page, self.page = self.page, None
        if page:
            with suppress(BrowserError):
                await page.close()

    async def find(self, query):
        if self.lock.locked():
            raise Notice("A search is already going.")
        async with self.lock:
            session = self.panel.session
            if session is None:
                raise SignIn("TikTok only shows search results once you are signed in.")
            await self.close()
            self.seen, self.pictures, self.layout = {}, {}, ""
            if self.setup:
                await self.setup(self.panel.context)
            async with session.site.opening:
                page = await open_quietly(self.panel.page)
            self.page = page
            page.on("response", self.keep_picture)
            response = await page.goto(
                ORIGIN + "/search/user?" + urlencode({"q": query}),
                wait_until="domcontentloaded",
                timeout=20000,
            )
            if response and response.status in REFUSED:
                await self.close()
                raise Notice("TikTok refused the search. Wait a few minutes, then try again.")
            return await self.read()

    async def more(self):
        if self.lock.locked():
            raise Notice("A search is already going.")
        async with self.lock:
            if self.page is None or self.page.is_closed():
                raise Notice("That search has closed. Search again.")
            await self.page.evaluate(
                """() => { for (const n of [document.scrollingElement, ...document.querySelectorAll('main, main *')])
                     if (n && n.scrollHeight > n.clientHeight + 40) n.scrollTop = n.scrollHeight }"""
            )
            return await self.read(PATIENCE / 3)

    def keep_picture(self, response):
        if response.request.resource_type == "image" and len(self.pictures) < 600:
            self.pictures[response.url] = response

    async def read(self, patience=None):
        page, before, steady = self.page, len(self.seen), 0
        end = time.monotonic() + (patience or PATIENCE)
        while time.monotonic() < end:
            if page.is_closed():
                raise Notice("The search tab was closed. Search again.")
            if not official(page.url) or not urlsplit(page.url).path.startswith("/search"):
                break
            if await needs_verification(page):
                await self.wait_for_owner(page)
                end = time.monotonic() + PATIENCE
                continue
            if await page.locator(LOGIN_POPUP).count():
                await self.close()
                raise SignIn("TikTok wants you to sign in before it shows any results.")
            size = len(self.seen)
            for row in await page.evaluate(RESULTS):
                if HANDLE.fullmatch(row["handle"]) and len(self.seen) < MOST:
                    row["name"] = " ".join(row["name"].split())
                    self.seen[row["handle"]] = row
            steady = steady + 1 if len(self.seen) == size else 0
            if len(self.seen) > before and steady >= 3:
                break
            if not self.seen and await page.get_by_text(NOBODY).filter(visible=True).count():
                break
            await asyncio.sleep(0.25)
        rows = list(self.seen.values())[before:]
        if not self.seen and not await page.get_by_text(NOBODY).filter(visible=True).count():
            with suppress(BrowserError):
                self.layout = await page.evaluate(OUTLINE)
            raise Notice(
                "TikTok's results did not load. Try again, or paste the @handle in the box above."
            )
        await asyncio.gather(*(self.add_picture(row) for row in rows))
        return rows

    async def add_picture(self, row):
        response = self.pictures.get(row["picture"])
        row["picture"] = ""
        if response:
            with suppress(BrowserError, asyncio.TimeoutError):
                body = await asyncio.wait_for(response.body(), 3)
                kind = response.headers.get("content-type", "").split(";")[0]
                if len(body) < 200_000 and re.fullmatch(r"image/(jpeg|png|webp|avif|gif)", kind):
                    row["picture"] = f"data:{kind};base64," + base64.b64encode(body).decode()

    async def wait_for_owner(self, page):
        home = self.panel.page
        await home.evaluate("searchNeeds(true)")
        shown = False
        end = time.monotonic() + CHECK
        try:
            while time.monotonic() < end and not page.is_closed():
                if not shown and await home.evaluate("takeSearchWanted()"):
                    shown = True
                    await page.bring_to_front()
                with suppress(BrowserError):
                    if not await needs_verification(page):
                        return
                await asyncio.sleep(0.3)
            raise Notice("TikTok's check was not finished, so there are no results.")
        finally:
            await home.evaluate("searchNeeds(false)")
            if shown:
                await home.bring_to_front()
