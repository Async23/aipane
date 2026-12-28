import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aip_web_search.config import Config
from aip_web_search.credentials import Credentials
from aip_web_search.errors import SearchError


def jwt(expires):
    value = base64.urlsafe_b64encode(json.dumps({"exp": expires}).encode()).decode().rstrip("=")
    return "header." + value + ".signature"


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.config = Config(home=self.home, directory=self.home / "config")
        self.env = patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_default_and_xdg_credentials_use_the_cli_name(self):
        relative = Path("aip-web-search/credentials.json")
        self.assertEqual(Config(home=self.home).credentials_file, self.home / ".config" / relative)
        xdg = self.home / "custom"
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.assertEqual(Config(home=self.home).credentials_file, xdg / relative)

    def test_key_storage_permissions_and_environment_precedence(self):
        creds = Credentials(self.config)
        creds.set_key("kimi", "file-key")
        self.assertEqual(self.config.credentials_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.directory.stat().st_mode & 0o777, 0o700)
        os.environ["AIP_WEB_SEARCH_KIMI_API_KEY"] = "environment-key"
        self.assertEqual(creds.get("kimi").token, "environment-key")
        self.assertNotIn("environment-key", repr(creds.get("kimi")))

    def test_existing_dsh_key_is_read_without_copying_it(self):
        folder = self.config.native_home("deepseek")
        folder.mkdir()
        path = folder / ".credentials.yaml"
        text = "version: 1\nrefs:\n  DEEPSEEK_API_KEY: dsh-test-key\n"
        path.write_text(text)
        creds = Credentials(self.config)
        self.assertEqual(creds.get("deepseek").token, "dsh-test-key")
        self.assertEqual(path.read_text(), text)
        self.assertFalse(self.config.credentials_file.exists())

    def test_expired_login_delegates_to_native_cli_and_rereads_auth(self):
        for provider in ("codex", "grok"):
            with self.subTest(provider=provider):
                folder = self.config.native_home(provider)
                folder.mkdir()
                expired, fresh = jwt(time.time() - 100), jwt(time.time() + 3600)
                old = (
                    {"tokens": {"access_token": expired, "account_id": "example"}}
                    if provider == "codex"
                    else {"session": {"key": expired, "auth_mode": "web_login"}}
                )
                updated = (
                    {"tokens": {"access_token": fresh, "account_id": "example"}}
                    if provider == "codex"
                    else {"session": {"key": fresh, "auth_mode": "web_login"}}
                )
                (folder / "auth.json").write_text(json.dumps(old))
                executable = self.home / (provider + "-fixture")
                home_variable = "CODEX_HOME" if provider == "codex" else "GROK_HOME"
                executable.write_text(
                    "#!/usr/bin/env python3\nimport os,json,sys\nfrom pathlib import Path\n"
                    + f"updated={updated!r}\n"
                    + f"path=Path(os.environ[{home_variable!r}])/'auth.json'\n"
                    + (
                        "for line in sys.stdin:\n"
                        " request=json.loads(line)\n"
                        " if request.get('method')=='initialize':\n"
                        "  print(json.dumps({'id':1,'result':{}}),flush=True)\n"
                        " if request.get('method')=='account/read':\n"
                        "  assert request['params']['refreshToken'] is True\n"
                        "  path.write_text(json.dumps(updated))\n"
                        "  print(json.dumps({'id':2,'result':{}}),flush=True)\n"
                        if provider == "codex"
                        else (
                            "assert sys.argv[1:] == ['models']\n"
                            "path.write_text(json.dumps(updated))\n"
                        )
                    )
                )
                executable.chmod(0o700)
                with patch("aip_web_search.native_auth.shutil.which", return_value=str(executable)):
                    actual = Credentials(self.config).get(provider)
                self.assertEqual(actual.token, fresh)
                self.assertFalse(self.config.credentials_file.exists())

    def test_refresh_that_leaves_expired_token_is_not_reported_as_success(self):
        folder = self.config.native_home("codex")
        folder.mkdir()
        (folder / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": jwt(1), "account_id": "example"}})
        )
        with patch("aip_web_search.native_auth.NativeAuth.refresh"):
            with self.assertRaises(SearchError) as context:
                Credentials(self.config).get("codex")
        self.assertEqual(context.exception.code, "login_required")

    def test_multiple_grok_accounts_require_explicit_native_selection(self):
        folder = self.config.native_home("grok")
        folder.mkdir()
        (folder / "auth.json").write_text(
            json.dumps(
                {
                    "first": {"key": "one"},
                    "second": {"key": "two"},
                }
            )
        )
        with self.assertRaises(SearchError) as context:
            Credentials(self.config).get("grok")
        self.assertEqual(context.exception.code, "ambiguous_credentials")


if __name__ == "__main__":
    unittest.main()
