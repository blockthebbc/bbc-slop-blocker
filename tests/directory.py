import atexit
import contextlib
import io
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from bbc_slop_blocker import build

build.DATA = Path(__file__).with_name("data")

from bbc_slop_blocker import ledger

UNTICKED = {
    "sample.person10",
    "bbciplayer",
    "bbclearningenglish",
    "bbcgladiators",
    "sample.person12",
    "sample.person23",
    "sample.person06",
    "sample.person15",
}
KIND = {"PERSON": "PRESENTER"}


def use(case):
    listed = {
        target["locator"]: {
            "handle": target["locator"],
            "name": "",
            "group": "people" if subject["subject_type"] == "PERSON" else "other",
            "level": "full",
            "reason": "Test entry",
            "kind": "NEWS SERVICE"
            if target["locator"].startswith("bbcnews")
            else KIND.get(subject["subject_type"], "BRAND"),
        }
        for target, subject in ledger.ROSTER.values()
        if target["locator"] not in UNTICKED
    }
    for patch in (
        mock.patch.dict(ledger.LISTED, listed),
        mock.patch.object(ledger, "LEFT_OUT", set()),
        mock.patch.object(ledger, "read_protected", lambda *_: {"protectedperson"}),
    ):
        patch.start()
        case.addCleanup(patch.stop)


def database():
    folder = tempfile.TemporaryDirectory()
    atexit.register(folder.cleanup)
    path = Path(folder.name) / "seed.db"
    with contextlib.redirect_stdout(io.StringIO()):
        build.build(path)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO policy_exemption
            SELECT subject_key,'Protected',20261222 FROM dim_subject
            WHERE subject_code='PROTECTED_PERSON'""")
    return path
