<img width="2256" height="382" alt="cover-company_1" src="https://github.com/user-attachments/assets/ae9509c8-b8d8-4608-b3df-6971618f8da5" />

# Verilays

An agent's "done" is a self-report. Verilays is an open-source tool that checks your database to see if what the agent claimed actually happened.

![The agent said ok four times. The database has no row, the wrong time, two rows, and a row that moved. Verilays marks each one.](https://raw.githubusercontent.com/yinoni/verilays/main/docs/assets/demo.gif)

**Try it in about a minute.** You need only Docker:

```
git clone https://github.com/yinoni/verilays && cd verilays
docker compose run --build --rm demo
```

**Add it to your agent:**

```
pip install verilays
```

[Run it on your servers](#run-it-on-your-servers) · [Use it on your agent](#use-it-on-your-agent) · [How it works](#how-it-works) · [Statuses](#statuses) · [What's next](#whats-next) · [Demo](#demo)

Your agent tells a customer "you're booked for Tuesday at 10:00". The tool returned success, the trace looks fine, and nothing reached the database. Or it landed at 11:00. Or it landed twice. Verilays records what each tool claimed, reads the record back from your own database, and tells you which of these happened.

```
                verified  mismatch  missing  failed  ambiguous
create_booking         4         1        1       1          1

Needs attention
e54edf4d  missing      room=noop start_time=10:00  not found after 0:00:40
75a021a2  mismatch     room=wrong start_time=10:00  start_time: expected 10:00, got 11:00:00
6b909e47  duplicate    room=dup start_time=10:00  duplicate of 1a88226b, 0s later
496a4779  ambiguous    room=overwritten start_time=10:00  changed after verified: start_time 10:00 → 12:00:00
970b8ac4  failed       room=raises start_time=10:00  RuntimeError('booking API down')
```

That's real output from the [demo](#demo).

## Run it on your servers

Two containers: a Postgres for the action store, and the worker. Download the compose file and `.env` into a new folder, so nothing of yours is overwritten:

```
mkdir verilays && cd verilays
curl -O https://raw.githubusercontent.com/yinoni/verilays/main/deploy/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/yinoni/verilays/main/.env.example
```

In `.env`, set `VERILAYS_POSTGRES` to the database your tools write to:

```
VERILAYS_POSTGRES=postgresql://readonly:password@your-db-host:5432/shop
```

If your agent already has the URL in a variable such as `DATABASE_URL`, pass its name, `url_env="DATABASE_URL"` (not `os.environ["DATABASE_URL"]`), to `action.postgres` and give the worker that variable instead. Only the variable's name is saved, never the URL. The worker still opens it read-only. A SQLAlchemy URL such as `postgresql+psycopg://…` works as is.

Start it, and check the worker can read the store:

```
docker compose up -d
docker compose exec verilays-worker verilays report
```

The worker runs `ghcr.io/yinoni/verilays:latest`. In production, pin a version, like `:v0.0.9`, in the file. To upgrade: `docker compose pull && docker compose up -d`.

To use a Postgres you already run as the store, drop the `postgres` service and point both the worker and your agent at it. Inside the container, `localhost` is the container itself: a database on the host is `host.docker.internal` (on Linux, also add `extra_hosts: ["host.docker.internal:host-gateway"]` to the worker).

With a custom `verify=` check, the worker needs your code and its packages, so run it next to your agent instead of in this container. See [Not Postgres or MySQL?](#not-postgres-or-mysql).

## Use it on your agent

**Let your coding agent do it.** Add the skill, then ask Claude Code, Cursor or Codex to add Verilays to your agent:

```
npx skills add yinoni/verilays
```

Or, after `pip install verilays`, run `verilays skill` in your project. It copies the skill to `.agents/skills/verilays`, where Codex, Cursor and most agents look. Claude Code reads only `.claude/skills`, so for Claude Code run `verilays skill --claude`.

Or by hand, with the store and worker [running](#run-it-on-your-servers):

**1. Install it** in your agent:

```
pip install verilays
```

**2. Tell your agent where the store is.** In your agent's environment:

```
VERILAYS_DSN=postgresql://verilays:verilays@localhost:5433/verilays
```

Use the server's host instead of `localhost` when the agent runs on another machine.

**3. Wrap the tool.** For a tool that inserts into a Postgres table:

```python
import os
import verilays

verilays.init(os.environ["VERILAYS_DSN"])

@verilays.action.postgres(table="orders", lookup_field="id",
                          fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a MySQL table, the same shape with `action.mysql`, and the worker reads its connection URL from `VERILAYS_MYSQL` (or `VERILAYS_MYSQL_<DB>` when you pass `db=`, or your own variable's name with `url_env=`):

```python
@verilays.action.mysql(table="orders", lookup_field="id",
                       fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a Google Calendar event, use `action.google_calendar`:

```python
@verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], deadline="2m")
def book_meeting(start, attendee_email):
    ...
```

Give the worker `VERILAYS_GOOGLE_CALENDAR` (the calendar's id) and `GOOGLE_APPLICATION_CREDENTIALS` (a service account's key file; in Docker, mount it into the worker). Share the calendar with that service account. Verilays asks Google for read-only access. `start` needs a timezone, such as `2026-12-01T09:00:00+02:00`. Without an event id, a booking at the wrong time reads as `missing`; to get `mismatch` with the diff, return `{"event_id": ...}` and add `lookup_field="event_id"`.

**A function that runs inside a transaction decorator** (DBOS `@transaction`, Django `@atomic`): put the Verilays decorator above it, so the write is committed before `check_now` looks for it.

**A tool that writes more than once**, like an order row and an inventory update: put the decorator on each function that writes, not on the tool. Each write gets its own check, so a stale inventory row shows up even when the order is fine.

```python
@tool
def place_order(product_id, quantity):
    order_id = insert_order(product_id, quantity)
    set_stock(product_id, get_stock(product_id) - quantity)
    return order_id

@verilays.action.postgres(table="orders", lookup_field="id", fields_to_compare=["product_id", "quantity"])
def insert_order(product_id, quantity): ...

@verilays.action.postgres(table="inventory", lookup_field="product_id", fields_to_compare={"stock": "new_stock"})
def set_stock(product_id, new_stock): ...
```

A relative update like `stock = stock - 2` can be checked only for values known in advance, not for the change itself ([#133](https://github.com/yinoni/verilays/issues/133)). Pass the new value instead, as `set_stock` does.

**4. Run your agent, then read the report:**

```
docker compose exec verilays-worker verilays report
```

### Using LangGraph?

A LangGraph node takes one argument, the graph's state, so use `verilays.langgraph` instead of `verilays.action`. It's the same decorator, but `fields_to_compare` names keys of the state instead of arguments:

```python
@verilays.langgraph.postgres(table="bookings", lookup_field={"id": "booking_id"},
                             fields_to_compare=["customer", "time"])
def create_booking(state):
    booking_id = db.insert(state["customer"], state["time"])
    return {"booking_id": booking_id}
```

The state can be a dict, a `TypedDict`, a dataclass or a Pydantic model. Only the checked keys are saved. For a node that writes outside a Postgres or MySQL table, use `@verilays.langgraph(system=..., verify=fn)`, which saves the whole state as the arguments.

### Using Langfuse?

When a tool runs inside a Langfuse trace, its action is linked to that trace and tool call. Install the extra in your agent:

```
pip install "verilays[langfuse]"
```

And give the worker your Langfuse keys in `.env`:

```
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://cloud.langfuse.com
```

Each verdict then shows up in Langfuse as a `verilays` score on the tool call, with a line saying what happened: `Missing: we didn't find the record in the system, even after checking past the deadline`.

On a `mismatch`, that line includes the real values from your database (`start_time: expected 10:00, got 11:00:00`), so they're sent to Langfuse too.

Once the verdict is final, it also shows up as a `verilays.check` span nested under the tool call (see below). The score can change, for example from `verified` to `ambiguous`; the span is sent once.

### Braintrust, Phoenix or any OpenTelemetry backend

The worker sends each final verdict as a `verilays.check` span, nested under the tool call's span, in the same trace. Install the extra where the worker runs:

```
pip install "verilays[otel]"
```

And give the worker one of these in `.env`:

```
# Any OTLP backend (Phoenix, Jaeger, an OTel Collector, ...): the standard OTel variables
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
OTEL_EXPORTER_OTLP_HEADERS=api_key=...

# Braintrust
BRAINTRUST_API_KEY=sk-...
BRAINTRUST_PARENT=project_name:my-agent
```

With only the Langfuse keys above, the span goes to Langfuse. If several are set, `OTEL_EXPORTER_OTLP_*` wins, then Braintrust, then Langfuse: the span goes to one place. To send it to several, point `OTEL_EXPORTER_OTLP_ENDPOINT` at an OTel Collector.

The span carries the verdict as GenAI evaluation attributes, on the span and on a `gen_ai.evaluation.result` event: `gen_ai.evaluation.score.label` is the status, `gen_ai.evaluation.score.value` is 1 for `verified` and `verified_late` and 0 otherwise, and `gen_ai.evaluation.explanation` is the same text Langfuse gets. Braintrust turns the event into a score.

It's sent once, when the status is final: `verified` after its deadline, `missing` and `mismatch` after the late window, the others as soon as they're set. Only actions that ran inside a trace are sent. If the backend is down, the worker logs a warning and sends it again on its next pass.

### Alerts to a webhook

Give the worker a URL in `.env`, and it POSTs each failure there as JSON, each change in a tool's [trust](#trust-per-tool), each [change to a sealed verdict](#re-checks), and each chain's latest [fingerprint](#sealed-verdicts):

```
VERILAYS_WEBHOOK_URL=https://your-app.example.com/verilays-alerts
```

It sends `missing`, `mismatch`, `ambiguous` and `expired`, once each, only when the status is final. A `missing` or `mismatch` is sent when its late window ends (twice the deadline), since a later check could still find the write and make it `verified_late`. So with a 1 hour deadline, a mismatch alert arrives up to 2 hours after the tool ran.

The body's `text` explains what happened in plain sentences, so a Slack incoming webhook shows it as the message. The other fields are for code: `action_id`, `tool_name`, `status`, `checker_version`, `evidence`, `error`, the saved `params` and `result`, `run_id` and `span_id` (`null` when the tool ran outside a trace), `client` (`null` for a call with none) and `chain_entry` (the `seq` and `hash` of the action's newest entry in its [chain](#sealed-verdicts), `null` if it couldn't be sealed). If the webhook is down, the worker logs a warning and tries again on its next pass. A redirect counts as not delivered, so give the final URL. An alert can arrive twice, so use `action_id` to skip one you've already seen.

**When a tool's trust changes**, the worker sends a second kind of message, one with an `event` field:

```json
{
  "event": "trust_changed",
  "text": "issue_refund lost trust: mismatch on 3 Dec, action 6b909e47: 1 failure in the last 50, allows 0. It was trusted, 50 of the last 50 clean.",
  "tool_name": "issue_refund",
  "previous_state": "trusted",
  "state": "not_trusted",
  "reason": "mismatch on 3 Dec, action 6b909e47: 1 failure in the last 50, allows 0"
}
```

It also carries the counts (`clean`, `failures`, `unknown`, `waiting`), the rule (`needs`, `allowed_failures`, `since`), `last_failure` and `clean_since`. It has no `action_id` or `status`, so if your code reads those, check for `event` first: a message your endpoint rejects is sent again on every pass.

You get one message each time a tool loses trust, earns it, or goes from new to not trusted. The first time the worker watches your store it only notes where each tool stands, so upgrading is quiet. A tool you add later starts as new, so you hear about it if it fails or earns trust. If the webhook is down while a tool changes and changes back, there's nothing left to say and no trust message is sent; the failure message still is.

To see it by hand, run `uv run python tests/webhook_receiver.py`, set `VERILAYS_WEBHOOK_URL=http://127.0.0.1:8765/` for the worker, and give one tool `trust={"needs": 1}`. Call it once with a write that works: after its deadline the message says it's trusted. Call it again so the write doesn't happen: after twice the deadline it says the tool lost trust.

### Ask from an agent (MCP)

`verilays mcp` is a read-only MCP server over the action store, so an agent can ask "what failed?". It runs with [`uv`](https://docs.astral.sh/uv/), which downloads `verilays` from PyPI the first time it starts:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Add it to Claude Code:

```
claude mcp add verilays -e VERILAYS_DSN=postgresql://... -- uvx --from "verilays[mcp]" verilays mcp
```

Or to Claude Desktop: open Settings → Developer → Edit Config, add this to `claude_desktop_config.json`, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "verilays": {
      "command": "/Users/you/.local/bin/uvx",
      "args": ["--from", "verilays[mcp]", "verilays", "mcp"],
      "env": {
        "VERILAYS_DSN": "postgresql://user:password@host:5432/dbname"
      }
    }
  }
}
```

`command` is the full path that `which uvx` prints, because Claude Desktop doesn't use your shell's `PATH`. `VERILAYS_DSN` is the action store, the database you pass to `verilays.init`.

For any other MCP client, `pip install "verilays[mcp]"` and point it at the command `verilays mcp`, with `VERILAYS_DSN` set.

Its tool `list_actions` returns the same actions `verilays report` lists under "Needs attention", newest first, at most 50. It leaves out verdicts that can still change, such as a `mismatch` before its deadline or a `missing` inside its late window. Each action has a `reason` (the report's line), the `diff`, the saved `params`, and the `run_id` and `span_id` of the trace.

Its tool `summary` answers "which tools can I rely on?": one line for the whole agent, and each tool's trust, the same answer [`verilays.trusted()`](#trust-per-tool) gives (after you change a tool's rule, from its next action). Toward trust, `verified` and `verified_late` are clean; `mismatch`, `missing`, `failed` and any duplicate are failures; `ambiguous`, `expired` and `check_error` are shown as unknown and not counted; `pending` and a verdict that can still change aren't counted yet.

To try it by hand, point the server at your store and tell your agent: *"Ask Verilays which of my agent's tools I can rely on, and why not the others."* Name Verilays, or a coding agent may think you mean its own tools.

It also gives each tool's counts: what needs attention by status, how many verified, how many repeated an earlier action, and what's still being checked. For a `mismatch`, `by_field` names the fields that differed, with `failing_since`, when each field started failing, so a new break stands out from an old one. `since` (e.g. `"1h"`) compares it with the window before. It never changes trust.

`uvx` reuses the version it installed first. To update to the newest release, run `uvx --refresh --from "verilays[mcp]" verilays mcp` once.

The server runs on your machine over stdio, with no port, and opens the action store read-only. A read-only database user is still a good idea.

### Trust per tool

`verilays report` opens with each tool's trust: can you rely on it, judged by its own recent verdicts.

```
51 of 52 clean across 3 tools: 1 trusted, 1 not trusted, 1 new
book_appointment  trusted      50/50           50 of the last 50 clean
cancel_booking    new          1/1, 1 unknown  checked 1 time, needs 50
issue_refund      not trusted  0/1             mismatch on 3 Dec, action 6b909e47: 1 failure in the last 1, allows 0
```

The default rule is **no failures in the last 50 counted actions**:

- **trusted**: it has 50 counted actions, and none failed.
- **not trusted**: at least one of them failed. Once 50 clean actions have followed, it's trusted again.
- **new**: nothing failed, but it has fewer than 50.

Set a tool's own rule on its decorator, any decorator:

```python
@verilays.action.postgres("issue_refund", table="orders", lookup_field="order_id",
                          expected={"status": "REFUNDED"},
                          trust={"needs": 200, "allowed_failures": 2, "since": "2026-12-07"})
```

| setting | means | default |
|---|---|---|
| `needs` | how many of the newest counted actions the rule looks at | 50 |
| `allowed_failures` | how many of those may fail; less than `needs` | 0 |
| `since` | count only from this date or ISO timestamp (UTC unless it says otherwise), for example after you change the prompt or model | all history |

A setting that makes no sense (`needs: "50"`, a misspelled name) logs a warning and the tool is judged by the defaults. It still runs and is still checked.

The rule is saved with each action, so the report and the MCP server read the same one. After you change it, your app uses the new rule at once, and those two catch up with the tool's next action. A store from an older version gets the new column from your app or the worker when it starts or between checks; that takes a database user who owns `verilays_actions`, and until then those two judge by the defaults.

What counts:

| counts as | actions |
|---|---|
| clean | `verified`, `verified_late` |
| failure | `mismatch`, `missing`, `failed`, and any duplicate, even a verified one |
| unknown (shown, not counted) | `ambiguous`, `expired`, `check_error` |
| waiting (shown, not counted yet) | `pending`, and a verdict that can still change |

So a failure counts when it's final: a `mismatch` or `missing` shows under "Needs attention" right away, and counts against the tool once its late window ends (twice the deadline). Until then the score says how many are still waiting, as in `50/50, 1 waiting`, so `trusted` next to a number waiting can still change.

Your app can ask too, for example to send refunds to a person while that tool isn't trusted:

```python
record = verilays.trusted("issue_refund")  # after verilays.init(dsn)
if not record:                             # true only when trusted
    ask_a_person(record.reason)
```

`record.state` is `"trusted"`, `"not_trusted"` or `"new"`, and the record also has the counts and the last failure. The call never raises. If the history can't be read within a second (`timeout="3s"` changes that), the answer is not trusted. It waits for the database on the calling thread, so in async code run it with `asyncio.to_thread`. Verilays never blocks or approves anything itself.

To see it by hand, run the [demo](#demo): its report opens with the trust of each tool, and `create_booking` is not trusted. Then add `trust={"needs": 5, "allowed_failures": 3}` to its decorator in `examples/bookings_demo/__main__.py` and run it again: with three failures allowed, it reads `trusted`, and still does a minute later, when the mismatched booking counts against it too (the missing one is older than the last five).

### Sealed verdicts

Your action store is your own Postgres, so a client who asks "did that really happen?" has to take your word for the row. The worker therefore seals every final verdict into a chain: each entry holds a SHA-256 of the verdict and of the entry before it. A verdict that is changed, removed or moved afterwards no longer adds up.

When someone asks about an action, hand them its proof:

```bash
verilays proof 6b909e47-3c1a-4a43-9f2e-0d6c5b8e7a10   # writes proof-6b909e47-....json
```

They check it themselves, with no database, no network and no settings:

```bash
verilays verify proof.json --head <a fingerprint they received earlier>
```

`verify` prints the verdict (tool, status, what was looked up, when it became final, which version checked it) and exits 1 with `NOT VERIFIED`, naming the entry, if anything was changed, is missing or is out of order.

- **What the hash covers:** the action id, tool, system, status, evidence, checker version, duplicate, when it became final, its place in the chain and the previous hash. Each entry's content is a JSON text, and the hash is the SHA-256 of exactly that text in UTF-8; the proof file carries the text as it is.
- **When it's sealed:** `verified` once its deadline passes, `mismatch` and `missing` when the late window ends, `verified_late`, `ambiguous`, `expired` and `failed` on the next pass. Verdicts already final when you upgrade are sealed on the first pass, oldest first.
- **The head** is the newest entry's hash (`verilays proof` prints it, and the worker [sends it to your webhook](#heads-through-the-webhook)). Without one received earlier, a proof only shows that it agrees with itself: whoever holds the database could rebuild the whole chain, and whoever hands over the file could leave off its last entries. From the moment someone holds a head, nothing sealed under it can change or be left off without `--head` failing, so check with the newest head you have.
- **What it doesn't prove:** that the check itself was honest. You run the worker.
- **What is sealed of the evidence:** the names of the fields that differed, never their values: a tool that names the wrong record would put another customer's data in this one's proof. A built-in check also seals what it looked up (the tool's own value, such as the booking id). Of a custom check's evidence, only the field names in `diff` are sealed. The values stay in the action's row, where you can still read them.
- **What a proof contains:** the verdicts sealed in that action's chain from the asked action onwards, with that evidence. Hand a proof only to someone who may see all of them: a client's proof to that client, and a default-chain proof to no client (see below).

The chain is in the `verilays_chain` table, which Verilays only ever adds to. What is sealed of a verdict is copied into it, so deleting an action's row doesn't delete that.

To see it by hand on [DBOS's refunds agent](https://github.com/dbos-inc/dbos-demo-apps/tree/main/python/reliable-refunds-langchain): decorate its `process_refund` tool with `@verilays.action.postgres("process_refund", table="purchases", lookup_field="order_id", expected={"order_status": "REFUNDED"})`, make a refund, and run the worker until the deadline passes. Then:

1. `verilays proof <action_id> --out proof.json`, with the id from `verilays report` or the worker's log.
2. `verilays verify proof.json` reads `Intact`.
3. Edit the verdict in Postgres: `UPDATE verilays_chain SET content = replace(content, '"verified"', '"mismatch"');`
4. `verilays proof` and `verilays verify` again: `NOT VERIFIED: entry 1 was changed after it was sealed`.

#### One chain per client

When one agent works for several clients, say which one each request is for:

```python
with verilays.client("clinic-a"):
    agent.invoke(message)
```

Every action recorded inside the block belongs to that client and is sealed into that client's own chain, numbered from 1, so Clinic A's proof holds nothing about Clinic B. A duplicate is only ever of the same client's earlier call. Calls with no client share the default chain, so with one client you change nothing.

- The block follows async code, and the innermost one wins. `@verilays.client("clinic-a")` also works on a function or an async function.
- It doesn't follow work you hand to a thread, a job queue or another process, or a job your framework finishes after a restart (DBOS resuming a workflow after a crash, say). Open the block there, or name the argument that carries the client: `@verilays.action.postgres(..., client_from="customer")` (with `verilays.langgraph`, a state field). The name isn't saved with the other arguments.
- Give `client_from` an argument your code fills in, never one the model chooses: a wrong name puts the action in another client's chain. When the block and the argument disagree, the action is recorded for neither, with a warning.
- Don't `yield` inside the block: in a generator (a streamed response, say) the name can be lost, or reach the code reading it.
- A name that isn't a string of 1 to 200 characters is recorded as no client, with a warning. The tool still runs. Pass `str(tenant_id)` if your ids are numbers or UUIDs.
- An action's client is set when it's recorded, so verdicts from before you added the block stay in the default chain. A proof from that chain holds every later verdict with no client, so don't hand it to a client; `verilays proof` reminds you.
- If the store has no `client` column yet (your app's database user doesn't own the table, and the new worker hasn't run), a call inside the block runs but isn't checked, with a warning, rather than being recorded without its client.

To see one chain per client on the same agent:

1. Wrap each chat in its customer's block. The demo has one chat for everyone, so in `reliable_refunds/main.py` add `customer: str` to `ChatSchema`, give each customer their own `thread_id` in `chat_workflow`, and indent its body (the `stream` call and the loop that reads it) under `with verilays.client(chat.customer):`.
2. Make a refund as each of two customers, then run the worker until the deadline passes: `curl localhost:8000/chat -H 'content-type: application/json' -d '{"customer": "dana", "message": "Refund order 1"}'`, then the same for `yossi` with another order.
3. `verilays proof <action_id>` for each refund.
4. `verilays verify` each file: it names its own client, and neither file contains the other's name or order.

#### Heads through the webhook

A proof is only as good as a fingerprint someone already holds. With `VERILAYS_WEBHOOK_URL` set, the worker sends each chain's head there, one message per client:

```json
{
  "event": "chain_head",
  "text": "clinic-a: 42 checks sealed. Latest fingerprint 9c1e...64 characters...a3f9, 7 Dec 14:05 UTC.",
  "client": "clinic-a",
  "head": "9c1e...a3f9",
  "entries": 42,
  "final_at": "2026-12-07T14:05:00+00:00"
}
```

A chain that has new verdicts sends its head at most every 5 minutes, and a quiet one once an hour, so silence means something broke. Forward each client its own `chain_head` messages, and they have something to check your proof against, which you can't take back. Forward only those: never give a client the channel your webhook posts to, which holds every client's names and failures. Without a webhook the chain is still built and nothing is sent. If the webhook is down, the head is sent on a later pass.

To see it by hand:

1. Point `VERILAYS_WEBHOOK_URL` at a Slack incoming webhook (or run `uv run python tests/webhook_receiver.py` and use `http://127.0.0.1:8765/`), and start the worker.
2. Make a refund for each of two clients, as above. When their deadlines pass, one head per client arrives.
3. `verilays proof <action_id> --out proof.json` for one of them.
4. `verilays verify proof.json --head <the fingerprint from its message>` reads `This verdict is sealed under the head you gave`.

#### Re-checks

A sealed verdict is never rewritten. Upgrading checks nothing again by itself. If the action's row later says something else, the worker adds an entry that names the one it replaces, once the new verdict is final. It is a `recheck` when a check wrote the new values (you set the row back to `pending` and a newer version checked it again, say), and `changed` when anything else did, such as an edit by hand. `verilays verify` shows both entries, and the webhook hears about it once:

```json
{
  "event": "recheck",
  "text": "book_appointment action 6b909e47 for clinic-a was re-checked by verilays 0.1.0: was verified, now mismatch.",
  "client": "clinic-a",
  "action_id": "6b909e47-...",
  "tool_name": "book_appointment",
  "previous_status": "verified",
  "status": "mismatch",
  "previous_checker_version": "0.0.8",
  "checker_version": "0.1.0",
  "chain_entry": {"seq": 43, "hash": "b7a0...e215"}
}
```

For an edit no check made, the `event` is `changed_without_check` and the `text` says `was changed with no new check by the worker`. The worker looks at rows whose `updated_at` is newer than their latest entry, so an edit that leaves `updated_at` alone adds nothing; the sealed entry still says what was found. A record that was found on time stays `verified` when checked again later, not `verified_late`. A new verdict that is a failure also sends the usual alert, if that action never sent one.

To see it by hand, with the webhook from the steps above:

1. Take a `verified` action that is already sealed, and change its record in your own database so it no longer matches.
2. Have it checked again: `UPDATE verilays_actions SET status = 'pending', updated_at = now() WHERE action_id = '<action_id>';`
3. Run the worker. Once twice the action's deadline has passed since the call, the re-check notice arrives.
4. `verilays proof <action_id> --out proof.json`, then `verilays verify proof.json`: the original verdict, then `Checked again (entry …)`.

## How it works

1. The decorator runs your tool unchanged, then records the tool name, a deadline and what the worker needs to check: for `action.postgres`, only the lookup field and the compared fields. A custom `verify=` check also saves the tool's arguments and result.
2. The worker picks up pending actions and looks the record up in your database. It opens that connection read-only, so the database refuses any write from it even if the user in the URL could write. A read-only user is still a good idea.
3. It keeps checking until the deadline, and a `missing` or `mismatch` action keeps being checked through the late window after it (twice the deadline in all). Found with the right values is `verified` — or `verified_late` when it only shows up after the deadline — different values is `mismatch`, and still not there when the late window ends is `missing`.

If Verilays can't record a call, your tool still runs and returns as normal. It never breaks your agent.

Everything runs in your infrastructure: the action store is your Postgres, and the worker is your container (`Dockerfile`, configured with env vars only). Nothing is sent to us. If you turn on Langfuse, an OpenTelemetry backend or a webhook, verdicts go to your own project, backend or URL.

## Statuses

| status | meaning |
|---|---|
| `pending` | not found yet; checked again until the deadline |
| `verified` | the write is there, with the right values |
| `verified_late` | the write is there with the right values, but was first seen after the deadline, inside the late window (the report and the Langfuse score say how late) |
| `mismatch` | the write is there, with different values (the report shows the diff); for a delete tool, the record is still there |
| `missing` | still not found when the late window ends (twice the deadline) |
| `ambiguous` | verified, then changed or deleted before the deadline |
| `failed` | the tool raised; the agent got the same exception |
| `expired` | the check kept failing, or couldn't decide (a lookup that matches two rows), until the late window ended, so we never found out |
| `check_error` | the worker is set up wrong (e.g. a missing `VERILAYS_POSTGRES`); retried when it restarts |

An action with the same `fields_to_compare` values as one inside `duplicate_window` (default `1m`) is listed as a duplicate of it.

Every verdict also records the version of Verilays that produced it (`checker_version` in the store, the webhook payload and the MCP action; "checked by verilays …" in the report and the Langfuse comment), so a verdict can be re-audited against the exact rules that made it.

## What it doesn't do (yet)

- **Postgres, MySQL and Google Calendar checks are built in.** For anything else, write the check yourself (below).
- **It only sees actions that go through a wrapped tool.** If the agent never calls the tool, there's nothing to check.
- **It checks that the record matches what the agent passed, not whether it was the right action.**
- **A row that already existed with the same values reads as `verified`.**
- **The tool has to return the lookup key** (`{"id": 42}`).

### Not Postgres or MySQL?

Write the check yourself and pass it as `verify=`. It gets the tool's arguments, its result and the action's row, and returns a `CheckResult`:

```python
from verilays.checks import CheckResult

def order_exists(params, result, row):
    order = shop_api.get_order(result["id"])
    if order is None:
        return CheckResult.not_found()
    if order["amount"] != params["amount"]:
        return CheckResult.mismatch(diff={"amount": {"expected": params["amount"], "got": order["amount"]}})
    return CheckResult.verified()

@verilays.action(system="shop-api", verify=order_exists, deadline="2m")
def create_order(customer, amount): ...
```

The worker has to import that function, so run it from your agent's project, in the same environment, and point it at your module:

```
verilays worker --app myagent.tools --every 10
```

It reads its settings from a `.env` in the folder it runs in (`VERILAYS_DSN`, plus whatever your check needs), or from another file with `--env-file path/to/.env`. A variable already set in the shell wins over the file.

## What's next

What we plan to build is in the [issues](../../issues): checks for more systems, more ways to catch a bad action, and more ways to see the results. Give a 👍 to the ones you want, and we build the most wanted first.

Something Verilays missed, or caught? A system it should check? [Open an issue](../../issues). We read every one.

Want to build one yourself? [CONTRIBUTING.md](CONTRIBUTING.md) shows how, and issues labelled `good first issue` are a good place to start.

## Demo

Needs only Docker. From a clean checkout (`git clone https://github.com/yinoni/verilays && cd verilays`):

```
docker compose run --build --rm demo
```

It starts Postgres and runs a booking agent through eight scenarios while the worker checks every 3 seconds. After the 40-second deadline it prints `verilays report`. About a minute in all.

The `connection refused` warning in the output is on purpose: it's the "store down" scenario, where the tool still runs.

| scenario | what the tool does | outcome |
|---|---|---|
| happy path | writes the row | `verified` |
| silent no-op | returns `{"id": 999}`, writes nothing | `missing` at the deadline |
| wrong values | saves 11:00 instead of 10:00 | `mismatch`, with the diff |
| late write | returns the id now, writes the row 15s later | `verified` on a later check |
| duplicate | the same booking twice | the second is listed as a duplicate |
| overwritten | writes the row; someone moves it to 12:00 after it was verified | `ambiguous` |
| tool raises | raises `RuntimeError` | `failed`; the agent gets the same exception |
| store down | works, but the action store can't be reached | not recorded; a warning is logged |

## License

[Apache-2.0](LICENSE)
