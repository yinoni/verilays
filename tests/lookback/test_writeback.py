"""`verilays backfill --write-to-retell`: each call's verdict written onto the Retell call, Retell faked at
the HTTP boundary (examples/lookback/fake_platforms.py, whose update-call replaces the metadata it's sent).
"""
from tests.conftest import db  # noqa: F401 (fixture)
from tests.lookback.test_pull import CHECK, KIT, WINDOW, fake, run  # noqa: F401 (fake is a fixture)

OWN = {"crm_ticket": "T-88", "tags": ["vip"]}


def writes(served):
    return [request for request in served.requests if request[0] == "PATCH"]


def write_back(*extra):
    result = run("backfill", "--from", "retell", *WINDOW, *CHECK, "--rate", "1000", "--write-to-retell", *extra)
    assert result.exit_code == 0, result.output
    return result.output


def test_nothing_is_written_to_retell_unless_asked(fake):
    served = fake()

    result = run("backfill", "--from", "retell", *WINDOW, *CHECK, "--rate", "1000")

    assert result.exit_code == 0, result.output
    assert writes(served) == []
    assert served.metadata == {}
    assert "Verilays only read calls from Retell and the records." in result.output


def test_each_call_gets_its_verdict_and_the_teams_own_metadata_is_kept(fake):
    served = fake(metadata={"call_04": OWN})

    output = write_back()

    note = served.metadata["call_04"]
    assert {k: v for k, v in note.items() if k != "verilays"} == OWN
    assert note["verilays"]["status"] == "missing"
    assert note["verilays"]["reason"] == "create_booking tc_04a: not found"
    assert len(note["verilays"]["checked_at"]) == len("2026-12-04T12:00:00Z")
    by_call = {call_id: m["verilays"]["status"] for call_id, m in served.metadata.items()}
    assert by_call == {"call_01": "ambiguous", "call_02": "verified", "call_03": "mismatch", "call_04": "missing",
                       "call_05": "ambiguous", "call_06": "duplicate", "call_07": "verified", "call_08": "verified"}
    assert "start: expected 2026-12-09T14:00:00Z" in served.metadata["call_03"]["verilays"]["reason"]
    assert "same record as tc_06a" in served.metadata["call_06"]["verilays"]["reason"]
    assert "Retell: wrote the verdict onto 8 calls." in output
    assert "3 of 7 checked calls need attention (43%)." in output
    assert "and wrote the verdict onto 8 Retell calls (the verilays metadata entry)." in output


def test_a_rerun_writes_only_the_calls_whose_verdict_changed(fake):
    served = fake(metadata={"call_04": OWN})
    write_back()
    served.requests.clear()

    output = write_back()
    assert writes(served) == []
    assert "Retell: wrote the verdict onto 0 calls, 8 unchanged since the last run." in output

    # A note from an earlier run that said something else is replaced; the team's keys still stay.
    served.metadata["call_04"]["verilays"] = {"status": "verified", "reason": "1 tool call checked, all verified"}
    output = write_back()
    assert [path for _, path, _ in writes(served)] == ["/retell/v2/update-call/call_04"]
    assert served.metadata["call_04"]["verilays"]["status"] == "missing"
    assert served.metadata["call_04"]["crm_ticket"] == "T-88"
    assert "Retell: wrote the verdict onto 1 call, 7 unchanged since the last run." in output


def test_a_key_that_cant_edit_calls_is_said_once_and_the_report_still_prints(fake, monkeypatch):
    served = fake()
    monkeypatch.setenv("RETELL_API_KEY", "readonly")

    output = write_back()

    assert len(writes(served)) == 1  # the first refusal stops the rest
    assert output.count("Your Retell key can't edit calls") == 1
    assert served.metadata == {}
    assert "3 of 7 checked calls need attention (43%)." in output
    assert "Verilays only read calls from Retell and the records." in output


def test_a_failed_write_is_said_and_the_other_calls_and_the_store_are_unaffected(fake, db, monkeypatch):
    from tests.conftest import DSN

    served = fake(fail_update=["call_03"])
    monkeypatch.setenv("VERILAYS_DSN", DSN)

    output = write_back()

    assert "Couldn't write the verdict onto call call_03: HTTP 500" in output
    assert "Retell: wrote the verdict onto 7 calls, 1 failed." in output
    assert "call_03" not in served.metadata and len(served.metadata) == 7
    assert "Store (retell): wrote 9, skipped 0." in output
    assert "tc_03a  mismatch" in output


def test_calls_with_nothing_checked_get_no_note(fake):
    served = fake(fail=["call_03"])  # call_03 can't be fetched: unchecked, not a verdict

    write_back()

    assert "call_03" not in served.metadata
    assert "/retell/v2/update-call/call_03" not in [path for _, path, _ in writes(served)]


def test_metadata_that_isnt_an_object_is_left_alone(fake):
    served = fake(metadata={"call_04": ["not", "an", "object"]})

    output = write_back()

    assert served.metadata["call_04"] == ["not", "an", "object"]
    assert "Call call_04: its metadata isn't an object, so it was left alone." in output


def test_a_retell_export_file_can_be_written_back_and_other_platforms_cant(fake):
    served = fake()

    result = run("backfill", "--actions", str(KIT / "calls.json"), *CHECK, "--rate", "1000", "--write-to-retell")
    assert result.exit_code == 0, result.output
    assert served.metadata["call_04"]["verilays"]["status"] == "missing"

    refused = run("backfill", "--from", "vapi", *WINDOW, *CHECK, "--rate", "1000", "--write-to-retell")
    assert refused.exit_code == 2
    assert "--write-to-retell works on Retell calls" in refused.output
