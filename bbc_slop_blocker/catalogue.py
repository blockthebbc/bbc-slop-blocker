from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import time


@contextmanager
def connect(path):
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=8)
    ) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA recursive_triggers=ON;
            PRAGMA trusted_schema=OFF;
            PRAGMA synchronous=FULL;
        """)
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != 1112755266
            or db.execute("PRAGMA user_version").fetchone()[0] != 2
        ):
            raise ValueError("Unknown database identity or version")
        if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("Foreign keys must be enabled")
        yield db


def revise_target(db, target_key, *, locator, native_id, review_status, evidence_url, at_ms=None):
    if db.in_transaction:
        raise RuntimeError("Commit the open transaction before starting a catalogue revision")
    stamp = time.time_ns() // 1_000_000 if at_ms is None else at_ms
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute(
            """SELECT target_uid,subject_key,platform_key FROM v_catalogue
                                WHERE target_key=?""",
            (target_key,),
        ).fetchone()
        if current is None:
            raise ValueError("Stale or missing revision. Re-read the catalogue.")
        db.execute("UPDATE dim_target SET valid_to_ms=? WHERE target_key=?", (stamp, target_key))
        new = db.execute(
            """INSERT INTO dim_target(target_uid,locator,native_id,review_status,evidence_url,valid_from_ms)
                            VALUES(?,?,?,?,?,?)""",
            (current["target_uid"], locator, native_id, review_status, evidence_url, stamp),
        ).lastrowid
        db.execute(
            """INSERT INTO fact_catalogue(target_key,subject_key,platform_key,listed_date_key)
                VALUES(?,?,?,CAST(strftime('%Y%m%d',?/1000,'unixepoch') AS INTEGER))""",
            (new, current["subject_key"], current["platform_key"], stamp),
        )
        if db.execute("SELECT 1 FROM v_quality_issues LIMIT 1").fetchone():
            raise ValueError("Directory invariant failed. Revision rolled back.")
        return new
