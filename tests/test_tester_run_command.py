"""What `verilays tester run` does before it dials: no phone, no speech, no real calendar."""
import datetime

import pytest
from click.testing import CliRunner

pytest.importorskip("livekit.agents", reason="needs the tester extra: uv sync --extra tester")

from tests.conftest import DSN  # noqa: E402
from verilays.cli import main  # noqa: E402
from verilays.tester import run_command  # noqa: E402
from verilays.tester.run import CalendarDown  # noqa: E402
from verilays.tester.settings import REQUIRED, load  # noqa: E402
from verilays.tester.scenarios import scenario_dates  # noqa: E402
from verilays.tester.slot import TIMEZONE  # noqa: E402

SETTINGS = load({**{name: f"value-of-{name}" for name in REQUIRED},
                 "VERILAYS_DSN": DSN, "VERILAYS_TESTER_EMAIL": "tests@example.com"})


async def no_wait(seconds):
    pass


def dialled(monkeypatch, outcome="no answer"):
    """Stands in for the call: the callers that would have been dialled with."""
    callers = []

    async def no_phone(settings, number, language, caller):
        callers.append(caller)
        return outcome

    monkeypatch.setattr(run_command, "_call", no_phone)
    return callers


def test_every_scenario_runs_by_default_with_the_plain_address_and_free_times(db, monkeypatch):
    first = scenario_dates(datetime.datetime.now(TIMEZONE), set())["race"]
    monkeypatch.setattr(run_command, "booked_times", lambda calendar, email, since: {first})
    callers = dialled(monkeypatch, outcome="completed")
    monkeypatch.setattr(run_command, "SETTLE_SLEEP", no_wait)

    run_command.run_tester(SETTINGS, "+97230000000", "en")

    assert [c.plan.key for c in callers] == ["change-of-mind", "race-first", "race-second", "hang-up", "call-back"]
    assert {c.email for c in callers} == {"tests@example.com"}
    assert callers[1].dates["race"] != first and callers[0].taken == {first}


def test_only_the_chosen_scenario_is_called(db, monkeypatch):
    monkeypatch.setattr(run_command, "booked_times", lambda calendar, email, since: set())
    callers = dialled(monkeypatch, outcome="completed")

    run_command.run_tester(SETTINGS, "+97230000000", "en", ["race"])

    assert [c.plan.key for c in callers] == ["race-first", "race-second"]


def test_an_unreadable_calendar_stops_before_any_call(db, monkeypatch):
    def refused(calendar, email, since):
        raise CalendarDown("can't read the calendar")

    monkeypatch.setattr(run_command, "booked_times", refused)
    callers = dialled(monkeypatch)

    with pytest.raises(CalendarDown):
        run_command.run_tester(SETTINGS, "+97230000000", "en")
    assert callers == []


def test_the_command_says_why_it_did_not_call(db, monkeypatch):
    def refused(calendar, email, since):
        raise CalendarDown("can't read the calendar in VERILAYS_GOOGLE_CALENDAR: 404")

    monkeypatch.setattr(run_command, "booked_times", refused)
    for name in REQUIRED:
        monkeypatch.setenv(name, "value")
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.setenv("VERILAYS_TESTER_EMAIL", "tests@example.com")

    result = CliRunner().invoke(main, ["tester", "run", "--number", "+97230000000"])

    assert result.exit_code == 1 and "can't read the calendar" in result.output


def test_the_command_takes_a_scenario_and_refuses_an_unknown_one(monkeypatch):
    chosen = []
    monkeypatch.setattr(run_command, "run_tester",
                        lambda settings, number, language, names, out_dir: chosen.append(names) or "")
    for name in REQUIRED:
        monkeypatch.setenv(name, "value")
    monkeypatch.setenv("VERILAYS_TESTER_EMAIL", "tests@example.com")
    command = ["tester", "run", "--number", "+97230000000"]

    assert CliRunner().invoke(main, [*command, "--scenario", "race"]).exit_code == 0
    assert CliRunner().invoke(main, command).exit_code == 0
    assert CliRunner().invoke(main, [*command, "--scenario", "nope"]).exit_code == 2
    assert chosen == [["race"], []]


def test_each_call_is_recorded_into_the_runs_folder(db, monkeypatch, tmp_path):
    monkeypatch.setattr(run_command, "booked_times", lambda calendar, email, since: set())
    callers = dialled(monkeypatch, outcome="completed")

    run_command.run_tester(SETTINGS, "+97230000000", "en", ["race"], out_dir=tmp_path)

    assert [c.recording for c in callers] == [tmp_path / "call-1-race-first.wav", tmp_path / "call-2-race-second.wav"]
    assert (tmp_path / "report.html").exists()
