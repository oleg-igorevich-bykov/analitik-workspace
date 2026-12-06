from concurrent.futures import ThreadPoolExecutor
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server.__main__ import Handler
from server.agent import Paused
from server.mcp import MCP
from server.toolkit import Toolkit
from server.workplace import Workplace


REQUEST = {"operation": "update", "object": "Catalogs.Товары",
           "ref": "6ea722d1-5e1b-490f-8f4d-662fa99e5f8b", "values": {"Наименование": "Новое"}}


class TestBase:
    '''Only the 1C process is replaced. Calls use the real workplace, journal and SQLite state.'''

    write_supported = True

    def __init__(self):
        self.calls = []
        self.value = "Старое"
        self.version = 1
        self.drop_reply = False
        self.cancel_before_apply = False
        self.created = {}

    def execute_change(self, tool, params):
        self.calls.append((tool, params))
        if params["operation"] == "create":
            ref = params["ref"]
            exist = ref in self.created
            if tool == "preview_change":
                if exist:
                    return {"success": False, "error": "Этот объект уже создан"}
                result = {"user": "Аналитик 1С", "version": "new", "before": {}, "after": params["values"]}
            elif tool == "inspect_change":
                result = {"exists": exist, "current": self.created.get(ref, {}), "version": "created" if exist else ""}
            elif self.cancel_before_apply:
                raise OSError("Сеанс завершился до записи")
            else:
                self.created[ref] = params["values"]
                result = {"status": "applied"}
            return {"success": True, "data": result}
        if tool == "preview_change":
            result = {"user": "Аналитик 1С", "version": str(self.version),
                      "before": {"Наименование": self.value}, "after": params["values"]}
        elif tool == "inspect_change":
            result = {"current": {"Наименование": self.value}, "exists": True, "version": str(self.version)}
        elif tool == "apply_change":
            if self.cancel_before_apply:
                raise OSError("Сеанс завершился до записи")
            if params["version"] != str(self.version):
                result = {"status": "stale"}
            else:
                self.value = params["values"]["Наименование"]
                self.version += 1
                if self.drop_reply:
                    raise OSError("Связь прервалась")
                result = {"status": "applied"}
        return {"success": True, "data": result}


class WriteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite"
        self.kit = TestBase()
        self.app = Workplace(self.path)
        self.configure(self.app)
        self.turn = self.app.journal.begin(self.app.scope, "thread", "Правка", {}, {}, {})

    def configure(self, app):
        app.login = object()
        app.scope = "selected"
        app.context = {"base": "Учебная", "repo": "erp", "index": "https://local.invalid/index"}
        app.base_settings = {"connection": {"mode": "/F", "target": r"D:\test"}, "user": "Аналитик 1С"}
        app.kit = self.kit

    def propose(self, app=None, args=REQUEST, step="first-step"):
        app = app or self.app
        with self.assertRaises(Paused):
            app.writes.propose(self.turn, "thread", step, args)
        return app.writes.cards("thread")[-1]

    def decide(self, card, decision, *, thread="thread", app=None):
        app = app or self.app
        return app.writes.decide(thread, card["id"], decision)

    def tool_names(self):
        return [tool for tool, _ in self.kit.calls]

    def test_pending_and_cancelled_proposals_survive_restart(self):
        card = self.propose()
        self.assertEqual(card["before"], {"Наименование": "Старое"})
        self.assertEqual(card["after"], {"Наименование": "Новое"})
        self.assertEqual(card["count"], 1)
        restored = Workplace(self.path, recover=True)
        self.configure(restored)
        self.assertEqual(self.propose(restored), card)
        self.assertEqual(self.decide(card, "cancel", app=restored)["status"], "cancelled")
        again = Workplace(self.path, recover=True)
        self.configure(again)
        self.assertEqual(self.decide(card, "confirm", app=again)["status"], "cancelled")
        self.assertEqual(self.kit.value, "Старое")
        self.assertEqual(self.tool_names(), ["preview_change"])

    def test_double_confirmation_dispatches_once_and_journals_one_result(self):
        card = self.propose()
        outcomes = []
        errors = []
        barrier = threading.Barrier(2)

        def confirm():
            try:
                barrier.wait()
                outcomes.append(self.decide(card, "confirm")["status"])
            except Exception as error:
                errors.append(error)

        workers = [threading.Thread(target=confirm) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(errors, [])
        self.assertEqual(outcomes, ["applied", "applied"])
        self.assertEqual(self.kit.value, "Новое")
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change"])
        sent = self.kit.calls[-1][1]
        self.assertEqual(sent["expected_before"], {"Наименование": "Старое"})
        self.assertEqual(sent["expected_after"], {"Наименование": "Новое"})
        self.assertEqual({key: sent[key] for key in REQUEST}, REQUEST)
        events = self.app.journal.events(self.turn)
        self.assertEqual([event["kind"] for event in events].count("write_decision"), 1)
        self.assertEqual([event["kind"] for event in events].count("write_result"), 1)

    def test_scope_thread_and_parameters_do_not_transfer_approval(self):
        card = self.propose()
        with self.assertRaises(ValueError):
            self.decide(card, "confirm", thread="other-thread")
        self.app.base_settings["connection"]["target"] = r"D:\other"
        with self.assertRaises(ValueError):
            self.decide(card, "confirm")
        self.configure(self.app)
        with self.assertRaises(ValueError):
            self.app.writes.propose(self.turn, "thread", "first-step", {**REQUEST, "values": {"Наименование": "Иное"}})
        self.assertEqual(self.tool_names(), ["preview_change"])

    def test_different_1c_login_can_cancel_in_the_same_chat_but_cannot_confirm(self):
        card = self.propose()
        self.app.base_settings["user"] = "Другой аналитик 1С"
        self.assertTrue(self.app.writes.cards("thread")[0]["cancel_only"])
        with self.assertRaises(ValueError):
            self.decide(card, "confirm")
        with self.assertRaises(ValueError):
            self.decide(card, "cancel", thread="other-thread")
        self.app.scope = "other-scope"
        with self.assertRaises(ValueError):
            self.decide(card, "cancel")
        self.app.scope = "selected"
        self.assertEqual(self.decide(card, "cancel")["status"], "cancelled")
        self.assertEqual(self.app.writes.propose(self.turn, "thread", "first-step", REQUEST)["status"], "cancelled")
        self.assertEqual(self.tool_names(), ["preview_change"])

    def test_changed_object_requires_new_preview_and_separate_confirmation(self):
        card = self.propose()
        self.kit.version = 2
        self.kit.value = "Чужое изменение"
        self.assertEqual(self.decide(card, "confirm")["status"], "stale")
        old, renewed = self.app.writes.cards("thread")
        self.assertEqual(old["id"], card["id"])
        self.assertNotEqual(renewed["id"], card["id"])
        self.assertEqual(renewed["before"], {"Наименование": "Чужое изменение"})
        self.assertEqual(renewed["status"], "pending")
        self.assertEqual(self.decide(card, "confirm")["status"], "stale")
        self.assertEqual(self.decide(renewed, "confirm")["status"], "applied")
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change", "preview_change", "apply_change"])

    def test_lost_write_reply_requires_read_only_inspection(self):
        card = self.propose()
        self.kit.drop_reply = True
        self.assertEqual(self.decide(card, "confirm")["status"], "unknown")
        self.assertEqual(self.decide(card, "confirm")["status"], "unknown")
        restored = Workplace(self.path, recover=True)
        self.configure(restored)
        checked = self.decide(card, "inspect", app=restored)
        self.assertEqual(checked["status"], "unknown")
        self.assertEqual(checked["inspection"]["current"], {"Наименование": "Новое"})
        with self.assertRaisesRegex(ValueError, "неизвестным исходом"):
            restored.writes.propose(self.turn, "thread", "fresh-step", REQUEST)
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change", "inspect_change"])

    def test_inspection_of_unchanged_data_allows_only_a_fresh_approval(self):
        card = self.propose()
        self.kit.cancel_before_apply = True
        self.assertEqual(self.decide(card, "confirm")["status"], "unknown")
        with self.assertRaisesRegex(ValueError, "неизвестным исходом"):
            self.app.writes.propose(self.turn, "thread", "fresh-step", REQUEST)
        inspected = self.decide(card, "inspect")
        self.assertEqual(inspected["inspection"]["current"], {"Наименование": "Старое"})
        self.kit.cancel_before_apply = False
        with self.assertRaises(Paused):
            self.app.writes.propose(self.turn, "thread", "fresh-step", REQUEST)
        fresh = self.app.writes.cards("thread")[-1]
        self.assertNotEqual(fresh["id"], card["id"])
        self.assertEqual(fresh["status"], "pending")
        self.assertEqual(self.kit.value, "Старое")
        self.assertEqual(self.decide(card, "confirm")["status"], "unknown")
        self.assertEqual(self.decide(fresh, "confirm")["status"], "applied")
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change", "inspect_change", "preview_change", "apply_change"])

    def test_pending_proposal_in_another_chat_cannot_bypass_unknown_result(self):
        first = self.propose()
        second_turn = self.app.journal.begin(self.app.scope, "second", "Правка", {}, {}, {})
        with self.assertRaises(Paused):
            self.app.writes.propose(second_turn, "second", "first-step", REQUEST)
        second, = self.app.writes.cards("second")
        self.kit.cancel_before_apply = True
        self.assertEqual(self.decide(first, "confirm")["status"], "unknown")
        with self.assertRaisesRegex(ValueError, "неизвестным исходом"):
            self.decide(second, "confirm", thread="second")
        self.assertEqual(self.tool_names(), ["preview_change", "preview_change", "apply_change"])

    def test_reviewed_unknown_allows_fresh_change_and_preserves_audit(self):
        card = self.propose()
        self.kit.drop_reply = True
        self.assertEqual(self.decide(card, "confirm")["status"], "unknown")
        with self.assertRaisesRegex(ValueError, "проверк"):
            self.decide(card, "close_inspection")
        self.assertEqual(self.decide(card, "inspect")["inspection"]["current"], {"Наименование": "Новое"})
        checked = self.decide(card, "close_inspection")
        self.assertEqual(checked["status"], "reviewed")
        self.assertEqual(self.decide(card, "close_inspection"), checked)
        restored = Workplace(self.path, recover=True)
        self.configure(restored)
        self.assertEqual(restored.writes.propose(self.turn, "thread", "first-step", REQUEST)["status"], "reviewed")
        self.assertEqual(self.decide(card, "confirm", app=restored)["status"], "reviewed")
        self.assertEqual(self.propose(restored, step="new-step")["before"], {"Наименование": "Новое"})
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change", "inspect_change", "preview_change"])
        events = self.app.journal.events(self.turn)
        self.assertEqual([event["data"]["status"] for event in events if event["kind"] == "write_result"], ["unknown"])
        self.assertEqual([event["kind"] for event in events].count("write_inspection_closed"), 1)

    def test_creation_reuses_uuid_once_then_releases_it_after_replacement_resolves(self):
        create = {key: value for key, value in REQUEST.items() if key != "ref"} | {"operation": "create"}
        for decision in ("confirm", "cancel"):
            with self.subTest(decision=decision):
                first = self.propose(args=create, step=decision)
                self.kit.cancel_before_apply = True
                self.assertEqual(self.decide(first, "confirm")["status"], "unknown")
                self.assertFalse(self.decide(first, "inspect")["inspection"]["exists"])
                if decision == "cancel":
                    self.assertEqual(self.decide(first, "close_inspection")["status"], "reviewed")
                replacement = self.propose(args=create, step=decision + "-replacement")
                self.assertEqual(replacement["ref"], first["ref"])
                self.assertNotEqual(replacement["id"], first["id"])
                old = self.app.writes.propose(self.turn, "thread", decision, create)
                self.assertEqual(old["replacement_id"], replacement["id"])
                self.assertEqual(old["status"], "superseded" if decision == "confirm" else "reviewed")
                with self.assertRaisesRegex(ValueError, "решения"):
                    self.app.writes.propose(self.turn, "thread", decision + "-too-early", create)
                self.assertNotIn(replacement["ref"], self.kit.created)
                self.kit.cancel_before_apply = False
                result = self.decide(replacement, decision)
                self.assertEqual(result["status"], "applied" if decision == "confirm" else "cancelled")
                independent = self.propose(args=create, step=decision + "-independent")
                self.assertNotEqual(independent["ref"], first["ref"])

    def test_retry_creation_matches_equivalent_1c_numbers_and_names(self):
        create = {"operation": "create", "object": "Catalogs.Товары", "values": {"Количество": 1}}
        first = self.propose(args=create)
        self.kit.cancel_before_apply = True
        self.assertEqual(self.decide(first, "confirm")["status"], "unknown")
        self.decide(first, "inspect")
        equivalent = {"operation": "create", "object": "Catalogs.ТОВАРЫ", "values": {"количество": 1.0}}
        replacement = self.propose(args=equivalent, step="equivalent")
        self.assertEqual(replacement["ref"], first["ref"])
        boolean = {**equivalent, "values": {"количество": True}}
        self.assertNotEqual(self.propose(args=boolean, step="boolean")["ref"], first["ref"])

    def test_model_pause_and_resume_cannot_confirm_write(self):
        self.app.journal.status(self.turn, "done")
        prior = self.app.journal.begin(self.app.scope, "new", "Правка", {}, {}, {})
        self.app.journal.finish(self.app.scope, "new", prior, [], [
            {"role": "user", "content": "Предыдущее исследование"},
            {"role": "assistant", "content": "Подробности предыдущего исследования.\n" * 1800},
        ])
        request = {"thread": "new", "question": "Подтверждаю запись в чат",
                   "profile": {"model": "test", "context_window": 13000, "response_reserve": 2000}}
        invoke = {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function", "function": {
            "name": "propose_1c_change", "arguments": json.dumps(REQUEST)}}]}
        with patch("server.workplace.MCP", side_effect=OSError("индекс отключён")), \
                patch("server.agent.completion", side_effect=[invoke, {"role": "assistant", "content": "Готово"}]) as model:
            self.assertEqual(self.app.answer(request, lambda *_: None, threading.Event()), "paused")
            active = self.app.journal.active(self.app.scope, "new")
            self.assertTrue(any("compression" in event["data"] for event in self.app.journal.events(active["id"])))
            card = self.app.thread("new")["writes"][0]
            self.app = Workplace(self.path, recover=True)
            self.configure(self.app)
            with self.assertRaises(ValueError):
                self.app.answer({**request, "resume": True}, lambda *_: None, threading.Event())
            self.assertEqual(self.app.thread("new")["writes"], [card])
            self.decide(card, "confirm", thread="new")
            self.assertEqual(self.app.answer({**request, "resume": True}, lambda *_: None, threading.Event()), "done")
            tool_result = next(message for message in model.call_args.args[1] if message["role"] == "tool")
            self.assertEqual(json.loads(tool_result["content"])["status"], "applied")
            self.assertEqual(self.app.thread("new")["writes"][0]["status"], "applied")
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change"])

    def test_resume_delivers_unknown_to_model_without_a_second_write(self):
        request = {"thread": "new", "question": "Измени объект", "profile": {"model": "test"}}

        def invoke(key):
            return {"role": "assistant", "tool_calls": [{"id": key, "type": "function", "function": {
                "name": "propose_1c_change", "arguments": json.dumps(REQUEST)}}]}

        with patch("server.workplace.MCP", side_effect=OSError("индекс отключён")), \
                patch("server.agent.completion", side_effect=[invoke("first"), invoke("second"),
                                                             {"role": "assistant", "content": "Проверьте состояние"}]) as model:
            self.assertEqual(self.app.answer(request, lambda *_: None, threading.Event()), "paused")
            card, = self.app.thread("new")["writes"]
            self.kit.drop_reply = True
            self.assertEqual(self.decide(card, "confirm", thread="new")["status"], "unknown")
            self.assertEqual(self.app.answer({**request, "resume": True}, lambda *_: None, threading.Event()), "done")
            history = model.call_args.args[1]
            self.assertEqual(json.loads(next(message["content"] for message in history
                                             if message.get("tool_call_id") == "first"))["status"], "unknown")
            self.assertIn("неизвестным исходом", history[-1]["content"])
        self.assertEqual(self.tool_names(), ["preview_change", "apply_change"])

    def test_write_route_requires_authenticated_window_and_exact_proposal(self):
        card = self.propose()
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.address = f"http://127.0.0.1:{server.server_port}"
            server.app, server.secret = self.app, "test-window-secret"
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                payload = {"id": card["id"], "thread": "thread", "decision": "confirm"}

                def decide(origin=None, secret="test-window-secret", body=None):
                    headers = {"X-Workspace": secret, "Content-Type": "application/json"}
                    if origin:
                        headers["Origin"] = origin
                    return urlopen(Request(server.address + "/api/write/decision", headers=headers,
                                           data=json.dumps(payload if body is None else body).encode()), timeout=3)

                for origin, secret in [(None, server.secret), ("https://outside.invalid", server.secret), (server.address, "")]:
                    with self.assertRaises(HTTPError) as refused:
                        decide(origin, secret)
                    self.assertEqual(refused.exception.code, 403)
                with self.assertRaises(HTTPError) as refused:
                    decide(server.address, body={**payload, "values": {"Наименование": "Иное"}})
                self.assertEqual(refused.exception.code, 400)
                self.assertEqual(self.tool_names(), ["preview_change"])
                with decide(server.address) as response:
                    self.assertEqual(json.load(response)["status"], "applied")
            finally:
                server.shutdown()
                worker.join()

    def test_restart_waits_for_confirmed_write_to_finish(self):
        card = self.propose()
        apply_started = threading.Event()
        finish_apply = threading.Event()
        execute_change = self.kit.execute_change

        def apply(command, params):
            if command == "apply_change":
                apply_started.set()
                if not finish_apply.wait(5):
                    raise TimeoutError("The test did not release the write")
            return execute_change(command, params)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.address = f"http://127.0.0.1:{server.server_port}"
            server.app, server.secret = self.app, "test-window-secret"
            worker = threading.Thread(target=server.serve_forever)
            worker.start()

            def post(route, payload):
                request = Request(server.address + "/api/" + route, data=json.dumps(payload).encode(),
                                  headers={"X-Workspace": server.secret, "Origin": server.address,
                                           "Content-Type": "application/json"})
                with urlopen(request, timeout=6) as response:
                    return json.load(response)

            try:
                with patch.object(self.kit, "execute_change", side_effect=apply), ThreadPoolExecutor() as pool:
                    confirmed = pool.submit(post, "write/decision", {"thread": "thread", "id": card["id"],
                                                                    "decision": "confirm"})
                    try:
                        self.assertTrue(apply_started.wait(3), "The confirmed write never reached the 1C adapter")
                        with self.assertRaises(HTTPError) as busy:
                            post("update/restart", {})
                        self.assertEqual(busy.exception.code, 409)
                    finally:
                        finish_apply.set()
                    self.assertEqual(confirmed.result(6)["status"], "applied")
                    self.assertEqual(self.tool_names(), ["preview_change", "apply_change"])
                self.assertEqual(post("update/restart", {}), {"ok": True})
                self.assertEqual(post("update/cancel", {}), {"ok": True})
            finally:
                server.shutdown()
                worker.join()


class WriteTransportTests(unittest.TestCase):
    def test_poll_negotiation_never_exposes_mutation_via_mcp(self):
        kit = Toolkit()
        self.addCleanup(kit.close)
        poll = f"{kit.url}/1c/poll?channel={kit.channel}&timeout=0.1"
        with urlopen(poll, timeout=3) as response:
            self.assertEqual(response.status, 204)
        self.assertFalse(kit.write_supported)
        with self.assertRaises(ValueError):
            kit.execute_change("apply_change", REQUEST)
        poll += "&write_v1=1"
        with urlopen(poll, timeout=3) as response:
            self.assertEqual(response.status, 204)
        self.assertTrue(kit.write_supported)
        with MCP(kit.url + "/mcp", kit.bearer) as mcp:
            self.assertEqual({tool["name"] for tool in mcp.tools()}, {"get_metadata", "execute_query"})
            with self.assertRaises(ValueError):
                mcp.call("apply_change", REQUEST)
        replies = []
        worker = threading.Thread(target=lambda: replies.append(kit.execute_change("apply_change", REQUEST)), daemon=True)
        worker.start()
        with urlopen(poll, timeout=3) as response:
            dispatched = json.load(response)
        self.assertEqual(dispatched["tool"], "apply_change")
        self.assertEqual(dispatched["params"], REQUEST)
        payload = {"id": dispatched["id"], "success": True, "data": {"status": "applied"}}
        with urlopen(Request(f"{kit.url}/1c/result?channel={kit.channel}", data=json.dumps(payload).encode()), timeout=3) as response:
            self.assertTrue(json.load(response)["success"])
        worker.join(timeout=3)
        self.assertEqual(replies, [payload])
        with urlopen(poll, timeout=3) as response:
            self.assertEqual(response.status, 204)
