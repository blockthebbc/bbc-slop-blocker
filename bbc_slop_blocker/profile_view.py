import asyncio
from contextlib import suppress
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

MEDIA = {"image", "media", "font"}
FILTERABLE = MEDIA | {"fetch", "xhr"}
MEDIA_FILES = (".mp4", ".webm", ".mov", ".mp3", ".m4a", ".m3u8", ".m4s", ".ts")
FEEDS = (
    "/api/post/item_list",
    "/api/repost/item_list",
    "/api/creator/item_list",
    "/api/preload/item_list",
    "/api/recommend/",
    "/api/user/playlist",
    "/api/story/",
)
PROMPT_FILES = ("captcha", "verify", "verification", "challenge", "security")

COMPACT = """
html:not(:has(#captcha_container,[id*="captcha-verify"],[class*="captcha-verify"],[data-e2e="captcha"],
    iframe[src*="captcha"])) :is(#main-content-others_homepage,[data-e2e="user-page"]) {
    margin:0!important;
    padding:12px 14px!important;
    box-sizing:border-box!important;
    width:min(100%,450px)!important;
    min-width:0!important;
    min-height:0!important;
    & :is([data-e2e="user-title"],[data-e2e="user-subtitle"]) {
        margin:0 0 4px!important;
        font-size:18px!important;
        line-height:1.3!important;
        overflow-wrap:anywhere;
    }
    & :is([data-e2e="user-post-item-list"],[data-e2e="user-post-item"],
        [data-e2e="user-favorite-item-list"],[data-e2e="user-liked-item-list"],
        [data-e2e="user-avatar"],[data-e2e="user-bio"],[data-e2e="user-link"],
        [data-e2e="user-posts"],[data-e2e="user-tabs"],[data-e2e="user-stats"],
        [data-e2e="user-recommend-list"],[data-e2e="user-playlist"],video,audio)
    {display:none!important}
}
"""


class ProfileView:
    def __init__(self, page):
        self.page = page
        self.manual = False
        self.style = None
        self.filtered = 0
        self.session = self.frame = None
        self.jobs = set()

    async def install(self):
        try:
            self.session = await self.page.context.new_cdp_session(self.page)
            tree = await self.session.send("Page.getFrameTree")
            self.frame = tree["frameTree"]["frame"]["id"]
            self.session.on("Fetch.requestPaused", self.paused)
            await self.session.send(
                "Fetch.enable",
                {
                    "patterns": [
                        {"urlPattern": "*", "resourceType": kind}
                        for kind in ("Image", "Media", "Font")
                    ]
                    + [{"urlPattern": f"*{end}*"} for end in MEDIA_FILES[:-1]]
                    + [{"urlPattern": f"*{path}*"} for path in FEEDS]
                },
            )
        except BrowserError:
            await self.page.route("**/*", self.resources)

    def paused(self, event):
        job = asyncio.ensure_future(self.decide(event))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def decide(self, event):
        kind = event["resourceType"].lower()
        with suppress(BrowserError):
            if event["frameId"] == self.frame and self.unwanted(kind, event["request"]["url"]):
                self.filtered += 1
                await self.session.send(
                    "Fetch.failRequest",
                    {"requestId": event["requestId"], "errorReason": "BlockedByClient"},
                )
            else:
                await self.session.send("Fetch.continueRequest", {"requestId": event["requestId"]})

    def unwanted(self, kind, address):
        if self.manual or kind not in FILTERABLE:
            return False
        url = urlsplit(address)
        path = url.path.lower()
        if kind not in MEDIA and not (path.endswith(MEDIA_FILES) or path.startswith(FEEDS)):
            return False
        return urlsplit(self.page.url).path.startswith("/@") and not any(
            key in (url.netloc + url.path).lower() for key in PROMPT_FILES
        )

    async def resources(self, route):
        request = route.request
        if request.frame != self.page.main_frame or not self.unwanted(
            request.resource_type, request.url
        ):
            return await route.fallback()
        self.filtered += 1
        await route.abort("blockedbyclient")

    async def compact(self):
        with suppress(BrowserError):
            self.style = await self.page.add_style_tag(content=COMPACT)

    async def show_prompt(self):
        self.manual = True
        if self.style:
            with suppress(BrowserError):
                await self.style.evaluate("node=>node.remove()")
            self.style = None
