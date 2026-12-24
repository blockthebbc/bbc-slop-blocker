import re
from contextlib import suppress

from . import __version__, ledger
from .management import Notice, current, exact_handle, insert, protected, revise
from .storage import LEDGER, snapshot


OLD_RULE = "NEW.blue_tick_observed IS NOT 1"
NEW_RULE = "NEW.blue_tick_observed IS NULL"
RECONCILE = re.compile(r"    SELECT RAISE\(ABORT,'reconcile the previous block[^;]*;\n")
LATEST = """
 AND NOT EXISTS (SELECT 1 FROM fact_target_action n
                 WHERE n.profile_key=b.profile_key AND n.platform_key=b.platform_key
                   AND n.observed_native_id=b.observed_native_id
                   AND n.operation_key=1 AND n.outcome_key=2 AND n.action_key>b.action_key)"""


def back_up(directory, label=__version__):
    folder = directory / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    copy = folder / f"ledger-before-{label}.db"
    if not copy.exists():
        snapshot(directory / LEDGER, copy)


def upgrade(db, directory):

    def sql(name):
        return db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()["sql"]

    trigger, view = sql("action_reserve"), sql("v_owned_blocks")
    wanted = RECONCILE.sub("", trigger.replace(OLD_RULE, NEW_RULE))
    latest = view if "n.action_key>b.action_key" in "".join(view.split()) else view + LATEST
    if (wanted, latest) == (trigger, view):
        return False
    back_up(directory, "list-rule" if OLD_RULE in trigger else "block-rule")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TRIGGER action_reserve")
        db.execute("DROP VIEW v_owned_blocks")
        db.execute(latest)
        db.execute(wanted)
    return True


def adopt(db):
    mine = ledger.MINE
    if not mine.path or mine.path.exists():
        return
    old = {
        row["locator"].lower(): {"name": ledger.selection_name(row)}
        for row in ledger.targets(db, None, ledger.BLOCK, "all", everyone=True)
        if ledger.managed(row)
        and row["locator"].lower() not in ledger.LISTED
        and row["locator"].lower() not in ledger.REMOVED
    }
    if old:
        mine.data["added"].update(old)
        mine.write()


def take_out(db, directory):
    for handle in ledger.REMOVED:
        row = current(db, handle)
        if (
            ledger.MINE.added(handle)
            or not row
            or not ledger.managed(row)
            or db.execute(
                "SELECT 1 FROM dim_target WHERE target_uid=? AND review_status='RETIRED'",
                (row["target_uid"],),
            ).fetchone()
        ):
            continue
        back_up(directory, "removal")
        with suppress(Notice):
            revise(db, row, "RETIRED")


def sync(db, directory):
    adopt(db)
    take_out(db, directory)
    known = {
        row["locator"].lower()
        for row in db.execute("SELECT locator FROM v_catalogue WHERE platform_key=1")
    }
    new = [
        row
        for handle, row in ledger.LISTED.items()
        if handle not in known
        and exact_handle("@" + handle) == handle
        and not protected(handle, row["name"])
    ]
    if not new:
        return 0
    back_up(directory)
    try:
        insert(db, [(row["handle"], row["name"], row["group"]) for row in new])
    except Notice as exc:
        raise ledger.Halt("The BBC list failed its check. Nothing was added.") from exc
    return len(new)
