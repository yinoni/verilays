"""A fake Retell, Vapi and Langfuse on this machine, serving the clinic's week from calls.json.

Lets you try `verilays backfill --from ...` without an account. Run it, then paste the lines it prints:

    uv run python examples/lookback/fake_platforms.py

Each platform answers the same calls in its own shape, with the parts of the real API that Verilays uses:
listing calls in a time window (page by page) and getting one call; Retell also updates a call's
metadata (for --write-to-retell). A key of "bad" is refused (401), a Retell key of "readonly" can read but
not update (403), and the calls named in --fail answer 500, so you can see what happens when a platform
says no. --metadata 'call_01={"crm_ticket": "T-88"}' gives a call some metadata of the team's own.
"""
import argparse
import json
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CALLS = Path(__file__).with_name("calls.json")


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _ms(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def _tool_calls(call):
    """[(tool call id, name, arguments text, result text)] of one Retell call."""
    results = {item["tool_call_id"]: item.get("content") for item in call["transcript_with_tool_calls"]
               if item["role"] == "tool_call_result"}
    return [(item["tool_call_id"], item["name"], item["arguments"], results.get(item["tool_call_id"]))
            for item in call["transcript_with_tool_calls"] if item["role"] == "tool_call_invocation"]


def as_vapi(call):
    messages = []
    for tid, name, arguments, result in _tool_calls(call):
        messages.append({"role": "tool_calls",
                         "toolCalls": [{"id": tid, "type": "function",
                                        "function": {"name": name, "arguments": arguments}}]})
        messages.append({"role": "tool_call_result", "toolCallId": tid, "name": name, "result": result})
    started = _iso(call["start_timestamp"])
    return {"id": call["call_id"], "assistantId": call["agent_id"], "createdAt": started,
            "startedAt": started, "status": "ended", "messages": messages}


def as_langfuse(call):
    """Langfuse's v2 observations API sends input and output as JSON text."""
    started = _iso(call["start_timestamp"])
    return [{"id": tid, "traceId": call["call_id"], "type": "TOOL", "name": name, "startTime": started,
             "traceName": call["agent_id"], "input": arguments, "output": result}
            for tid, name, arguments, result in _tool_calls(call)]


class Platforms:
    def __init__(self, calls, fail=(), page_size=1000, empty=(), metadata=None, fail_update=()):
        # Each Retell call's metadata, as update-call left it.
        self.metadata = json.loads(json.dumps(metadata or {}))
        # Calls whose update answers 500.
        self.fail_update = set(fail_update)
        # Calls whose get answers 200 with an empty body (null).
        self.empty = set(empty)
        # The most a list answers at once, whatever the limit asked: smaller shows the paging.
        self.page_size = page_size
        self.calls = sorted(calls, key=lambda call: call["start_timestamp"], reverse=True)
        self.fail = set(fail)
        # Every request, so tests can see what was asked: (method, path, query or body).
        self.requests = []

    def retell_list(self, body):
        criteria = body.get("filter_criteria") or {}
        low, high = (criteria.get("start_timestamp") or {}).get("value") or [0, 2**62]
        agents = {a["agent_id"] for a in criteria.get("agent") or []}
        found = [c for c in self.calls if low <= c["start_timestamp"] <= high
                 and (not agents or c["agent_id"] in agents)]
        start = int(body.get("pagination_key") or 0)
        limit = min(int(body.get("limit") or 50), self.page_size)
        page = found[start:start + limit]
        more = start + limit < len(found)
        # The list leaves the transcript out: it comes with get-call.
        items = [{k: v for k, v in c.items() if k != "transcript_with_tool_calls"} for c in page]
        answer = {"items": items, "has_more": more, "pagination_key": str(start + limit) if more else None}
        if body.get("include_total"):
            answer["total"] = len(found)
        return answer

    def vapi_list(self, query):
        low = _ms(query["createdAtGe"]) if "createdAtGe" in query else 0
        high = _ms(query["createdAtLt"]) if "createdAtLt" in query else 2**62
        if "createdAtLe" in query:
            high = _ms(query["createdAtLe"]) + 1
        agent = query.get("assistantId")
        found = [as_vapi(c) for c in self.calls if low <= c["start_timestamp"] < high
                 and (agent is None or c["agent_id"] == agent)]
        limit = min(int(query.get("limit", 100)), self.page_size)
        return [{k: v for k, v in c.items() if k != "messages"} for c in found][:limit]

    def langfuse_list(self, query):
        low = _ms(query["fromStartTime"]) if "fromStartTime" in query else 0
        high = _ms(query["toStartTime"]) if "toStartTime" in query else 2**62
        found = [o for c in self.calls if low <= c["start_timestamp"] < high for o in as_langfuse(c)
                 if ("name" not in query or o["name"] == query["name"])
                 and ("type" not in query or o["type"] == query["type"])]
        start = int(query.get("cursor") or 0)
        limit = min(int(query.get("limit") or 50), self.page_size)
        more = start + limit < len(found)
        return {"data": found[start:start + limit], "meta": {"cursor": str(start + limit) if more else None}}

    def get(self, platform, call_id):
        if call_id in self.fail:
            return 500, {"error": "internal error"}
        if call_id in self.empty:
            return 200, None
        [call] = [c for c in self.calls if c["call_id"] == call_id] or [None]
        if call is None:
            return 404, {"error": "not found"}
        if platform == "retell":
            return 200, ({**call, "metadata": self.metadata[call_id]} if call_id in self.metadata else call)
        return 200, as_vapi(call)

    def retell_update(self, call_id, body):
        """Retell's docs don't say whether metadata merges; the fake replaces it, the case that loses data."""
        if call_id in self.fail_update:
            return 500, {"error": "internal error"}
        if not any(c["call_id"] == call_id for c in self.calls):
            return 422, {"error": "Cannot find requested asset under given api key."}
        if "metadata" in body:
            self.metadata[call_id] = body["metadata"]
        return self.get("retell", call_id)


def _handler(platforms):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _route(self, method):
            url = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(url.query))
            body = {}
            if method in ("POST", "PATCH"):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            platforms.requests.append((method, url.path, body or query))
            auth = self.headers.get("Authorization") or ""
            if not auth or auth.endswith(" bad") or auth == "Basic YmFkOmJhZA==":  # "bad:bad"
                return self._answer(401, {"error": "Unauthorized"})
            path = url.path.rstrip("/")
            if method == "PATCH" and path.startswith("/retell/v2/update-call/"):
                if auth.endswith(" readonly"):
                    return self._answer(403, {"error": "This API key can't update calls."})
                return self._answer(*platforms.retell_update(urllib.parse.unquote(path.rsplit("/", 1)[1]), body))
            if method == "POST" and path == "/retell/v3/list-calls":
                return self._answer(200, platforms.retell_list(body))
            if method == "GET" and path.startswith("/retell/v2/get-call/"):
                return self._answer(*platforms.get("retell", urllib.parse.unquote(path.rsplit("/", 1)[1])))
            if method == "GET" and path == "/vapi/call":
                return self._answer(200, platforms.vapi_list(query))
            if method == "GET" and path.startswith("/vapi/call/"):
                return self._answer(*platforms.get("vapi", urllib.parse.unquote(path.rsplit("/", 1)[1])))
            if method == "GET" and path == "/langfuse/api/public/v2/observations":
                return self._answer(200, platforms.langfuse_list(query))
            return self._answer(404, {"error": f"no route {method} {path}"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PATCH(self):
            self._route("PATCH")

    return Handler


def start(calls=None, fail=(), port=0, page_size=1000, empty=(), metadata=None, fail_update=()):
    """Serve in a background thread. Returns (server, platforms, base url); server.shutdown() stops it."""
    calls = json.loads(CALLS.read_text()) if calls is None else calls
    platforms = Platforms(calls, fail, page_size, empty, metadata, fail_update)
    server = ThreadingHTTPServer(("127.0.0.1", port), _handler(platforms))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, platforms, f"http://127.0.0.1:{server.server_address[1]}"


def env(base):
    """The environment variables that point Verilays at the fake (fake keys: any but "bad" works)."""
    return {"RETELL_BASE_URL": f"{base}/retell", "RETELL_API_KEY": "fake-retell-key",
            "VAPI_BASE_URL": f"{base}/vapi", "VAPI_API_KEY": "fake-vapi-key",
            "LANGFUSE_BASE_URL": f"{base}/langfuse", "LANGFUSE_PUBLIC_KEY": "pk-fake",
            "LANGFUSE_SECRET_KEY": "sk-fake"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fail", action="append", default=[], help="A call id that answers 500. Repeatable.")
    parser.add_argument("--metadata", action="append", default=[],
                        help='A Retell call\'s own metadata, CALLID=JSON (e.g. call_01=\'{"crm_ticket": "T-88"}\').')
    parser.add_argument("--fail-update", action="append", default=[],
                        help="A Retell call id whose update answers 500. Repeatable.")
    options = parser.parse_args()
    seeded = {}
    for item in options.metadata:
        call_id, _, value = item.partition("=")
        seeded[call_id] = json.loads(value)
    server, _, base = start(fail=options.fail, port=options.port, metadata=seeded, fail_update=options.fail_update)
    print(f"Fake Retell, Vapi and Langfuse at {base}. In another terminal, paste:\n")
    for name, value in env(base).items():
        print(f"export {name}={value}")
    print("\nCtrl-C stops it.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()
