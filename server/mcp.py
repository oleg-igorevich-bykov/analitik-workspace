from contextlib import suppress
from http.client import HTTPException
from itertools import count
import json
import re
from urllib.error import HTTPError, URLError

from .http import events, http


def error_message(value):
    if isinstance(value, dict):
        value = value.get("message") or value
    return str(value)


def execution_limit_exceeded(value):
    return bool(re.fullmatch(r"Execution call limit exceeded: \d+ >= \d+", error_message(value).strip(), re.I))


class MCPToolError(ValueError):
    def __init__(self, value):
        if isinstance(value, dict):
            self.result = {**value, "error": value.get("error") or "Инструмент сообщил об ошибке без описания."}
        else:
            self.result = {"error": value}
        super().__init__(error_message(self.result["error"])[:600])


def transport_error_kind(error):
    if isinstance(error, HTTPError):
        if error.code in {408, 504}:
            return "timeout"
        if 500 <= error.code < 600:
            return "server_error"
    elif isinstance(error, TimeoutError) or (isinstance(error, URLError) and isinstance(error.reason, TimeoutError)):
        return "timeout"
    elif isinstance(error, (OSError, HTTPException)):
        return "connection_error"
    return None


class MCP:
    def __init__(self, url, token):
        self.url = url
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}"}
        self.ids = count(1)
        self.observe = None

    def rpc(self, method, params, notify=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            payload["id"] = next(self.ids)
        with http(self.url, headers=self.headers, body=json.dumps(payload).encode(), timeout=65) as response:
            if session := response.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = session
            if notify:
                return
            if response.headers.get_content_type() == "text/event-stream":
                packets = (json.loads(s) for s in events(response))
                packet = next((p for p in packets if p.get("id") == payload["id"]), {})
            else:
                packet = json.load(response)
        if method == "tools/call" and packet.get("id") == payload["id"] and "error" in packet:
            raise MCPToolError({"error": packet["error"]})
        if packet.get("id") != payload["id"] or "result" not in packet:
            raise ValueError(str(packet.get("error", "Некорректный ответ MCP"))[:600])
        return packet["result"]

    def __enter__(self):
        try:
            init = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                          "clientInfo": {"name": "analitik-workspace", "version": "0.1"}})
            self.headers["MCP-Protocol-Version"] = init["protocolVersion"]
            self.rpc("notifications/initialized", {}, notify=True)
        except Exception:
            self.close()
            raise
        return self

    def __exit__(self, *error):
        self.close()

    def close(self):
        if self.headers.get("Mcp-Session-Id"):
            with suppress(OSError):
                with http(self.url, method="DELETE", headers=self.headers, timeout=3):
                    pass

    def tools(self):
        params = {}
        for _ in range(25):
            result = self.rpc("tools/list", params)
            yield from result["tools"]
            if not result.get("nextCursor"):
                return
            params = {"cursor": result["nextCursor"]}
        raise ValueError("Слишком много страниц в каталоге MCP.")

    def call(self, name, args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        if self.observe:
            self.observe(result)
        value = result.get("structuredContent")
        if isinstance(value, dict) and value.keys() == {"result"}:
            value = value["result"]
        if value is None:
            content = [item["text"] for item in result.get("content", []) if item.get("type") == "text"]
            value = content[0] if len(content) == 1 else content
        if isinstance(value, str):
            with suppress(ValueError):
                value = json.loads(value)
        if name == "rlm_help" and isinstance(value, dict):
            details = value.get("result")
            if isinstance(details, dict) and details.get("error"):
                raise MCPToolError({**value, "error": details["error"]})
        if result.get("isError") or isinstance(value, dict) and (value.get("error") or value.get("success") is False):
            raise MCPToolError(value)
        return value
