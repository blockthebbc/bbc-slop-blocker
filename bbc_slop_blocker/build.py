import argparse
import calendar
import csv
import datetime as dt
from pathlib import Path
import sqlite3
import tempfile

ROOT = Path(__file__).resolve().parent
SHIPPED = ROOT / "data" if (ROOT / "data").is_dir() else ROOT.parent / "db"
DATA = SHIPPED
RELEASE = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)
AS_OF = int(RELEASE.timestamp()) * 1000
DATE_KEY = int(RELEASE.strftime("%Y%m%d"))
GUIDE = {
    "dim_date": "UTC day, 2000–2100. Key 0 is the open end of an incomplete event. ISO weeks use ISO week years.",
    "dim_profile": "One opaque account binding within a local shell. Derive it locally from a stable identity. Keep keys outside this database.",
    "dim_subject": "One durable service, programme or person. Portfolio denotes an association, not a contract or current employment.",
    "dim_target": "One SCD type 2 version of a platform target. Use target_uid across versions. Time intervals are [from,to) in UTC epoch milliseconds. NULL upper bound means current.",
    "dim_platform": "One destination and effect. A YouTube filter and a Windows host entry have different effects from a TikTok account block.",
    "dim_operation": "One available button. Desired state is 1 for block and 0 for undo.",
    "dim_outcome": "One reconciliation outcome. Unknown results stay open and receive no confirmed change credit.",
    "fact_catalogue": "Factless coverage. One source-backed subject and platform assignment per directory version. Join on target_key. Filter is_current for headcounts.",
    "fact_run": "Accumulating snapshot. One button press on one platform. Role-playing dates cover start and finish. Use one random run_id per press, even across retries.",
    "fact_target_action": "Accumulating snapshot. One decision per native target per run. Commit PENDING before acting. Reconcile with CHANGED or FAILED. ALREADY_SET is an observed no-op. Recheck UNCERTAIN effects. A change of unproven ownership is UNATTRIBUTED and excluded from Undo.",
    "fact_global_run": "One opt-in terminal receipt per random run ID in a reporting copy. Never add these counts to local counts. Presses are not unique people.",
    "policy_exemption": "One protected subject across platforms. Empty by default. Resolve identities before approving a new target.",
    "v_catalogue": "Current inventory including unresolved handles. REVIEW requires manual checking. Evidence is a lead, not proof of live ownership or verification.",
    "v_exemptions": "Protected identities including those without a known social account.",
    "v_block_candidates": "Approved current IDs only. Confirm the native identity again and require a live verified badge for every personal account.",
    "v_owned_blocks": "Outstanding confirmed changes without a completed or in-flight reversal. An external manual change requires reconciliation.",
    "v_undo_candidates": "Filter by authenticated profile_key and platform_key. Recheck native ID. Use original_action_key for the single matched reversal.",
    "v_hosts_entries": "Exact Windows hostname entries only. The caller must preserve unowned lines and track its own additions.",
    "v_run_stats": "Exactly one row per press. Changed counts exclude pre-existing and uncertain results. Net change is signed.",
    "v_export_run": "Optional payload for the reporting database. No profile, shell, subject, target, precise timestamps or credentials. No networking code.",
    "v_global_daily": "Reporting copy only. One UTC day, platform and operation. Counts received opt-in terminal runs, including cancelled runs.",
    "v_quality_issues": "Should be empty after each load. Also run PRAGMA integrity_check and PRAGMA foreign_key_check.",
    "model_dictionary": "One definition per table or view. Every writer must set foreign_keys=ON and recursive_triggers=ON. Use BEGIN IMMEDIATE for multi-row changes. Timestamps are UTC epoch milliseconds.",
}


def dates():
    date = dt.date(2000, 1, 1)
    while date.year <= 2100:
        year, week, weekday = date.isocalendar()
        yield (
            date.year * 10000 + date.month * 100 + date.day,
            date.isoformat(),
            date.year,
            1 + (date.month - 1) // 3,
            date.month,
            calendar.month_name[date.month],
            date.day,
            year,
            week,
            weekday,
            calendar.day_name[weekday - 1],
            int(weekday > 5),
        )
        date += dt.timedelta(days=1)


def load_csv(name):
    with (DATA / name).open(encoding="utf-8", newline="") as src:
        yield from csv.DictReader(src)


def install_guards(db):
    permanent = {
        "dim_profile": "profile_key=NEW.profile_key OR (shell_ref=NEW.shell_ref AND profile_ref=NEW.profile_ref)",
        "dim_subject": "subject_key=NEW.subject_key OR subject_code=NEW.subject_code OR (subject_type=NEW.subject_type AND display_name=NEW.display_name)",
        "policy_exemption": "subject_key=NEW.subject_key",
    }
    for table, duplicate in permanent.items():
        db.execute(f"""CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}
          WHEN EXISTS(SELECT 1 FROM {table} WHERE {duplicate})
          BEGIN SELECT RAISE(ABORT,'duplicate protected identity'); END""")
    fixed = ["dim_operation", "dim_platform", "dim_outcome", "dim_date", "model_dictionary"]
    for table in [
        *fixed,
        *permanent,
        "fact_catalogue",
        "fact_global_run",
        "fact_run",
        "fact_target_action",
    ]:
        verbs = ["DELETE"]
        if table not in ("fact_run", "fact_target_action"):
            verbs.append("UPDATE")
        if table in fixed:
            verbs.append("INSERT")
        for verb in verbs:
            db.execute(f"""CREATE TRIGGER {table}_no_{verb.lower()} BEFORE {verb} ON {table}
                BEGIN SELECT RAISE(ABORT,'immutable {table} record'); END""")


def seed(db):
    db.execute("INSERT INTO dim_date(date_key) VALUES(0)")
    db.executemany("INSERT INTO dim_date VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", dates())
    db.executemany(
        """INSERT INTO dim_subject(subject_code,subject_type,display_name,portfolio)
                   VALUES(:subject_code,:subject_type,:display_name,:portfolio)""",
        load_csv("subjects.csv"),
    )
    subjects = dict(db.execute("SELECT subject_code,subject_key FROM dim_subject"))
    platforms = dict(db.execute("SELECT platform_code,platform_key FROM dim_platform"))
    for row in load_csv("targets.csv"):
        row["native_id"] = row["native_id"] or None
        row["effective"] = AS_OF
        cursor = db.execute(
            """INSERT INTO dim_target(target_uid,locator,native_id,review_status,evidence_url,valid_from_ms)
              VALUES(:target_uid,:locator,:native_id,:review_status,:evidence_url,:effective)""",
            row,
        )
        db.execute(
            "INSERT INTO fact_catalogue VALUES(?,?,?,?)",
            (
                cursor.lastrowid,
                subjects[row["subject_code"]],
                platforms[row["platform_code"]],
                DATE_KEY,
            ),
        )
    db.executemany("INSERT INTO model_dictionary VALUES(?,?)", GUIDE.items())
    install_guards(db)


def validate(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("integrity check failed")
    for check in ["PRAGMA foreign_key_check", "SELECT * FROM v_quality_issues"]:
        issues = db.execute(check).fetchall()
        if issues:
            raise RuntimeError((check, issues))
    names = {
        row[0]
        for row in db.execute("""SELECT name FROM sqlite_schema
            WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'""")
    }
    if names != set(GUIDE):
        raise RuntimeError("dictionary coverage mismatch")
    for name in names:
        db.execute(f'SELECT * FROM "{name}" LIMIT 1').fetchone()


def build(dest):
    if sqlite3.sqlite_version_info < (3, 40, 0):
        raise RuntimeError("SQLite 3.40 or later required")
    dest = Path(dest).absolute()
    if dest.exists():
        raise FileExistsError(f"Choose a new file. Refusing to replace {dest}")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        new = Path(tmp) / "build.db"
        db = sqlite3.connect(new)
        try:
            for part in sorted((ROOT / "sql").glob("*.sql")):
                db.executescript(part.read_text(encoding="utf-8"))
            with db:
                seed(db)
            db.execute("VACUUM")
            validate(db)
            print(
                db.execute("""SELECT platform_code,review_status,count(*)
                    FROM v_catalogue GROUP BY 1,2 ORDER BY 1,2""").fetchall()
            )
        finally:
            db.close()
        with dest.open("xb") as dst:
            dst.write(new.read_bytes())
    print(dest.name, dest.stat().st_size, "bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Build a new standalone SQLite file. Never rebuild over an existing history."
    )
    parser.add_argument("path", nargs="?", default="BBC-SLOP-BLOCKER.db")
    build(parser.parse_args().path)
