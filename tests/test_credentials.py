import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from server.catalog import Login
from server.profiles import Profiles, windows_secret
from server.workplace import Workplace


@unittest.skipUnless(os.name == "nt", "DPAPI requires Windows")
class CredentialTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.gitea = "https://gitea.fixture.invalid"
        self.connection = {"mode": "/F", "target": "C:\\Bases\\Example", "version": "8.3"}

    def instance(self, name):
        return Workplace(self.path / "history.sqlite", session_file=self.path / f"{name}.dpapi",
                         credentials_file=self.path / "credentials.dpapi")

    def record(self):
        app = self.instance("first")
        app.login = Login("client", {"access_token": "gitea-sample-token", "refresh_token": "sample-refresh"},
                          "https://gateway.fixture.invalid")
        app.user = "analyst"
        app.git, app.gateway, app.repos = self.gitea, "https://gateway.fixture.invalid", ["team/erp"]
        app.context = {"repo": "team/erp", "base": "Учебная", "index": "index", "project": "main"}
        app.scope = "test-scope"
        app.base_settings = {"connection": self.connection, "user": "Оператор", "password": "sample-1c-password"}
        app.remember_base()
        return app

    def test_full_exit_and_new_session_retains_a_verified_account_and_1c_password(self):
        first = self.record()
        first.sessions.clear()
        model = {"preset": "custom", "url": "https://model.fixture.invalid/v1", "model": "fixture", "key": "model-sample-key"}
        Profiles(self.path).apply(model)
        ciphertext = (self.path / "credentials.dpapi").read_bytes()
        self.assertNotIn(b"sample-1c-password", ciphertext)
        self.assertNotIn(b"gitea-sample-token", ciphertext)
        self.assertNotIn(b"model-sample-key", (self.path / "model.dpapi").read_bytes())
        second = self.instance("different-launch")
        with patch.object(second, "gitea_account", return_value=("analyst", ["team/erp"])) as verify:
            second.restore_saved_sign_in()
        checked_git, checked_login = verify.call_args.args
        self.assertEqual(checked_git, self.gitea)
        self.assertEqual(checked_login.token(), "gitea-sample-token")
        self.assertEqual(second.context["repo"], "team/erp")
        self.assertEqual(second.base_settings["password"], "sample-1c-password")
        self.assertEqual(second.base_status, "recovering")
        self.assertEqual(second.base_login({"mode": "/F", "target": "c:/bases/example"},
                                              {"use_saved_1c": True})["user"], "Оператор")
        self.assertEqual(second.base_login(self.connection, {})["password"], "")
        self.assertEqual(Profiles(self.path).profile["key"], "model-sample-key")
        exposed = json.dumps(second.session_status(), ensure_ascii=False)
        self.assertNotIn("gitea-sample-token", exposed)
        self.assertNotIn("sample-1c-password", exposed)

    def test_expired_token_does_not_drop_1c_password_or_open_old_project(self):
        self.record()
        second = self.instance("different-launch")
        unauthorized = HTTPError(self.gitea, 401, "Unauthorized", {}, None)
        with patch.object(second, "gitea_account", side_effect=unauthorized):
            second.restore_saved_sign_in()
        self.assertEqual(second.sign_in_status, "expired")
        self.assertIsNone(second.context)
        self.assertTrue(second.credentials.file.is_file())
        verified = Login("client", {"access_token": "new-sample-token"}, "https://gateway.fixture.invalid")
        with (patch("server.workplace.gitea_login", return_value=verified),
              patch.object(second, "gitea_account", return_value=("analyst", ["team/erp"]))):
            second.sign_in({"git": self.gitea, "gateway": "https://gateway.fixture.invalid", "method": "oauth"})
        self.assertEqual(second.base_login(self.connection, {"use_saved_1c": True})["password"], "sample-1c-password")
        second.logout()
        self.assertFalse(second.credentials.file.exists())
        self.assertFalse(second.sessions.file.exists())

    def test_renewable_oauth_deadline_is_persisted_as_wall_time(self):
        first = self.record()
        encrypted = first.credentials.read()
        self.assertGreater(encrypted["login"]["expires_at"], time.time())
        second = self.instance("different-launch")
        encrypted["login"]["expires_at"] = time.time() - 60
        second.credentials.write(encrypted)
        with (patch("server.catalog.api", return_value={"access_token": "renewed", "refresh_token": "next-refresh",
                                                        "expires_in": 600}),
              patch("server.workplace.json_http", return_value={"login": "analyst"}),
              patch("server.workplace.repositories", return_value=["team/erp"])):
            second.restore_saved_sign_in()
        self.assertEqual(second.credentials.read()["login"]["access"], "renewed")
        self.assertEqual(second.credentials.read()["login"]["refresh_token"], "next-refresh")

    def test_model_presets_keep_their_own_keys_and_import_old_profiles(self):
        first = {"preset": "deepseek", "model": "sample-d", "url": "https://example.invalid/d", "key": "key-d"}
        second = {"preset": "gemini", "model": "sample-g", "url": "https://example.invalid/g", "key": "key-g"}
        (self.path / "model.dpapi").write_bytes(windows_secret(json.dumps(first).encode(), True))
        profiles = Profiles(self.path)
        self.assertEqual(profiles.profile, first)
        profiles.apply(second)
        profiles = Profiles(self.path)
        self.assertEqual(profiles.profile, second)
        self.assertEqual(profiles.get("deepseek")["key"], "key-d")
        self.assertEqual(profiles.get("gemini")["key"], "key-g")
        self.assertTrue(profiles.public_profiles()["deepseek"]["has_key"])
        self.assertNotIn("key-d", json.dumps(profiles.public_profiles()))
        profiles.clear()
        self.assertIsNone(Profiles(self.path).profile)


if __name__ == "__main__":
    unittest.main()
