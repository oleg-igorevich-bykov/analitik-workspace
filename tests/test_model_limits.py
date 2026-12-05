import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from server.__main__ import Handler
from server.context_window import ContextWindow
from server.http import http, json_http
from server.profiles import Profiles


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
        self.assertGreaterEqual(result["context_window"], 1_000_000)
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
