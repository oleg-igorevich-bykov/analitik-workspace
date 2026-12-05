from hashlib import sha256
from http.client import IncompleteRead
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from server.agent import Paused, restore_failed_calls, run
from server.mcp import MCP
from server.toolkit import TOOLS
from server.workplace import Workplace


def calls(*items):
    return {"role": "assistant", "tool_calls": [
        {"id": ident, "type": "function",
         "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        for ident, name, args in items
    ]}


def model_results(messages):
    return {message["tool_call_id"]: json.loads(message["content"])
            for message in messages if message["role"] == "tool"}


TRACE = 'Traceback (most recent call last):\n  File "/remote/sandbox.py", line 10, in execute\n' * 12
SIGNATURE = "TypeError: search() got an unexpected keyword argument 'path'"
SERVER_HINT = "HINT: Сигнатура: search(query, scope='all', limit=30) -> list[dict]"


class ToolRegression(unittest.TestCase):
    def test_metadata_schema_guides_discovery_and_details(self):
        fields = next(tool for tool in TOOLS if tool["name"] == "get_metadata")["inputSchema"]["properties"]
        self.assertIn("Тип.Имя", fields["filter"].get("description", ""))
        self.assertIn("синоним", fields["name_mask"].get("description", ""))
        self.assertIn("ПодпискаНаСобытие", fields["meta_type"].get("description", ""))
        self.assertIn("РегламентноеЗадание", fields["meta_type"].get("description", ""))

    def test_mcp_error_keeps_partial_stdout_and_signature_for_model_and_journal(self):
        result = {"stdout": "Module.bsl:25\n", "error": f"{TRACE}{SIGNATURE}\n\n{SERVER_HINT}"}
        connector = MCP("fixture", "fixture")
        events = []
        with patch.object(connector, "rpc", return_value={"isError": True, "structuredContent": result}):
            output = self.turn(connector.call, [
                calls(("search", "rlm_execute", {"code": "search('x', path='cf')"})),
                {"role": "assistant", "content": "Done"},
            ], events)
        detail = model_results(output)["search"]
        self.assertEqual(detail["stdout"], "Module.bsl:25\n")
        self.assertEqual(detail["error_kind"], "signature")
        self.assertIn("search(query, scope='all'", detail["provider_hint"])
        self.assertNotIn("search(query, scope='all'", detail["hint"])
        self.assertIn("rlm_help", detail["hint"])
        logged = next(value for kind, value in events if kind == "result")
        self.assertEqual(logged["full_result"], result)

    def test_tool_errors_offer_specific_recovery_and_keep_distinct_calls_open(self):
        answers = {
            "filter": "Неверный формат имени объекта. Ожидается: Тип.Имя",
            "meta_type": "Неизвестный тип метаданных: EventSubscription",
            "rows": TRACE + "AttributeError: 'list' object has no attribute 'get'",
            "import": TRACE + "ImportError: Import of 'subprocess' is not allowed in the sandbox",
            "bad": SIGNATURE,
        }
        dispatched = []

        def execute(name, args):
            key = next(iter(args)) if name == "get_metadata" else args["code"]
            dispatched.append(key)
            if key in answers:
                return {"error": answers[key]}
            return {"stdout": "OK"}

        output = self.turn(execute, [
            calls(("bad_filter", "get_metadata", {"filter": "битрикс"}),
                  ("bad_type", "get_metadata", {"meta_type": "EventSubscription"}),
                  ("rows", "rlm_execute", {"code": "rows"}),
                  ("import", "rlm_execute", {"code": "import"}),
                  ("bad1", "rlm_execute", {"code": "bad"})),
            calls(("bad2", "rlm_execute", {"code": "bad"}), ("new", "rlm_execute", {"code": "fixed"})),
            {"role": "assistant", "content": "Done"},
        ])
        results = model_results(output)
        self.assertIn("name_mask", results["bad_filter"].get("hint", ""))
        self.assertIn("ПолноеИмя", results["bad_type"].get("hint", ""))
        self.assertEqual(results["rows"]["error_kind"], "result_type")
        self.assertEqual(results["import"]["error_kind"], "sandbox_restriction")
        self.assertEqual(results["bad2"]["error_kind"], "repeated_failure")
        self.assertEqual(dispatched, ["filter", "meta_type", "rows", "import", "bad", "fixed"])

    def test_start_reminds_model_of_available_result_shapes_and_search_scope(self):
        result = {"session_id": "fixture", "available_functions": [
            "search(query, scope='all', limit=30) -> [{text, path}]",
            "safe_grep(pattern, name_hint='', max_files=20) -> {results, candidates_total, scanned_files}  # bounded",
            "find_event_subscriptions(object_name='', limit=None) -> list[dict] | {subscriptions, total, has_more}",
            "find_code_usages(object_ref, kind=None, limit=1000) -> {usages, by_kind}",
        ]}
        output = self.turn(lambda *_: result, [
            calls(("start", "rlm_start", {})),
            {"role": "assistant", "content": "Done"},
        ])
        detail = model_results(output)["start"]
        self.assertIn("safe_grep", str(detail["available_functions"]))
        self.assertIn("subscriptions", str(detail["available_functions"]))
        self.assertIn("usages", str(detail["available_functions"]))
        self.assertIn("частич", detail.get("hint", ""))

    def test_workplace_retries_only_known_reads_and_reports_ambiguous_execution(self):
        class Connector:
            observe = None

            def __init__(self, *_):
                self.dispatched = []

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def tools(self):
                for name in ("rlm_start", "rlm_execute", "rlm_help", "rlm_end"):
                    yield {"name": name, "inputSchema": {"type": "object"}}

            def call(self, name, args):
                payload = args.get("code")
                self.dispatched.append((name, payload))
                if name == "rlm_start":
                    return {"session_id": "fixture"}
                if name == "rlm_end":
                    return {}
                if name == "rlm_help" and self.dispatched.count((name, None)) > 1:
                    return {"result": [{"sig": "read_file(path) -> str"}]}
                if payload == "long()":
                    raise TimeoutError("timed out")
                raise HTTPError("http://fixture", 500, "Internal Server Error", None, None)

        index = Connector()
        response = [
            calls(("start", "rlm_start", {}), ("read", "rlm_help", {"helpers": ["read_file"]}),
                  ("ambiguous", "rlm_execute", {"code": "operation()"}),
                  ("timeout", "rlm_execute", {"code": "long()"})),
            calls(("repeat", "rlm_execute", {"code": "operation()"})),
        ]

        def model(_profile, messages, *_):
            if response:
                return response.pop(0)
            results = model_results(messages)
            self.assertIn("result", results["read"])
            self.assertEqual(results["ambiguous"]["error_kind"], "server_error")
            self.assertTrue(results["ambiguous"]["execution_unknown"])
            self.assertEqual(results["timeout"]["error_kind"], "timeout")
            self.assertTrue(results["timeout"]["execution_unknown"])
            self.assertEqual(results["repeat"]["error_kind"], "repeated_failure")
            self.assertTrue(results["repeat"]["execution_unknown"])
            return {"role": "assistant", "content": "Done"}

        with tempfile.TemporaryDirectory() as directory, patch("server.workplace.MCP", return_value=index), \
                patch("server.agent.completion", side_effect=model):
            app = Workplace(Path(directory) / "history.sqlite")
            app.scope = "fixture"
            app.context = {"repo": "org/conf", "base": "Тест", "index": "fixture", "project": "org-conf-main"}
            app.login = SimpleNamespace(token=lambda: "fixture")
            self.assertEqual(app.answer({"thread": "thread", "question": "Как выполняется отправка новых заявок в битрикс",
                                         "profile": {"model": "fixture"}}, lambda *_: None, threading.Event()), "done")
        self.assertEqual(index.dispatched, [
            ("rlm_start", None), ("rlm_help", None), ("rlm_help", None),
            ("rlm_execute", "operation()"), ("rlm_execute", "long()"), ("rlm_end", None),
        ])

    def test_invalid_toolkit_arguments_never_recover_the_base(self):
        kit = MCP("fixture", "fixture")
        error = "Неверный формат имени объекта. Ожидается: Тип.Имя"

        def rpc(method, _params, notify=False):
            if method == "initialize":
                return {"protocolVersion": "2025-03-26"}
            if method == "tools/list":
                return {"tools": TOOLS}
            if not notify:
                return {"isError": True, "structuredContent": {"success": False, "error": error}}

        with tempfile.TemporaryDirectory() as directory, patch("server.workplace.MCP") as index, \
                patch.object(kit, "rpc", side_effect=rpc):
            index.return_value.__enter__.side_effect = OSError("Индекс отключён")
            app = Workplace(Path(directory) / "history.sqlite")
            app.scope = "fixture"
            app.context = {"repo": "org/conf", "base": "Тест", "index": "fixture", "project": "org-conf-main"}
            app.login = SimpleNamespace(token=lambda: "fixture")
            app.base_settings = {"fixture": True}
            events = []
            with patch.object(app, "toolkit_connection", return_value=kit), \
                    patch.object(app, "recover_base") as recover, patch("server.agent.completion", side_effect=[
                        calls(("bad", "get_metadata", {"filter": "Имя"})),
                        {"role": "assistant", "content": "Done"},
                    ]):
                status = app.answer({"thread": "thread", "question": "Проверь метаданные",
                                     "profile": {"model": "fixture"}}, lambda *event: events.append(event),
                                    threading.Event())
            self.assertEqual(status, "done")
            recover.assert_not_called()
            result = next(data["result"] for kind, data in events if kind == "result")
            self.assertEqual(result["error"], error)
            self.assertEqual(result["error_kind"], "invalid_arguments")

    def test_structured_unknown_outcome_prevents_repeated_execution(self):
        connector = MCP("fixture", "fixture")
        result = {"error": "Lost worker result", "execution_unknown": True}
        with patch.object(connector, "rpc", return_value={"isError": True, "structuredContent": result}) as rpc:
            output = self.turn(connector.call, [
                calls(("initial", "rlm_execute", {"code": "operation()"})),
                calls(("repeat", "rlm_execute", {"code": "operation()"})),
                {"role": "assistant", "content": "Done"},
            ])
        rpc.assert_called_once()
        feedback = model_results(output)["repeat"]
        self.assertEqual(feedback["error_kind"], "repeated_failure")
        self.assertTrue(feedback["execution_unknown"])

    def test_unknown_outcome_survives_resume_and_changed_domains(self):
        messages = [{"role": "user", "content": "Проверь результат выполнения"}]
        snapshots, dispatched = [], []

        def execute(_, args):
            dispatched.append(args["code"])
            if args["code"] == "operation()":
                raise TimeoutError("timed out")
            return {"stdout": "checked"}

        model = calls(("initial", "rlm_execute", {"code": "operation()", "domains": ["код"]}),
                      ("repeat", "rlm_execute", {"code": "operation()", "domains": ["поиск"]}),
                      ("check", "rlm_execute", {"code": "check()"}))
        with patch("server.agent.completion", return_value=model):
            with self.assertRaises(Paused):
                run({}, messages, [], execute, lambda *_: None, threading.Event(), limit=1,
                    save=lambda _kind, _payload, state: snapshots.append(json.loads(json.dumps(state))))
        snapshot = snapshots[-1]
        with patch("server.agent.completion", return_value={"role": "assistant", "content": "Done"}):
            output = run({}, snapshot["messages"], [], execute, lambda *_: None, threading.Event(),
                         pending=snapshot["pending"], failed_calls=snapshot["failed_calls"])
        self.assertEqual(dispatched, ["operation()", "check()"])
        feedback = model_results(output)["repeat"]
        self.assertEqual(feedback["error_kind"], "repeated_failure")
        self.assertIn("результат неизвестен", feedback["error"])

    def test_execution_limit_pause_only_uses_actual_error(self):
        diagnostic = "Execution call limit exceeded: 600 >= 600"
        output = self.turn(lambda *_: {"error": "Other failure", "stdout": f'Example: "{diagnostic}"'}, [
            calls(("example", "rlm_execute", {"code": "read_example()"})),
            {"role": "assistant", "content": "Done"},
        ])
        self.assertIn("Example", model_results(output)["example"]["stdout"])
        with self.assertRaisesRegex(Paused, "лимит сеанса RLM"):
            self.turn(lambda *_: {"error": {"message": diagnostic}}, [
                calls(("limit", "rlm_execute", {"code": "read_file(path)"})),
            ])

    def test_transport_failures_around_response_prevent_reexecution(self):
        for error in (HTTPError("http://fixture", 507, "Insufficient Storage", None, None),
                      HTTPError("http://fixture", 524, "A Timeout Occurred", None, None),
                      IncompleteRead(b"partial", 20)):
            with self.subTest(error=error):
                execute = Mock(side_effect=error)
                output = self.turn(execute, [
                    calls(("first", "rlm_execute", {"code": "operation()"})),
                    calls(("repeat", "rlm_execute", {"code": "operation()"})),
                    {"role": "assistant", "content": "Done"},
                ])
                execute.assert_called_once()
                self.assertTrue(model_results(output)["first"]["execution_unknown"])
                self.assertTrue(model_results(output)["repeat"]["execution_unknown"])

    def test_legacy_checkpoint_recovers_uncertain_rlm_code_from_journal(self):
        old_args = {"code": "operation()", "domains": ["код"]}
        old_key = sha256(json.dumps(["rlm_execute", old_args], sort_keys=True).encode()).hexdigest()
        old = {old_key: {"tool": "rlm_execute", "execution_unknown": True}}
        attempted = {"kind": "tool", "data": {"id": "attempt", "name": "rlm_execute", "args": old_args}}
        unknown = {"kind": "result", "data": {"id": "attempt", "result": {"execution_unknown": True}}}
        for saved, events in ((old, [attempted]), ({}, [attempted, unknown])):
            execute = Mock(return_value={"stdout": "checked"})
            with patch("server.agent.completion", side_effect=[
                calls(("repeat", "rlm_execute", {"code": "operation()", "domains": ["поиск"]}),
                      ("check", "rlm_execute", {"code": "check()"})),
                {"role": "assistant", "content": "Done"},
            ]):
                output = run({}, [{"role": "user", "content": "Проверь результат"}], [], execute,
                             lambda *_: None, threading.Event(), failed_calls=restore_failed_calls(saved, events))
            execute.assert_called_once_with("rlm_execute", {"code": "check()"})
            self.assertTrue(model_results(output)["repeat"]["execution_unknown"])

    def test_long_indent_in_numbered_code_is_ranked_promptly(self):
        subprocess.run([sys.executable, "-c",
                        "from server.context_window import rank; rank('1 | ' + ' ' * 32768 + 'text', set())"],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=5)

    def turn(self, execute, responses, events=None):
        with patch("server.agent.completion", side_effect=responses):
            return run({"model": "fixture"}, [{"role": "user", "content": "Как отправляются заявки?"}], [], execute,
                       lambda *_: None, threading.Event(),
                       save=lambda kind, data, _: events.append((kind, data)) if events is not None else None)
