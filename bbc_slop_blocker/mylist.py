import copy
import json
import os
from contextlib import suppress
from pathlib import Path

NAME = "my_list.json"
KINDS = {
    "news": "BBC News",
    "brands": "BBC Channels and Brands",
    "presenters": "BBC Rich List",
    "other": "Everyone else",
}
TABLE = {
    "NEWS SERVICE": "news",
    "BRAND": "brands",
    "RADIO": "brands",
    "SPORT": "brands",
    "PRODUCTION COMPANY": "brands",
    "PRESENTER": "presenters",
}
LEVELS = ("full", "optional")
UNDOS = 50
EMPTY = {"added": {}, "removed": [], "changed": {}}


class MyList:
    def __init__(self):
        self.path = None
        self.clear()

    def clear(self):
        self.path, self.data, self.past = None, copy.deepcopy(EMPTY), []

    def open(self, directory):
        self.clear()
        self.path = Path(directory) / NAME
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("added"), dict)
                or not isinstance(data.get("changed"), dict)
                or not isinstance(data.get("removed"), list)
            ):
                raise ValueError(f"{NAME} is damaged")
            self.data = {key: data[key] for key in EMPTY}

    def write(self):
        if self.path:
            spare = self.path.with_suffix(".tmp")
            spare.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(spare, self.path)

    def edit(self, change):
        before = copy.deepcopy(self.data)
        change(self.data)
        if self.data == before:
            return False
        try:
            self.write()
        except OSError:
            self.data = before
            raise
        self.past = [*self.past, before][-UNDOS:]
        return True

    def undo(self):
        if not self.past:
            return False
        now, self.data = self.data, self.past[-1]
        try:
            self.write()
        except OSError:
            self.data = now
            raise
        self.past.pop()
        return True

    def removed(self, handle):
        return handle.lower() in self.data["removed"]

    def added(self, handle):
        return handle.lower() in self.data["added"] and not self.removed(handle)

    def entry(self, handle):
        handle = handle.lower()
        return {
            **self.data["added"].get(handle, {}),
            **self.data["changed"].get(handle, {}),
        }

    def learn(self, handle, name):
        entry = self.data["added"].get(handle.lower())
        if entry is not None and name and not entry.get("name"):
            entry["name"] = name
            with suppress(OSError):
                self.write()


MINE = MyList()
