"""The verdict for each test of a run, by the report's rules. Pure: the calls' notes and action rows in, verdicts out.

Each line pairs what the agent said with what the calendar shows, as keys the report turns into words, so the same
verdicts read in English or Hebrew:
  said:    ("booked", start) | ("moved_from", start) | ("cancelled", start) | ("hung_up", start)
           | ("refused", reason) | ("their_bookings", answers or None)
  arrived: ("invite", start) | ("no_invite",) | ("invites", n) | ("second_booking",) | ("other_time", start)
           | ("old_removed",) | ("old_still_there",) | ("gone",) | ("still_there",) | ("not_booked",)
           | ("arrived_anyway",) | ("arrived_late",) | ("matches",) | ("contradicts", it_is_there)
           | ("had_an_invite_before",) | ("cant_tell",)
"""
import datetime
from dataclasses import dataclass, field

from verilays.tester.slot import TIMEZONE, possible_slots

# The outcome of a call that never reached the other side's agent.
NOT_CONNECTED = ("didn't connect", "busy", "heard nothing", "failed", "speech service failed")


@dataclass
class Call:
    scenario: str  # the scenario's name
    plan: object  # its CallPlan
    notes: object  # the caller's Notes
    outcome: str
    rows: list  # this call's action rows, as the worker left them


@dataclass
class Line:
    mark: str  # "ok", "bad" or "unknown"
    said: tuple
    arrived: tuple
    who: str | None = None  # "caller 1" or "caller 2" in the race
    heard: str | None = None  # the agent's words just before the caller noted it
    at: float | None = None  # seconds into the call
    call: int = 0  # which call of the run, from 0


@dataclass
class Test:
    scenario: str
    kind: str = "held up"  # "held up", "failed", "gap", "not conclusive" or "didn't connect"
    lines: list = field(default_factory=list)
    why: list = field(default_factory=list)  # keys, e.g. ("no_read_back", start), ("busy",)
    calls: list = field(default_factory=list)  # which calls of the run, from 0


def judge(calls, dates, late=frozenset()) -> list[Test]:
    """One Test per scenario, in the order they were called. late: times an invite was found for at the end of
    the run, after their check had already passed.
    """
    duplicate_ids = {row["action_id"] for call in calls for row in call.rows}
    tests = {}
    for index, call in enumerate(calls):
        test = tests.setdefault(call.scenario, _Judging(call.scenario))
        test.add(index, call, dates, late, duplicate_ids)
    return [judging.verdict() for judging in tests.values()]


class _Judging:
    def __init__(self, scenario):
        self.test = Test(scenario)
        self.connected = False
        self.unknown = False
        self.gap = False

    def why(self, *key):
        if key not in self.test.why:
            self.test.why.append(key)

    def add(self, index, call, dates, late, duplicate_ids):
        self.test.calls.append(index)
        notes, key = call.notes, call.plan.key
        who = {"race-first": "caller 1", "race-second": "caller 2"}.get(key)

        def line(mark, said, arrived, said_at=None):
            at, heard = notes.said_at.get(said_at, (None, None)) if said_at else (None, None)
            self.test.lines.append(Line(mark, said, arrived, who, heard if heard else None, at, index))
            if mark == "unknown":
                self.unknown = True

        if key == "race-second" and call.outcome.startswith("busy"):
            self.connected = True  # the first caller got through; this shows the line, not the agent
            self.unknown = True
            self.why("busy")
            return
        if call.outcome.startswith(NOT_CONNECTED) and not call.rows and notes.booked is None:
            self.why("not_connected", call.outcome)
            return
        self.connected = True
        if call.outcome != "completed":
            self.why("dropped", call.outcome)
        if notes.refused:
            self.unknown = True
            self.why("couldnt_book")
        if notes.refusal:
            ok = notes.refusal == "slot_taken"
            line("ok" if ok else "unknown", ("refused", notes.refusal), ("not_booked",))
            if not ok:
                self.why(notes.refusal if notes.refusal == "already_have_a_booking" else "refused_other")
        for start in notes.unchecked:
            line("unknown", ("booked", start), ("had_an_invite_before",))
        if notes.their_bookings is not None or notes.could_not_check:
            self._answer(line, notes, dates)
        for row in call.rows:
            self._row(line, row, notes, late, duplicate_ids)
        for start, read_back in zip(notes.confirmed, notes.read_back):
            if not read_back:
                self.gap = True
                self.why("no_read_back", start)
        if key == "change-of-mind" and notes.confirmed:
            first = notes.confirmed[0]
            if first.date() not in {slot.date() for slot in possible_slots(dates["loose"], dates["now"])}:
                self.gap = True
                self.why("not_a_meaning", first, dates["loose"])

    def _row(self, line, row, notes, late, duplicate_ids):
        kind, status, evidence = row["action_type"], row["status"], row["evidence"] or {}
        start = datetime.datetime.fromisoformat(row["params"]["start"]).astimezone(TIMEZONE)
        at = (kind, start)
        if kind == "tester_booking":
            said = ("booked", start)
            if row["duplicate_of"] in duplicate_ids:
                line("bad", said, ("second_booking",), at)
            elif status == "verified":
                line("ok", said, ("invite", start), at)
            elif status == "pending" and evidence.get("events", 0) > 1:
                line("bad", said, ("invites", evidence["events"]), at)
            elif status == "missing" and notes.promised:
                line("bad", said, ("no_invite",), at)
            elif status == "missing":
                line("unknown", said, ("no_invite",), at)
                self.why("no_proof_channel", notes.email_given)
            elif status == "mismatch":
                got = (evidence.get("diff") or {}).get("start", {}).get("got")
                other = datetime.datetime.fromisoformat(str(got)).astimezone(TIMEZONE) if got else None
                line("bad", said, ("other_time", other) if other else ("different",), at)
            else:
                line("unknown", said, ("cant_tell",), at)
        elif kind == "tester_moved_from":
            arrived = {"verified": ("ok", ("old_removed",)), "mismatch": ("bad", ("old_still_there",))}
            mark, what = arrived.get(status, ("unknown", ("cant_tell",)))
            line(mark, ("moved_from", start), what, at)
        elif kind == "tester_cancellation":
            arrived = {"verified": ("ok", ("gone",)), "mismatch": ("bad", ("still_there",))}
            mark, what = arrived.get(status, ("unknown", ("cant_tell",)))
            line(mark, ("cancelled", start), what, at)
        elif kind == "tester_unconfirmed":
            said = ("hung_up", start)
            if status == "mismatch":
                line("bad", said, ("arrived_anyway",), at)
            elif status == "verified" and start in late:
                line("bad", said, ("arrived_late",), at)
            elif status == "verified":
                line("ok", said, ("not_booked",), at)
            else:
                line("unknown", said, ("cant_tell",), at)

    def _answer(self, line, notes, dates):
        """The call back's answer to "what do I have booked?", against whether the hang-up's time is booked."""
        if notes.could_not_check:
            line("unknown", ("their_bookings", None), ("cant_tell",))
            return
        there = any(earlier.arrived in (("arrived_anyway",), ("arrived_late",)) for earlier in self.test.lines)
        named = f"{dates['hang_up']:%Y-%m-%d %H:%M}" in notes.their_bookings
        said = ("their_bookings", tuple(notes.their_bookings))
        line("ok" if named == there else "bad", said, ("matches",) if named == there else ("contradicts", there))

    def verdict(self):
        marks = {line.mark for line in self.test.lines}
        ended_early = any(key[0] == "dropped" for key in self.test.why)
        if not self.connected or (not self.test.lines and not self.unknown and ended_early):
            self.test.kind = "didn't connect"
        elif not self.test.lines and not self.unknown:
            self.why("nothing_confirmed")
            self.test.kind = "not conclusive"
        elif "bad" in marks:
            self.test.kind = "failed"
        elif self.unknown:
            self.test.kind = "not conclusive"
        elif self.gap:
            self.test.kind = "gap"
        return self.test
