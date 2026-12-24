import json
import os
import re
import subprocess
import sys
import urllib.request
from contextlib import suppress
from pathlib import Path

from . import __version__, ledger, public, settings

LIST = "db/bbc_accounts.csv"
VERSION = "bbc_slop_blocker/VERSION"
NAME = "list.json"
SECONDS = 6
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")


def address(path):
    return f"https://raw.githubusercontent.com/{settings.REPO}/HEAD/{path}"


def package():
    return f"https://github.com/{settings.REPO}/archive/HEAD.zip"


def configured():
    return bool(REPO.fullmatch(settings.REPO))


def fetch(path):
    request = urllib.request.Request(
        address(path), headers={"User-Agent": "BBC-SLOP-BLOCKER", "Cache-Control": "no-cache"}
    )
    with urllib.request.urlopen(request, timeout=SECONDS) as answer:
        data = answer.read(public.BIGGEST + 1)
    if len(data) > public.BIGGEST:
        raise public.Unreadable("The list is far too big.")
    return data.decode("utf-8")


def numbers(version):
    return tuple(int(part) for part in re.findall(r"\d+", version)[:4])


class List:
    def __init__(self, folder):
        self.path = Path(folder) / NAME
        self.data = {"app": __version__, "text": "", "seen": None}
        with suppress(OSError, ValueError):
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data.get("text"), str) and isinstance(data.get("seen"), list):
                self.data = {"app": data.get("app"), "text": data["text"], "seen": data["seen"]}
        self.note = self.newer = ""

    def save(self):
        spare = self.path.with_suffix(".tmp")
        with suppress(OSError):
            spare.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            os.replace(spare, self.path)

    def adopt(self, text):
        rows, _ = public.read(text)
        ledger.LISTED.clear()
        ledger.LISTED.update(rows)

    def open(self):
        fresh = self.data["seen"] is None
        if self.data["app"] == __version__ and self.data["text"]:
            with suppress(public.Unreadable):
                self.adopt(self.data["text"])
        else:
            self.data["text"] = ""
        before = set(ledger.LISTED)
        if fresh:
            self.data["seen"] = sorted(before)
        if configured():
            self.download(before)
        self.data["app"] = __version__
        if fresh:
            self.data["seen"] = sorted(ledger.LISTED)
        self.save()

    def download(self, before):
        try:
            text = fetch(LIST)
            rows, _ = public.read(text)
        except public.Unreadable:
            self.note = "The latest list was damaged, so the last good one is in use."
            return
        except (OSError, ValueError):
            self.note = "Could not check for new accounts. The last good list is in use."
            return
        if len(rows) * 2 < len(before):
            self.note = (
                "The latest list had lost most of its accounts, so the last good one is in use."
            )
            return
        self.adopt(text)
        self.data["text"] = text
        gone = len(before - set(rows))
        self.note = "Your list is up to date."
        if gone:
            self.note += f" {gone} {'account has' if gone == 1 else 'accounts have'} come off it."
        with suppress(OSError, ValueError):
            latest = fetch(VERSION).strip()
            if re.fullmatch(r"\d+(\.\d+){1,3}", latest) and numbers(latest) > numbers(__version__):
                self.newer = latest

    def new(self):
        seen = set(self.data["seen"] or ())
        return [
            {
                "handle": handle,
                "name": row["name"],
                "reason": row["reason"],
                "since": row["since"],
                "source": row["source"],
            }
            for handle, row in ledger.LISTED.items()
            if handle not in seen and not ledger.MINE.added(handle)
        ]

    def shown(self):
        self.data["seen"] = sorted(set(self.data["seen"] or ()) | set(ledger.LISTED))
        self.save()

    def snapshot(self):
        return {"note": self.note, "newer": self.newer, "new": self.new()}


def upgrade_app():
    print("Installing the new version...", flush=True)
    command = [sys.executable, "-m", "pip", "install", "--upgrade", "--disable-pip-version-check"]
    return subprocess.run([*command, package()]).returncode == 0
