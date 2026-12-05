from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from server.agent import MAX_TOOL_LIMIT, TOOL_LIMIT, Paused, run
from server.dialog_export import markdown, pdf
from server.workplace import Workplace


class JournalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "history.sqlite"
        self.app = Workplace(self.db)
        self.context = {"repo": "team/erp", "base": "Учебная", "branch": "main"}
        self.app.context, self.app.scope = self.context, "owner"

    def begin(self):
        self.original = {"question": "Проверка заявки", "files": ["снимок.webp"],
                         "display": {"role": "user", "content": [{"type": "text", "text": "Проверка заявки"}]}}
        return self.app.journal.begin("owner", "thread", "Проверка заявки", self.original,
                                      {"messages": [{"role": "user", "content": "Вопрос"}], "pending": []},
                                      {"model": "Тест"})

    @staticmethod
    def tool(call_id):
        return {"id": call_id, "type": "function", "function": {"name": "get_metadata", "arguments": '{"limit":1}'}}

    def test_pause_reopens_the_same_pending_calls(self):
        turn = self.begin()
        executed = []
        def execute(name, args):
            executed.append((name, args))
            return {"code": len(executed)}
        answers = [{"role": "assistant", "tool_calls": [self.tool(x) for x in ("a", "b", "c")]},
                   {"role": "assistant", "content": "Выполнены все проверки."}]
        system = {"role": "system", "content": "Инструкция"}
        def checkpoint(kind, data, state):
            self.app.journal.record(turn, kind, data, state)
        with patch("server.agent.completion", side_effect=answers) as model:
            with self.assertRaises(Paused):
                run({}, [system, {"role": "user", "content": "Вопрос"}], [], execute, lambda *_: None,
                    threading.Event(), limit=2, save=checkpoint)
            self.app.journal.status(turn, "paused", "Лимит")
            suspended = self.app.journal.active("owner", "thread")
            saved = suspended["snapshot"]
            self.assertEqual([m.get("tool_call_id") for m in saved["messages"][-2:]], ["a", "b"])
            self.assertEqual(saved["pending"][0]["call"]["id"], "c")
            self.assertEqual(model.call_count, 1)
            completed = run({}, [system, *saved["messages"]], [], execute, lambda *_: None, threading.Event(),
                            limit=2, pending=saved["pending"], save=checkpoint)
        self.assertEqual(len(executed), 3)
        self.assertEqual(completed[-1]["content"], "Выполнены все проверки.")
        self.assertEqual([e["kind"] for e in self.app.journal.events(turn)].count("result"), 3)

    def test_default_budget_allows_six_hundred_sequential_tool_calls(self):
        answers = [{"role": "assistant", "tool_calls": [self.tool(str(i))]} for i in range(600)]
        answers.append({"role": "assistant", "content": "Анализ завершён."})
        with patch("server.agent.completion", side_effect=answers) as model:
            output = run({}, [{"role": "system", "content": "Инструкция"}], [],
                         lambda *_: {"ready": True}, lambda *_: None, threading.Event())
        self.assertEqual(self.app.tool_limit, 600)
        self.assertEqual(model.call_count, 601)
        self.assertEqual(len([m for m in output if m["role"] == "tool"]), 600)
        self.assertEqual(output[-1]["content"], "Анализ завершён.")

    def test_chat_settings_are_restored_and_invalid_values_are_rejected(self):
        self.assertEqual(self.app.tool_limit, TOOL_LIMIT)
        prompt = "Проверяй номер документа.\nУказывай источник."
        self.assertEqual(self.app.set_chat_settings(80, prompt), {"tool_limit": 80, "agent_prompt": prompt})
        for invalid in (True, 0, MAX_TOOL_LIMIT + 1, "82", 4.5):
            with self.assertRaises(ValueError):
                self.app.set_chat_settings(invalid, "")
        for invalid in ([], "a" * 12001, "a\x00b"):
            with self.assertRaises(ValueError):
                self.app.set_chat_settings(80, invalid)
        restored = Workplace(self.db)
        self.assertEqual((restored.tool_limit, restored.agent_prompt), (80, prompt))
        self.assertEqual(restored.set_chat_settings(81)["agent_prompt"], prompt)
        restored.set_chat_settings(81, "")
        self.assertEqual(Workplace(self.db).agent_prompt, "")

    def test_crashed_worker_preserves_checkpoint_and_uncertain_tool(self):
        turn = self.begin()
        state = {"messages": [{"role": "assistant", "tool_calls": [self.tool("a")]}],
                 "pending": [{"step": "once", "call": self.tool("a"), "started": True}]}
        self.app.journal.record(turn, "tool", {"id":"once","name":"get_metadata","args":{}}, state)
        self.app.journal.record(turn, "text", {"text":"Уже полученный текст"})
        worker = Workplace(self.db, recover=True)
        worker.context, worker.scope = self.context, "owner"
        active = worker.journal.active("owner", "thread")
        self.assertEqual(active["phase"], "interrupted")
        self.assertIn("Уже полученный текст", str(worker.thread("thread")))
        with patch("server.agent.completion", return_value={"role":"assistant","content":"Продолжение"}):
            output = run({}, [{"role":"system","content":""}, *state["messages"]], [],
                         lambda *_: self.fail("Вызов с неизвестным результатом повторён"), lambda *_: None,
                         threading.Event(), pending=state["pending"])
        self.assertIn("результат неизвестен", json.loads(output[-2]["content"])["error"])

    def test_exports_keep_full_result_and_remove_tokens(self):
        turn = self.begin()
        self.app.journal.record(turn, "tool", {"id": "a", "name": "rlm_execute", "args": {"query":"Проверить проведение"}})
        self.app.journal.record(turn, "result", {"id": "a", "result":{"excerpt":"Фрагмент"},
            "full_result": {"end":"Полный результат", "authorization":"Bearer TEST_ONLY_SECRET"}, "error":False})
        self.app.journal.record(turn, "tool", {"id": "b", "name": "execute_query", "args": {}})
        self.app.journal.record(turn, "result", {"id": "b", "result":{"error":"Параметр Маска отсутствует"}, "error":True})
        self.app.journal.status(turn, "paused", "Достигнут лимит")
        thread = self.app.thread("thread")
        turns = self.app.journal.turns("owner", "thread")
        md = markdown(thread, self.context, turns).decode()
        for token in ("Полный результат", "Параметр Маска отсутствует", "Достигнут лимит"):
            self.assertIn(token, md)
        self.assertNotIn("TEST_ONLY_SECRET", md)
        result = pdf(thread, self.context, turns, lambda _: None)
        self.assertTrue(result.startswith(b"%PDF-"))
        self.assertGreater(len(result), 10000)

    def test_markdown_keeps_execution_versions_and_resolved_profiles_after_updates(self):
        self.begin()
        self.app.context.update(index="fixture-index", project="fixture-project")
        profile = {"model": "glm-5.3-flash", "url": "https://api.z.ai/private-path",
                   "key": "TEST_ONLY_MODEL_KEY", "context_mode": "auto", "context_source": "catalog",
                   "context_window": 1_000_000, "response_reserve": 8192}

        def answer_on(version, *answers, **request):
            with patch.dict("os.environ", {"ANALITIK_APP_VERSION": version}):
                worker = Workplace(self.db, recover=True)
            worker.context, worker.scope = self.app.context, "owner"
            with patch("server.workplace.MCP", side_effect=OSError("offline")), \
                    patch.object(worker, "toolkit_connection", side_effect=OSError("offline")), \
                    patch("server.agent.completion", side_effect=answers):
                worker.answer({"thread": "thread", "profile": profile, **request}, lambda *_: None, threading.Event())
            return worker

        answer_on("1.0.5", {"role": "assistant", "content": "Старый ответ"}, resume=True)
        with self.assertRaisesRegex(OSError, "network"):
            answer_on("1.0.5", OSError("network"), question="Второй вопрос")
        worker = answer_on("1.0.6", {"role": "assistant", "content": "Продолжение"}, resume=True)
        turns = worker.journal.turns("owner", "thread")
        self.assertEqual(turns[1]["meta"]["app_version"], "1.0.5")
        self.assertEqual(turns[1]["meta"]["context_window"], 1_000_000)
        with patch.dict("os.environ", {"ANALITIK_APP_VERSION": "1.0.7"}):
            later = Workplace(self.db)
        later.context, later.scope = self.app.context, "owner"
        rendered = markdown(later.thread("thread"), self.context, later.journal.turns("owner", "thread")).decode()
        self.assertIn("Версия не записана", rendered)
        self.assertIn("1.0.5 → 1.0.6", rendered)
        for fragment in ("api.z.ai", "glm-5.3-flash", "1 000 000", "8 192", "каталог", "Контекст"):
            self.assertIn(fragment, rendered)
        for private in ("TEST_ONLY_MODEL_KEY", "private-path", "1.0.7"):
            self.assertNotIn(private, rendered)


if __name__ == "__main__":
    unittest.main()
