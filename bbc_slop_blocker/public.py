import csv
import io
import re
from datetime import date
from urllib.parse import urlsplit

FIELDS = ["handle", "name", "group", "level", "reason", "kind", "since", "source"]
HANDLE = re.compile(r"[a-z0-9_.]{1,23}[a-z0-9_]|[a-z0-9_]")
BODIES = {"NEWS SERVICE", "BRAND", "RADIO", "SPORT", "PRODUCTION COMPANY"}
GROUPS = {"news", "other"}
LEVELS = {"full", "optional"}
START = date(2027, 1, 1)
LONGEST = 300
BIGGEST = 2_000_000


class Unreadable(ValueError):
    pass


def is_person(row):
    return row["kind"] not in BODIES or row["group"] not in GROUPS


def problem(row):
    if not HANDLE.fullmatch(row["handle"]):
        return "The handle is not a TikTok handle."
    if any(len(v) > LONGEST or not v.isprintable() for v in row.values()):
        return "A field is too long or holds hidden characters."
    if row["level"] not in LEVELS or not row["kind"] or not row["group"]:
        return "The group, level or kind is missing."
    if not row["reason"].strip():
        return "It needs a reason."
    if not is_person(row):
        return ""
    try:
        since = date.fromisoformat(row["since"])
    except ValueError:
        return "A person needs the date they took BBC money, such as 2027-01-31."
    if since < START:
        return "A person only counts from 1 January 2027."
    link = urlsplit(row["source"])
    if link.scheme != "https" or "." not in link.netloc:
        return "A person needs a link to the source."
    return ""


def read(text):
    if len(text) > BIGGEST:
        raise Unreadable("The list is far too big.")
    table = csv.DictReader(io.StringIO(text.removeprefix("\ufeff")))
    if table.fieldnames != FIELDS:
        raise Unreadable("The list has the wrong columns.")
    good, bad = {}, []
    try:
        for row in table:
            if None in row or None in row.values():
                bad.append(str(row.get("handle")))
            elif row["handle"] in good or problem(row):
                bad.append(row["handle"])
            else:
                good[row["handle"]] = row
    except csv.Error as exc:
        raise Unreadable("The list is damaged.") from exc
    if not good:
        raise Unreadable("The list is empty.")
    return good, bad


def write(rows):
    out = io.StringIO()
    table = csv.DictWriter(out, FIELDS, restval="", extrasaction="ignore", lineterminator="\n")
    table.writeheader()
    table.writerows(sorted(rows, key=lambda row: row["handle"]))
    return out.getvalue()
