from contextlib import suppress
from itertools import count
import json

from .http import events, http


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
        if value and set(value) == {"result"}:
            value = value["result"]
        if value is None:
            content = [item["text"] for item in result.get("content", []) if item.get("type") == "text"]
            value = content[0] if len(content) == 1 else content
        if isinstance(value, str):
            with suppress(ValueError):
                value = json.loads(value)
        if result.get("isError") or isinstance(value, dict) and (value.get("error") or value.get("success") is False):
            raise ValueError(str(value.get("error") or value if isinstance(value, dict) else value)[:600])
        return value
