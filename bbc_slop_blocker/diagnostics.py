import argparse
import re
import sqlite3
import sys
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, ledger
from .storage import report_directory, state_dir

KEEP = 30
SCOPES = {"first": "First test", "pilot": "Two profiles", "all": "Full catalogue"}
OPERATIONS = {ledger.BLOCK: "Block", ledger.UNDO: "Undo"}
ROSTER = frozenset(row["locator"].lower() for row, _ in ledger.ROSTER.values())
SCHEMA = """
PRAGMA foreign_keys=ON;
PRAGMA trusted_schema=OFF;
CREATE TABLE IF NOT EXISTS attempt (
    attempt_key INTEGER PRIMARY KEY,
    started_ms INTEGER NOT NULL,
    version TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('Block','Undo')),
    scope TEXT NOT NULL CHECK (scope IN ('first','pilot','all')),
    status TEXT NOT NULL DEFAULT 'RUNNING'
        CHECK(status IN ('RUNNING','OPEN','COMPLETE','PARTIAL','FAILED','CANCELLED')),
    finished_ms INTEGER,
    run_id TEXT,
    CHECK ((status='RUNNING')=(finished_ms IS NULL))
) STRICT;
CREATE TABLE IF NOT EXISTS event (
    attempt_key INTEGER NOT NULL REFERENCES attempt ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    at_ms INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('STEP','TOTALS','ERROR','SESSION')),
    message TEXT NOT NULL,
    PRIMARY KEY(attempt_key,sequence)
) STRICT, WITHOUT ROWID;
"""


def directory(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    return Path(path).parent if path else None


def timestamp(ms):
    return (
        datetime.fromtimestamp(ms / 1000, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def public(handle):
    return handle in ROSTER or handle in ledger.LISTED


def public_text(text):
    line = " ".join(text.split())
    if re.search(
        r"(?i)https?://|bearer\s|cookie\b|token\b|password\b|\d{10,}|[A-Za-z]:\\|/home/|/Users/",
        line,
    ):
        return "[Private details omitted]"
    return re.sub(
        r"@([A-Za-z0-9_.]+)",
        lambda m: m[0] if public(m[1].rstrip(".").lower()) else "[private account]",
        line,
    )[:500]


def render(version, operation, scope, status, entries):
    lines = [
        f"BBC-SLOP-BLOCKER {version} | TikTok | {operation} | {SCOPES[scope]}",
        f"Status {status} | UTC",
    ]
    lines.extend(f"{timestamp(ms)}  {kind:<7}  {public_text(line)}" for ms, kind, line in entries)
    if status == "RUNNING":
        lines.append("No final result recorded. This attempt is running or was interrupted.")
    return "\n".join(lines)


class RunLog:
    def __init__(self, db, request):
        self.operation = OPERATIONS[request["op"]]
        self.scope = request["scope"]
        self.events = []
        self.conn = None
        try:
            root = directory(db)
            if root is None:
                return
            self.conn = sqlite3.connect(root / "diagnostics.db", timeout=0.5)
            self.conn.executescript(SCHEMA)
            with self.conn:
                self.attempt = self.conn.execute(
                    "INSERT INTO attempt(started_ms,version,operation,scope) VALUES(?,?,?,?)",
                    (ledger.clock(), __version__, self.operation, self.scope),
                ).lastrowid
                self.conn.execute(
                    "DELETE FROM attempt WHERE attempt_key IN (SELECT attempt_key FROM attempt ORDER BY attempt_key DESC LIMIT -1 OFFSET ?)",
                    (KEEP,),
                )
        except (sqlite3.Error, OSError):
            self.close()

    def close(self):
        if self.conn is not None:
            with suppress(sqlite3.Error):
                self.conn.close()
            self.conn = None

    def add(self, message, kind="STEP"):
        entry = (ledger.clock(), kind, public_text(message))
        self.events.append(entry)
        if self.conn is not None:
            try:
                with self.conn:
                    self.conn.execute(
                        "INSERT INTO event VALUES(?,?,?,?,?)",
                        (self.attempt, len(self.events), *entry),
                    )
            except sqlite3.Error:
                self.close()

    def finish(self, result):
        status = result["status"]
        if "requested" in result:
            label = "Blocked" if self.operation == "Block" else "Undone"
            self.add(
                f"Requested {result['requested']} | {label} {result.get('changed_count', 0)} | "
                f"Already set {result.get('already_count', 0)} | Skipped {result.get('skipped', 0)} | "
                f"Unconfirmed {result.get('unresolved_count', 0)}",
                "TOTALS",
            )
        if result.get("error"):
            self.add(result["error"], "ERROR")
        self.add(result["logout"], "SESSION")
        saved = False
        if self.conn is not None:
            try:
                with self.conn:
                    self.conn.execute(
                        "UPDATE attempt SET status=?,finished_ms=?,run_id=? WHERE attempt_key=?",
                        (status, ledger.clock(), result.get("run_id"), self.attempt),
                    )
                saved = True
            except sqlite3.Error:
                pass
            finally:
                self.close()
        report = render(__version__, self.operation, self.scope, status, self.events)
        return report, saved


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def ledger_summary(db):
    row = db.execute("""SELECT r.started_ms,s.* FROM fact_run r JOIN v_run_stats s USING(run_id)
                     WHERE r.platform_key=1 ORDER BY r.started_ms DESC, r.run_id DESC LIMIT 1""").fetchone()
    if row is None:
        return ""
    lines = [
        "BBC-SLOP-BLOCKER | TikTok | Reconstructed from the local ledger",
        f"{timestamp(row['started_ms'])}  {OPERATIONS[row['operation_key']]} | Status {row['status']}",
        f"Confirmed {row['changed_count']} | Already set {row['already_count']} | Unconfirmed {row['unresolved_count']} | Other outcomes {row['failed_count']}",
        "The earlier ledger did not record skips, detailed errors or logout messages.",
    ]
    labels = {
        1: "Pending",
        2: "Confirmed",
        3: "Already set",
        4: "Change not observed",
        5: "Unconfirmed",
        6: "Unattributed",
    }
    for item in db.execute(
        """SELECT a.checked_ms,a.outcome_key,t.locator FROM fact_target_action a
                            JOIN dim_target t USING(target_key) WHERE a.run_id=? ORDER BY a.action_key""",
        (row["run_id"],),
    ):
        lines.append(
            f"{timestamp(item['checked_ms'])}  {labels[item['outcome_key']]}  {public_text('@' + item['locator'])}"
        )
    return "\n".join(lines)


def latest(root):
    if root is None:
        return ""
    path = root / "diagnostics.db"
    try:
        if path.is_file():
            with closing(readonly(path)) as db:
                row = db.execute(
                    "SELECT * FROM attempt ORDER BY attempt_key DESC LIMIT 1"
                ).fetchone()
                if row:
                    events = db.execute(
                        "SELECT at_ms,kind,message FROM event WHERE attempt_key=? ORDER BY sequence",
                        (row["attempt_key"],),
                    )
                    return render(
                        row["version"],
                        row["operation"],
                        row["scope"],
                        row["status"],
                        events,
                    )
        if (root / "ledger.db").is_file():
            with closing(readonly(root / "ledger.db")) as db:
                return ledger_summary(db)
    except (sqlite3.Error, OSError, ValueError, KeyError, OverflowError):
        return "Could not read the local log. Check that this is the original shell."
    return ""


def main():
    parser = argparse.ArgumentParser(
        description="Local worker log. Run bbc-slop-blocker --last-log for the last safe report."
    )
    parser.add_argument("--state", type=Path, default=state_dir())
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(latest(report_directory(args.state)) or "No local runs found in this shell.")


if __name__ == "__main__":
    main()
