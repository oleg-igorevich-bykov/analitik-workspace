import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from server.workplace import Workplace


def tool(ident, name, **args):
    return {"id": ident, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class Index:
    def __init__(self):
        self.calls = []
        self.sessions = {}
        self.starts = 0
        self.toolkit_queries = []
        self.observe = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def tools(self):
        for name in ("rlm_start", "rlm_execute", "rlm_end", "execute_query"):
            properties = {"domains": {}, "max_execute_calls": {}} if name == "rlm_start" else {}
            yield {"name": name, "inputSchema": {"type": "object", "properties": properties}}

    def call(self, name, args):
        if name == "execute_query":
            self.toolkit_queries.append(args["query"])
            return {"data": [{"Количество": 7}]}
        if name == "rlm_start":
            self.starts += 1
            ident = f"session-{self.starts}"
            self.sessions[ident] = {}
            self.calls.append((name, ident, args.copy()))
            return {"session_id": ident}
        ident = args["session_id"]
        code = args.get("code")
        self.calls.append((name, ident, code))
        if name == "rlm_end":
            self.sessions.pop(ident, None)
            return {"success": True}
        if ident not in self.sessions:
            raise ValueError(f"Session '{ident}' not found or expired")
        if code == "answer = search_methods('Проведение'); print(answer)":
            self.sessions[ident]["answer"] = "Module.bsl:31"
            return {"stdout": "Module.bsl:31"}
        if code == "print(answer)":
            return {"stdout": self.sessions[ident]["answer"]}
        if code == "print('Module.bsl:31')":
            return {"stdout": "Module.bsl:31"}
        raise AssertionError(f"Unexpected request: {code}")


class RLMResumeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "history.sqlite"
        self.index = Index()
        connector = patch("server.workplace.MCP", return_value=self.index)
        connector.start()
        self.addCleanup(connector.stop)

    def workplace(self, recover=False):
        app = Workplace(self.db, tool_limit=3, recover=recover)
        app.scope = "owner"
        app.context = {"repo": "org/erp", "base": "Тест", "index": "fixture", "project": "org-erp-main"}
        app.kit = SimpleNamespace(url="fixture", bearer="fixture")
        app.login = SimpleNamespace(token=lambda: "fixture")
        return app

    def start(self, app, *pending):
        self.cancelled = threading.Event()
        data = {"thread": "thread", "question": "Проверь проведение", "profile": {"model": "fixture"}}
        model_answer = {"role": "assistant", "tool_calls": [
            tool("start", "rlm_start", query="Найди проведение", domains=["код"]),
            tool("seed", "rlm_execute", code="answer = search_methods('Проведение'); print(answer)"),
            tool("query", "execute_query", query="ВЫБРАТЬ 7 КАК Количество"),
            *pending,
        ]}
        with patch("server.agent.completion", return_value=model_answer):
            self.assertEqual(app.answer(data, lambda *_: None, self.cancelled), "paused")

    def resume(self, app, completion):
        data = {"thread": "thread", "resume": True, "profile": {"model": "fixture"}}
        with patch("server.agent.completion", side_effect=completion):
            self.assertEqual(app.answer(data, lambda *_: None, threading.Event()), "done")

    def test_resume_checks_report_against_tool_result_before_pause(self):
        self.start(self.workplace(), tool("next", "rlm_execute", code="print(answer)"))
        prompts = []

        def respond(_, messages, *_args):
            prompts.append(messages[0]["content"])
            if len(prompts) == 1:
                return {"role": "assistant", "content": json.dumps({
                    "type": "tool_execution_failed", "tool_name": "rlm_start",
                    "tool_call_id": "start", "error": "invented"})}
            return {"role": "assistant", "content": "Поиск продолжен."}

        self.resume(self.workplace(recover=True), respond)
        self.assertEqual(len(prompts), 2)
        self.assertIn("rlm_start завершился успешно", prompts[1])
        self.assertEqual(self.index.starts, 1)

    def test_resume_after_worker_restart_keeps_python_state_and_uses_results_once(self):
        app = self.workplace()
        self.start(app, tool("next", "rlm_execute", code="print(answer)"))

        def finish(_, messages, *_args):
            outputs = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
            self.assertEqual(outputs["next"], {"stdout": "Module.bsl:31"})
            self.assertEqual(outputs["seed"], {"stdout": "Module.bsl:31"})
            self.assertEqual(outputs["query"], {"data": [{"Количество": 7}]})
            return {"role": "assistant", "content": "Проверено."}

        self.resume(self.workplace(recover=True), finish)
        self.assertEqual([(name, sid) for name, sid, _ in self.index.calls],
                         [("rlm_start", "session-1"), ("rlm_execute", "session-1"),
                          ("rlm_execute", "session-1"), ("rlm_end", "session-1")])
        self.assertEqual(self.index.toolkit_queries, ["ВЫБРАТЬ 7 КАК Количество"])

    def test_resume_legacy_http_errors_blocks_same_code_after_worker_restart(self):
        for code, status in (("step_500()", "HTTP Error 500: Internal Server Error"),
                             ("step_502()", "HTTP Error 502: Bad Gateway")):
            with self.subTest(status=status):
                with tempfile.TemporaryDirectory() as directory:
                    self.db = Path(directory) / "history.sqlite"
                    app = self.workplace()
                    self.start(app, tool("repeat", "rlm_execute", code=code))
                    turn = app.journal.active("owner", "thread")["id"]
                    app.journal.record(turn, "tool", {"id": "old-error", "name": "rlm_execute", "args": {"code": code}})
                    app.journal.record(turn, "dispatch", {"id": "old-error", "name": "rlm_execute", "args": {"code": code}})
                    app.journal.record(turn, "result", {"id": "old-error", "result": {"error": status}, "error": True})
                    before = len(self.index.calls)

                    def finish(_, messages, *_args):
                        replies = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
                        self.assertTrue(replies["repeat"]["execution_unknown"])
                        self.assertEqual(replies["repeat"]["error_kind"], "repeated_failure")
                        return {"role": "assistant", "content": "Повтор отменён."}

                    resumed = self.workplace(recover=True)
                    self.resume(resumed, finish)
                    self.assertEqual([name for name, _, _ in self.index.calls[before:]], ["rlm_end"])
                    results = [event["data"]["result"] for event in resumed.journal.events(turn)
                               if event["kind"] == "result"]
                    self.assertTrue(results[-1]["execution_unknown"])

    def test_expired_session_reopens_and_agent_adapts_only_pending_work(self):
        app = self.workplace()
        self.start(app, tool("next", "rlm_execute", code="print(answer)"),
                   tool("other", "rlm_execute", code="print(answer)"))
        self.index.sessions.clear()

        def finish(_, messages, *_args):
            outputs = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
            if "adapted" not in outputs:
                self.assertFalse(outputs["next"]["code_executed"])
                self.assertFalse(outputs["other"]["code_executed"])
                self.assertEqual(outputs["seed"]["stdout"], "Module.bsl:31")
                return {"role": "assistant", "tool_calls": [
                    tool("adapted", "rlm_execute", code="print('Module.bsl:31')")]}
            self.assertEqual(outputs["adapted"]["stdout"], "Module.bsl:31")
            return {"role": "assistant", "content": "Проверено."}

        self.resume(app, finish)
        starts = [args for name, _, args in self.index.calls if name == "rlm_start"]
        self.assertEqual(starts, [{"query": "Найди проведение", "project": "org-erp-main",
                                  "domains": ["код"], "max_execute_calls": 600}] * 2)
        self.assertEqual([(sid, code) for name, sid, code in self.index.calls if name == "rlm_execute"],
                         [("session-1", "answer = search_methods('Проведение'); print(answer)"),
                          ("session-1", "print(answer)"), ("session-2", "print('Module.bsl:31')")])
        self.assertEqual(self.index.toolkit_queries, ["ВЫБРАТЬ 7 КАК Количество"])

    def test_resume_old_turn_that_closed_rlm_on_pause(self):
        app = self.workplace()
        self.start(app, tool("next", "rlm_execute", code="print(answer)"))
        active = app.journal.active("owner", "thread")
        old_snapshot = {k: v for k, v in active["snapshot"].items() if k != "rlm"}
        result = self.index.call("rlm_end", {"session_id": "session-1"})
        app.journal.record(active["id"], "cleanup", {"name": "rlm_end", "result": result}, old_snapshot)

        def finish(_, messages, *_args):
            result = json.loads(messages[-1]["content"])
            self.assertEqual(result["session_id"], "session-2")
            self.assertFalse(result["code_executed"])
            return {"role": "assistant", "content": "Использованы сохранённые результаты."}

        self.resume(self.workplace(recover=True), finish)
        self.assertEqual([(name, sid) for name, sid, _ in self.index.calls],
                         [("rlm_start", "session-1"), ("rlm_execute", "session-1"), ("rlm_end", "session-1"),
                          ("rlm_start", "session-2"), ("rlm_end", "session-2")])
        self.assertEqual(self.index.toolkit_queries, ["ВЫБРАТЬ 7 КАК Количество"])


if __name__ == "__main__":
    unittest.main()
