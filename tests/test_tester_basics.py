"""The tester's parts that need no telephony packages: settings, the command, the test slot, the run's verdicts."""
import builtins
import datetime
from zoneinfo import ZoneInfo

import pytest
from click.testing import CliRunner

import verilays
from verilays.cli import main
from verilays.systems import google_calendar
from verilays.tester.settings import REQUIRED, MissingSettings, SettingsError, load
from verilays.tester.run import CalendarDown, StoreDown, booked_times, check_store
from verilays.tester.slot import first_free, possible_slots
from verilays.tester.scenarios import scenario_dates
from tests.conftest import DSN
from tests.test_google_calendar import FakeCalendar
from verilays.worker import run_once

ENV = {name: f"value-of-{name}" for name in REQUIRED}


def test_all_settings_present():
    settings = load(ENV)
    assert settings.sip_trunk == "value-of-VERILAYS_TESTER_SIP_TRUNK"
    assert settings.caller_id is None


def test_every_missing_setting_is_named():
    env = {**ENV, "LIVEKIT_URL": "", "VERILAYS_TESTER_EMAIL": ""}
    with pytest.raises(MissingSettings, match="LIVEKIT_URL, VERILAYS_TESTER_EMAIL"):
        load(env)


def test_a_slot_is_the_first_working_day_from_there_with_that_hour_free():
    assert first_free(datetime.date(2026, 12, 4), 10, set()) == jerusalem(12, 6, 10)  # Friday, Saturday skipped
    assert first_free(datetime.date(2026, 12, 6), 10, {jerusalem(12, 6, 10)}) == jerusalem(12, 7, 10)
    assert first_free(datetime.date(2026, 12, 6), 12, {jerusalem(12, 6, 10)}) == jerusalem(12, 6, 12)


def test_the_scenario_dates_are_a_few_days_ahead_and_never_today():
    dates = scenario_dates(jerusalem(12, 1), set())  # a Tuesday
    # Thursday is 2 days ahead, but the day after it is a Friday, and the change of mind moves there.
    assert dates["loose"] == "next sunday evening around six"
    assert (dates["race"], dates["hang_up"]) == (jerusalem(12, 6, 10), jerusalem(12, 7, 12))
    for day in range(1, 8):
        now = jerusalem(12, day)
        assert now.date() not in [slot.date() for slot in possible_slots(scenario_dates(now, set())["loose"], now)]


def test_scenario_dates_avoid_times_that_already_have_an_invite():
    dates = scenario_dates(jerusalem(12, 1), {jerusalem(12, 6, 18), jerusalem(12, 6, 10)})
    assert dates["loose"] == "next monday evening around six"
    assert dates["race"] == jerusalem(12, 7, 10)


def test_a_plus_address_is_refused_because_google_calendar_never_adds_its_invites():
    with pytest.raises(SettingsError, match=r"VERILAYS_TESTER_EMAIL.*without a \+"):
        load({**ENV, "VERILAYS_TESTER_EMAIL": "tests+calls@gmail.com"})


def invite(event_id, start, email, status="confirmed"):
    return {"id": event_id, "status": status, "start": {"dateTime": start}, "attendees": [{"email": email}]}


def test_the_times_already_taken_include_cancelled_invites_to_the_test_address_only(monkeypatch):
    events = [invite("a", "2026-12-06T08:00:00Z", "Tests@example.com"),
              invite("b", "2026-12-07T10:00:00+02:00", "tests@example.com", status="cancelled"),
              invite("c", "2026-12-08T10:00:00+02:00", "someone@else.com"),
              {"id": "d", "status": "cancelled"}]  # a deleted event Google kept only the id of
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar(events))

    taken = booked_times("calendar-id", "tests@example.com", since=datetime.datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC")))

    assert taken == {SLOT, SLOT + datetime.timedelta(days=1)}


def test_an_unreadable_calendar_is_reported_by_name(monkeypatch):
    def refused():
        raise RuntimeError("404 Not Found")

    monkeypatch.setattr(google_calendar, "_service", refused)
    with pytest.raises(CalendarDown, match="VERILAYS_GOOGLE_CALENDAR.*404"):
        booked_times("calendar-id", "tests@example.com", since=datetime.datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC")))


def run_command(monkeypatch, env, *args):
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return CliRunner().invoke(main, ["tester", "run", *args])


def test_a_missing_setting_stops_before_any_call(monkeypatch):
    result = run_command(monkeypatch, {}, "--number", "+97230000000", "--language", "he")
    assert result.exit_code == 1
    assert "VERILAYS_TESTER_SIP_TRUNK" in result.output


@pytest.mark.parametrize("number", ["03-000-0000", "0521234567", "+972 3 000 0000", "4444"])
def test_a_number_not_in_international_form_is_refused(monkeypatch, number):
    result = run_command(monkeypatch, ENV, "--number", number, "--language", "he")
    assert result.exit_code == 2 and "international" in result.output


def test_without_the_extra_it_says_to_install_it(monkeypatch):
    real_import = builtins.__import__

    def no_livekit(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "verilays.tester.run_command":
            raise ModuleNotFoundError("No module named 'livekit'", name="livekit")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_livekit)
    result = run_command(monkeypatch, ENV, "--number", "+97230000000", "--language", "he")
    assert result.exit_code == 1 and "verilays[tester]" in result.output


def test_one_pass_can_check_a_single_run(db):
    @verilays.action(system="custom", verify=lambda p, r, row: verilays.checks.CheckResult.verified())
    def book(n):
        return {}

    book(1)
    book(2)
    db.execute("UPDATE verilays_actions SET run_id = 'mine' WHERE params @> '{\"n\": 1}'")
    run_once(run_id="mine")

    rows = db.execute("SELECT status FROM verilays_actions ORDER BY created_at").fetchall()
    assert [row["status"] for row in rows] == ["verified", "pending"]


SLOT = datetime.datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Asia/Jerusalem"))


def test_an_unreachable_store_stops_before_any_call():
    with pytest.raises(StoreDown):
        check_store("postgresql://nobody:nothing@localhost:1/none")


def jerusalem(month, day, hour=9, year=2026):
    return datetime.datetime(year, month, day, hour, tzinfo=ZoneInfo("Asia/Jerusalem"))


@pytest.mark.parametrize("now, expected", [
    # Tuesday morning: tonight is still one of the two.
    (jerusalem(12, 1), [jerusalem(12, 1, 18), jerusalem(12, 8, 18)]),
    # Tuesday evening: tonight has passed.
    (jerusalem(12, 1, 19), [jerusalem(12, 8, 18), jerusalem(12, 15, 18)]),
    # Saturday, across the week boundary.
    (jerusalem(12, 5), [jerusalem(12, 8, 18), jerusalem(12, 15, 18)]),
    # Monday: tomorrow, or a week after it.
    (jerusalem(11, 30), [jerusalem(12, 1, 18), jerusalem(12, 8, 18)]),
    # Across the year.
    (jerusalem(12, 31), [jerusalem(1, 5, 18, year=2027), jerusalem(1, 12, 18, year=2027)]),
])
def test_next_tuesday_evening_can_mean_either_of_the_next_two_tuesdays(now, expected):
    assert possible_slots("next tuesday evening around six", now) == expected


def test_the_day_after_tomorrow_is_one_date():
    assert possible_slots("the day after tomorrow in the morning around ten", jerusalem(12, 31, 23)) == [
        jerusalem(1, 2, 10, year=2027)]


def test_a_phrase_nobody_defined_is_an_error():
    with pytest.raises(KeyError):
        possible_slots("sometime soon", jerusalem(12, 1))


def test_the_loose_date_never_means_a_day_that_already_has_an_invite():
    # "Next Sunday" said on Tuesday 1 Dec means the 6th or the 13th: if either is taken, ask for another weekday.
    taken = {jerusalem(12, 13, 18)}
    dates = scenario_dates(jerusalem(12, 1), taken)
    for slot in possible_slots(dates["loose"], jerusalem(12, 1)):
        moves = {slot, slot.replace(hour=11), slot.replace(hour=11) + datetime.timedelta(days=1)}
        assert not moves & taken


def test_the_loose_date_moves_to_another_hour_when_every_evening_at_six_is_taken():
    now = jerusalem(12, 2)  # a Wednesday morning
    taken = {jerusalem(12, day, hour) for day in range(1, 32) for hour in (11, 18)}
    dates = scenario_dates(now, taken)
    for slot in possible_slots(dates["loose"], now):
        assert slot.weekday() not in (4, 5) and slot.date() >= datetime.date(2026, 12, 4)
        assert not {slot, slot.replace(hour=dates["move_hour"]),
                    slot.replace(hour=dates["move_hour"]) + datetime.timedelta(days=1)} & taken


def test_a_calendar_with_no_free_loose_date_is_an_error_not_a_weekend():
    now = jerusalem(12, 2)
    taken = {jerusalem(12, day, hour) + datetime.timedelta(days=31 * month)
             for month in range(3) for day in range(1, 32) for hour in range(8, 21)}
    with pytest.raises(ValueError, match="no free time"):
        scenario_dates(now, taken)
