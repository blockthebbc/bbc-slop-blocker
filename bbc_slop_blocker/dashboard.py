import asyncio
import csv
import json
import math
import secrets
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

from . import build, ledger
from .mylist import KINDS

CATEGORIES = {
    "news": "News services",
    "people": "Presenters",
    "shows": "Programmes",
    "other": "Other BBC services",
    "propaganda": "Propaganda",
}
RETRY = "retry"
DONE = {"changed", "already", "skipped", "failed", "uncertain"}
HTML = Path(__file__).with_name("panel.html")


def category(row):
    if row["portfolio"] == "Propaganda":
        return "propaganda"
    if row["subject_type"] == "PERSON":
        return "people"
    if row["subject_type"] == "PROGRAMME":
        return "shows"
    if row["portfolio"] in {"News", "World Service"} or row["subject_code"].startswith("BBCNEWS"):
        return "news"
    return "other"


def overrides():
    with (build.SHIPPED / "category_overrides.csv").open(encoding="utf-8-sig", newline="") as src:
        choices = {}
        for row in csv.DictReader(src):
            uid, name = row["target_uid"], row["category"]
            if uid not in ledger.ROSTER or uid in choices or name not in CATEGORIES:
                raise ledger.Halt("Check category_overrides.csv for an unknown or duplicate entry.")
            choices[uid] = name
    return choices


def sections(work):
    choices = overrides()
    return {
        row["target_uid"]: ledger.kind_of(row, choices.get(row["target_uid"], category(row)))
        for row in work
    }


class Progress:
    def __init__(self):
        self.feed = []
        self.status = "IDLE"
        self.op = ledger.BLOCK
        self.started = None
        self.ended = None
        self.entries = {}
        self.width = 1
        self.why = ""
        self.batch = 0
        self.stage = "applying"
        self.phase_start = None
        self.parallel = 1
        self.sign_in = 0
        self.profiles_open = 0
        self.peak = 0
        self.last_result = None
        self.paused_at = None
        self.paused_seconds = 0.0

    def now(self):
        return (self.paused_at or time.monotonic()) - self.paused_seconds

    def pause(self):
        self.paused_at = time.monotonic()

    def resume(self):
        if self.paused_at is not None:
            self.paused_seconds += time.monotonic() - self.paused_at
            self.paused_at = None

    def watch_tabs(self, panel, original, others=lambda: ()):
        context = panel.context

        def recount(*args):
            pages = [
                p
                for p in context.pages
                if p is not panel and p not in others() and not p.is_closed()
            ]
            self.sign_in = int(original in pages)
            self.profiles_open = len(pages) - self.sign_in
            self.peak = max(self.peak, len(pages))

        def added(page):
            page.on("close", recount)
            recount()

        context.on("page", added)
        added(original)

    def plan(self, work, op, width, again=()):
        kinds = sections(work)
        self.feed = []
        self.op, self.width = op, width
        self.entries = {row["target_uid"]: [kinds[row["target_uid"]], "pending"] for row in work}
        for row in again:
            self.entries[row["target_uid"]][0] = RETRY
        self.started = self.now()
        self.status = "RUNNING"

    def begin(self, number, size, stage="applying"):
        self.batch = number
        self.parallel = size
        if self.stage != stage:
            self.phase_start = self.now()
            self.last_result = None
        self.stage = stage

    def update(self, row, outcome, why=""):
        entry = self.entries[row["target_uid"]]
        if outcome == "pending":
            entry[0] = RETRY
        entry[1] = outcome
        if outcome in DONE or outcome == "pending":
            why = why or ledger.reason_for(row["locator"])
            self.feed.append([entry[0], row["locator"], outcome, why])
        if outcome in DONE or outcome == "ready":
            self.last_result = self.now()

    def finish(self, status):
        self.status = status
        self.resume()
        self.ended = self.now()

    def snapshot(self):
        now = self.ended or self.now()
        elapsed = max(0, now - self.started) if self.started else 0
        counts = Counter(state for _, state in self.entries.values())
        processed = sum(counts[state] for state in DONE)
        total = len(self.entries)
        status = "VERIFYING" if self.paused_at is not None else self.status
        running = status == "RUNNING"
        batches = math.ceil(total / self.width)
        opening = self.stage == "opening"
        checked = processed + counts["ready"]
        completed = checked if opening else processed
        visible_done = DONE | {"ready"} if opening else DONE
        timed = completed if opening else completed - counts["skipped"]
        rate = (
            (self.last_result - (self.phase_start or self.started)) / timed
            if timed and running and self.last_result
            else None
        )

        def estimate(count):
            if not count:
                return 0
            if not rate:
                return None
            seconds = count * rate - (now - self.last_result)
            return math.ceil(seconds) if seconds > 0 else None

        groups = []
        for code, title in {**KINDS, RETRY: "Second Tries"}.items():
            states = [state for key, state in self.entries.values() if key == code]
            if states:
                groups.append(
                    {
                        "code": code,
                        "title": title,
                        "done": sum(state in visible_done for state in states),
                        "total": len(states),
                        "begun": any(state != "pending" for state in states),
                    }
                )
        return {
            "status": status,
            "op": self.op,
            "elapsed": int(elapsed),
            "total": total,
            "done": processed,
            "stage": self.stage,
            "checked": checked,
            "eta": estimate(total - completed) if running else None,
            "changed": counts["changed"],
            "already": counts["already"],
            "skipped": counts["skipped"],
            "failed": counts["failed"],
            "uncertain": counts["uncertain"],
            "batch": self.batch,
            "batches": batches,
            "why": self.why,
            "tabs": self.profiles_open + self.sign_in,
            "signIn": self.sign_in,
            "profilesOpen": self.profiles_open,
            "peakTabs": self.peak,
            "width": self.parallel,
            "active": counts["working"] if running else 0,
            "groups": groups,
        }


class Dashboard:
    def __init__(self):
        self.progress = Progress()
        self.path = "/" + secrets.token_urlsafe(24) + "/"
        self.content = (
            HTML.read_bytes()
            .replace(b"</style>", HTML.with_name("management.css").read_bytes() + b"</style>", 1)
            .replace(b"</script>", HTML.with_name("management.js").read_bytes() + b"</script>", 1)
        )
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0, limit=8192)
        self.authority = "127.0.0.1:" + str(self.server.sockets[0].getsockname()[1])
        self.url = "http://" + self.authority + self.path
        return self.url

    def close(self, *args):
        if self.server:
            self.server.close()

    async def handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            request, *headers = head.decode("latin-1").split("\r\n")
            hosts = [h.partition(":")[2].strip() for h in headers if h.lower().startswith("host:")]
            method, target, _ = request.split()
            code, body, ctype = "404 Not Found", b"", "text/plain"
            if method == "GET" and hosts == [self.authority]:
                if target == self.path:
                    code, body, ctype = "200 OK", self.content, "text/html"
                elif target == self.path + "progress":
                    code, body, ctype = (
                        "200 OK",
                        json.dumps(self.progress.snapshot()).encode(),
                        "application/json",
                    )
            header = (
                f"HTTP/1.1 {code}\r\nContent-Type: {ctype}; charset=utf-8\r\n"
                "Cache-Control: no-store\r\nX-Frame-Options: DENY\r\nReferrer-Policy: no-referrer\r\n"
                "X-Content-Type-Options: nosniff\r\nCross-Origin-Resource-Policy: same-origin\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            )
            writer.write(header.encode("ascii") + body)
            await writer.drain()
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            asyncio.TimeoutError,
            OSError,
            ValueError,
        ):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
