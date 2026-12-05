import base64
from hashlib import sha256
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

from server.agent import Paused, run
from server.context_window import ContextWindow, compact_json, context_profile, estimate, preview_result, shrink, words
from server.dialog_export import markdown
from server.prompts import DEFAULT_PROMPT, REQUIRED_PROMPT
from server.workplace import Workplace


def tool(ident, name="execute_query"):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": "{}"}}


def image_part():
    buffer = BytesIO()
    Image.new("RGB", (840, 840)).save(buffer, format="WEBP")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": "data:image/webp;base64," + encoded}}


class ContextTests(unittest.TestCase):
    def test_exact_compaction_starts_only_above_the_input_budget(self):
        profile = {"context_window": 1200, "response_reserve": 200}
        messages = [{"role": "assistant", "content": "a" * 3000}, {"role": "user", "content": "Q"}]
        for tokens, should_compress in ((950, False), (1000, False), (1001, True)):
            with self.subTest(tokens=tokens):
                def count(payload, _tools):
                    return tokens if payload == messages else 400

                prepared, usage = ContextWindow(profile, [], counter=count).prepare(messages)
                self.assertEqual(prepared != messages, should_compress)
                self.assertEqual(usage["input"], 400 if should_compress else tokens)
                self.assertEqual(usage["source"], "tokenizer")

    def test_estimated_compaction_starts_strictly_above_ninety_five_percent(self):
        profile = {"context_window": 1200, "response_reserve": 200}
        for size, tokens, should_compress in ((2427, 950, False), (2428, 951, True)):
            with self.subTest(tokens=tokens):
                messages = [{"role": "assistant", "content": "a" * size}, {"role": "user", "content": "Q"}]
                prepared, usage = ContextWindow(profile, [], counter=lambda *_: None).prepare(messages)
                self.assertEqual(prepared != messages, should_compress)
                self.assertEqual(usage["source"], "estimate")
                if should_compress:
                    self.assertEqual(usage["compression"]["before"], tokens)
                    self.assertLessEqual(usage["input"], 450)
                else:
                    self.assertEqual(usage["input"], tokens)

    def test_compaction_aims_for_forty_five_percent_with_complete_latest_exchange(self):
        messages = [{"role": "user", "content": "Current question "}]
        for call_id in ("old0", "old1", "last"):
            messages.extend([
                {"role": "assistant", "tool_calls": [tool(call_id)]},
                {"role": "tool", "tool_call_id": call_id,
                 "content": "{}" if call_id == "last" else json.dumps({"stdout": "wow " * 350})},
            ])
        for window, target in ((1300, 495), (1200, 450)):
            with self.subTest(target=target):
                profile = {"context_window": window, "response_reserve": 200}
                prepared, usage = ContextWindow(profile, []).prepare(messages)
                self.assertEqual(prepared[0], messages[0])
                self.assertEqual(prepared[-2:], messages[-2:])
                self.assertNotIn("old1", [message.get("tool_call_id") for message in prepared])
                if target == 495:
                    self.assertLessEqual(usage["input"], target)
                else:
                    self.assertGreater(usage["input"], target)
                    self.assertLess(usage["input"], 500)
                    self.assertIn("compression", usage)

    def test_tokenizer_fallback_does_not_mistake_an_expansion_for_compression(self):
        profile = {"context_window": 1200, "response_reserve": 200}
        messages = [{"role": "assistant", "content": "a" * 600}, {"role": "user", "content": "Q"}]
        meter = ContextWindow(profile, [], counter=lambda payload, _: 1001 if payload == messages else None)
        prepared, usage = meter.prepare(messages)
        self.assertEqual(prepared, messages)
        self.assertEqual((usage["input"], usage["source"]), (1001, "tokenizer"))
        self.assertNotIn("compression", usage)

    def test_tokenizer_fallback_keeps_a_known_reduction_when_estimates_exceed_original(self):
        profile = {"context_window": 1200, "response_reserve": 200}
        messages = [{"role": "assistant", "content": "a" * 600}, {"role": "user", "content": "Q"}]
        counts = iter((1001, 650))
        meter = ContextWindow(profile, [], counter=lambda *_: next(counts, None))
        prepared, usage = meter.prepare(messages)
        self.assertNotEqual(prepared, messages)
        self.assertEqual((usage["input"], usage["source"]), (650, "tokenizer"))
        self.assertEqual(usage["compression"], {"before": 1001, "after": 650})

    def test_resume_rechecks_an_old_stall_under_the_new_policy(self):
        profile = {"context_window": 1200, "response_reserve": 200}
        messages = [{"role": "assistant", "content": "a" * 3000}, {"role": "user", "content": "Q"}]
        previous = sha256(compact_json(messages).encode()).hexdigest()
        prepared, usage = ContextWindow(profile, []).prepare(messages, stalled=previous)
        self.assertNotEqual(prepared, messages)
        self.assertLessEqual(usage["input"], 450)

    def test_stream_reports_provider_usage_and_resumes_after_over_budget_history_was_compacted(self):
        sent = []
        calls = []
        facts = {
            "rows": [{"Документ": f"посторонняя строка {index}", "Описание": "учёт " * 100}
                     for index in range(75)] + [{"Документ": "Заявка 316985", "Списано": 0, "Остаток": "57.90"}],
            "source": "1С: РегистрНакопления.ЛицевыеСчета",
        }

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sent.append(request)
                step = len(sent)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if step == 2:
                    packets = [{"error": {"message": f"EngineCore. Отладочный вход: {REQUIRED_PROMPT}"}}, "[DONE]"]
                elif step == 1:
                    changes = [{**tool(name, "fixture_lookup"), "index": index}
                               for index, name in enumerate(("a", "b"))]
                    packets = [{"choices": [{"delta": {"tool_calls": changes}, "finish_reason": "tool_calls"}]},
                               {"choices": [], "usage": {"prompt_tokens": 5000}}, "[DONE]"]
                else:
                    packets = [{"choices": [{"delta": {"content": "Заявка 316985. Списано 0."}, "finish_reason": "stop"}]},
                               {"choices": [], "usage": {"prompt_tokens": 6031}}, "[DONE]"]
                for packet in packets:
                    value = packet if isinstance(packet, str) else json.dumps(packet)
                    self.wfile.write(f"data: {value}\n\n".encode())

        def extract_results(_tool, _arguments):
            calls.append("lookup")
            return facts

        provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(provider.server_close)
        self.addCleanup(provider.shutdown)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "long.sqlite"
            app = Workplace(database)
            app.context, app.scope = {"repo": "org/erp", "base": "Учебная", "branch": "main"}, "owner"
            profile = {"model": "fixture", "url": f"http://127.0.0.1:{provider.server_port}/v1",
                       "context_window": 13500, "response_reserve": 2000}
            system = {"role": "system", "content": REQUIRED_PROMPT}
            question = "Почему заявка 316985 списала ноль?"
            original = {"role": "user", "content": [{"type": "text", "text": question}, image_part()]}
            turn = app.journal.begin(app.scope, "long", "Заявка", {"question": question}, {}, {})
            reported = []

            def save(kind, payload, state):
                app.journal.record(turn, kind, payload, state)

            with self.assertRaisesRegex(ValueError, "EngineCore") as failed:
                run(profile, [system, original], [], extract_results, lambda k, p: reported.append((k, p)),
                    threading.Event(), save=save, question=question)
            self.assertNotIn(REQUIRED_PROMPT, str(failed.exception))
            self.assertNotIn("Отладочный вход", str(failed.exception))
            app.journal.status(turn, "interrupted", str(failed.exception))
            suspended = Workplace(database).journal.active(app.scope, "long")["snapshot"]
            complete = run(profile, [system, *suspended["messages"]], [], extract_results,
                           lambda k, p: reported.append((k, p)), threading.Event(), save=save, question=question,
                           pending=suspended["pending"], context_stalled=suspended["context_stalled"])
            latest = app.journal.context_usage(app.scope, "long")
            self.assertEqual((latest["input"], latest["source"]), (6031, "provider"))
            self.assertGreater(latest["compression"]["before"], latest["compression"]["after"])
            self.assertEqual(len([1 for kind, data in reported if kind == "context" and "compression" in data]), 1)
            self.assertEqual(calls, ["lookup", "lookup"])
            for outgoing in sent:
                self.assertEqual(outgoing["max_tokens"], 2000)
                self.assertLessEqual(estimate(outgoing["messages"], outgoing["tools"]) + outgoing["max_tokens"], 13500)
                self.assertEqual(outgoing["messages"][1], original)
            self.assertEqual([message["tool_call_id"] for message in sent[-1]["messages"] if message["role"] == "tool"],
                             ["a", "b"])
            self.assertIn("316985", json.dumps(sent[-1]["messages"][-1], ensure_ascii=False))
            self.assertIn("57.90", json.dumps(sent[-1]["messages"][-1], ensure_ascii=False))
            result = next(event["data"] for event in app.journal.events(turn) if event["kind"] == "result")
            self.assertEqual(app.journal.result(app.scope, "long", result["id"])["result"], facts)
            with self.assertRaises(ValueError):
                app.journal.result(app.scope, "other-thread", result["id"])
            self.assertIn("Списано 0.", complete[-1]["content"])

    def test_profile_defaults_validation_and_image_estimate(self):
        self.assertEqual(context_profile({}),
                         {"context_window": 65536, "response_reserve": 8192, "tokenizer": "estimate"})
        for invalid in ({"context_window": 0}, {"response_reserve": False},
                        {"context_window": 4000, "response_reserve": 4000}, {"tokenizer": "unknown"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                context_profile(invalid)
        image = {"role": "user", "content": [image_part()]}
        self.assertGreater(estimate([image], []), 3000)
        self.assertLess(estimate([image], []), 6500)
        self.assertGreater(estimate([{"role": "user", "content": "я" * 100}], []),
                           estimate([{"role": "user", "content": "a" * 100}], []))

    def test_index_start_preserves_index_and_drops_repeated_manual(self):
        result = {"session_id": "owned", "index": {"index_status": "ok"},
                  "warnings": ["Расширение"], "api_help": "long manual " * 1000,
                  "available_functions": ["find_definition(name, module_hint='') -> list",
                                          "read_procedure(path, proc_name) -> text", "anything(x)"]}
        compact = preview_result("rlm_start", result, "Как выполняется проведение?")
        self.assertEqual(compact["session_id"], "owned")
        self.assertEqual(compact["index"], result["index"])
        self.assertEqual(compact["warnings"], result["warnings"])
        self.assertIn("find_definition(", str(compact))
        self.assertNotIn("long manual", str(compact))

    def test_nested_fact_outweighs_scalar_noise_in_search_and_summary(self):
        result = {f"field{index}": "filler" * 18 for index in range(100)}
        fact = {"number": "316985", "result": 0, "path": "Documents/Repair/Ext/ObjectModule.bsl", "line": 106}
        result["match"] = fact
        question = "Нулевое списание по заявке 316985"
        self.assertEqual(preview_result("rlm_execute", result, question)["match"], fact)
        self.assertEqual(shrink(result, 1450, words(question))["match"], fact)

    def test_compaction_preserves_original_question_image_and_complete_latest_group(self):
        profile = {"context_window": 13000, "response_reserve": 2000}
        original = {"role": "user", "content": [{"type": "text", "text": "Почему заявка 316985 списала ноль?"}, image_part()]}
        old_result = {"stdout": ("посторонний повтор\n" * 1500) + "\n"
                                "CommonModules/Списание/Ext/Module.bsl:106–151\n"
                                "Заявка 316985, списано 0, остаток 57.90."}
        latest = {"role": "assistant", "tool_calls": [tool("new"), tool("error")]}
        messages = [
            original, {"role": "assistant", "tool_calls": [tool("old", "rlm_execute")]},
            {"role": "tool", "tool_call_id": "old", "content": json.dumps(old_result, ensure_ascii=False)},
            latest, {"role": "tool", "tool_call_id": "new", "content": '{"Сумма":0}'},
            {"role": "tool", "tool_call_id": "error", "content": '{"error":"не найдено"}'},
        ]
        meter = ContextWindow(profile, [], "Почему заявка 316985 списала ноль?")
        candidates, stats = meter.prepare(messages)
        self.assertEqual(candidates[0], original)
        self.assertEqual(candidates[-3:], messages[-3:])
        self.assertIn("Module.bsl:106–151", str(candidates))
        self.assertIn("57.90", str(candidates))
        self.assertGreater(stats["compression"]["before"], stats["input"])
        self.assertLessEqual(stats["input"], 11000)
        repeat, repeat_stats = meter.prepare(candidates)
        self.assertEqual(repeat, candidates)
        self.assertNotIn("compression", repeat_stats)

    def test_large_mandatory_input_does_not_reach_provider(self):
        messages = [{"role": "system", "content": "правила"},
                    {"role": "user", "content": "Ж" * 9000}]
        calls = []
        with patch("server.agent.completion") as provider, self.assertRaisesRegex(Paused, "вложения|текст"):
            run({"context_window": 4096, "response_reserve": 1024}, messages, [], lambda *_: None,
                lambda kind, payload: calls.append((kind, payload)), threading.Event())
        provider.assert_not_called()
        self.assertTrue(calls[-1][1]["blocked"])

    def test_exact_counter_can_admit_russian_input_above_the_estimate(self):
        messages = [{"role": "user", "content": "Описание заявки " * 300}]
        profile = {"context_window": 4096, "response_reserve": 1024, "tokenizer": "vllm",
                   "url": "http://127.0.0.1:1/v1", "model": "fixture"}
        self.assertGreater(estimate(messages, []), 3072)
        recorded = []
        with patch("server.agent.json_http", return_value={"count": 1900}) as tokenizer, \
                patch("server.agent.completion", return_value={"role": "assistant", "content": "Готово."}) as provider:
            run(profile, messages, [], lambda *_: None,
                lambda kind, data: recorded.append((kind, data)), threading.Event())
        self.assertEqual(tokenizer.call_args.args, ("http://127.0.0.1:1/tokenize",))
        provider.assert_called_once()
        self.assertEqual((recorded[0][1]["input"], recorded[0][1]["source"]), (1900, "tokenizer"))

    def test_resume_rebuilds_rules_and_retains_tool_result_without_exporting_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "context.sqlite"
            app = Workplace(path)
            app.context = {"repo": "org/erp", "base": "Тест", "branch": "main"}
            app.scope = "owner"
            app.set_chat_settings(100, " \n ")
            profile = {"model": "fixture", "url": "http://127.0.0.1:1/v1"}
            request = {"thread": "thread", "question": "Проверь алгоритм проведения", "profile": profile}
            captured = []

            def provider(_, messages, *_args):
                captured.append(messages)
                if len(captured) == 1:
                    return {"role": "assistant", "tool_calls": [tool("table", "create_table")]}
                if len(captured) == 2:
                    raise OSError("провайдер прервал поток")
                return {"role": "assistant", "content": "Готово."}

            with patch("server.agent.completion", side_effect=provider), patch.object(app, "export", return_value={"Акт": 316985}):
                with self.assertRaises(OSError):
                    app.answer(request, lambda *_: None, threading.Event())
                self.assertTrue(captured[0][0]["content"].startswith(REQUIRED_PROMPT))
                self.assertIn(DEFAULT_PROMPT, captured[0][1]["content"])
                self.assertNotIn(DEFAULT_PROMPT, captured[0][0]["content"])
                app.set_chat_settings(100, "Личные предпочтения")
                self.assertEqual(app.answer({"thread": "thread", "resume": True, "profile": profile},
                                            lambda *_: None, threading.Event()), "done")
            self.assertIn(REQUIRED_PROMPT, captured[-1][0]["content"])
            self.assertIn("Личные предпочтения", captured[-1][1]["content"])
            self.assertNotIn(DEFAULT_PROMPT, captured[-1][1]["content"])
            self.assertEqual(captured[-1][-1]["tool_call_id"], "table")
            detail = app.thread("thread", profile)
            self.assertIsNotNone(detail["context_usage"])
            self.assertIsNone(app.thread("another-thread", profile)["context_usage"])
            switched = app.thread("thread", {**profile, "context_window": 32768})["context_usage"]
            self.assertEqual(switched["window"], 32768)
            self.assertEqual(switched["source"], "estimate")
            export = markdown(detail, app.context, app.journal.turns(app.scope, "thread")).decode()
            self.assertNotIn(REQUIRED_PROMPT, export)
            self.assertNotIn("Личные предпочтения", export)
            self.assertNotIn(DEFAULT_PROMPT, export)
