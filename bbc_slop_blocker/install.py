import json
import os
import shutil
import string
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

NAME = "BBC_SLOP"
SYSTEMS = {"win32": "Windows", "darwin": "macOS"}


class Refused(Exception):
    pass


def system():
    return SYSTEMS.get(sys.platform, "Linux")


def settings_file():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "BBC-SLOP-BLOCKER" / "install.json"


def saved():
    try:
        folder = json.loads(settings_file().read_text(encoding="utf-8"))["folder"]
        return Path(folder)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def places():
    if os.name == "nt":
        roots = [Path(f"{letter}:\\") for letter in string.ascii_uppercase]
        found = [root for root in roots if root.is_dir()]
    else:
        found = [Path.home()]
        user = os.environ.get("USER", "")
        for parent in (f"/media/{user}", f"/run/media/{user}", "/mnt", "/Volumes"):
            with suppress(OSError):
                found += sorted(p for p in Path(parent).iterdir() if p.is_dir())
        found = [p for p in found if os.access(p, os.W_OK)]
        found = [p for i, p in enumerate(found) if i == 0 or p.is_mount()]
    return found


def free(place):
    with suppress(OSError):
        return f"{shutil.disk_usage(place).free / 1e9:.0f} GB free"
    return "size unknown"


def pick(wanted):
    if os.name == "nt" and len(wanted.rstrip(":\\/")) == 1:
        wanted = wanted[0].upper() + ":\\"
    place = Path(wanted).expanduser().absolute()
    if not place.is_dir():
        raise Refused(f"There is no disk or folder called {wanted}.")
    return place


def ask(found):
    held = [p for p in found if (p / NAME / "db" / "ledger.db").is_file()]
    found = held + [p for p in found if p not in held]
    if not found:
        raise Refused("No writable disk was found. Name a folder with --disk.")
    if len(found) == 1 or not sys.stdin.isatty():
        return found[0]
    print("\nWhich disk should it live on?\n")
    for number, place in enumerate(found, 1):
        note = " · your history is already here" if place in held else ""
        print(f"  {number}  {place}  {free(place)}{note}")
    while True:
        answer = input("\nType a number and press Enter [1]: ").strip() or "1"
        if answer.isdecimal() and 1 <= int(answer) <= len(found):
            return found[int(answer) - 1]
        print(f"Choose a number from 1 to {len(found)}.")


def private(folder):
    if folder.exists():
        return
    folder.mkdir(mode=0o700, parents=True)
    if os.name != "nt":
        return
    listing = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True
    )
    owner = listing.stdout.strip().rpartition(",")[2].strip('"')
    rules = [f"*{who}:(OI)(CI)F" for who in (owner, "S-1-5-18", "S-1-5-32-544")]
    done = (
        owner.startswith("S-1-")
        and not subprocess.run(
            ["icacls", str(folder), "/inheritance:r", "/grant:r", *rules], capture_output=True
        ).returncode
    )
    if not done:
        print("Windows would not make the folder private. Other users of this PC can read it.")


def browser():
    if os.name == "nt":
        roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        files = {
            "msedge": Path("Microsoft", "Edge", "Application", "msedge.exe"),
            "chrome": Path("Google", "Chrome", "Application", "chrome.exe"),
        }
        for name, file in files.items():
            if any(root and (Path(root) / file).is_file() for root in roots):
                return name
    elif sys.platform == "darwin":
        apps = {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}
        for name, app in apps.items():
            if Path(f"/Applications/{app}.app").exists():
                return name
    else:
        programs = {"chrome": "/opt/google/chrome/chrome", "msedge": "/opt/microsoft/msedge/msedge"}
        for name, program in programs.items():
            if Path(program).exists():
                return name
    return None


def download(folder):
    print("No Edge or Chrome found. Downloading a browser, about 150 MB.")
    here = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(folder / "browser")}
    command = [sys.executable, "-m", "playwright", "install", "chromium"]
    if subprocess.run(command, env=here).returncode:
        raise Refused("The browser could not be downloaded. Check the connection and try again.")


def shortcut(folder):
    if os.name == "nt":
        file = folder / "START.cmd"
        text = (
            f'@echo off\r\n"{sys.executable}" -m bbc_slop_blocker %*\r\nif errorlevel 1 pause\r\n'
        )
        file.write_bytes(text.encode("mbcs" if sys.platform == "win32" else "utf-8"))
    else:
        file = folder / ("start.command" if sys.platform == "darwin" else "start.sh")
        file.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m bbc_slop_blocker "$@"\n')
        file.chmod(0o755)
    return file


def set_up(disk=None):
    print(f"Setting up BBC-SLOP-BLOCKER on {system()}.")
    folder = (pick(disk) if disk else ask(places())) / NAME
    try:
        folder.mkdir(exist_ok=True)
        private(folder / "db")
        if browser() is None:
            download(folder)
        file = shortcut(folder)
        settings_file().parent.mkdir(parents=True, exist_ok=True)
        settings_file().write_text(json.dumps({"folder": str(folder)}), encoding="utf-8")
    except OSError as exc:
        raise Refused(f"Could not write to {folder} ({exc.strerror}). Try another disk.") from exc
    print(f"Ready in {folder}\nNext time, open {file} or type bbc-slop-blocker.")
    return folder


def prepare(disk=None):
    folder = saved()
    ready = folder and folder.is_dir() and (browser() or (folder / "browser").is_dir())
    if disk or not (ready or os.environ.get("BBC_STATE")):
        folder = set_up(disk)
    if folder and (folder / "browser").is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(folder / "browser"))
    os.environ.setdefault("BBC_BROWSER", browser() or "chromium")
    return folder
