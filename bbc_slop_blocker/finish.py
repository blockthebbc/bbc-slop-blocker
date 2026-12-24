import asyncio
import json
import os
import urllib.request
from contextlib import suppress
from urllib.parse import urlencode, urlsplit

from playwright.async_api import Error as BrowserError

from . import settings
from .engine import reason, shut, within
from .ledger import BLOCK, Halt, Skip

NAME = "finish.json"
LOCAL = ("127.0.0.1", "localhost")
DIRECTIONS = {True: "block", False: "unblock"}


class Finish:
    def __init__(self, folder):
        self.path = folder / NAME
        self.data = {
            "asked": False,
            "optin": False,
            "report": True,
            "followed": [],
            "reported": [],
        }
        with suppress(OSError, ValueError):
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            for key, usual in list(self.data.items()):
                if type(saved.get(key)) is type(usual):
                    self.data[key] = saved[key]

    def save(self):
        spare = self.path.with_suffix(".tmp")
        with suppress(OSError):
            spare.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
            os.replace(spare, self.path)

    def choices(self):
        return {
            "account": settings.FOLLOW,
            "counter": bool(settings.REPORT_URL),
            "ask": bool(settings.FOLLOW) and not self.data["asked"],
            "follow": self.data["optin"],
            "report": self.data["report"],
        }

    def choose(self, request):
        if isinstance(request.get("follow"), bool):
            self.data.update(asked=True, optin=request["follow"])
        if isinstance(request.get("report"), bool):
            self.data["report"] = request["report"]
        self.save()

    async def after(self, site, owner, request, emit):
        blocked = request["op"] == BLOCK
        if blocked and request.get("follow") is True and settings.FOLLOW:
            await self.follow(site, owner, emit)
        if request.get("report") is True and settings.REPORT_URL:
            await self.report(DIRECTIONS[blocked], emit)

    async def follow(self, site, owner, emit):
        handle = settings.FOLLOW.lower()
        if owner in self.data["followed"] or handle == site.actor.handle:
            return
        tab = None
        try:
            tab = await site.new_tab()
            fresh = await within(tab, tab.follow(handle))
        except (Halt, Skip, BrowserError) as exc:
            await emit(f"Could not follow @{handle} · {reason(exc)}")
            return
        finally:
            if tab:
                await shut(tab)
        self.data["followed"].append(owner)
        self.data["optin"] = False
        self.save()
        await emit(f"Now following @{handle}." if fresh else f"Already following @{handle}.")

    async def report(self, direction, emit):
        if direction in self.data["reported"]:
            return
        try:
            await asyncio.to_thread(send, direction)
        except (OSError, ValueError):
            await emit(
                "The user count could not be reached. It is tried again after your next run."
            )
            return
        self.data["reported"].append(direction)
        self.save()
        await emit(f"Added one to the user count: anon, 1, success, {direction}.")


def send(direction):
    url = urlsplit(settings.REPORT_URL)
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in LOCAL):
        raise ValueError("The counter needs an https address.")
    row = {"user": "anon", "count": 1, "status": "success", "direction": direction}
    request = urllib.request.Request(
        settings.REPORT_URL,
        data=urlencode(row).encode(),
        headers={"User-Agent": "BBC-SLOP-BLOCKER"},
    )
    with urllib.request.urlopen(request, timeout=10):
        pass
