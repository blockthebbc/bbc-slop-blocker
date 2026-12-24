import os
import subprocess
from pathlib import Path

from . import public
from .mylist import KINDS, MINE
from .search import Notice

NAME = "publish_to.txt"
FILE = Path("db") / "bbc_accounts.csv"
FILED = {
    "news": ("NEWS SERVICE", "news"),
    "brands": ("BRAND", "other"),
    "presenters": ("PRESENTER", "people"),
    "other": ("OTHER", "people"),
}
AUTHOR = ("BBC-SLOP-BLOCKER", "noreply@example.invalid")


def checkout():
    if not MINE.path:
        return None
    try:
        text = MINE.path.with_name(NAME).read_text(encoding="utf-8").strip().strip('"')
    except OSError:
        return None
    folder = Path(text).expanduser()
    return folder if text and (folder / FILE).is_file() else None


def git(folder, *words):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(
            ["git", "-C", str(folder), *words],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Notice("Git did not answer. The list was not published.") from exc


def shared(folder):
    return (folder / ".git").exists() and bool(git(folder, "remote").stdout.strip())


def current(folder):
    try:
        return public.read((folder / FILE).read_text(encoding="utf-8"))[0]
    except (OSError, ValueError) as exc:
        raise Notice("The repo's list can't be read. Check db/bbc_accounts.csv.") from exc


def changed(handle, row):
    mine = MINE.data["changed"].get(handle, {})
    row = dict(row)
    if mine.get("kind") in KINDS:
        row["kind"], row["group"] = FILED[mine["kind"]]
    for field in ("level", "reason"):
        row[field] = mine.get(field) or row[field]
    return row


def drafts(rows):
    found = []
    for handle in MINE.data["added"]:
        if handle in rows or MINE.removed(handle):
            continue
        entry = MINE.entry(handle)
        kind, group = FILED[entry.get("kind") or "other"]
        found.append(
            {
                "handle": handle,
                "name": entry.get("name") or "",
                "group": group,
                "level": entry.get("level") or "full",
                "reason": entry.get("reason") or "",
                "kind": kind,
                "since": "",
                "source": "",
            }
        )
    return found


def compare(rows):
    kept = {h: changed(h, row) for h, row in rows.items() if not MINE.removed(h)}
    return kept, {
        "removed": [h for h in rows if h not in kept],
        "altered": [h for h in kept if kept[h] != rows[h]],
    }


def plan():
    folder = checkout()
    if folder is None:
        raise Notice("No repo folder is set up on this computer.")
    if shared(folder) and git(folder, "pull", "--ff-only").returncode:
        raise Notice("Could not fetch the repo's latest version. Check it in git first.")
    rows = current(folder)
    _, changes = compare(rows)
    own = [{**row, "person": public.is_person(row)} for row in drafts(rows)]
    return {"own": own, **changes, "online": shared(folder)}


def publish(picks):
    folder = checkout()
    if folder is None or not isinstance(picks, list):
        raise Notice("No repo folder is set up on this computer.")
    rows = current(folder)
    kept, changes = compare(rows)
    ready = {row["handle"]: row for row in drafts(rows)}
    for pick in picks:
        row = ready.get(pick.get("handle")) if isinstance(pick, dict) else None
        if row is None:
            raise Notice("That account is no longer on your list. Open this again.")
        for field in ("reason", "since", "source"):
            if isinstance(pick.get(field), str):
                row[field] = " ".join(pick[field].split())
        kept[row["handle"]] = row
    for handle, row in kept.items():
        if why := public.problem(row):
            raise Notice(f"@{handle} can't be public yet. {why}")
    if not kept:
        raise Notice("That would leave the public list empty.")
    counts = [
        (len(picks), "added"),
        (len(changes["removed"]), "removed"),
        (len(changes["altered"]), "changed"),
    ]
    summary = ", ".join(f"{n} {what}" for n, what in counts if n)
    online = shared(folder)
    if summary:
        (folder / FILE).write_text(public.write(kept.values()), encoding="utf-8", newline="\n")
    elif not online or not git(folder, "log", "--oneline", "@{u}..").stdout.strip():
        raise Notice("The public list already matches yours.")
    if not online:
        return {"done": f"Saved to {folder / FILE}: {summary}. Upload it to publish."}
    if summary:
        who = ("-c", f"user.name={AUTHOR[0]}", "-c", f"user.email={AUTHOR[1]}")
        commit = git(folder, *who, "commit", "-m", f"List update: {summary}", "--", str(FILE))
        if commit.returncode:
            raise Notice("The file is saved, but git would not commit it.")
    if git(folder, "push").returncode:
        raise Notice("Saved and committed, but the push was refused. Press Publish to try again.")
    return {
        "done": f"Published: {summary or 'your last changes'}. Everyone gets it when they next open the app."
    }
