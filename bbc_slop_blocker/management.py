import asyncio
import re
from contextlib import suppress
from urllib.parse import urlsplit

from . import catalogue

from . import ledger, publish
from .dashboard import category, overrides
from .mylist import KINDS, LEVELS
from .search import Notice, SignIn
from .tiktok import HANDLE, ORIGIN

GROUPS = {
    "news": ("SERVICE", "News"),
    "people": ("PERSON", "Presenters"),
    "shows": ("PROGRAMME", "Programmes"),
    "other": ("SERVICE", "Services"),
    "propaganda": ("SERVICE", "Propaganda"),
}
MAX_TEXT = 2_000_000
MOST = 20000


def exact_handle(value):
    if value.startswith("@"):
        handle = value[1:]
    else:
        if re.match(r"^(?:www\.|m\.)?tiktok\.com/", value, re.IGNORECASE):
            value = "https://" + value
        try:
            url = urlsplit(value)
        except ValueError:
            return None
        if url.scheme != "https" or url.netloc.lower() not in (
            "www.tiktok.com",
            "tiktok.com",
            "m.tiktok.com",
        ):
            return None
        if not re.fullmatch(r"/@[a-zA-Z0-9_.]{1,24}/?", url.path):
            return None
        handle = url.path[2:].removesuffix("/")
    if HANDLE.fullmatch(handle) and not handle.endswith("."):
        return handle.lower()
    return None


LINK = re.compile(
    r"(?:https?://|www\.|m\.|vm\.|vt\.)[^\s<>\"'()\[\],;|]+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+/[^\s<>\"'()\[\],;|]*",
    re.IGNORECASE,
)
TIKTOK = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?tiktok\.com/@([a-z0-9_.]{1,24})(?![a-z0-9_.%-])", re.IGNORECASE
)
MENTION = re.compile(r"(?<![\w.@/])@([a-z0-9_.]{1,24})(?![\w@-])", re.IGNORECASE)
BARE = re.compile(r"[a-z0-9_.]{2,24}", re.IGNORECASE)


def read_paste(text):
    if not isinstance(text, str) or not text.strip():
        raise Notice("Paste some @handles or TikTok links first.")
    if len(text) > MAX_TEXT:
        raise Notice("That paste is too big. Split it in two.")
    found, unread, words = {}, [], []

    def take(handle):
        handle = exact_handle("@" + handle.rstrip("."))
        if handle:
            found[handle] = None
        return bool(handle)

    for line in text.splitlines():
        line = re.sub(r"^\s*(?:[-*•–>]|\d{1,5}[.)])\s+", "", line).strip(" \t\"'`,;|")
        if not line:
            continue
        got = False
        for link in LINK.findall(line):
            if match := TIKTOK.match(link):
                got = take(match[1]) or got
        rest = LINK.sub(" ", line)
        for match in MENTION.finditer(rest):
            got = take(match[1]) or got
        if got:
            continue
        parts = [p.strip(" \"'`") for p in re.split(r"[,;|\t]", rest) if p.strip(" \"'`")]
        plain = rest.strip() == line and parts and all(BARE.fullmatch(p) for p in parts)
        if plain and all(exact_handle("@" + p.rstrip(".")) for p in parts):
            words += parts
        else:
            unread.append(line[:100])
    if not found:
        for word in words:
            take(word)
        words = []
    if len(found) > MOST:
        raise Notice(f"That's {len(found)} accounts. Add up to {MOST} at a time.")
    return list(found), unread, list(dict.fromkeys(words))


def current(db, handle):
    return db.execute(
        """SELECT * FROM v_catalogue WHERE platform_key=1 AND locator=? COLLATE NOCASE
           ORDER BY review_status='RETIRED' LIMIT 1""",
        (handle,),
    ).fetchone()


def protected(handle, name):
    return ledger.normal(handle) in ledger.PROTECTED or ledger.normal(name) in ledger.PROTECTED


def insert(db, rows):
    stamp = ledger.clock()
    with db:
        db.execute("BEGIN IMMEDIATE")
        for handle, name, group in rows:
            kind, portfolio = GROUPS[group]
            subject = db.execute(
                """INSERT INTO dim_subject(subject_code,subject_type,display_name,portfolio)
                   VALUES(?,?,?,?)""",
                (
                    "USER_" + handle.upper(),
                    kind,
                    f"{name} (@{handle})" if name else "@" + handle,
                    portfolio,
                ),
            ).lastrowid
            target = db.execute(
                """INSERT INTO dim_target(target_uid,locator,review_status,evidence_url,valid_from_ms)
                   VALUES(?,?,'REVIEW',?,?)""",
                ("U-" + handle, handle, ORIGIN + "/@" + handle, stamp),
            ).lastrowid
            db.execute(
                """INSERT INTO fact_catalogue(target_key,subject_key,platform_key,listed_date_key)
                   VALUES(?,?,1,CAST(strftime('%Y%m%d',?/1000,'unixepoch') AS INTEGER))""",
                (target, subject, stamp),
            )
        if db.execute("SELECT 1 FROM v_quality_issues LIMIT 1").fetchone():
            raise Notice("The list failed its check, so nothing was added.")


def revise(db, row, status):
    if not row or not ledger.managed(row):
        raise Notice("Only profiles you added can be removed.")
    if db.execute(
        """SELECT 1 FROM fact_target_action a JOIN dim_target t USING(target_key)
           WHERE t.target_uid=? AND a.outcome_key IN (1,5)""",
        (row["target_uid"],),
    ).fetchone():
        raise Notice("Finish the interrupted check for this profile first.")
    catalogue.revise_target(
        db,
        row["target_key"],
        locator=row["locator"],
        native_id=row["native_id"],
        review_status=status,
        evidence_url=row["evidence_url"],
        at_ms=max(ledger.clock(), row["valid_from_ms"] + 1),
    )


class Manager:
    def __init__(self, db, search):
        self.db, self.search = db, search
        self.choices = overrides()

    def rows(self):
        return {
            row["locator"].lower(): row
            for row in ledger.targets(self.db, None, ledger.BLOCK, "all", everyone=True)
        }

    def profiles(self):
        mine = ledger.MINE
        newest = {handle: i for i, handle in enumerate(mine.data["added"], 1)}
        found = []
        for handle, row in self.rows().items():
            group = self.choices.get(row["target_uid"], category(row))
            entry = mine.entry(handle)
            if ledger.off_list(row):
                continue
            if ledger.managed(row):
                name = entry.get("name") or ledger.selection_name(row)
            else:
                name = row["display_name"]
            found.append(
                {
                    "handle": handle,
                    "name": ledger.LISTED.get(handle, {}).get("name") or name,
                    "kind": ledger.kind_of(row, group),
                    "optional": ledger.optional(row),
                    "reason": ledger.reason_for(handle),
                    "mine": handle in newest,
                    "unticked": not ledger.listed(handle),
                }
            )
        found.sort(key=lambda p: (-newest.get(p["handle"], 0), p["optional"], p["name"].casefold()))
        return found

    def snapshot(self):
        return {
            **self.state(),
            "kinds": KINDS,
            "publisher": publish.checkout() is not None,
            "blocked": [],
            "lastBlocked": self.blocked(self.last_owner()),
        }

    def last_owner(self):
        row = self.db.execute(
            "SELECT profile_key FROM fact_run ORDER BY started_ms DESC LIMIT 1"
        ).fetchone()
        return row and row[0]

    def blocked(self, owner):
        if owner is None:
            return []
        done = ledger.settled(self.db, owner)
        return [h for h, row in self.rows().items() if row["target_uid"] in done]

    def add(self, handles, kind, reason, names=None, ticks=()):
        names, mine, stored = names or {}, ledger.MINE, {}
        for row in self.db.execute("SELECT * FROM v_catalogue WHERE platform_key=1"):
            handle = row["locator"].lower()
            if handle not in stored or stored[handle]["next_step"] == "RETIRED":
                stored[handle] = row
        new, chosen, there, refused = [], [], [], []
        for handle in handles:
            row = stored.get(handle)
            if protected(handle, names.get(handle, "")) or (row and row["next_step"] == "EXEMPT"):
                refused.append(handle)
            elif row is None:
                new.append(handle)
                chosen.append(handle)
            elif row["next_step"] == "RETIRED":
                if ledger.managed(row):
                    revise(self.db, row, "APPROVED" if row["native_id"] else "REVIEW")
                    chosen.append(handle)
                else:
                    refused.append(handle)
            elif ledger.off_list(row) or not ledger.listed(handle):
                chosen.append(handle)
            else:
                there.append(handle)
        group = {"news": "news", "presenters": "people"}
        insert(self.db, [(h, names.get(h, ""), group.get(kind, "other")) for h in new])

        def change(data):
            for handle in chosen:
                if handle not in ledger.LISTED:
                    entry = data["added"].pop(handle, {})
                    entry.setdefault("name", names.get(handle, ""))
                    entry.update({k: v for k, v in (("kind", kind), ("reason", reason)) if v})
                    if handle in ticks:
                        entry["tick"] = True
                    data["added"][handle] = entry
            data["removed"] = [h for h in data["removed"] if h not in set(chosen)]

        mine.edit(change)
        return {"added": chosen, "there": there, "refused": refused}

    async def request(self, message):
        if not isinstance(message, dict):
            raise Notice("Invalid command.")
        action, mine, answer = message.get("action"), ledger.MINE, {}
        if action == "find":
            return await self.find(message.get("query"))
        if action == "more":
            return self.hits(await self.search.more())
        if action == "close":
            await self.search.close()
            return {}
        if action == "plan":
            return await asyncio.to_thread(publish.plan)
        if action == "publish":
            return await asyncio.to_thread(publish.publish, message.get("picks"))
        if action == "undo":
            if not mine.undo():
                raise Notice("There is nothing left to undo.")
            return {**answer, **self.state()}
        kind, level = message.get("kind") or "", message.get("level") or ""
        reason = message.get("reason") or ""
        if (
            (kind and kind not in KINDS)
            or (level and level not in LEVELS)
            or not isinstance(reason, str)
        ):
            raise Notice("Choose a category from the list.")
        reason = " ".join(reason.split())[:200]
        if action == "add":
            handles, unread, words = read_paste(message.get("text"))
            names = message.get("names")
            names = names if isinstance(names, dict) else {}
            if not handles:
                raise Notice(
                    "No @handles or TikTok links in there. Names alone can't be added, "
                    "but the TikTok search can find one."
                )
            answer = self.add(
                handles,
                kind,
                reason,
                {h: " ".join(str(n).split())[:96] for h, n in names.items() if h in handles},
                [h for h in handles if h in (message.get("ticks") or [])],
            )
            answer.update(unread=unread, words=words)
            return {**answer, **self.state()}
        everyone = self.rows()
        handles = message.get("handles")
        if (
            not isinstance(handles, list)
            or not handles
            or not all(isinstance(h, str) and h in everyone for h in handles)
        ):
            raise Notice("That account is no longer on the list.")
        if action == "remove":
            mine.edit(
                lambda data: data["removed"].extend(
                    h for h in dict.fromkeys(handles) if h not in data["removed"]
                )
            )
        elif action == "restore":
            mine.edit(
                lambda data: data.update(
                    removed=[h for h in data["removed"] if h not in set(handles)]
                )
            )
        elif action == "change" and (kind or level):
            new = {k: v for k, v in (("kind", kind), ("level", level)) if v}

            def change(data):
                for handle in handles:
                    data["changed"][handle] = {**data["changed"].get(handle, {}), **new}

            mine.edit(change)
        else:
            raise Notice("Invalid command.")
        return self.state()

    def state(self):
        return {
            "profiles": self.profiles(),
            "off": [h for h, row in self.rows().items() if ledger.off_list(row)],
            "canUndo": bool(ledger.MINE.past),
        }

    async def find(self, query):
        query = " ".join(query.split()) if isinstance(query, str) else ""
        if not 0 < len(query) <= 100 or not any(c.isalnum() for c in query):
            raise Notice("Type a name to look up.")
        try:
            return self.hits(await self.search.find(query))
        except SignIn as exc:
            return {"signIn": str(exc)}
        except Notice:
            if self.search.layout and ledger.MINE.path:
                with suppress(OSError):
                    ledger.MINE.path.with_name("tiktok_search_page.txt").write_text(
                        self.search.layout, encoding="utf-8"
                    )
            raise

    def hits(self, rows):
        return {"hits": [r for r in rows if not protected(r["handle"], r["name"])]}
