"""Vapi call export → actions. Pairs each tool call with its result by tool-call id."""
import json

from .types import Action


def _parse_args(value):
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_result(value):
    if isinstance(value, dict):
        return value, True
    if value is None or value == "":
        return None, True
    if not isinstance(value, str):
        return None, False
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None, False
    return (parsed, True) if isinstance(parsed, dict) else (None, False)


def read_vapi_actions(data):
    """data: one call dict or a list of calls, each with messages."""
    calls = data if isinstance(data, list) else [data]
    actions = []
    for call in calls:
        agent = str(call.get("assistantId") or call.get("assistant_id") or "")
        time = str(call.get("startedAt") or call.get("createdAt") or call.get("created_at") or "")
        ended_at = call.get("endedAt") or call.get("ended_at") or None
        pending = {}
        for message in call.get("messages") or []:
            role = message.get("role")
            if role == "tool_calls":
                for tc in message.get("toolCalls") or message.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    tid = tc.get("id")
                    if not tid:
                        continue
                    pending[tid] = {
                        "name": fn.get("name") or tc.get("name") or "",
                        "arguments": _parse_args(fn.get("arguments") or tc.get("arguments")),
                    }
            elif role in ("tool_call_result", "tool"):
                tid = message.get("toolCallId") or message.get("tool_call_id")
                if tid not in pending:
                    continue
                result, readable = _parse_result(message.get("result") or message.get("content"))
                info = pending.pop(tid)
                actions.append(Action(
                    call_id=str(tid),
                    time=time,
                    agent=agent,
                    tool=str(info["name"] or message.get("name") or ""),
                    arguments=info["arguments"],
                    result=result,
                    result_readable=readable,
                    trace_id=str(call.get("id") or ""),
                ended_at=ended_at,
                ))
        # Invocations with no result yet still become actions (empty result).
        for tid, info in pending.items():
            actions.append(Action(
                call_id=str(tid),
                time=time,
                agent=agent,
                tool=str(info["name"]),
                arguments=info["arguments"],
                result=None,
                result_readable=True,
                trace_id=str(call.get("id") or ""),
                ended_at=ended_at,
            ))
    return actions
