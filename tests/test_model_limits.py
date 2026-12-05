import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from server.__main__ import Handler
from server.context_window import ContextWindow
from server.dialog_export import markdown
from server.http import http, json_http
from server.profiles import Profiles
from server.workplace import Workplace


class ModelLimitsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profiles = Profiles(Path(tmp.name))
        self.profile = {"preset": "custom", "url": "http://localhost:12345/v1", "model": "glm", "key": "test",
                        "context_window": 65536, "response_reserve": 8192}

    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.address = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        return server

    def test_state_uses_worker_version_and_update_reserves_the_chat_and_write_lock(self):
        app = self.serve(Handler)
        with patch.dict("os.environ", {"ANALITIK_APP_VERSION": "1.0.5"}):
            app.app = Workplace(self.profiles.path.parent / "test.sqlite")
        app.profiles, app.secret, app.boot = self.profiles, "test-ui", "boot"
        headers = {"X-Workspace": app.secret, "Origin": app.address}

        def post(path):
            try:
                return json_http(app.address + "/api/" + path, headers=headers, payload={})
            except HTTPError as error:
                return error.code

        with patch("server.__main__.databases", return_value={}):
            self.assertEqual(post("state").get("app_version"), "1.0.5")
            with patch.dict("os.environ", {"ANALITIK_APP_VERSION": ""}):
                app.app = Workplace(self.profiles.path.parent / "test.sqlite")
            self.assertEqual(post("state").get("app_version"), "сборка разработки")
        with app.app.run_lock:
            self.assertEqual(post("update/restart"), 409)
            self.assertEqual(post("update/cancel"), {"ok": True})
            self.assertTrue(app.app.run_lock.locked())
        self.assertEqual(post("update/restart"), {"ok": True})
        self.assertEqual(post("update/restart"), {"ok": True})
        self.assertEqual(post("chat"), 409)
        self.assertEqual(post("write/decision"), 409)
        self.assertEqual(post("update/cancel"), {"ok": True})
        self.assertEqual(post("update/cancel"), {"ok": True})
        self.assertFalse(app.app.run_lock.locked())

    def test_window_through_settings_restart_and_chat_resume(self):
        hits = []

        class Metadata(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                hits.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data":[{"id":"glm","context_length":1048576}]}')

        provider = self.serve(Metadata)
        app = self.serve(Handler)
        app.profiles, app.secret, app.boot, app.checked_profile = self.profiles, "test-ui", "boot", None
        app.app = Mock(context={"repo": "local"}, run_lock=threading.Lock(), tool_limit=600, agent_prompt="")
        app.app.app_version = "сборка разработки"
        app.app.session_status.return_value = {}
        app.app.answer.return_value = "done"
        app.app.thread.return_value = {}
        headers = {"X-Workspace": app.secret}
        def post(path, data):
            return json_http(app.address + "/api/" + path, headers=headers, payload=data)

        data = {**self.profile, "url": provider.address + "/v1", "context_mode": "auto"}
        with patch("server.__main__.verify_model") as verify:
            preview = post("model/test", data)["profile"]
            self.assertNotIn("key", preview)
            self.assertEqual(preview["context_window"], 1048576)
            applied = post("model/apply", {**data, **preview})["profile"]
            self.assertEqual(applied, preview)
            verify.assert_called_once()
        self.assertEqual(hits, [("/v1/models", "Bearer test")])

        # Reopen the DPAPI profile, exactly as a fresh Windows worker does.
        if self.profiles.path.exists():
            app.profiles = Profiles(self.profiles.path.parent)
        with patch("server.__main__.databases", return_value={}):
            self.assertEqual(post("state", {})["profile"], preview)
        post("thread", {"thread": "chat"})
        self.assertEqual(app.app.thread.call_args.args[1]["context_window"], 1048576)
        for turn in ({"thread": "chat", "question": "Вопрос"}, {"thread": "chat", "resume": True}):
            with http(app.address + "/api/chat", headers=headers, body=json.dumps(turn).encode()) as response:
                self.assertIn(b'"done"', response.read())
            self.assertEqual(app.app.answer.call_args.args[0]["profile"]["context_window"], 1048576)

    def test_large_resolved_window_reaches_the_model_without_compacting_saved_history(self):
        sent = []
        model = "glm-5.3-flash"
        history = "я" * 100_000

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, payload):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def do_GET(self):
                self.respond({"data": [{"id": model, "context_length": 1_000_000}]})

            def do_POST(self):
                sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.respond({"choices": [{"message": {"role": "assistant", "content": "Проверено."}}],
                              "usage": {"prompt_tokens": 90_000}})

        provider = self.serve(Provider)
        self.profiles.apply({**self.profile, "url": provider.address + "/v1", "model": model})
        profiles = Profiles(self.profiles.path.parent) if self.profiles.path.exists() else self.profiles
        app = Workplace(self.profiles.path.parent / "history.sqlite")
        app.scope, app.context = "owner", {"repo": "fixture/project", "base": "Учебная", "index": "fixture",
                                            "project": "fixture-main"}
        turn = app.journal.begin(app.scope, "thread", "Длинный диалог",
                                 {"question": "Вопрос", "display": {"role": "user", "content": []}},
                                 {"messages": [{"role": "user", "content": history}], "pending": []}, {"model": model})
        app.journal.status(turn, "interrupted")
        with patch("server.workplace.MCP", side_effect=OSError("offline")), \
                patch.object(app, "toolkit_connection", side_effect=OSError("offline")):
            resolved = profiles.current()
            self.assertEqual(app.answer({"thread": "thread", "profile": resolved, "resume": True},
                                        lambda *_: None, threading.Event()), "done")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["model"], model)
        self.assertEqual(sent[0]["max_tokens"], 8192)
        self.assertIn({"role": "user", "content": history}, sent[0]["messages"])
        thread = app.thread("thread", profiles.public())
        usage = thread["context_usage"]
        self.assertGreater(usage["estimated"], 65_536)
        self.assertLess(usage["estimated"], 1_000_000 - 8192)
        self.assertEqual((usage["input"], usage["window"], usage["window_source"]), (90_000, 1_000_000, "provider"))
        self.assertNotIn("compression", usage)
        exported = markdown(thread, app.context, app.journal.turns(app.scope, "thread")).decode()
        self.assertIn("окно 1 000 000", exported)
        self.assertIn("источник лимита метаданные провайдера", exported)

    @patch("server.model_limits.json_http")
    def test_old_default_uses_selected_deployment_and_agent_budget(self, fetch):
        self.profiles.apply(self.profile)
        fetch.return_value = {"data": [{"id": "other", "max_model_len": 4096},
                                       {"id": "glm", "context_length": 1_048_576, "max_tokens": 8192}]}
        profile = self.profiles.current()
        self.assertEqual((profile["context_window"], profile["context_source"]), (1_048_576, "provider"))
        self.assertEqual(self.profiles.public()["context_window"], 1_048_576)
        self.assertNotIn("key", self.profiles.public())
        self.assertEqual(fetch.call_args.args, ("http://localhost:12345/v1/models",))
        self.assertEqual(fetch.call_count, 1)
        msgs = [{"role": "user", "content": "я" * 100_000}]
        history, usage = ContextWindow(profile, []).prepare(msgs)
        self.assertEqual(history, msgs)
        self.assertGreater(usage["input"], 65_536)
        self.assertLess(usage["input"], usage["window"] - usage["reserve"])
        self.assertNotIn("compression", usage)
        fetch.return_value = {"data": [{"id": "glm", "max_model_len": 4096, "context_length": 1_048_576}]}
        refreshed = self.profiles.resolve(self.profile, refresh=True)
        self.assertEqual(refreshed["context_window"], 4096)
        self.assertLess(refreshed["response_reserve"], 4096)

    @patch("server.model_limits.json_http")
    def test_manual_and_nondefault_legacy_profiles_survive(self, fetch):
        for profile in ({**self.profile, "context_window": 128000}, {**self.profile, "context_mode": "manual"}):
            self.profiles.apply(profile)
            self.assertEqual(self.profiles.current()["context_window"], profile["context_window"])
            self.assertEqual(self.profiles.public()["context_source"], "manual")
        fetch.assert_not_called()

    @patch("server.model_limits.json_http")
    def test_unknown_model_or_output_limit_does_not_inherit_previous_window(self, fetch):
        fetch.return_value = {"data": [{"id": "glm", "context_length": 1_000_000}]}
        self.assertEqual(self.profiles.resolve(self.profile)["context_window"], 1_000_000)
        renamed = {**self.profile, "model": "other"}
        fetch.return_value = {"data": [{"id": "glm", "context_length": 1_000_000},
                                       {"id": "other", "max_tokens": 8_192}]}
        result = self.profiles.resolve(renamed)
        self.assertEqual((result["context_window"], result["context_source"]), (65_536, "fallback"))
        fetch.return_value = {"data": [{"id": "glm", "max_model_len": 32000}]}
        self.assertEqual(self.profiles.resolve({**self.profile, "url": "http://localhost:12346/v1"})["context_window"], 32000)

    @patch("server.model_limits.json_http")
    def test_official_glm_catalog_only_for_official_endpoint(self, fetch):
        official = {**self.profile, "url": "https://api.z.ai/api/paas/v4", "model": "glm-5.3-flash"}
        fetch.return_value = {"data": [{"id": official["model"], "object": "model"}]}
        result = self.profiles.resolve(official)
        self.assertEqual(result["context_window"], 1_000_000)
        self.assertEqual(result["context_source"], "catalog")
        fetch.return_value = {"data": [{"id": official["model"], "context_length": 32768}]}
        self.assertEqual(self.profiles.resolve(official, refresh=True)["context_window"], 32768)
        fetch.side_effect = OSError("offline")
        result = self.profiles.resolve({**official, "url": self.profile["url"]})
        self.assertEqual((result["context_window"], result["context_source"]), (65536, "fallback"))

    @patch("server.model_limits.json_http")
    def test_model_detail_and_route_limits(self, fetch):
        fetch.side_effect = [{"data": [{"id": "vendor/glm"}]},
                             {"data": {"id": "vendor/glm", "context_length": 5242880, "top_provider": {"context_length": 4000000}}}]
        result = self.profiles.resolve({**self.profile, "model": "vendor/glm"})
        self.assertEqual(result["context_window"], 4000000)
        self.assertEqual(fetch.call_args.args[0], "http://localhost:12345/v1/models/vendor%2Fglm")

    @patch("server.model_limits.json_http")
    def test_openrouter_uses_the_exact_selected_model_and_route_limit(self, fetch):
        profile = {**self.profile, "url": "https://openrouter.ai/api/v1", "model": "z-ai/glm-5.3-flash"}
        fetch.return_value = {"data": {"id": profile["model"], "context_length": 1_048_576,
                                        "top_provider": {"context_length": 1_048_576}}}
        result = self.profiles.resolve(profile)
        self.assertEqual((result["context_window"], result["context_source"]), (1_048_576, "provider"))
        self.assertEqual(fetch.call_args.args, ("https://openrouter.ai/api/v1/model/z-ai/glm-5.3-flash",))
