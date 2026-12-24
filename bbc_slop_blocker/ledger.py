import csv
import hashlib
import hmac
import secrets
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import build, catalogue, public, storage
from .mylist import KINDS, MINE, TABLE

Halt = storage.Halt


@contextmanager
def shell(directory):
    with storage.shell(directory) as opened:
        try:
            MINE.open(directory)
            PROTECTED.update(read_protected(opened[0], directory))
        except (OSError, ValueError) as exc:
            raise Halt(
                "my_list.json or never_block.txt in the db folder can't be read. "
                "Nothing was opened. Mend the file, or rename it to start afresh."
            ) from exc
        try:
            yield opened
        finally:
            MINE.clear()
            PROTECTED.clear()


SCOPES = {"first": ("T-0001",), "pilot": ("T-0001", "T-0052"), "all": None}
BLOCK, UNDO = 1, 2
PENDING, CHANGED, ALREADY, FAILED, UNCERTAIN, UNATTRIBUTED = range(1, 7)


class Skip(Exception):
    pass


class Stopped(Halt):
    pass


class Fatal(Halt):
    pass


class Limit(Halt):
    pass


@dataclass(frozen=True)
class Profile:
    handle: str
    uid: str
    name: str
    badge: bool


def clock():
    return time.time_ns() // 1_000_000


def normal(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.casefold()) if c.isalnum())


ALIASES = {
    "BBCSTRICTLY": ("BBC Strictly",),
    "BBC1XTRA": ("BBC 1Xtra",),
    "BBCRADIO4": ("Radio 4",),
    "BBCNI": ("BBC NI",),
    "BBCNEWSAZERI": ("BBC News Azərbaycanca",),
    "BBCNEWSJAPAN": ("BBCニュース",),
    "BBCGLADIATORS": ("BBC Gladiators",),
}
NEVER = "never_block.txt"
PROTECTED = set()


def read_protected(db, directory):
    names = [row["display_name"] for row in db.execute("SELECT * FROM v_exemptions")]
    path = Path(directory) / NEVER
    if path.exists():
        names += path.read_text(encoding="utf-8").splitlines()
    return {normal(name) for name in names if normal(name)}


def read_roster():
    with (build.DATA / "subjects.csv").open(encoding="utf-8", newline="") as f:
        people = {r["subject_code"]: r for r in csv.DictReader(f)}
    with (build.DATA / "targets.csv").open(encoding="utf-8", newline="") as f:
        return {
            r["target_uid"]: (r, people[r["subject_code"]])
            for r in csv.DictReader(f)
            if r["platform_code"] == "TIKTOK"
        }


ROSTER = read_roster()


def read_listed():
    return public.read((build.SHIPPED / "bbc_accounts.csv").read_text(encoding="utf-8"))[0]


LISTED = read_listed()


def read_removed():
    with (build.SHIPPED / "removed_accounts.csv").open(encoding="utf-8", newline="") as f:
        return [r["handle"] for r in csv.DictReader(f)]


REMOVED = read_removed()


def reason_for(handle):
    mine = MINE.entry(handle).get("reason")
    return mine or LISTED.get(handle.lower(), {}).get("reason") or ""


LEFT_OUT = {"PERSON", "PROGRAMME", "SERVICE"}


def off_list(row):
    handle = row["locator"]
    if MINE.removed(handle):
        return True
    if MINE.added(handle):
        return False
    ours = managed(row) or row["subject_type"] in LEFT_OUT
    return ours and handle.lower() not in LISTED


def optional(row):
    handle = row["locator"].lower()
    level = MINE.entry(handle).get("level") or LISTED.get(handle, {}).get("level")
    return level == "optional"


def kind_of(row, group):
    handle = row["locator"].lower()
    if (kind := MINE.entry(handle).get("kind")) in KINDS:
        return kind
    if handle in LISTED:
        return TABLE.get(LISTED[handle].get("kind"), "other")
    return {"news": "news", "people": "presenters"}.get(
        group, "other" if managed(row) else "brands"
    )


def references(secret, actor):
    if not actor.uid.isascii() or not actor.uid.isdecimal():
        raise Halt("The signed-in profile lacks a stable numeric ID.")
    return (
        hmac.new(secret, b"shell", hashlib.sha256).hexdigest()[:32],
        hmac.new(secret, ("tiktok:" + actor.uid).encode(), hashlib.sha256).hexdigest(),
    )


def find(db, secret, actor):
    row = db.execute(
        "SELECT profile_key FROM dim_profile WHERE shell_ref=? AND profile_ref=?",
        references(secret, actor),
    ).fetchone()
    return row["profile_key"] if row else None


def listed(handle):
    return handle.lower() in LISTED or MINE.added(handle)


def bind(db, secret, actor, *, preview=False):
    tag, digest = references(secret, actor)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM dim_profile WHERE shell_ref<>?", (tag,)).fetchone():
            raise Halt("The shell key does not match this ledger. No changes made.")
        owner = find(db, secret, actor)
        if owner is not None or preview:
            return owner
        return db.execute(
            "INSERT INTO dim_profile(shell_ref,profile_ref) VALUES(?,?)", (tag, digest)
        ).lastrowid


def standing(db, owner):
    if owner is None:
        return "New account · it starts with its own list and history."
    blocked = len(settled(db, owner))
    waiting = len(interrupted(db, owner)[1])
    return f"Returning account · {blocked} already blocked in this app" + (
        f" · {waiting} to confirm first." if waiting else "."
    )


def targets(db, owner, operation, scope, *, everyone=False):
    selected = SCOPES[scope]
    if operation == BLOCK:
        sql = """SELECT c.*,NULL AS original_action_key FROM v_catalogue c
                 WHERE c.platform_code='TIKTOK' AND c.next_step NOT IN ('EXEMPT','RETIRED')"""
        args = ()
    else:
        sql = """SELECT c.*,u.original_action_key FROM v_undo_candidates u
                 JOIN v_catalogue c ON c.target_key=u.target_key
                 WHERE u.profile_key=? AND u.platform_key=1"""
        args = (owner,)
    return [
        row
        for row in db.execute(sql + " ORDER BY c.target_uid", args)
        if (selected is None or row["target_uid"] in selected)
        and (everyone or operation == UNDO or not off_list(row))
    ]


def settled(db, owner):
    return {
        row["target_uid"]
        for row in db.execute(
            """SELECT t.target_uid,a.after_blocked,max(a.action_key)
               FROM fact_target_action a JOIN dim_target t USING(target_key)
               WHERE a.profile_key=? AND a.platform_key=1 AND a.resolved_ms IS NOT NULL
               GROUP BY t.target_uid""",
            (owner,),
        )
        if row["after_blocked"]
    }


def managed(row):
    handle = row["locator"]
    return (
        row["target_uid"] == "U-" + handle
        and row["subject_code"] == "USER_" + handle.upper()
        and row["evidence_url"] == "https://www.tiktok.com/@" + handle
    )


def selection_name(row):
    label, handle = row["display_name"], row["locator"]
    if label == "@" + handle:
        return ""
    return label.removesuffix(f" (@{handle})")


def validate_target(db, target, observed, actor, operation, *, preview=False):
    code = target["subject_code"]
    checked = listed(target["locator"])
    known = target["native_id"] or LISTED.get(target["locator"].lower(), {}).get("id")
    if observed.handle.casefold() != target["locator"].casefold() or observed.uid == actor.uid:
        raise Skip("Unexpected profile or self.")
    if not observed.uid.isascii() or not observed.uid.isdecimal() or int(observed.uid) == 0:
        raise Skip("No stable target ID.")
    if known and known != observed.uid:
        raise Skip("Account ID changed. Review this handle.")
    if operation == UNDO:
        if not target["native_id"] or not target["original_action_key"]:
            raise Halt("Missing original action.")
        return target
    if (
        target["pass_name"]
        or normal(observed.name) in PROTECTED
        or normal(observed.handle) in PROTECTED
    ):
        raise Skip("Protected identity.")
    if target["requires_blue_tick"] and not (observed.badge or checked):
        raise Skip("Personal account has no confirmed blue tick.")
    if target["review_status"] == "APPROVED" and target["native_id"]:
        return target
    if target["review_status"] != "REVIEW":
        raise Skip("Outside the reviewed roster.")
    if managed(target):
        expected = selection_name(target)
        if expected and not known and normal(observed.name) != normal(expected):
            raise Skip("Display name changed since selection.")
        if not (observed.badge or checked):
            raise Skip("First binding requires the listed handle and a verified badge.")
    else:
        if target["target_uid"] not in ROSTER:
            raise Skip("Outside the reviewed roster.")
        seed, subject = ROSTER[target["target_uid"]]
        if (
            seed["subject_code"] != code
            or subject["subject_type"] != target["subject_type"]
            or seed["locator"] != target["locator"]
            or not (observed.badge or checked)
        ):
            raise Skip("First binding requires the listed handle and a verified badge.")
        allowed = (subject["display_name"], *ALIASES.get(code, ()))
        if observed.handle in LISTED:
            allowed += (LISTED[observed.handle]["name"],)
        if not known and normal(observed.name) not in {normal(n) for n in allowed}:
            raise Skip("Display name needs review.")
    if clock() <= target["valid_from_ms"]:
        raise Halt("Check the computer clock. It predates this directory.")
    if preview:
        return target
    key = catalogue.revise_target(
        db,
        target["target_key"],
        locator=target["locator"],
        native_id=observed.uid,
        review_status="APPROVED",
        evidence_url=target["target_url"],
    )
    return db.execute("SELECT * FROM v_block_candidates WHERE target_key=?", (key,)).fetchone()


def start(db, owner, operation):
    run = secrets.token_hex(16)
    with db:
        db.execute(
            """INSERT INTO fact_run(run_id,profile_key,platform_key,operation_key,started_ms)
                      VALUES(?,?,1,?,?)""",
            (run, owner, operation, clock()),
        )
    return run


def reserve(db, run, owner, op, target, observed, before):
    stamp = clock()
    same = bool(before) == (op == BLOCK)
    with db:
        db.execute("BEGIN IMMEDIATE")
        key = db.execute(
            """INSERT INTO fact_target_action
             (run_id,profile_key,platform_key,operation_key,subject_key,target_key,outcome_key,
              checked_ms,resolved_ms,observed_native_id,blue_tick_observed,before_blocked,
              after_blocked,reverses_action_key) VALUES(?,?,1,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run,
                owner,
                op,
                target["subject_key"],
                target["target_key"],
                ALREADY if same else PENDING,
                stamp,
                stamp if same else None,
                observed.uid,
                int(observed.badge),
                int(before),
                int(before) if same else None,
                target["original_action_key"] if op == UNDO else None,
            ),
        ).lastrowid
    return None if same else key


def resolve(db, action, after, *, attributed=True):
    with db:
        row = db.execute(
            "SELECT * FROM fact_target_action WHERE action_key=?", (action,)
        ).fetchone()
        if after is None and row["outcome_key"] == UNCERTAIN:
            return
        result = (
            UNCERTAIN
            if after is None
            else (CHANGED if int(after) != row["before_blocked"] else FAILED)
        )
        if not attributed:
            result = UNATTRIBUTED
        db.execute(
            "UPDATE fact_target_action SET outcome_key=?,after_blocked=?,resolved_ms=? WHERE action_key=?",
            (result, after, None if after is None else clock(), action),
        )


def counts(db, run):
    row = stats(db, run)
    return {name: row[name] or 0 for name in ("changed_count", "already_count")}


def tried(db, run):
    return {
        row[0]
        for row in db.execute(
            """SELECT t.target_uid FROM fact_target_action a
               JOIN dim_target t USING(target_key) WHERE a.run_id=?""",
            (run,),
        )
    }


def resumable(db, owner):
    run, pending = interrupted(db, owner)
    if not run:
        return None, {}
    kind = db.execute("SELECT operation_key FROM fact_run WHERE run_id=?", (run,)).fetchone()[0]
    rows = {row["locator"]: row for row in targets(db, owner, BLOCK, "all")}
    if kind != BLOCK or any(item["locator"] not in rows for item in pending):
        return None, {}
    found = ((rows[item["locator"]], {**dict(item), "sent": True}) for item in pending)
    return run, {row["target_uid"]: (row, item) for row, item in found}


def finish(db, run, status):
    with db:
        db.execute(
            "UPDATE fact_run SET status=?,finished_ms=? WHERE run_id=?",
            (status, clock(), run),
        )


def stats(db, run):
    return dict(db.execute("SELECT * FROM v_run_stats WHERE run_id=?", (run,)).fetchone())


def interrupted(db, owner):
    row = db.execute(
        "SELECT run_id FROM fact_run WHERE profile_key=? AND platform_key=1 AND status='OPEN'",
        (owner,),
    ).fetchone()
    if not row:
        return None, []
    return row[0], list(
        db.execute(
            """SELECT a.action_key,a.before_blocked,a.operation_key,
           a.observed_native_id,c.locator,c.display_name FROM fact_target_action a
           JOIN v_catalogue c USING(target_key) WHERE a.run_id=? AND a.outcome_key IN (1,5)""",
            (row[0],),
        )
    )
