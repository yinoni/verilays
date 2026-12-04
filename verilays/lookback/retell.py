"""Retell call export → actions. Pairs tool_call_invocation with tool_call_result by tool_call_id."""
import json
from datetime import datetime, timezone

from .types import Action


def _parse_jsonish(value):
    """Parse a JSON string when it is JSON; keep text otherwise. Dicts/lists pass through."""
    if isinstance(value, (dict, list)):
        return value, True
    if value is None:
        return None, True
    text = str(value).strip()
    if not text:
        return None, True
    try:
        return json.loads(text), True
    except json.JSONDecodeError:
        return text, True


def _ms_time(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _call_time(call):
    if call.get("start_timestamp") is not None:
        return _ms_time(call["start_timestamp"])
    return call.get("start_time") or call.get("created_at") or ""


def _call_end(call):
    """When the call ended: the agent's writes during it land before then."""
    if call.get("end_timestamp") is not None:
        return _ms_time(call["end_timestamp"])
    return call.get("end_time") or None


def read_retell_actions(data):
    """data: one call dict, or a list of calls, each with transcript_with_tool_calls."""
    calls = data if isinstance(data, list) else [data]
    actions = []
    for call in calls:
        agent = str(call.get("agent_id") or call.get("agent") or "")
        time = _call_time(call)
        ended_at = _call_end(call)
        by_id = {}
        for item in call.get("transcript_with_tool_calls") or []:
            role = item.get("role")
            tid = item.get("tool_call_id")
            if role == "tool_call_invocation" and tid:
                args, _ = _parse_jsonish(item.get("arguments"))
                by_id[tid] = {
                    "name": item.get("name") or item.get("tool_name") or "",
                    "arguments": args if isinstance(args, dict) else {},
                    "result": None,
                    "readable": True,
                }
            elif role == "tool_call_result" and tid and tid in by_id:
                content, _ = _parse_jsonish(item.get("content"))
                if isinstance(content, dict):
                    by_id[tid]["result"] = content
                elif content is None:
                    by_id[tid]["result"] = None
                else:
                    by_id[tid]["result"] = None
                    by_id[tid]["readable"] = False
        for tid, info in by_id.items():
            actions.append(Action(
                call_id=str(tid),
                time=time,
                agent=agent,
                tool=str(info["name"]),
                arguments=info["arguments"],
                result=info["result"],
                result_readable=info["readable"],
                trace_id=str(call.get("call_id") or ""),
                ended_at=ended_at,
            ))
    return actions
