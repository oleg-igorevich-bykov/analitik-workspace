import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from server.agent import verify_model
from server.catalog import index_for, parse_connection
from server.mcp import MCP
from server.workplace import Workplace


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tail = payload["messages"][-1]
        tools = {item["function"]["name"] for item in payload["tools"]}
        if tail["role"] == "tool":
            result = json.loads(tail["content"])
            expected = {"r1": "rlm_start", "r2": "rlm_execute", "d1": "execute_query"}
            tool = expected.get(tail["tool_call_id"])
            if tool == "rlm_start":
                name, args, call_id = "rlm_execute", {"code": "print('read method')"}, "r2"
            elif tool == "rlm_execute":
                name, args, call_id = "execute_query", {"query": "ВЫБРАТЬ 7 КАК Количество"}, "d1"
            else:
                return self.answer("Проверено: " + str(result.get("control") or result["data"][0]["Количество"]))
        elif "read_control" in tools:
            name, args, call_id = "read_control", {}, "check"
        else:
            name, args, call_id = "rlm_start", {"project": "другой", "query": "найди проведение"}, "r1"
        text = json.dumps(args, ensure_ascii=False)
        self.stream([{"tool_calls": [{"index": 0, "id": call_id, "function": {"name": name, "arguments": text[:1]}}]},
                     {"tool_calls": [{"index": 0, "function": {"arguments": text[1:]}}]}], "tool_calls")

    def answer(self, text):
        self.stream([{"content": text[:5]}, {"content": text[5:]}], "stop")

    def stream(self, chunks, finish):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta in chunks + [{}]:
            packet = {"choices": [{"delta": delta, "finish_reason": None if delta else finish}]}
            self.wfile.write(("data: " + json.dumps(packet) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


class Integration(unittest.TestCase):
    def setUp(self):
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        self.profile = {"url": f"http://127.0.0.1:{self.model.server_port}/v1", "model": "fixture"}

    def test_model_actually_uses_tool_result(self):
        verify_model(self.profile, threading.Event())

    def test_main_then_1c_and_scoped_history(self):
        calls = []
        class Connector:
            def __init__(self, *_):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def tools(self):
                for name in ("rlm_start", "rlm_execute", "rlm_end", "execute_query"):
                    yield {"name": name, "inputSchema": {"type": "object"}}
            def call(self, name, args):
                calls.append((name, args))
                if name == "rlm_start":
                    return {"session_id": "owned"}
                if name == "rlm_execute":
                    return "Module.bsl:31"
                return {"data": [{"Количество": 7}]}
        with tempfile.TemporaryDirectory() as folder, patch("server.workplace.MCP", Connector):
            app = Workplace(Path(folder) / "test.sqlite")
            app.scope = "target-base"
            app.context = {"repo": "team/erp", "base": "Тест", "index": "test", "project": "team-erp-main"}
            app.kit = SimpleNamespace(url="test", bearer="none")
            app.login = SimpleNamespace(token=lambda: "fixture")
            packets = []
            app.answer({"thread": "test", "question": "Проверь движения", "profile": self.profile},
                       lambda kind, data: packets.append((kind, data)), threading.Event())
            self.assertEqual([name for name, _ in calls], ["rlm_start", "rlm_execute", "execute_query", "rlm_end"])
            self.assertEqual(calls[0][1]["project"], "team-erp-main")
            self.assertEqual(calls[1][1]["session_id"], "owned")
            self.assertEqual(len([1 for kind, _ in packets if kind == "result"]), 3)
            _, display, saved = app.load("test")
            self.assertEqual(display[-1]["content"][-1]["text"], "Проверено: 7")
            self.assertEqual(saved[-2]["tool_call_id"], "d1")
            app.scope = "other-base"
            self.assertEqual(app.load("test"), ("", [], []))

    def test_enterprise_addresses(self):
        self.assertEqual(index_for("https://gateway", "Org/erp_bb"), "https://gateway/mcp/org-erp-bb-main-rlm")
        self.assertEqual(parse_connection('Srvr="s";Ref="base";')["target"], "s\\base")
        with self.assertRaises(ValueError):
            parse_connection('Srvr="s";Ref="base";Pwd="secret";')


if __name__ == "__main__":
    unittest.main()
