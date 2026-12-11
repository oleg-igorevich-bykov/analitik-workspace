"""Verify standalone tool-error reports in assistant text against results of this turn."""
import json
import re

from .mcp import error_message


class ReplyStream:
    """Hold possible JSON reports until checked; publish ordinary prose as it arrives."""

    def __init__(self, publish):
        self.publish = publish
        self.parts = []
        self.start = ""

    def write(self, text):
        if self.parts is None:
            self.publish(text)
            return
        self.parts.append(text)
        start = self.start
        if len(start) < 8:
            chunk = text if start else text.lstrip()
            self.start = start = (start + chunk[:8]).lower()[:8]
        if (start.startswith("{") or "```json".startswith(start) or start.startswith("```json")
                or (start.startswith("```") and start[3:4].isspace())):
            return
        self.flush()

    def flush(self):
        if self.parts:
            self.publish("".join(self.parts))
        self.parts = None


class TagStream:
    """Publish prose immediately while holding an unfinished bracketed tag."""

    def __init__(self, publish):
        self.publish = publish
        self.tail = ''

    def write(self, text):
        value = self.tail + text
        self.tail = ''
        left = value.rfind('[')
        if left > value.rfind(']') and len(value) - left <= 40:
            value, self.tail = value[:left], value[left:]
        if value:
            self.publish(value)

    def flush(self):
        if self.tail:
            self.publish(self.tail)
            self.tail = ''


def reported_failure(content):
    if not isinstance(content, str):
        return None
    text = content.strip()
    if text.startswith("```"):
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.I | re.S)
        if not fence:
            return None
        text = fence[1].strip()
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    name = value.get("tool_name")
    if not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,128}", name):
        return None
    if (value.get("error") or value.get("success") is False or value.get("isError") is True
            or value.get("status") in ("error", "failed") or value.get("type") == "tool_execution_failed"):
        return value
    return None


class TurnToolResults:
    def __init__(self, events=()):
        self.completed = []
        calls = {}
        for event in events:
            data = event["data"]
            if event["kind"] == "tool":
                calls[data["id"]] = (data["name"], data.get("provider_id"))
            elif event["kind"] == "result" and data["id"] in calls:
                self.record(*calls[data["id"]], data.get("full_result", data["result"]), data["error"])

    def record(self, name, call_id, result, failed):
        reason = None
        if failed:
            error = result.get("error") if isinstance(result, dict) else result
            reason = error_message(error or "Инструмент вернул ошибку.")[:1200]
        self.completed.append((name, call_id, reason))

    def verify(self, report):
        name = report["tool_name"]
        call_id = report.get("tool_call_id")
        for called, identifier, reason in reversed(self.completed):
            if called == name and (call_id is None or call_id == identifier):
                if reason:
                    return True, f"Инструмент {name} вернул ошибку. {reason}"
                return False, f"В этом ходе вызов {name} завершился успешно."
        return False, f"В журнале этого хода нет результата для указанного вызова {name}."
