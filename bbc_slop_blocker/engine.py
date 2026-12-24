import asyncio
import re
import sqlite3
from collections import Counter, deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from . import ledger as log
from .dashboard import Progress, sections
from .ledger import BLOCK, UNDO, Fatal, Halt, Limit, Skip, Stopped
from .mylist import KINDS


async def recover(db, owner, site, confirm, emit):
    previous, pending = log.interrupted(db, owner)
    if not previous:
        return
    for item in pending:
        handle = item["locator"]
        label(site, handle, "checking")
        await emit(f"Checking interrupted action on @{handle}.")
        attempt = 0
        while True:
            attempt += 1
            try:
                fresh = await site.load(handle)
                if fresh.uid != item["observed_native_id"]:
                    raise Halt("The interrupted action points to a different ID. Keeping it open.")
                actual, _ = await site.control(fresh)
                break
            except Skip:
                actual = False
                break
            except Limit:
                if attempt >= TRIES:
                    raise
            except (Halt, BrowserError) as exc:
                if ends_run(exc) or attempt >= RECHECKS:
                    raise
                await emit(f"Reading @{handle} again · {reason(exc)}")
        claim = True
        if item["operation_key"] == BLOCK and actual:
            claim = await confirm(handle)
            if claim is None:
                raise Stopped("Recovery postponed. No additional changes.")
        log.resolve(db, item["action_key"], actual, attributed=claim)
        label(site, handle, "blocked" if actual else "unblocked")
        await emit(
            f"Recovered @{handle} · {'blocked' if actual else 'clear'}"
            + (" · kept protected" if not claim else "")
        )
    log.finish(db, previous, "PARTIAL")


async def review_first_test(db, secret, site, op, emit, confirm, approve):
    owner = log.bind(db, secret, site.actor, preview=True)
    if owner is not None:
        _, pending = log.interrupted(db, owner)
        if any(item["locator"] != "bbc" for item in pending):
            raise Halt("Another profile needs recovery. Reopen its original scope first.")
        await recover(db, owner, site, confirm, emit)
    work = log.targets(db, owner, op, "first")
    if not work:
        return None
    if len(work) != 1 or work[0]["locator"] != "bbc" or work[0]["subject_code"] != "BBC":
        raise Halt("The first test is restricted to @bbc.")
    await emit("Checking @bbc before any change.")
    seen = await site.load("bbc")
    log.validate_target(db, work[0], seen, site.actor, op, preview=True)
    if not seen.badge or log.normal(seen.name) != "bbc":
        raise Halt("The verified BBC identity could not be confirmed.")
    before, _ = await site.control(seen)
    if before != (op == BLOCK) and (
        approve is None or await approve(site.actor.handle, op) is not True
    ):
        raise Stopped("No change approved. Your block list was left alone.")
    return seen, before


MAX_TABS = 20
RECHECKS = 3
TRIES = 2
STREAK = 5
WAITS = (60, 180, 600)
PATIENCE = 90
BREATHER = 10
OFFLINE = re.compile(r"net::ERR_(INTERNET|NAME|NETWORK|CONNECTION|ADDRESS|PROXY|TIMED_OUT)")
REFUSALS = 3
LATER = "Stopped here. The rest are left for your next run."
CALM = 20


class Tuner:
    FIRST, STEP, LEAST, MOST = 5, 2, 3, 5
    GAP, LEAST_GAP = 1.0, 0.5
    WINDOW = 15

    def __init__(self, clock):
        self.clock = clock
        self.width = self.FIRST
        self.gap = self.GAP
        self.best = (0.0, self.FIRST)
        self.climbing = True
        self.wait_until = 0.0
        self.restart()

    def restart(self):
        self.began, self.done = self.clock(), 0

    def finished(self):
        self.done += 1

    def limit(self, width, seconds=180):
        self.width = max(1, width)
        self.best = (0.0, self.width)
        self.wait_until = self.clock() + seconds
        self.climbing = True
        self.restart()

    def step(self):
        now, before = self.clock(), self.width
        spent = now - self.began
        if spent < self.WINDOW or self.done < max(8, self.width):
            return None
        rate = 60 * self.done / spent
        self.restart()
        if self.wait_until and now >= self.wait_until:
            self.wait_until, self.best = 0.0, (0.0, self.width)
        if rate > self.best[0] * 1.07:
            self.best = (rate, self.width)
            self.gap = max(self.LEAST_GAP, self.gap * 0.8)
            if self.climbing and now >= self.wait_until:
                self.width = min(self.MOST, self.width + self.STEP)
                self.climbing = self.width > before
        elif self.climbing and self.width != self.best[1]:
            self.width, self.climbing = self.best[1], False
        elif not self.climbing and rate < self.best[0] * 0.6 and self.width > self.LEAST:
            self.width -= self.STEP
            self.best = (rate, self.width)
        return f"{rate:.0f} profiles a minute on {tabs_text(before)}" + (
            f" · now {tabs_text(self.width)}" if self.width != before else ""
        )


def tabs_text(count):
    return f"{count} tab" + ("" if count == 1 else "s")


async def shut(tab):
    with suppress(BrowserError, asyncio.TimeoutError):
        await asyncio.wait_for(tab.close_tab(), 10)


async def within(tab, work, seconds=None):
    seconds = seconds or PATIENCE
    clock = getattr(tab, "now", None) or asyncio.get_running_loop().time
    waiting = getattr(getattr(tab, "gate", None), "queue", ())
    task, began = asyncio.ensure_future(work), clock()
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=1)
            if not task.done() and tab not in waiting and clock() - began > seconds:
                raise Halt("The page stopped responding.")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def tabs(site, size):
    await site.check_original()
    opened = await asyncio.gather(*(site.new_tab() for _ in range(size)), return_exceptions=True)
    extras = [child for child in opened if not isinstance(child, BaseException)]
    try:
        if not extras:
            raise Halt("The browser could not open a TikTok tab.")
        site.working = extras
        yield extras
    finally:
        await asyncio.gather(*(shut(tab) for tab in extras))


def reason(exc):
    if isinstance(exc, (Halt, Skip)):
        return str(exc)
    if isinstance(exc, sqlite3.Error):
        return f"Ledger check failed ({getattr(exc, 'sqlite_errorname', 'SQLite')})."
    if offline(exc):
        return "The internet connection dropped."
    if isinstance(exc, BrowserTimeout):
        return "The page took too long."
    if isinstance(exc, BrowserError):
        return "The tab closed or stopped working."
    return f"Something unexpected went wrong ({type(exc).__name__})."


def offline(exc):
    return isinstance(exc, BrowserError) and bool(OFFLINE.search(str(exc)))


def ends_run(exc):
    return isinstance(exc, (Fatal, Stopped, sqlite3.Error)) and not isinstance(
        exc, sqlite3.IntegrityError
    )


@dataclass
class Candidate:
    tab: object
    target: sqlite3.Row
    seen: log.Profile
    before: bool
    button: object


def label(tab, handle, state, note=""):
    tab.shown = (handle, state, note)


async def perform(
    db,
    secret,
    site,
    op,
    scope,
    emit,
    confirm,
    approve=None,
    *,
    batch_size=None,
    start_at=None,
    meter=None,
    pace=0.0,
    optional=True,
    skip_done=False,
    only=None,
    hold=None,
):
    if op not in (BLOCK, UNDO) or scope not in log.SCOPES:
        raise Halt("Unknown operation or profile selection.")
    tuner = None
    if batch_size is None:
        tuner = Tuner(asyncio.get_running_loop().time)
        batch_size, pace = tuner.width, pace or tuner.GAP
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_TABS:
        raise Halt("Choose between 1 and 20 tabs.")
    if type(pace) not in (int, float) or not 0 <= pace <= 60:
        raise Halt("Choose a pace between 0 and 60 seconds.")
    if start_at is not None and (
        scope != "all" or op != BLOCK or not isinstance(start_at, str) or not start_at
    ):
        raise Halt("Choose a starting profile only for a full catalogue block.")
    actor = site.actor
    reviewed = None
    if scope == "first":
        async with tabs(site, 1) as preview:
            label(preview[0], "bbc", "opening")
            reviewed = await review_first_test(db, secret, preview[0], op, emit, confirm, approve)
        if reviewed is None:
            await emit(
                "No @bbc block saved by this shell." if op == UNDO else "No eligible @bbc entry."
            )
            return {"status": "COMPLETE", "changed_count": 0, "requested": 0}
    if scope == "all":

        async def confirm(handle):
            return True

    owner = log.bind(db, secret, actor)
    resumed, rechecks = None, {}
    if scope == "all" and op == BLOCK:
        resumed, rechecks = log.resumable(db, owner)
    if scope != "first" and not resumed and log.interrupted(db, owner)[0]:
        async with tabs(site, 1) as recovery:
            await recover(db, owner, recovery[0], confirm, emit)
    work = log.targets(db, owner, op, scope)
    if only is not None:
        only = {handle.lower() for handle in only}
        work = [row for row in work if row["locator"].lower() in only]
    if op == BLOCK and scope == "all":
        work = [row for row in work if optional or not log.optional(row)]
    if scope == "all" and start_at is None:
        kinds, places = sections(work), list(KINDS)
        work.sort(key=lambda row: (places.index(kinds[row["target_uid"]]), log.optional(row)))
    if start_at is not None:
        offsets = [i for i, row in enumerate(work) if row["locator"] == start_at]
        if len(offsets) != 1:
            raise Halt("The selected starting profile is unavailable. Check the list.")
        pos = offsets[0]
        await emit(
            f"Starting at @{start_at} · profile {pos + 1} of {len(work)}. "
            f"Checking the remaining {len(work) - pos} profiles only."
        )
        work = work[pos:]
    if op == BLOCK and skip_done:
        done = log.settled(db, owner)
        left = [row for row in work if row["target_uid"] not in done]
        if len(left) < len(work):
            await emit(
                f"Leaving out {len(work) - len(left)} profiles already blocked on this account."
            )
        work = left
    later = []
    if resumed:
        tried = log.tried(db, resumed)
        later = [r for r in work if r["target_uid"] in tried - set(rechecks)]
        work = [r for r in work if r["target_uid"] not in tried]
        work += [row for row, _ in rechecks.values()]
    meter = meter or Progress()
    again = later + [row for row, _ in rechecks.values()]
    meter.plan(work + later, op, batch_size, again)
    run = resumed or log.start(db, owner, op)
    earlier, finished = log.counts(db, run), []
    total = len(work) + len(later)
    order = {row["target_uid"]: i for i, row in enumerate(work + later, 1)}
    queue, retry = deque(work), []
    attempts, looks = Counter(), Counter()
    skipped = failed = streak = holds = strikes = calm = busy = changing = 0
    width = batch_size
    error = ""
    lost = False
    status = "COMPLETE"
    clear = asyncio.Event()
    clear.set()
    endings = []
    refused = 0

    async def rest(seconds):
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            await site.ready()
            await asyncio.sleep(min(0.25, left))

    class Turns:
        def __init__(self):
            self.lock = asyncio.Lock()
            self.due = 0.0

        async def take(self):
            nonlocal busy
            clock = asyncio.get_running_loop().time
            while True:
                await clear.wait()
                async with self.lock:
                    await rest(self.due - clock())
                    if endings:
                        return False
                    if clear.is_set():
                        self.due = clock() + pace
                        busy += 1
                        return True

    def parked():
        return len(getattr(getattr(site, "gate", None), "queue", ()))

    def opened():
        return getattr(getattr(site, "gate", None), "opened", ())

    async def undocked(tab):
        if tab in opened():
            label(tab, tab.shown[0], "yours")
        while not endings and tab in opened():
            await rest(0.25)

    loads, clicks = Turns(), Turns()

    async def pause(why, era, *, slow=False):
        nonlocal holds, strikes, calm, width, pace, streak
        if era != holds:
            return
        holds += 1
        if not slow:
            strikes = 1 if calm >= CALM else strikes + 1
            calm = 0
        clear.clear()
        await emit(f"Slowing down · {why}")
        while busy > parked():
            await asyncio.sleep(0.05)
        if not slow and (hold is None or strikes > len(WAITS)):
            raise Limit(f"{why} {LATER}")
        width = max(1 if strikes > 1 else 2, width // 2)
        pace = min(2 * (tuner.gap if tuner else pace), 8)
        if tuner:
            tuner.limit(width, 180 if strikes > 1 else 60)
            tuner.gap = pace
        seconds = BREATHER if slow else WAITS[strikes - 1]
        await emit(f"Waiting {seconds} seconds before carrying on.")
        if slow:
            await rest(seconds)
        elif not await hold(why, seconds):
            raise Stopped(f"{why} {LATER}")
        streak = 0
        await emit(f"Carrying on with {tabs_text(width)}, more slowly.")
        cause = "Several pages were slow" if slow else "TikTok refused a page"
        if "connection" in why:
            cause = "The internet connection dropped"
        meter.why = f"{cause}, so {tabs_text(width)} for now. More are tried in a minute or so."
        clear.set()

    def turned_away(problem):
        nonlocal refused
        refused += 1
        if refused >= REFUSALS:
            raise Limit(
                f"TikTok refused {refused} profiles in a row, so it is turning this account "
                f"away for now, not just one window. {problem} {LATER}"
            )

    async def react(problem, era):
        if streak >= STREAK and not offline(problem):
            await pause(f"{streak} profiles in a row had a problem.", era, slow=True)
        elif problem and offline(problem):
            await pause("The internet connection dropped.", era)

    async def give_back(target, exc, tab, era):
        nonlocal failed, streak
        if scope == "first":
            raise exc
        uid, handle = target["target_uid"], target["locator"]
        attempts[uid] += 1
        streak += era == holds and not isinstance(exc, Limit)
        if attempts[uid] < TRIES + 2 * offline(exc):
            retry.append(target)
            meter.update(target, "pending", reason(exc))
            label(tab, handle, "retry", reason(exc))
            await emit(f"Problem with @{handle} · {reason(exc)} Trying again at the end.")
        else:
            failed += 1
            meter.update(target, "failed", reason(exc))
            label(tab, handle, "failed", reason(exc))
            await emit(f"Gave up on @{handle} · {reason(exc)}")

    async def prepare(tab, target):
        nonlocal skipped, streak
        known = rechecks.get(target["target_uid"])
        handle = target["locator"]
        original = target
        meter.update(target, "working")
        label(tab, handle, "opening")
        began = asyncio.get_running_loop().time()
        tab.trusted = False
        tab.quick = op == BLOCK
        await emit(f"{order[target['target_uid']]}/{total}   Checking @{handle}")
        try:
            if op == BLOCK and not known and log.MINE.removed(handle):
                raise Skip("You took it off your list.")
            seen = await tab.load(handle)
            loaded = asyncio.get_running_loop().time()
            if tab.actor != actor or (reviewed and seen != reviewed[0]):
                raise Halt("Profile changed during review. No action sent.")
            target = log.validate_target(db, target, seen, actor, op)
            if target is None:
                raise Skip("No eligible directory revision.")
            tab.trusted = log.listed(handle)
            log.MINE.learn(handle, seen.name)
            before, button = await tab.control(seen)
            if reviewed and before != reviewed[1] and not known:
                raise Halt("Block status changed during review. No action sent.")
        except Skip as exc:
            if known:
                log.resolve(db, known[1]["action_key"], False)
                del rechecks[original["target_uid"]]
            skipped += 1
            streak = 0
            meter.update(original, "skipped", str(exc))
            label(tab, handle, "skipped", str(exc))
            await emit(f"Skipped @{handle} · {exc}")
            return None
        meter.update(target, "ready")
        label(tab, handle, "ready")
        tab.spent = (loaded - began, asyncio.get_running_loop().time() - loaded)
        return Candidate(tab, target, seen, before, button)

    async def inspect(tab, target, era):
        nonlocal streak, calm
        try:
            candidate = await within(tab, prepare(tab, target))
            seen = candidate and candidate.seen
            fresh = candidate and target["target_uid"] not in rechecks
            if fresh and candidate.before == (op == BLOCK):
                log.reserve(db, run, owner, op, candidate.target, seen, candidate.before)
        except Exception as exc:
            if ends_run(exc):
                raise
            await give_back(target, exc, tab, era)
            return None, exc
        if candidate and (known := rechecks.get(target["target_uid"])):
            if candidate.seen.uid != known[1]["observed_native_id"]:
                exc = Halt("The profile now points to a different ID.")
                await give_back(target, exc, tab, era)
                return None, exc
            del rechecks[target["target_uid"]]
            await settle_known(candidate, known[1])
            return None, None
        if candidate is None or candidate.before != (op == BLOCK):
            return candidate, None
        streak = 0
        calm += 1
        meter.update(candidate.target, "already")
        label(tab, seen.handle, "already")
        await emit(f"Already {'blocked' if candidate.before else 'clear'} · @{seen.handle}")
        return None, None

    async def settle_known(candidate, item):
        nonlocal streak, calm, failed
        tab, handle, target = candidate.tab, candidate.seen.handle, candidate.target
        done = candidate.before == (op == BLOCK)
        ours = item["sent"] or op == UNDO or not done
        log.resolve(db, item["action_key"], candidate.before, attributed=ours)
        streak = 0
        calm += 1
        uid = target["target_uid"]
        attempts[uid] += 1
        if done:
            meter.update(target, "changed" if ours else "already")
            label(tab, handle, "blocked" if op == BLOCK else "unblocked")
            await emit(f"Confirmed {'block' if op == BLOCK else 'undo'} · @{handle} · found done")
        elif attempts[uid] < TRIES:
            later.append(target)
            meter.update(target, "pending", "TikTok did not make the change.")
            label(tab, handle, "retry")
            await emit(f"No change made on @{handle} yet. Trying it once more.")
        else:
            failed += 1
            meter.update(target, "failed", "TikTok did not make the change.")
            label(tab, handle, "failed")
            await emit(f"Gave up on @{handle} · TikTok did not make the change.")

    def look_again(target, seen, key, sent, why):
        nonlocal failed
        uid = target["target_uid"]
        looks[uid] += 1
        rechecks[uid] = (
            target,
            {"action_key": key, "observed_native_id": seen.uid, "sent": sent},
        )
        if looks[uid] < RECHECKS:
            retry.append(target)
            meter.update(target, "pending", why)

    async def change(candidate, era):
        nonlocal streak, calm
        tab, seen, target = candidate.tab, candidate.seen, candidate.target
        await tab.ready()
        meter.update(target, "working")
        label(tab, seen.handle, "blocking" if op == BLOCK else "unblocking")
        try:
            before, button = candidate.before, candidate.button
            if not tab.trusted:
                before, button = await within(tab, tab.control(seen))
            if before != candidate.before:
                raise Halt("Block status changed while the other profiles opened.")
            key = log.reserve(db, run, owner, op, target, seen, before)
        except Exception as exc:
            if ends_run(exc):
                raise
            await give_back(target, exc, tab, era)
            return exc
        began = asyncio.get_running_loop().time()
        try:
            after = await within(tab, tab.apply(seen, op == BLOCK, button))
            if after != (op == BLOCK):
                raise Halt("Unconfirmed change.")
            log.resolve(db, key, after)
        except BaseException as exc:
            log.resolve(db, key, None)
            meter.update(target, "uncertain", reason(exc))
            if not isinstance(exc, Exception) or ends_run(exc):
                raise
            streak += era == holds and not isinstance(exc, Limit)
            label(tab, seen.handle, "unconfirmed", reason(exc))
            look_again(target, seen, key, getattr(tab, "sent", True), reason(exc))
            await emit(
                f"Not confirmed yet · @{seen.handle} · {reason(exc)} Back to the end of the queue."
            )
            return exc
        streak = 0
        calm += 1
        meter.update(target, "changed")
        label(tab, seen.handle, "blocked" if after else "unblocked")
        spent = asyncio.get_running_loop().time() - began
        await emit(
            f"Confirmed {'block' if after else 'undo'} · @{seen.handle} · "
            "open {:.1f}s, menu {:.1f}s, ".format(*tab.spent)
            + f"block {spent:.1f}s · {getattr(tab, 'evidence', '')}"
            + (f" · {why}" if after and (why := log.reason_for(seen.handle)) else "")
        )
        return None

    async def one(tab, target):
        nonlocal busy, changing
        era = holds
        try:
            candidate, problem = await inspect(tab, target, era)
        finally:
            busy -= 1
        if candidate is None:
            if tuner and not problem:
                tuner.finished()
            return problem, era
        if not await clicks.take():
            return None, era
        era = holds
        changing += 1
        try:
            problem = await change(candidate, era)
            if tuner and not problem:
                tuner.finished()
            return problem, era
        finally:
            busy -= 1
            changing -= 1

    async def renew(pages, place):
        shown = None
        if place < len(pages):
            shown = getattr(pages[place], "shown", None)
            await shut(pages[place])
        for _ in range(3):
            try:
                tab = await asyncio.wait_for(site.new_tab(), 20)
            except (BrowserError, asyncio.TimeoutError):
                await rest(1)
                continue
            if place < len(pages):
                pages[place] = tab
            else:
                pages.append(tab)
            if shown:
                tab.shown = shown
            return True
        await emit("The browser could not open another tab. Carrying on with the others.")
        return False

    async def worker(place, pages):
        nonlocal refused
        try:
            while place < width and queue:
                await undocked(pages[place])
                if not await loads.take():
                    break
                if not queue or place >= width:
                    release()
                    break
                problem, era = await one(pages[place], queue.popleft())
                if not problem:
                    refused = 0
                else:
                    await undocked(pages[place])
                    if isinstance(problem, Limit):
                        turned_away(problem)
                    else:
                        await react(problem, era)
                    if place < width and queue:
                        if not await renew(pages, place):
                            return
            await undocked(pages[place])
            if place >= width and queue:
                label(pages[place], "", "resting")
            await shut(pages[place])
        except Exception as exc:
            endings.append(exc)
            clear.set()
            while changing > parked():
                await asyncio.sleep(0.05)
            site.halt_batch()

    async def crew(pages):
        nonlocal width, pace
        jobs = {place: asyncio.create_task(worker(place, pages)) for place in range(len(pages))}
        try:
            while any(not job.done() for job in jobs.values()):
                await asyncio.wait([job for job in jobs.values() if not job.done()], timeout=0.5)
                if endings or not tuner:
                    continue
                if not clear.is_set() or parked() or opened():
                    tuner.restart()
                    continue
                if note := tuner.step():
                    await emit(note)
                    meter.why = note
                width, pace = tuner.width, tuner.gap
                for place in range(min(width, len(pages) + len(queue))):
                    if not queue:
                        break
                    if place in jobs and not jobs[place].done():
                        continue
                    if not await renew(pages, place):
                        tuner.limit(max(1, place))
                        break
                    jobs[place] = asyncio.create_task(worker(place, pages))
                meter.begin(1, sum(not job.done() for job in jobs.values()))
        except Exception as exc:
            endings.append(exc)
            clear.set()
            site.halt_batch()
        finally:
            await asyncio.gather(*jobs.values(), return_exceptions=True)

    def release():
        nonlocal busy
        busy -= 1

    try:
        if not work:
            await emit(
                "No matching blocks owned by this shell."
                if op == UNDO
                else "No profiles left to block in this selection."
            )
        while queue or retry or later:
            if not queue and retry:
                await emit(f"Second try for {len(retry)} profiles that had a problem.")
                queue.extend(retry)
                retry.clear()
            size = max(1, min(width, len(queue)))
            meter.begin(1, size)
            await emit(
                f"Working through {len(queue)} profiles · {size} {'tab' if size == 1 else 'tabs'} open"
            )
            async with tabs(site, size) as pages:
                await crew(pages)
                if endings:
                    raise next((e for e in endings if not isinstance(e, Stopped)), endings[0])
            if later and not queue and not retry:
                if log.stats(db, run)["unresolved_count"]:
                    failed += len(later)
                    await emit(f"{len(later)} profiles are left for your next run.")
                    break
                log.finish(db, run, "PARTIAL")
                finished.append(run)
                run = log.start(db, owner, op)
                queue.extend(later)
                later.clear()
    except Stopped as exc:
        status, error = "CANCELLED", str(exc)
    except Exception as exc:
        status, error = "FAILED", reason(exc)
        lost = isinstance(exc, Fatal)
    finally:
        summary = log.stats(db, run)
        if not summary["unresolved_count"]:
            if status != "CANCELLED" and (
                skipped
                or failed
                or summary["failed_count"]
                or (error and summary["checked_count"] > 0)
            ):
                status = "PARTIAL"
            log.finish(db, run, status)
    summary = log.stats(db, run)
    for name, before in earlier.items():
        summary[name] += sum(log.counts(db, r)[name] for r in finished) - before
    summary.update(skipped=skipped, failed=failed, requested=total, error=error, lost=lost)
    return summary
