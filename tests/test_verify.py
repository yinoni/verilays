"""`verilays verify` on a proof file alone: no database, no settings.

tests/fixtures/proof_v1.json was written by `verilays proof` with format 1. It must keep verifying:
if it stops, proofs people already hold stop verifying too. Never regenerate it to make a test pass.
"""
import copy
import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from verilays.chain import digest
from verilays.cli import main

PROOF = Path(__file__).parent / "fixtures" / "proof_v1.json"
HEAD = "8d4401951fd74677457e652827c113782e107442398b08584ba7cc9cd2a5bee0"


@pytest.fixture(autouse=True)
def no_settings(monkeypatch):
    for name in list(os.environ):
        if name.startswith("VERILAYS"):
            monkeypatch.delenv(name)


def proof():
    return json.loads(PROOF.read_text(encoding="utf-8"))


def verify(tmp_path, built, *args):
    path = tmp_path / "proof.json"
    path.write_text(json.dumps(built, ensure_ascii=False), encoding="utf-8")
    return CliRunner().invoke(main, ["verify", str(path), *args])


def edit(entry, change):
    """Change what an entry says, leaving its hash as it was."""
    content = json.loads(entry["content"])
    change(content)
    entry["content"] = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def forge(entry, change):
    """A forger's edit: the entry's hash matches its content again."""
    edit(entry, change)
    entry["hash"] = digest(entry["content"])


def appended(built, **changes):
    """A hand-made entry after the last one, linked and hashed like a real one."""
    last = built["entries"][-1]
    entry = {"content": built["entries"][0]["content"], "hash": ""}
    forge(entry, lambda content: content.update(
        {"seq": json.loads(last["content"])["seq"] + 1, "prev_hash": last["hash"], **changes}))
    built["entries"].append(entry)


def test_a_proof_made_with_format_1_still_verifies(tmp_path):
    result = CliRunner().invoke(main, ["verify", str(PROOF), "--head", HEAD])

    assert result.exit_code == 0, result.output
    assert "Intact: 3 entries, 1 to 3" in result.output
    assert "Dana Cohen / דנה" in result.output
    assert f"Head: {HEAD}" in result.output
    assert "sealed under the head you gave (entry 3" in result.output


def changed_status(built):
    edit(built["entries"][0], lambda content: content.update(status="missing"))


def changed_evidence(built):
    edit(built["entries"][2], lambda content: content["evidence"]["diff"]["time"].update(got="14:00"))


def swapped_order(built):
    entries = built["entries"]
    entries[1], entries[2] = entries[2], entries[1]


def missing_middle(built):
    del built["entries"][1]


def another_client(built):
    forge(built["entries"][1], lambda content: content.update(client="clinic-b"))


def forged_middle(built):
    forge(built["entries"][1], lambda content: content.update(status="mismatch"))


def first_removed(built):
    del built["entries"][0]


def unreadable(built):
    built["entries"][1]["content"] = "{"


def second_verdict(built):
    appended(built, status="mismatch")


def unknown_kind(built):
    appended(built, kind="correction")


@pytest.mark.parametrize("broken, reason", [
    (changed_status, "entry 1 was changed after it was sealed"),
    (changed_evidence, "entry 3 was changed after it was sealed"),
    (swapped_order, "entry 2 is missing or out of order"),
    (missing_middle, "entry 2 is missing or out of order"),
    (another_client, "entry 2 belongs to another client"),
    (forged_middle, "entry 3 doesn't follow the one before it"),
    (first_removed, "entry 2 doesn't follow the one before it"),
    (unreadable, "entry 2 was changed after it was sealed"),
    (second_verdict, "entry 4 is a second verdict for one action"),
    (unknown_kind, "entry 4 is of a kind this verilays doesn't know"),
])
def test_a_broken_copy_fails_naming_the_entry_and_why(tmp_path, broken, reason):
    built = proof()
    broken(built)

    result = verify(tmp_path, built)

    assert result.exit_code == 1
    assert f"NOT VERIFIED: {reason}" in result.output
    assert "Intact" not in result.output


def test_a_head_that_is_not_in_the_proof_fails(tmp_path):
    result = verify(tmp_path, proof(), "--head", "a" * 64)

    assert result.exit_code == 1
    assert "the head you gave isn't in this proof" in result.output


def test_a_chain_resealed_from_start_to_end_is_caught_only_by_a_head_held_before(tmp_path):
    built = proof()
    previous = built["previous_hash"]
    for entry in built["entries"]:
        forge(entry, lambda content: content.update(status="verified", prev_hash=previous))
        previous = entry["hash"]

    assert verify(tmp_path, built).exit_code == 0
    assert verify(tmp_path, built, "--head", HEAD).exit_code == 1


def test_an_entry_added_after_the_head_you_hold_is_not_vouched_for_by_it(tmp_path):
    built = proof()
    appended(built, kind="recheck", status="mismatch", replaces=1)

    result = verify(tmp_path, built, "--head", HEAD)

    assert result.exit_code == 0, result.output
    before, recheck = result.output.split("Checked again (entry 4)")
    assert "added after the head you gave" in recheck
    assert "added after" not in before


def test_a_head_from_before_the_verdict_says_it_does_not_cover_it(tmp_path):
    built = proof()
    later = copy.deepcopy(built)
    later["action_id"] = json.loads(later["entries"][1]["content"])["action_id"]
    later["previous_hash"] = later["entries"][0]["hash"]
    del later["entries"][0]

    result = verify(tmp_path, later, "--head", built["entries"][0]["hash"])

    assert result.exit_code == 1
    assert "from before this verdict was sealed" in result.output


def test_a_shortened_head_is_asked_for_in_full(tmp_path):
    result = verify(tmp_path, proof(), "--head", HEAD[:8])

    assert result.exit_code == 1
    assert "full fingerprint" in result.output


def test_text_in_the_file_cannot_add_lines_to_the_answer(tmp_path):
    built = proof()
    entry = built["entries"][0]
    forge(entry, lambda content: content.update(
        tool="book\nIntact: forged\x1b[2J", status="verified\nThis verdict is sealed",
        evidence={"note": "x\nHead: forged"}))
    built["entries"] = [entry]

    result = verify(tmp_path, built)

    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output
    assert not any(line.startswith(("Intact: forged", "Head: forged", "This verdict is sealed"))
                   for line in result.output.splitlines())
    assert "book\\nIntact: forged" in result.output


@pytest.mark.parametrize("text", ["not json", "[1, 2]", "{}", '{"format": 1, "entries": [1]}'])
def test_a_file_that_is_not_a_proof_fails_without_a_traceback(tmp_path, text):
    path = tmp_path / "proof.json"
    path.write_text(text)

    result = CliRunner().invoke(main, ["verify", str(path)])

    assert result.exit_code == 1
    assert "proof" in result.output
    assert "Traceback" not in result.output


def test_a_proof_from_a_newer_format_asks_for_an_upgrade(tmp_path):
    built = proof()
    built["format"] = 2

    result = verify(tmp_path, built)

    assert result.exit_code == 1
    assert "upgrade verilays" in result.output


def test_a_file_cut_short_is_not_called_complete(tmp_path):
    built = proof()
    del built["entries"][-1]

    result = verify(tmp_path, built)
    with_head = verify(tmp_path, built, "--head", HEAD)

    assert result.exit_code == 0, result.output
    assert "nothing changed, missing" not in result.output
    assert "entries after entry 2 could have been left off" in result.output
    assert with_head.exit_code == 1
    assert "cut short" in with_head.output


def test_a_head_shows_nothing_was_cut_off_only_up_to_it(tmp_path):
    result = CliRunner().invoke(main, ["verify", str(PROOF), "--head", HEAD])

    assert "Nothing up to entry 3 was left off" in result.output
    assert "only a newer fingerprint" in result.output
