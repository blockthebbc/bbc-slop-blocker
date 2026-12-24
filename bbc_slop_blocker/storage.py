import hashlib
import hmac
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import build, catalogue, install

WINDOWS_DB = Path(r"C:\BBC_SLOP\db")
LEDGER = "ledger.db"
KEY = "shell.key"
LOG = "diagnostics.db"


class Halt(Exception):
    pass


def legacy_windows():
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share"))
    return base / "BBC-SLOP-BLOCKER" / "default"


def state_dir():
    if os.environ.get("BBC_STATE"):
        return Path(os.environ["BBC_STATE"]).expanduser()
    if folder := install.saved():
        return folder / "db"
    if os.name == "nt":
        return WINDOWS_DB
    return legacy_windows()


def legacy_for(directory):
    destination = Path(directory).resolve()
    if os.name == "nt" and destination == state_dir().resolve():
        return legacy_windows()
    previous = os.environ.get("BBC_LEGACY_STATE")
    if previous and destination == state_dir().resolve():
        return Path(previous).expanduser()
    return None


def report_directory(directory):
    if any((directory / name).exists() for name in (LEDGER, LOG, KEY)):
        return directory
    return legacy_for(directory) or directory


@contextmanager
def locked(directory, *, previous=False):
    path = directory / "running.lock"
    mode = "rb" if previous and os.name != "nt" and path.exists() else "a+b"
    with path.open(mode) as lock:
        try:
            if os.name == "nt":
                import msvcrt

                if lock.tell() == 0:
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Halt("Close the other worker before opening this shell.") from exc
        yield


def has_history(directory):
    if directory is None or not directory.exists():
        return False
    present = [(directory / name).is_file() for name in (LEDGER, KEY)]
    if all(present):
        return True
    if any(present) or (directory / LOG).exists() or any(directory.glob("*.db*")):
        raise Halt(
            "Incomplete state folder. Restore ledger.db and its matching shell.key together."
        )
    return False


def read_key(path):
    key = path.read_bytes()
    if len(key) != 32:
        raise Halt("Invalid shell key. Restore the original key and ledger together.")
    return key


def validate(db, key):
    if (
        db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
        or db.execute("SELECT 1 FROM v_quality_issues LIMIT 1").fetchone()
    ):
        raise Halt("Local database health check failed. Keep the folder for recovery.")
    rows = list(db.execute("SELECT shell_ref FROM dim_profile"))
    tag = hmac.new(key, b"shell", hashlib.sha256).hexdigest()[:32]
    if not all(hmac.compare_digest(tag, row[0]) for row in rows):
        raise Halt("The shell key does not match this ledger. Keep the original pair together.")


def snapshot(source, destination):
    deadline = time.monotonic() + 30

    def check_time(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise Halt("Previous database is busy. Close the old worker and try again.")

    uri = source.resolve().as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True, timeout=2)) as src,
        closing(sqlite3.connect(destination)) as dst,
    ):
        src.execute("PRAGMA trusted_schema=OFF")
        src.backup(dst, pages=256, progress=check_time)
        dst.execute("PRAGMA trusted_schema=OFF")
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise Halt("The previous database failed its integrity check. The original is intact.")


def private_file(name, flags):
    return os.open(name, flags, 0o600)


def publish(stage, directory):
    created = []
    try:
        for name in (KEY, LOG, LEDGER):
            source = stage / name
            if not source.exists():
                continue
            dest = directory / name
            with source.open("rb") as src, open(dest, "xb", opener=private_file) as dst:
                created.append(dest)
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
    except (OSError, KeyboardInterrupt):
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def initialise(directory, previous):
    with tempfile.TemporaryDirectory(prefix=".setup-", dir=directory) as temp:
        stage = Path(temp)
        if has_history(previous):
            with locked(previous, previous=True):
                key = read_key(previous / KEY)
                (stage / KEY).write_bytes(key)
                snapshot(previous / LEDGER, stage / LEDGER)
                if (previous / LOG).exists():
                    snapshot(previous / LOG, stage / LOG)
                with catalogue.connect(stage / LEDGER) as db:
                    validate(db, key)
                publish(stage, directory)
            print("Copied the previous ledger, shell key and available logs. Original retained.")
        else:
            (stage / KEY).write_bytes(secrets.token_bytes(32))
            build.build(stage / LEDGER)
            publish(stage, directory)


@contextmanager
def shell(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(directory):
        if not has_history(directory):
            previous = legacy_for(directory)
            if previous is not None and previous.resolve() == directory.resolve():
                previous = None
            initialise(directory, previous)
        key = read_key(directory / KEY)
        with catalogue.connect(directory / LEDGER) as db:
            validate(db, key)
            yield db, key
