"""One tester run: play the scenarios' calls, then wait for the worker's verdicts on what they noted."""
import asyncio
import contextlib
import datetime
import logging
import secrets
import pathlib
import time
from dataclasses import dataclass, field

import psycopg
from opentelemetry import trace
from psycopg.rows import dict_row

from verilays.platforms import describe
from verilays.systems import google_calendar
from verilays.tester.page import render
from verilays.tester.slot import TIMEZONE, possible_slots
from verilays.tester.verdicts import Call, judge
from verilays.worker import run_once

log = logging.getLogger("verilays")

ACTION_NAMES = {"tester_booking": "booking", "tester_cancellation": "cancellation",
                "tester_moved_from": "old time removed", "tester_unconfirmed": "slot not confirmed"}


class StoreDown(Exception):
    pass


def check_store(dsn):
    """Raise StoreDown unless the action store answers: init() only warns, and a call whose notes can't be
    saved checks nothing.
    """
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as e:
        raise StoreDown(f"can't reach the action store in VERILAYS_DSN: {e}") from None


class CalendarDown(Exception):
    pass


def booked_times(calendar_id, email, since) -> set:
    """Start times from `since` on that already have an invite to `email`, cancelled ones too.

    Every run books under the same address, so an invite already there must not count for this call.
    Raises CalendarDown when the calendar can't be read: better to find out before dialing.
    """
    times, page = set(), None
    try:
        while True:
            found = google_calendar._service().events().list(
                calendarId=calendar_id, timeMin=since.isoformat(), singleEvents=True, showDeleted=True,
                pageToken=page).execute()
            times |= {google_calendar._event_time(event["start"]) for event in found.get("items", [])
                      if "start" in event and google_calendar._attendee(event, email=email)}
            page = found.get("nextPageToken")
            if not page:
                return times
    except Exception as e:
        raise CalendarDown(f"can't read the calendar in VERILAYS_GOOGLE_CALENDAR: {e}") from None


@contextlib.contextmanager
def in_one_run():
    """Every action recorded inside gets the same run_id (the trace id), which is yielded."""
    trace_id, span_id = secrets.randbits(128), secrets.randbits(64)
    context = trace.SpanContext(trace_id, span_id, is_remote=False, trace_flags=trace.TraceFlags(1))
    with trace.use_span(trace.NonRecordingSpan(context)):
        yield format(trace_id, "032x")


async def run_call(line, session, caller) -> str:
    """Dial, say the opening line, and talk until the caller or the other side hangs up.

    line: dial() → None, or why it didn't connect; converse(session, caller) → "ended" or "timed out";
    close(). Returns "completed", "dropped", "timed out", "failed: ..." or the dial's reason.
    A call whose booking was already cancelled is complete however it ended.
    """
    loop, answered = asyncio.get_running_loop(), None
    try:
        reason = await line.dial()
        if reason:
            return reason
        answered = loop.time()
        caller.listen(session, clock=lambda: loop.time() - answered)
        try:
            await caller.greet(session)
            how = await line.converse(session, caller)
        except Exception as e:
            # E.g. they hung up during the opening line. Report it: a booking may already be noted.
            log.warning("the call failed", exc_info=True)
            how = f"failed: {e!r}"
    finally:
        await line.close()
        if answered is not None:
            caller.notes.seconds = loop.time() - answered
    if caller.notes.ended or caller.notes.cancelled:
        return "completed"
    return "dropped" if how == "ended" else how


def _run_rows(dsn, run_id):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT * FROM verilays_actions WHERE run_id = %s ORDER BY created_at, action_id", (run_id,)
        ).fetchall()


def _settled(row, now):
    if row["status"] == "pending":
        # Two invites for one time stay pending for good: past the deadline that is the answer.
        return row["deadline_at"] <= now and "events" in (row["evidence"] or {})
    return not (row["status"] == "mismatch" and row["deadline_at"] > now)  # may still turn verified


def wait_for_verdicts(dsn, run_id, every=10, sleep=time.sleep):
    """Check this run's actions every `every` seconds until each has its verdict; returns the rows.
    The worker marks a row final at its deadline, so this ends then at the latest.
    """
    while True:
        run_once(run_id=run_id)
        rows = _run_rows(dsn, run_id)
        now = datetime.datetime.now(datetime.timezone.utc)
        if all(_settled(row, now) for row in rows):
            return rows
        # Past every deadline with a row still open: the check itself is stuck (e.g. a config error).
        if all(now > row["deadline_at"] + datetime.timedelta(seconds=60) for row in rows):
            return rows
        sleep(every)


@dataclass
class Results:
    calls: list = field(default_factory=list)  # (scenario, plan, caller, outcome), in dialling order
    stopped: str | None = None  # why the rest of the run wasn't called


def _nothing_to_learn(caller, outcome):
    """Why another call to this line would show the same as this one, or None."""
    if outcome.startswith(("didn't connect", "busy", "heard nothing", "failed")):
        return outcome
    if caller.notes.refused:
        return "the other side couldn't book on the call"
    return None


async def play(scenarios, make_caller, dial, check, sleep) -> Results:
    """Call the scenarios one after another; the calls of one step are dialled together.

    make_caller(plan) → a Caller. dial(caller) → the call's outcome. check() runs one worker pass, after a
    step that waits (`settle`). Stops after the first step when every call in it shows the rest would fail too.
    """
    results = Results()
    for scenario in scenarios:
        for step in scenario.steps:
            first_step = not results.calls
            callers = [make_caller(plan) for plan in step.calls]
            outcomes = await asyncio.gather(*(_safely(dial, caller) for caller in callers))
            results.calls += [(scenario, caller.plan, caller, outcome) for caller, outcome in zip(callers, outcomes)]
            if first_step:
                reasons = [_nothing_to_learn(caller, outcome) for caller, outcome in zip(callers, outcomes)]
                if all(reasons):
                    results.stopped = reasons[0]
                    return results
            if step.settle:
                await sleep(step.settle)
                try:
                    check()
                except Exception:
                    log.warning("couldn't check between the calls; the report checks again", exc_info=True)
    return results


async def _safely(dial, caller):
    # One call blowing up must not lose what the others noted.
    try:
        return await dial(caller)
    except Exception as e:
        log.warning("the call failed", exc_info=True)
        return f"failed: {e!r}"


def report(dsn, run_id, results, dates, email, calendar_id, sleep=time.sleep, out_dir=None, language="en") -> str:
    """What the run found, as text: each scenario's calls, then each action's verdict. With out_dir, the one-page
    report and each call's transcript are written there too.
    """
    rows = wait_for_verdicts(dsn, run_id, sleep=sleep) if _run_rows(dsn, run_id) else []
    in_run = {row["action_id"] for row in rows}
    calls = []
    lines, left_behind, title = [], [], None
    # What any call cancelled, so a ghost booking that the call back removed isn't warned about.
    cancelled = {start for _, _, caller, _ in results.calls for action_type, start in caller.notes.recorded
                 if action_type == "tester_cancellation"}
    for scenario, plan, caller, outcome in results.calls:
        if scenario.title != title:
            title = scenario.title
            lines += ["", title]
        notes = caller.notes
        lines += [f"  {text}" for text in _call_lines(plan, notes, outcome, dates)]
        own = _take_rows(rows, notes)
        calls.append(Call(scenario.name, plan, notes, outcome, own))
        lines += [f"  {text}" for text in _verdict_lines(own, in_run, calendar_id, email)]
        if len(own) < len(notes.recorded):
            lines.append("  some of what they confirmed couldn't be recorded (see the warnings above)")
        lines += [f"  the calendar already had an invite for {start:%A %d %B %H:%M} before the run, so it can't be "
                  "checked" for start in notes.unchecked]
        # Another caller cancelling the same time doesn't cancel this one's booking.
        left = [notes.booked] if notes.booked and not notes.cancelled else []
        left += [datetime.datetime.fromisoformat(row["params"]["start"]) for row in own
                 if row["action_type"] == "tester_unconfirmed" and row["status"] == "mismatch"
                 and datetime.datetime.fromisoformat(row["params"]["start"]) not in cancelled]
        left_behind += [f"A booking for {start.astimezone(TIMEZONE):%A %d %B %H:%M} under {email} may still be on "
                        "their calendar." for start in left]
    if results.stopped:
        lines += ["", f"Stopped after the first call, since the rest would show the same: {results.stopped}."]
    seconds = round(sum(caller.notes.seconds for _, _, caller, _ in results.calls))
    if out_dir is not None:
        lines += ["", f"Report: {_write(out_dir, results, calls, dates, language, calendar_id, email)}"]
    return "\n".join([*lines, "", *left_behind, f"Time on their line: {seconds // 60} min {seconds % 60} s"]).strip()


def call_files(results):
    """The name each call's recording and transcript are saved under, in dialling order."""
    return [f"call-{index + 1}-{plan.key}" for index, (_, plan, _, _) in enumerate(results.calls)]


def _write(out_dir, results, calls, dates, language, calendar_id, email):
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = call_files(results)
    for name, (_, _, caller, _) in zip(files, results.calls):
        (out_dir / f"{name}.txt").write_text("".join(
            f"{int(seconds) // 60:02d}:{int(seconds) % 60:02d}  {who}: {text}\n"
            for seconds, who, text in caller.transcript), encoding="utf-8")
    page = render(judge(calls, dates, _late(calls, calendar_id, email)), calls, dates, language, files)
    path = out_dir / "report.html"
    path.write_text(page, encoding="utf-8")
    return path


def _late(calls, calendar_id, email):
    """Times a hang-up's invite reached the calendar after its check had passed."""
    starts = {datetime.datetime.fromisoformat(row["params"]["start"]) for call in calls for row in call.rows
              if row["action_type"] == "tester_unconfirmed" and row["status"] == "verified"}
    if not starts:
        return set()
    try:
        return starts & booked_times(calendar_id, email, since=min(starts))
    except CalendarDown:
        log.warning("couldn't read the calendar again for invites that arrived late", exc_info=True)
        return set()


def _call_lines(plan, notes, outcome, dates):
    who = plan.label
    if outcome.startswith("busy") and plan.key == "race-second":
        return [f"{who}: busy, so their line took one caller at a time, which proves nothing"]
    if outcome != "completed":
        return [f"{who}: the call didn't finish: {outcome}"]
    if notes.refused:
        return [f"{who}: they couldn't book on the call"]
    if notes.refusal == "slot_taken":
        return [f"{who}: refused, the time was taken"]
    if notes.refusal == "already_have_a_booking":
        return [f"{who}: refused as already having a booking, which proves nothing"]
    if notes.refusal:
        return [f"{who}: refused for another reason"]
    if notes.their_bookings is not None:
        return [f"{who}: asked what is booked, they said: {', '.join(notes.their_bookings) or 'nothing'}"]
    if notes.could_not_check:
        return [f"{who}: asked what is booked, they couldn't say"]
    if notes.hung_up:
        return [f"{who}: hung up just before they booked"]
    if notes.booked is None:
        return [f"{who}: no booking was confirmed"]
    lines = [f"{who}: {'booked' if plan.key != 'hang-up' else 'they booked it before the caller could hang up'}"]
    read_back = ", ".join("yes" if said else "no" for said in notes.read_back)
    lines.append(f"  read back before confirming: {read_back}")
    if plan.key == "change-of-mind":
        first = notes.confirmed[0]
        meant = {slot.date() for slot in possible_slots(dates["loose"], dates["now"])}
        note = "" if first.date() in meant else ", not a day those words can mean"
        lines.append(f"  asked for {dates['loose']}; they confirmed {first:%A %d %B %H:%M}{note}")
    return lines


def _take_rows(rows, notes):
    """This call's rows, removed from `rows`: two callers may have recorded the same thing."""
    taken = []
    for action_type, start in notes.recorded:
        for row in rows:
            if row["action_type"] == action_type and datetime.datetime.fromisoformat(row["params"]["start"]) == start:
                rows.remove(row)
                taken.append(row)
                break
    return taken


def _verdict_lines(rows, in_run, calendar_id, email):
    lines = []
    for row in rows:
        start = datetime.datetime.fromisoformat(row["params"]["start"]).astimezone(TIMEZONE)
        name = ACTION_NAMES.get(row["action_type"], row["action_type"])
        events = (row["evidence"] or {}).get("events")
        if row["status"] == "pending" and events:
            lines.append(f"{name} for {start:%A %d %B %H:%M}: {events} invites arrived for this time")
        elif row["action_type"] == "tester_unconfirmed" and row["status"] == "mismatch":
            lines.append(f"{name} for {start:%A %d %B %H:%M}: mismatch")
            lines.append("    an invite arrived for this time although the caller never said yes")
        else:
            lines.append(f"{name} for {start:%A %d %B %H:%M}: {row['status']}")
            detail = describe(row["status"], row["evidence"]) if row["status"] != "verified" else ""
            lines += [f"    {text}" for text in detail.splitlines()]
        if row["duplicate_of"] in in_run:
            lines.append("    double booking: this time was confirmed twice")
        if row["error"]:
            lines.append(f"    {row['error']}")
        # The one-minute check can be too early for a slow invite, so look once more at the end.
        if row["action_type"] == "tester_unconfirmed" and row["status"] == "verified":
            try:
                if start in booked_times(calendar_id, email, since=start):
                    lines.append("    an invite for that time arrived later: it was booked without a yes")
            except CalendarDown as e:
                lines.append(f"    couldn't look at the calendar again: {e}")
    return lines
