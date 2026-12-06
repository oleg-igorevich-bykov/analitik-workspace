"""Exercise Workplace.answer with scripted requests and local MCP replies.

Optionally replay the source journal with
    python -m tests.test_bitrix_replay --journal PATH [CONTEXT_WINDOW]
The command prints counts and evidence markers without printing journal contents.
The unittest cases use synthetic data and run without the journal.
"""

from collections import Counter
from http.client import responses
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from server.context_window import SUMMARY
from server.mcp import MCP
from server.toolkit import TOOLS
from server.workplace import Workplace


QUESTION = "Как выполняется отправка новых заявок в битрикс"
RLM_TOOLS = [
    {"name": name, "inputSchema": {"type": "object", "properties": properties}}
    for name, properties in {
        "rlm_start": dict.fromkeys(("query", "project", "domains", "max_execute_calls"), {}),
        "rlm_execute": {"code": {}, "domains": {}, "session_id": {}},
        "rlm_help": {"helpers": {}},
        "rlm_end": {"session_id": {}},
    }.items()
]


def completion_call(identifier, name, args):
    return {
        "id": identifier,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def replay(steps, envelopes, *, window=65536):
    """Replay tool requests. Capture the recipient inputs at the model boundary."""
    requests, emitted, calls = [], [], []
    provider_steps = iter(steps)
    replies = iter(envelopes)

    def rpc(client, method, params, notify=False):
        if method == "initialize":
            return {"protocolVersion": "2025-03-26"}
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return {"tools": TOOLS if client.url == "fixture-toolkit" else RLM_TOOLS}
        if method != "tools/call":
            raise AssertionError(method)
        name = params["name"]
        calls.append((name, params["arguments"]))
        if name == "rlm_end":
            return {"structuredContent": {"success": True}}
        expected_name, response = next(replies)
        if expected_name != name:
            raise AssertionError(f"Expected {expected_name}, received {name}")
        if isinstance(response, int):
            raise HTTPError(client.url, response, responses[response], None, None)
        return response

    def completion(_profile, messages, tools, _cancelled, _delta, _observe_attempt=None):
        requests.append((messages, tools))
        if batch := next(provider_steps, None):
            if isinstance(batch, dict):
                text = batch.get("content") or ""
                for i in range(0, len(text), 7):
                    _delta(text[i:i + 7])
                return batch
            return {"role": "assistant", "tool_calls": batch}
        return {"role": "assistant", "content": "Воспроизведение вызовов завершено."}

    with tempfile.TemporaryDirectory() as directory:
        app = Workplace(Path(directory) / "test.sqlite", tool_limit=100)
        app.scope = "fixture"
        app.context = {"repo": "fixture/project", "base": "Учебная", "index": "fixture-index",
                       "project": "fixture-main"}
        with patch.object(MCP, "rpc", rpc), patch.object(app, "index_token", return_value="fixture"), \
                patch.object(app, "toolkit_connection", side_effect=lambda: MCP("fixture-toolkit", "fixture")), \
                patch("server.agent.completion", side_effect=completion):
            status = app.answer(
                {"thread": "test", "question": QUESTION, "profile": {
                    "model": "replay", "context_window": window, "response_reserve": 2048,
                }},
                lambda kind, result: emitted.append((kind, result)), threading.Event(),
            )
        turn = app.journal.turns(app.scope, "test")[0]
        events = app.journal.events(turn["id"])
        results = {entry["data"]["id"]: app.journal.result(app.scope, "test", entry["data"]["id"])
                   for entry in events if entry["kind"] == "result"}
    return status, requests, emitted, calls, events, results


def envelope(result, *, failed=False):
    return {"structuredContent": {"result": result}, "isError": failed}


def received(messages, identifier):
    return json.loads(next(entry["content"] for entry in messages
                           if entry.get("tool_call_id") == identifier))


def replay_journal(path, window):
    """Inspect the structured journal section. The recorded final answer is unused."""
    _, journal = path.read_text(encoding="utf-8").split("## Журнал инструментов", 1)
    events = [(kind, json.loads(data)) for kind, data in re.findall(
        r"^### [^\n]+? — ([^\n]+)\n\n```json\n(.*?)\n```", journal, re.M | re.S,
    )]
    steps, call_records, replies = [], [], {}
    recorded_results = {}
    for kind, data in events:
        if kind == "Шаг модели" and data["calls"]:
            steps.append([])
        elif kind == "Вызов инструмента":
            call_records.append(data)
            steps[-1].append(completion_call(data["provider_id"], data["name"], data["args"]))
        elif kind == "Ответ MCP":
            replies[data["id"]] = data["response"]
        elif kind == "Результат":
            recorded_results[data["id"]] = data

    envelopes = []
    for call in call_records:
        identifier, name = call["id"], call["name"]
        response = replies.get(identifier)
        if response is None:
            error = recorded_results[identifier]["result"]["error"]
            response = int(re.match(r"HTTP Error (\d{3}):", error)[1])
        envelopes.append((name, response))

    status, requests, _, calls, actual_events, _ = replay(steps, envelopes, window=window)
    actual_results = [event["data"] for event in actual_events if event["kind"] == "result"]
    raw_results = [entry["full_result"] for entry in actual_results]
    model_receipts = {}
    for messages, _ in requests:
        for entry in messages:
            if entry["role"] == "tool":
                model_receipts.setdefault(entry["tool_call_id"], json.loads(entry["content"]))
    final = requests[-1][0]
    evidence = {
        "reset": r"ПопытокПередачи\s*=\s*0",
        "exchange_loading_guard": r"Если\s+Источник\.ОбменДанными\.Загрузка\s+Тогда",
        "queue_selection": r"ПопытокПередачи\s*<=\s*4",
        "received_http_result": r"HTTPОтвет\.КодСостояния\s*=\s*200",
        "increment": r"ПопытокПередачи\s*\+\s*1",
        "subscription_handler": r"event: OnWrite \| CommonModule\.",
    }

    def observed(sources):
        text = [value.get("stdout", "") if isinstance(value, dict) else value for value in sources]
        source = "\n".join(value for value in text if isinstance(value, str))
        return {label: bool(re.search(pattern, source)) for label, pattern in evidence.items()}

    compression = [event["data"]["compression"] for event in actual_events if event["kind"] == "context"
                   and "compression" in event["data"]]
    final_tool_results = [json.loads(entry["content"]) for entry in final if entry["role"] == "tool"]
    final_other_messages = [entry.get("content") for entry in final if entry["role"] != "tool"]
    if len(actual_results) != len(call_records):
        raise AssertionError(f"Expected {len(call_records)} results, replayed {len(actual_results)}")
    print(json.dumps({
        "status": status,
        "context_window": window,
        "context_compressions": compression,
        "recorded_calls": dict(Counter(call["name"] for call in call_records)),
        "recorded_mcp_responses": len(replies),
        "recorded_errors": sum(result["error"] for result in recorded_results.values()),
        "replayed_tool_calls": len(calls) - sum(name == "rlm_end" for name, _ in calls),
        "replayed_session_closures": sum(name == "rlm_end" for name, _ in calls),
        "replayed_result_count": len(actual_results),
        "replayed_errors": sum(result["error"] for result in actual_results),
        "replayed_error_kinds": dict(Counter(result.get("error_kind", "unclassified")
                                              for result in model_receipts.values() if isinstance(result, dict)
                                              and result.get("error"))),
        "recorded_calls_with_duplicates": sum(bool(result["result"].get("duplicates"))
                                                for result in recorded_results.values()
                                                if isinstance(result["result"], dict)),
        "replayed_calls_with_duplicates": sum(bool(result.get("duplicates")) for result in raw_results
                                              if isinstance(result, dict)),
        "chat_kept_full_result_count": sum(bool(result.get("has_full_result")) for result in actual_results),
        "journal_bsl_evidence": observed(raw_results),
        "bsl_evidence_in_first_receipts": observed(model_receipts.values()),
        "bsl_evidence_in_final_request": observed(final_tool_results + final_other_messages),
        "bsl_evidence_in_final_context_summary": observed(content for content in final_other_messages
                                                           if isinstance(content, str) and content.startswith(SUMMARY)),
        "initial_code_hint": "rlm_start" in requests[0][0][0]["content"],
        "initial_link_evidence_hint": "Совпадение имён пометь как гипотезу" in requests[0][0][0]["content"],
    }, indent=2, ensure_ascii=False))


class BitrixReplayTests(unittest.TestCase):
    def test_other_reported_errors_are_checked_against_the_specific_call(self):
        for name, args, report_fields in (
                ("get_metadata", {"name_mask": "Мастер"}, {"type": "access_denied", "error": "invented"}),
                ("execute_query", {"query": "ВЫБРАТЬ 1 КАК Номер"}, {"success": False, "message": "invented"})):
            with self.subTest(name=name):
                step = completion_call("read", name, args)
                report = {"tool_name": name, "tool_call_id": "read", **report_fields}
                status, requests, emitted, calls, _, _ = replay(
                    [[step], {"role": "assistant", "content": json.dumps(report)}],
                    [(name, envelope({"data": []}))])
                self.assertEqual(status, "done")
                self.assertEqual(len(requests), 3)
                self.assertEqual([tool for tool, _ in calls], [name])
                self.assertIn(f"{name} завершился успешно", requests[-1][0][0]["content"])
                self.assertNotIn("invented", "".join(p["text"] for k, p in emitted if k == "text"))

    def test_reported_start_failure_after_success_continues_from_found_method(self):
        error = json.dumps({"type": "tool_execution_failed", "error": "No such module: ExampleModule",
                            "tool_name": "rlm_start", "execution_time_ms": 42582})
        start = completion_call("open", "rlm_start", {})
        search = completion_call("search", "rlm_execute", {"code": "search_methods('Мастер')"})
        read = completion_call("read", "rlm_execute", {"code": "read_procedure(path, method)"})
        steps = [[start], [search], {"role": "assistant", "content": " " + error}, [read]]
        status, requests, emitted, calls, events, _ = replay(steps, [
            ("rlm_start", envelope({"session_id": "fixture"})),
            ("rlm_execute", envelope({"stdout": "Справочник.НайденныйМетод"})),
            ("rlm_execute", envelope({"stdout": "Код процедуры"}))])
        self.assertEqual(status, "done")
        self.assertEqual([name for name, _ in calls], ["rlm_start", "rlm_execute", "rlm_execute", "rlm_end"])
        retry = requests[3][0]
        self.assertIn("успешно", retry[0]["content"])
        self.assertIn("НайденныйМетод", received(retry, "search")["stdout"])
        self.assertNotIn("ExampleModule", json.dumps(retry, ensure_ascii=False))
        self.assertNotIn("ExampleModule", "".join(p["text"] for k, p in emitted if k == "text"))
        self.assertTrue(any(e["kind"] == "model" and e["data"].get("unconfirmed_tool_error") == "rlm_start"
                            for e in events))

    def test_verified_failure_uses_actual_error(self):
        start = completion_call("open", "rlm_start", {})
        error = json.dumps({"type": "tool_execution_failed", "error": "invented", "tool_name": "rlm_start"})
        status, requests, emitted, _, _, _ = replay(
            [[start], {"role": "assistant", "content": error}],
            [("rlm_start", envelope({"error": "index offline"}, failed=True))])
        self.assertEqual((status, len(requests)), ("done", 2))
        text = "".join(p["text"] for k, p in emitted if k == "text")
        self.assertIn("index offline", text)
        self.assertNotIn("invented", text)

    def test_unexecuted_tool_report_retries_once_then_pauses(self):
        error = {"role": "assistant", "content": '```json\n{"type":"tool_execution_failed",'
                 '"tool_name":"rlm_start","error":"invented"}\n```'}
        status, requests, emitted, calls, _, _ = replay([error, error], [])
        self.assertEqual((status, len(requests), calls), ("paused", 2, []))
        self.assertNotIn("invented", "".join(p["text"] for k, p in emitted if k == "text"))

    def test_report_accompanying_real_tool_call_keeps_the_call(self):
        error = '{"type":"tool_execution_failed","tool_name":"rlm_start","error":"invented"}'
        step = {"role": "assistant", "content": error,
                "tool_calls": [completion_call("open", "rlm_start", {})]}
        status, requests, emitted, calls, _, _ = replay([step], [("rlm_start", envelope({"session_id": "fixture"}))])
        self.assertEqual((status, len(requests)), ("done", 2))
        self.assertEqual([name for name, _ in calls], ["rlm_start", "rlm_end"])
        self.assertNotIn("invented", json.dumps(requests[-1], ensure_ascii=False))
        self.assertNotIn("invented", "".join(p["text"] for k, p in emitted if k == "text"))

    def test_ordinary_json_answer_is_preserved(self):
        content = '```json\n{"example":{"type":"tool_execution_failed","tool_name":"rlm_start","error":"example"}}\n```'
        status, requests, emitted, _, _, _ = replay([{"role": "assistant", "content": content}], [])
        self.assertEqual((status, len(requests)), ("done", 1))
        self.assertEqual("".join(p["text"] for k, p in emitted if k == "text"), content)

    def test_reports_sandbox_help_and_module_errors(self):
        start = completion_call("start", "rlm_start", {})
        denied = [
            completion_call(module, "rlm_execute", {"code": f"import {module}"})
            for module in ("subprocess", "glob")
        ]
        help_call = completion_call("discovery", "rlm_help", {"topic": "discovery"})
        valid_help = completion_call("menu", "rlm_help", {"format": "compact"})
        module_call = completion_call("common", "rlm_execute", {
            "code": "find_module('Example', module_type='CommonModule')",
        })
        trace = "Traceback (most recent call last):\n" + '  File "<rlm-sandbox>", line 1\n' * 100
        errors = {
            module: trace + f"ImportError: Import of '{module}' is not allowed in the sandbox\n"
            for module in ("subprocess", "glob")
        }
        category = trace + ("ValueError: module_type='CommonModule' — это категория. "
                            "Используй find_module(category='CommonModules'); допустимые module_type: Module\n")
        help_failure = {"mode": "topic", "result": {"topic": "discovery", "error": "unknown", "suggestions": []},
                        "warnings": []}
        status, requests, emitted, _, events, results = replay(
            [[start], [*denied, help_call, valid_help, module_call]],
            [("rlm_start", envelope({"session_id": "test"})),
             *[("rlm_execute", envelope({"stdout": "", "error": reason})) for reason in errors.values()],
             ("rlm_help", envelope(json.dumps(help_failure))),
             ("rlm_help", envelope({"mode": "menu", "result": {"available_topics": ["код"]}})),
             ("rlm_execute", envelope({"stdout": "", "error": category}))],
        )
        self.assertEqual(status, "done")
        system = requests[0][0][0]["content"]
        self.assertIn("subprocess", system)
        self.assertIn("glob", system)
        messages = requests[-1][0]
        displayed = [data["error"] for kind, data in emitted if kind == "result"]
        self.assertEqual(displayed, [False, True, True, True, False, True])
        for module in errors:
            feedback = received(messages, module)
            self.assertIn(module, feedback["error"])
            self.assertIn("sandbox", feedback["error"])
            self.assertIn("read_file", feedback["hint"])
            self.assertTrue(any(value["result"].get("error") == errors[module] for value in results.values()))
        self.assertIn("format", received(messages, "discovery")["hint"])
        self.assertIn("helpers", received(messages, "discovery")["hint"])
        self.assertIn("category='CommonModules'", received(messages, "common")["hint"])
        self.assertTrue(any(event["data"].get("response", {}).get("isError") is False
                            for event in events if event["kind"] == "mcp_response"))

    def test_exact_question_offers_code_investigation_and_metadata_lookup(self):
        status, requests, *_ = replay([], [])
        self.assertEqual(status, "done")
        messages, tools = requests[0]
        self.assertEqual(messages[-1], {"role": "user", "content": QUESTION})
        self.assertIn("rlm_start", messages[0]["content"])
        self.assertIn("rlm_help", messages[0]["content"])
        self.assertIn("read_procedure", messages[0]["content"])
        self.assertIn("Связь между объектами подтверждай ссылкой или вызовом.", messages[0]["content"])
        self.assertIn("Совпадение имён пометь как гипотезу.", messages[0]["content"])
        metadata = next(tool["function"] for tool in tools if tool["function"]["name"] == "get_metadata")
        self.assertIn("Тип.Имя", metadata["parameters"]["properties"]["filter"].get("description", ""))
        self.assertIn("РегламентноеЗадание",
                      metadata["parameters"]["properties"]["meta_type"].get("description", ""))

    def test_rlm_errors_are_actionable_and_uncertain_execution_is_not_repeated(self):
        start = completion_call("start", "rlm_start", {"query": QUESTION, "domains": ["код"]})
        invalid = completion_call("metadata", "get_metadata", {"meta_type": "EventSubscription"})
        signature = completion_call("signature", "rlm_execute", {
            "code": "find_event_subscriptions('ЗаказПокупателя', source='EventSubscriptions')",
        })
        transport = completion_call("transport", "rlm_execute", {"code": "print('ready')"})
        gateway = completion_call("gateway", "rlm_execute", {"code": "find_definition('example')"})
        repeat = completion_call("repeat", "rlm_execute", {"code": "find_definition('example')", "domains": ["код"]})
        success = completion_call("read", "rlm_execute", {"code": "print('line 25')"})
        diagnostic = {"error": "TypeError: find_event_subscriptions() got an unexpected keyword argument 'source'",
                      "stdout": "15 | Процедура ПриЗаписиЗаказаПокупателя()"}
        status, requests, emitted, calls, events, results = replay(
            [[start], [invalid, signature, transport, gateway], [repeat, success]],
            [
                ("rlm_start", envelope({"session_id": "fixture-session"})),
                ("get_metadata", envelope({"error": "Неизвестный тип метаданных: EventSubscription"}, failed=True)),
                ("rlm_execute", envelope(diagnostic)),
                ("rlm_execute", 500),
                ("rlm_execute", 502),
                ("rlm_execute", envelope({"stdout": "25 | Запись.ПопытокПередачи = 0;"})),
            ],
        )
        self.assertEqual(status, "done")
        messages = requests[-1][0]
        metadata_error = received(messages, "metadata")
        self.assertEqual(metadata_error.get("error_kind"), "invalid_arguments")
        self.assertIn("meta_type", metadata_error.get("hint", ""))
        signature_error = received(messages, "signature")
        self.assertEqual(signature_error.get("error_kind"), "signature")
        self.assertIn("rlm_help", signature_error.get("hint", ""))
        self.assertEqual(signature_error.get("stdout"), diagnostic["stdout"])
        uncertain = received(messages, "transport")
        self.assertEqual(uncertain.get("error_kind"), "server_error")
        self.assertIs(uncertain.get("execution_unknown"), True)
        self.assertEqual(uncertain.get("http_status"), 500)
        self.assertEqual(received(messages, "gateway")["http_status"], 502)
        self.assertEqual(received(messages, "repeat")["error_kind"], "repeated_failure")
        self.assertEqual([args["code"] for name, args in calls if name == "rlm_execute"].count("print('ready')"), 1)
        self.assertEqual([args["code"] for name, args in calls if name == "rlm_execute"].count("find_definition('example')"), 1)
        self.assertIn("ПопытокПередачи = 0", received(messages, "read")["stdout"])
        failures = [payload for kind, payload in emitted if kind == "result" and payload["error"]]
        self.assertEqual(len(failures), 5)
        journal_results = [event["data"] for event in events if event["kind"] == "result"]
        self.assertTrue(any(entry.get("feedback", {}).get("http_status") == 502 and
                            entry["full_result"]["error"].startswith("HTTP Error 502") for entry in journal_results))
        self.assertTrue(any(entry["result"].get("error_kind") == "repeated_failure" for entry in journal_results))
        self.assertTrue(any(entry["result"].get("stdout") == diagnostic["stdout"]
                            for entry in results.values() if isinstance(entry["result"], dict)))

    def test_large_help_keeps_helper_signature_and_source_evidence_visible(self):
        signature = "find_event_subscriptions(object_name) -> list"
        help_data = {"mode": "helpers", "result": [{
            "name": "find_event_subscriptions", "sig": signature, "category": "Связи",
            "recipe": "Иллюстрация использования вспомогательной функции.\n" * 220,
        }], "warnings": []}
        read_data = {"stdout": (
            "15 | Процедура ПриЗаписиЗаказаПокупателя(Источник, Отказ)\n"
            "16 | Если Источник.ОбменДанными.Загрузка Тогда Возврат; КонецЕсли;\n"
            "25 | Запись.ПопытокПередачи = 0;\n"
            "898 | HTTPОтвет = Соединение.ОтправитьДляОбработки(HTTPЗапрос);\n"
            "899 | ПромаркироватьЗаявки(МассивЗаявок, HTTPОтвет.КодСостояния = 200);"
        )}
        status, requests, _, _, _, results = replay(
            [[completion_call("start", "rlm_start", {"query": QUESTION})],
             [completion_call("read", "rlm_execute", {"code": "print(read_procedure(path, name))"})],
             [completion_call("help", "rlm_help", {"helpers": ["find_event_subscriptions"]})]],
            [("rlm_start", envelope({"session_id": "fixture-session"})),
             ("rlm_execute", envelope(read_data)),
             ("rlm_help", envelope(help_data))],
            window=32768,
        )
        self.assertEqual(status, "done")
        final_messages = requests[-1][0]
        preview = json.dumps(received(final_messages, "help"), ensure_ascii=False)
        self.assertIn(signature, preview)
        self.assertLess(len(preview), len(help_data["result"][0]["recipe"]))
        self.assertEqual(received(final_messages, "read"), read_data)
        self.assertTrue(any(entry["result"] == help_data for entry in results.values()))


if __name__ == "__main__":
    if len(sys.argv) in {3, 4} and sys.argv[1] == "--journal":
        replay_journal(Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) == 4 else 65536)
    else:
        unittest.main()
