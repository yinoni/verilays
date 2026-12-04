"""Pull past calls straight from Retell, Vapi or Langfuse, with the team's own key.

Gentle by default: the latest 50 calls (Langfuse: 50 tool calls per tool), chosen from the list before
any call is fetched one by one, at about 5 requests a second. Only reads: it lists calls and gets them.

Keys come from environment variables:
    Retell     RETELL_API_KEY (any key: only list-calls and get-call are used)
    Vapi       VAPI_API_KEY (the private key)
    Langfuse   LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, and LANGFUSE_BASE_URL or LANGFUSE_HOST
Each platform's address can be changed with RETELL_BASE_URL / VAPI_BASE_URL (tests point them at a fake).
"""
import base64
import csv
import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .compare import time_order
from .langfuse import read_langfuse_actions
from .retell import read_retell_actions
from .types import Action
from .vapi import read_vapi_actions

PLATFORMS = ("retell", "vapi", "langfuse")
DEFAULT_SAMPLE = 50
DEFAULT_SINCE = "7d"
TIMEOUT_SECONDS = 15
# Langfuse without --tool lists every TOOL observation in the window; stop scanning after this many.
LANGFUSE_MAX_SCAN = 5000
NOT_FETCHED = "(call not fetched)"


class PullError(Exception):
    """The pull can't start or list calls (no key, refused key, platform down); the message says why."""


class _HttpError(Exception):
    def __init__(self, status, text):
        super().__init__(f"HTTP {status}: {text[:200]}" if status else text)
        self.status = status


class _Http:
    def __init__(self, limiter, headers):
        self.limiter = limiter
        self.headers = {"Accept": "application/json", **headers}

    def _send(self, request):
        self.limiter.wait()
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as e:
            raise _HttpError(e.code, e.read().decode("utf-8", "replace")) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise _HttpError(None, f"couldn't reach {request.full_url.split('?')[0]}: {e}") from e
        except json.JSONDecodeError as e:
            raise _HttpError(None, f"the answer wasn't JSON: {e}") from e

    def get(self, url, params=None):
        if params:
            url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
        return self._send(urllib.request.Request(url, headers=self.headers))

    def post(self, url, body):
        headers = {**self.headers, "Content-Type": "application/json"}
        return self._send(urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers,
                                                 method="POST"))


@dataclass
class Pulled:
    """What a pull got: the actions, and the window and sample for the report's first lines."""
    platform: str
    actions: list
    since: datetime
    until: datetime
    # Calls (Retell, Vapi) or tool calls (Langfuse) taken, and how many the window held (None: unknown).
    taken: int
    total: int | None
    unit: str
    sample: int | None

    def summary(self):
        window = f"{_iso(self.since)} to {_iso(self.until)}"
        if self.total is not None and self.total > self.taken:
            took = f"checked the latest {self.taken} of {self.total} {self.unit}"
        elif self.total is None and self.sample and self.taken >= self.sample:
            took = f"checked the latest {self.taken} {self.unit} (there may be more: --sample all for every one)"
        else:
            took = f"checked all {self.taken} {self.unit}"
        failed = sum(1 for action in self.actions if action.fetch_error)
        tail = f"; {failed} couldn't be fetched" if failed else ""
        return f"Pulled from {self.platform.capitalize()}, {window}: {took}{tail}."


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms(moment):
    return int(moment.timestamp() * 1000)


_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_moment(text, now=None):
    """"7d" (or 30m, 12h, 2w) → that long before now; an ISO time as is (UTC when it has no zone)."""
    now = now or datetime.now(timezone.utc)
    match = re.fullmatch(r"\s*(\d+)\s*([mhdw])\s*", str(text))
    if match:
        return now - timedelta(**{_UNITS[match[2]]: int(match[1])})
    try:
        moment = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        raise PullError(f"a time must be a duration like 7d or an ISO time, got {text!r}") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def parse_sample(text):
    """"50" → 50; "all" → None (no limit)."""
    if str(text).strip().lower() == "all":
        return None
    try:
        sample = int(text)
    except ValueError:
        raise PullError(f"--sample must be a number or all, got {text!r}") from None
    if sample < 1:
        raise PullError("--sample must be at least 1, or all")
    return sample


def _key(name, platform):
    value = os.environ.get(name)
    if not value:
        raise PullError(f"{name} is not set: set it to the team's {platform} key to pull calls from {platform}")
    return value


def _not_fetched(call_id, agent, time, error):
    """A call listed but not fetched: one unchecked action with the reason, and the run carries on."""
    return Action(call_id=str(call_id), time=time or "", agent=agent or "", tool=NOT_FETCHED, arguments={},
                  fetch_error=str(error))


def _listing_failed(platform, error):
    if error.status in (401, 403):
        return PullError(f"{platform} refused the key ({error}). Check it's the right key and can read calls.")
    return PullError(f"couldn't list {platform} calls: {error}")


def _pull_retell(http, since, until, agents, sample):
    base = os.environ.get("RETELL_BASE_URL", "https://api.retellai.com").rstrip("/")
    criteria = {"start_timestamp": {"type": "range", "op": "bt", "value": [_ms(since), _ms(until)]}}
    if agents:
        criteria["agent"] = [{"agent_id": agent} for agent in agents]
    body = {"filter_criteria": criteria, "sort_order": "descending", "include_total": True,
            "limit": min(sample or 1000, 1000)}
    listed, total = [], None
    try:
        while True:
            page = http.post(f"{base}/v3/list-calls", body)
            total = page.get("total", total)
            listed += page.get("items") or []
            if sample and len(listed) >= sample:
                break
            if not page.get("has_more") or not page.get("pagination_key"):
                break
            body = {**body, "pagination_key": page["pagination_key"]}
    except _HttpError as e:
        raise _listing_failed("Retell", e) from e
    listed = listed[:sample] if sample else listed

    actions = []
    for call in listed:
        call_id = call.get("call_id")
        try:
            full = http.get(f"{base}/v2/get-call/{urllib.parse.quote(str(call_id), safe='')}")
            actions += read_retell_actions(full)
        except _HttpError as e:
            started = call.get("start_timestamp")
            time = _iso(datetime.fromtimestamp(started / 1000, tz=timezone.utc)) if started else ""
            actions.append(_not_fetched(call_id, call.get("agent_id"), time, e))
    return actions, len(listed), total


def _pull_vapi(http, since, until, agents, sample):
    base = os.environ.get("VAPI_BASE_URL", "https://api.vapi.ai").rstrip("/")
    window = {"createdAtGe": _iso(since), "createdAtLt": _iso(until), "limit": 1000}
    listed = []
    try:
        for agent in agents or [None]:
            params = {**window, **({"assistantId": agent} if agent else {})}
            listed += http.get(f"{base}/call", params) or []
    except _HttpError as e:
        raise _listing_failed("Vapi", e) from e
    listed.sort(key=lambda call: call.get("createdAt") or "", reverse=True)
    # The list holds at most 1000 per assistant; more than that, and the total is at least what we saw.
    total = len(listed) if len(listed) < 1000 * len(agents or [None]) else None
    taken = listed[:sample] if sample else listed

    actions = []
    for call in taken:
        try:
            full = http.get(f"{base}/call/{urllib.parse.quote(str(call.get('id')), safe='')}")
            actions += read_vapi_actions(full)
        except _HttpError as e:
            actions.append(_not_fetched(call.get("id"), call.get("assistantId"), call.get("createdAt"), e))
    return actions, len(taken), total


def _langfuse_base():
    return (os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST")
            or "https://cloud.langfuse.com").rstrip("/")


def _pull_langfuse(http, since, until, tools, sample):
    base = _langfuse_base()
    window = {"fromStartTime": _iso(since), "toStartTime": _iso(until), "fields": "core,basic,io"}
    kept, scanned = [], 0
    complete = True
    try:
        for name in tools or [None]:
            # One tool: its own latest N. No tools named: every TOOL observation, the latest N of each name.
            params = {**window, "limit": min(sample or 1000, 1000)}
            params.update({"name": name} if name else {"type": "TOOL"})
            per_name, cursor = {}, None
            while True:
                page = http.get(f"{base}/api/public/v2/observations", {**params, **({"cursor": cursor} if cursor else {})})
                for observation in page.get("data") or []:
                    scanned += 1
                    count = per_name.get(observation.get("name"), 0)
                    if sample is None or count < sample:
                        per_name[observation.get("name")] = count + 1
                        kept.append(observation)
                cursor = (page.get("meta") or {}).get("cursor")
                if not cursor:
                    break
                if name and sample and per_name.get(name, 0) >= sample:
                    complete = False
                    break
                if scanned >= LANGFUSE_MAX_SCAN:
                    complete = False
                    break
    except _HttpError as e:
        raise _listing_failed("Langfuse", e) from e
    return read_langfuse_actions(kept), len(kept), scanned if complete else None


def pull(platform, since, until=None, agents=(), tools=(), sample=DEFAULT_SAMPLE, limiter=None):
    """The platform's calls in the window, sampled, as actions. Raises PullError when it can't list them."""
    from .live import RateLimiter

    until = until or datetime.now(timezone.utc)
    if since >= until:
        raise PullError(f"the window is empty: since {_iso(since)} isn't before until {_iso(until)}")
    limiter = limiter or RateLimiter()
    if platform == "retell":
        http = _Http(limiter, {"Authorization": f"Bearer {_key('RETELL_API_KEY', 'Retell')}"})
        actions, taken, total = _pull_retell(http, since, until, agents, sample)
        unit = "calls"
    elif platform == "vapi":
        http = _Http(limiter, {"Authorization": f"Bearer {_key('VAPI_API_KEY', 'Vapi')}"})
        actions, taken, total = _pull_vapi(http, since, until, agents, sample)
        unit = "calls"
    elif platform == "langfuse":
        pair = f"{_key('LANGFUSE_PUBLIC_KEY', 'Langfuse')}:{_key('LANGFUSE_SECRET_KEY', 'Langfuse')}"
        http = _Http(limiter, {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()})
        actions, taken, total = _pull_langfuse(http, since, until, tools, sample)
        unit = "tool calls"
    else:
        raise PullError(f"unknown platform {platform!r}: use one of {', '.join(PLATFORMS)}")
    if tools and platform != "langfuse":
        actions = [a for a in actions if a.tool in tools or a.fetch_error]
    # Platforms list newest first; the report and the duplicate check read oldest first, like a file.
    actions.sort(key=time_order)
    return Pulled(platform, actions, since, until, taken, total, unit, sample)


def lean_csv(actions, setups):
    """An actions CSV with only the tools the setup checks and only the fields it compares: what a team
    can send instead of a key. `verilays backfill --actions` reads it back.
    """
    rows, argument_names = [], set()
    for action in actions:
        setup = setups.get(action.tool)
        if setup is None or action.fetch_error:
            continue
        names = set(setup.fields_to_compare.values())
        result = None
        if action.result is not None:
            result = {}
        if setup.lookup_field:
            [(_, name)] = setup.lookup_field.items()
            if action.result is not None and name in action.result:
                result = {name: action.result[name]}
            else:
                names.add(name)
        arguments = {name: action.arguments[name] for name in names if name in action.arguments}
        argument_names.update(arguments)
        if not action.result_readable:
            result_text = "(unreadable)"
        else:
            result_text = "" if result is None else json.dumps(result)
        rows.append({"call_id": action.call_id, "time": action.time, "ended_at": action.ended_at or "",
                     "agent": action.agent, "tool": action.tool, "result": result_text,
                     **{name: _cell(value) for name, value in arguments.items()}})
    columns = ["call_id", "time", "ended_at", "agent", "tool", "result", *sorted(argument_names)]
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, restval="", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue(), len(rows)


def _cell(value):
    return json.dumps(value) if isinstance(value, (dict, list)) else ("" if value is None else value)


def send_langfuse_scores(verdicts):
    """Each look-back verdict on a Langfuse observation as the `verilays` score the decorator sends
    (trace = the observation's trace). unchecked isn't a verdict, so it's never sent. Returns the count.
    """
    from verilays import platforms

    from .persist import _evidence

    [langfuse] = [platform for platform in platforms.PLATFORMS if platform.name == "langfuse"]
    client = langfuse()
    sent = 0
    for verdict in verdicts:
        action = verdict.action
        if verdict.no_setup or verdict.status == "unchecked" or not action.trace_id:
            continue
        # One score id per observation, so a rerun replaces the score instead of adding another.
        score_id = uuid.uuid5(uuid.NAMESPACE_URL, f"verilays-lookback:{action.trace_id}:{action.call_id}")
        row = {"action_id": score_id, "run_id": action.trace_id, "span_id": action.call_id}
        client.send(row, verdict.status, _evidence(verdict))
        sent += 1
    client.flush()
    return sent
