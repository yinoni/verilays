# Try look-back by hand

A made-up dental clinic, Sunrise Dental, has a Retell voice agent that books visits into Google
Calendar. This folder holds one week of its calls and the calendar as it looks today. Some bookings went
wrong on purpose, and you can check that `verilays backfill` finds exactly those.

| File | What it is |
|---|---|
| `calls.json` | The agent's calls, as Retell exports them: 8 phone calls, 12 tool calls |
| `calendar.ics` | The clinic's calendar, as Google Calendar exports it (Settings → Import & export) |
| `setup.yaml` | How each tool is checked against the calendar |

Verilays only reads these files. It never calls the agent's tools or changes the calendar.

No install? The [try-it page](https://yinoni.github.io/verilays/) runs the same files in your browser with
"Try with example files". Built locally: `python web/build.py`, then `python -m http.server -d web/dist`.

## What happened that week

| Tool call | Patient | What really happened | The report should say |
|---|---|---|---|
| tc_01b | Dana | booked; Dana called back later and moved it (tc_07a) | changed later, not the agent's fault |
| tc_02c | Omer | booked correctly | verified |
| tc_03a | Lior | the agent told her 9:00, the calendar has 10:00 | **mismatch** |
| tc_04a | Maya | the tool said "booked", but no event exists | **missing** |
| tc_05a | Noa | booked; the clinic cancelled it the next day | cancelled later, not the agent's fault |
| tc_06a, tc_06b | Ariel | the tool was slow, so the agent called it twice for one visit | **duplicate** |
| tc_07a | Dana | moved her visit to Thursday | verified (not a duplicate of her booking) |
| tc_08a | Eden | booked correctly | verified |
| 3 × check_availability | | only reads free slots | listed once as "not checked" |

The calendar also has a visit a person booked by phone (Ron). The agent never touched it, so the report
doesn't mention it.

## 1. Let Verilays guess the setup

Run from the repository's root folder. Without `--setup`, Verilays lists the tools it found and drafts a
setup from the two files.

```bash
uv run verilays backfill --actions examples/lookback/calls.json --records examples/lookback/calendar.ics
```

The draft should look up `create_booking` by `id: event_id`, and compare `start` with `start_time` and
`attendee_emails` with `email`. That's what `setup.yaml` says, written by hand.

## 2. Run the check

```bash
uv run verilays backfill --actions examples/lookback/calls.json --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml
```

You should see this (only the "checked at" time differs):

```
9 calls from 2026-12-07T14:02:00Z to 2026-12-08T14:15:00Z, checked at 2026-12-04 11:14 UTC.

Results per agent
agent                    verified  mismatch  missing  ambiguous  unchecked
agent_sunrise_reception         5         1        1          2          0

Needs attention
tc_03a  mismatch  start: expected 2026-12-09T14:00:00Z, got 2026-12-09T15:00:00Z
tc_04a  missing  not found
tc_06b  duplicate  same record as tc_06a (id=8q3w7e1r5t)

Changed by someone else after the call (not counted against the agent)
tc_01b  changed later  start: expected 2026-12-08T15:00:00Z, got 2026-12-10T15:00:00Z  (last changed 2026-12-08T13:00:05Z)
tc_05a  cancelled later  (last changed 2026-12-09T08:00:00Z)

Verified examples
tc_02c  id=3m8x1c5p2r  start=2026-12-08T11:00:00-05:00  attendee_emails=frontdesk@sunrise-dental.example, omer@example.com
tc_06a  id=8q3w7e1r5t  start=2026-12-11T11:00:00-05:00  attendee_emails=frontdesk@sunrise-dental.example, ariel@example.com
tc_07a  id=9k2f7d1a0q  start=2026-12-10T10:00:00-05:00

3 of 7 checked calls need attention (43%).

Not checked (no setup for these tools): check_availability ×3

Verilays only read these files. It never called the agent's tools.
```

Things worth checking by eye:

- The agent sends times in UTC, and the calendar keeps them in New York time. Omer's `16:00Z` and the
  calendar's `11:00-05:00` are the same moment, so he is verified.
- Every event has two guests, the clinic and the patient. A patient's email matches when it's one of them.
- Lior's event was last changed 10 seconds after her call started. That's the agent's own write, so it's a
  mismatch, not "changed later".

## 3. Break something yourself

Change the calendar and run step 2 again. Some ideas:

| Change in `calendar.ics` | Expected result |
|---|---|
| Omer's `DTSTART;TZID=America/New_York:20261208T110000` → `...T120000` | tc_02c becomes a mismatch |
| Delete Eden's whole event (from `BEGIN:VEVENT` to `END:VEVENT`) | tc_08a becomes missing |
| Change Eden's guest `eden@example.com` → `eden@other.com` | tc_08a: mismatch on `attendee_emails` |
| Change Omer's `STATUS:CONFIRMED` → `STATUS:CANCELLED` and his `LAST-MODIFIED` to `20261210T000000Z` | tc_02c: cancelled later |

Undo your changes afterwards:

```bash
git checkout examples/lookback/calendar.ics
```

## 4. Optional: keep the results and rerun

With a Verilays store (the Postgres in this repo's `docker-compose.yml`), results are kept. A second run
skips the calls it already checked.

```bash
docker compose up -d postgres
```

```bash
VERILAYS_DSN=postgresql://verilays:verilays@localhost:55432/verilays uv run verilays backfill --actions examples/lookback/calls.json --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml
```

The first run prints `Store (retell): wrote 9, skipped 0.`. Run the same command again: it prints
`wrote 0, skipped 9.`, and the report is the same. Add `--recheck` to check them all again.

The stored results show up in the usual report too, the duplicate included:

```bash
VERILAYS_DSN=postgresql://verilays:verilays@localhost:55432/verilays uv run verilays report
```

## 5. Pull straight from Retell, Vapi or Langfuse

A real team skips the export: `--from retell` (or `vapi`, `langfuse`) lists the calls in a window with
the team's own key and fetches each one. To try it without an account, start a fake of all three that
serves the same week of calls:

```bash
uv run python examples/lookback/fake_platforms.py
```

It prints `export ...` lines. Paste them into a second terminal (from the repository's root), then run:

```bash
uv run verilays backfill --from retell --since 2026-12-01 --until 2026-12-10 --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml
```

The report is the one from step 2, with a first line that says what was pulled:
`Pulled from Retell, 2026-12-01T00:00:00Z to 2026-12-10T00:00:00Z: checked all 8 calls.`
Try `--from vapi` and `--from langfuse` too: the same verdicts.

Things to try:

| Run | Expected result |
|---|---|
| add `--sample 3` | only the 3 latest calls are fetched: `checked the latest 3 of 8 calls` |
| change to `--since 2026-12-08` | calls of 7 December are left out: `checked all 5 calls` |
| restart the fake with `--fail call_03` | `call_03  couldn't fetch the call: HTTP 500 ...` under "Couldn't check", the rest checked |
| `export RETELL_API_KEY=bad` | stops with `Retell refused the key` |
| `--from langfuse` | also prints `Langfuse: sent 9 verdicts as the verilays score.` (or how to install the langfuse extra); the fake doesn't keep them. `--no-langfuse-scores` sends none |

With a real key, it reads the last 7 days by default (`--since 7d`) and the latest 50 calls
(`--sample 50`, or `all`), at most 5 requests a second (`--rate`).

### Write each verdict onto the Retell call (opt-in)

With `--write-to-retell`, each Retell call gets its verdict as a `verilays` entry in the call's metadata,
so the team sees it in Retell next to the call. Restart the fake with some metadata of the team's own on
one call:

```bash
uv run python examples/lookback/fake_platforms.py --metadata 'call_04={"crm_ticket": "T-88"}'
```

```bash
uv run verilays backfill --from retell --since 2026-12-01 --until 2026-12-10 --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml --write-to-retell
```

It prints `Retell: wrote the verdict onto 8 calls.`, and the report's last line says it wrote. Look at
call_04 as Retell now has it:

```bash
curl -s -H "Authorization: Bearer $RETELL_API_KEY" $RETELL_BASE_URL/v2/get-call/call_04 | python3 -m json.tool | tail -9
```

```
"metadata": {
    "crm_ticket": "T-88",
    "verilays": {
        "status": "missing",
        "reason": "create_booking tc_04a: not found",
        "checked_at": "..."
    }
}
```

The team's own `crm_ticket` is still there. The status is the call's worst: `mismatch`, `missing` or
`duplicate` first, then `ambiguous`, else `verified`. A call with nothing checked (no setup for its tools)
gets no note, and a call that couldn't be fetched, or with a tool call that couldn't be checked this run,
keeps the note it had: a note from part of a call could say `verified` over a missing booking. For the same
reason `--tool` can't be combined with `--write-to-retell`, and neither can a file `verilays pull` wrote with
`--tool` or with a smaller setup.

| Run | Expected result |
|---|---|
| run it again | `wrote the verdict onto 0 calls, 8 unchanged since the last run`: nothing is written when the verdict is the same |
| leave out `--write-to-retell` | nothing is written: it's off unless asked |
| `export RETELL_API_KEY=readonly` (the fake's read-only key), on a fresh fake | says once `Your Retell key can't edit calls, so the verdicts weren't written back`, and the report still prints |
| restart the fake with `--fail-update call_03` | `Couldn't write the verdict onto call call_03: HTTP 500 ...`, the other 7 written |
| `--from vapi --write-to-retell` | stops: it works on Retell calls only (Vapi calls have no place for it) |

With a real key it needs one that can edit calls; a read-only key still checks, it just can't write.

### A file instead of a key

A team that would rather not hand over a key can run `verilays pull` themselves and send the file. It
holds only the tools the setup checks and only the fields it compares: here no patient names.

```bash
uv run verilays pull --from retell --since 2026-12-01 --until 2026-12-10 --setup examples/lookback/setup.yaml --out lean.json
```

```bash
uv run verilays backfill --actions lean.json --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml
```

Same verdicts again.
