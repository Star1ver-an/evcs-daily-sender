"""Synthetic setup and host protection tests. No platform or WeChat connections."""

from contextlib import closing, redirect_stdout
from getpass import GetPassWarning
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import stat
from unittest import TestCase, skipUnless
from unittest.mock import patch
import warnings

import bootstrap
from daily_worker import _single_process
from delivery import Journal, digest
import local_settings
from test_agent_wechat import ACCOUNT, GROUP, JOINED, ONLINE, TOKEN, reply


class PortabilityTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "state"
        self.enterContext(patch.dict(os.environ, {"EVCS_DAILY_HOME": str(self.root)}))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.conn = self.enterContext(patch("agent_wechat.HTTPConnection"))
        self.get = self.conn.return_value.getresponse
        self.secret = "c" * 64
        self.enterContext(patch("bootstrap.secrets.token_hex", return_value=self.secret))

    def cli(self, *args):
        with redirect_stdout(StringIO()) as output:
            result = bootstrap.main(list(args))
        text = output.getvalue()
        for value in (self.secret, TOKEN, ACCOUNT, ONLINE["ownUsername"], GROUP):
            self.assertNotIn(value, text)
        return result, text

    def init(self, group=JOINED):
        self.get.side_effect = [reply(ONLINE), reply(group)]
        inputs = [TOKEN, ACCOUNT, ONLINE["ownUsername"], GROUP, JOINED["displayName"]]
        with patch("bootstrap._private_input", side_effect=inputs):
            return self.cli("init")

    def test_init_creates_only_locked_credentials_and_check_does_no_poll(self):
        status, text = self.init()
        self.assertEqual(status, 0, text)
        self.assertIn("JIEDIAN_PRODUCTION_DAILY_AGENT_SHA256=" + digest(self.secret), text)
        self.assertIn("JIEDIAN_PRODUCTION_DAILY_GROUP_SHA256=" + digest(ONLINE["ownUsername"] + "\n" + GROUP), text)
        self.assertEqual(local_settings.unseal("worker.dpapi"), {"token": self.secret, "live": False})
        self.assertIs(local_settings.unseal("wechat.dpapi")["allow_daily_reports"], False)
        self.assertFalse((self.root / "outbox.sqlite").exists())
        self.get.side_effect = [reply(ONLINE), reply(JOINED)]
        status, check = self.cli("check")
        self.assertEqual(status, 0)
        self.assertIn(digest(self.secret), check)
        self.assertEqual([c.args[0] for c in self.conn.return_value.request.call_args_list], ["GET"] * 4)
        worker = local_settings.config_path("worker.dpapi")
        if os.name == "nt":
            self.assertNotIn(self.secret.encode(), worker.read_bytes())
        else:
            self.assertEqual(worker.name, "worker.json")
            self.assertEqual(stat.S_IMODE(worker.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)

    def test_wrong_group_or_changed_own_name_cannot_create_binding(self):
        self.assertEqual(self.init(JOINED | {"displayName":"wrong"})[0], 1)
        self.assertFalse(local_settings.config_path("wechat.dpapi").exists())
        self.assertFalse(local_settings.config_path("worker.dpapi").exists())
        self.get.side_effect = [reply(ONLINE | {"ownUsername":"another"})]
        with patch("bootstrap._private_input", side_effect=[TOKEN, ACCOUNT, ONLINE["ownUsername"], GROUP, "A"]):
            self.assertEqual(self.cli("init")[0], 1)
        self.assertFalse(local_settings.config_path("wechat.dpapi").exists())

    def test_bootstrap_never_overwrites_existing_state_or_exposes_argv(self):
        self.assertEqual(self.init()[0], 0)
        path = local_settings.config_path("worker.dpapi")
        before = path.read_bytes()
        with patch("bootstrap._private_input") as read:
            self.assertEqual(self.cli("init")[0], 1)
            self.assertEqual(self.cli("init", self.secret)[0], 2)
            read.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(FileExistsError):
            local_settings.seal("worker.dpapi", {})
        with self.assertRaises(ValueError):
            local_settings.unseal("../worker.dpapi")

    def test_failed_second_write_cleans_only_first_new_config(self):
        original = local_settings.seal

        def fault(name, data):
            if name == "worker.dpapi":
                raise OSError(self.secret)
            original(name, data)

        with patch("local_settings.seal", side_effect=fault):
            self.assertEqual(self.init()[0], 1)
        self.assertFalse(local_settings.config_path("wechat.dpapi").exists())
        self.assertFalse(local_settings.config_path("worker.dpapi").exists())

    def test_terminal_is_mandatory_and_cleartext_fallback_is_forbidden(self):
        with patch("sys.stdin.isatty", return_value=False), patch("bootstrap.getpass.getpass") as read:
            self.assertEqual(self.cli("init")[0], 1)
            read.assert_not_called()

        def fake_echo(_prompt):
            warnings.warn("echo", GetPassWarning)
            return TOKEN

        with patch("sys.stdin.isatty", return_value=True), patch("bootstrap.getpass.getpass", side_effect=fake_echo):
            self.assertEqual(self.cli("init")[0], 1)
        self.conn.assert_not_called()

    def test_single_process_lock_refuses_parallel_and_releases_on_exception(self):
        path = local_settings.directory() / "worker.lock"
        with self.assertRaises(RuntimeError):
            with _single_process(path):
                with self.assertRaises(OSError):
                    with _single_process(path):
                        self.fail("unexpected duplicate")
                raise RuntimeError("simulated interruption")
        with _single_process(path):
            with closing(Journal(self.root / "outbox.sqlite")):
                pass
        self.assertEqual(local_settings.directory(), self.root)
        with patch("bootstrap._private_input") as read:
            self.assertEqual(self.cli("init")[0], 1)
            read.assert_not_called()

    def test_simulation_does_not_open_credentials_or_connections(self):
        with patch("local_settings.directory") as state, patch("daily_worker.HTTPSConnection") as https:
            self.assertEqual(self.cli("selftest")[0], 0)
            state.assert_not_called()
            https.assert_not_called()
        self.conn.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_relative_state_root_refused(self):
        with patch.dict(os.environ, {"EVCS_DAILY_HOME": "relative"}):
            with self.assertRaises(ValueError):
                local_settings.directory()

    @skipUnless(os.name == "posix", "POSIX file modes")
    def test_linux_private_owner_modes_links_and_database(self):
        self.assertEqual(self.init()[0], 0)
        path = local_settings.config_path("worker.dpapi")
        with patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(PermissionError):
                local_settings.unseal("worker.dpapi")
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            local_settings.unseal("worker.dpapi")
        self.root.chmod(0o700)
        path.chmod(0o640)
        with self.assertRaises(PermissionError):
            local_settings.unseal("worker.dpapi")
        path.chmod(0o600)
        link = self.root / "outbox.sqlite"
        link.symlink_to(path)
        with self.assertRaises(PermissionError):
            local_settings.directory()
        link.unlink()
        link.hardlink_to(path)
        with self.assertRaises(PermissionError):
            local_settings.unseal("worker.dpapi")
        link.unlink()
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root)
        with patch.dict(os.environ, {"EVCS_DAILY_HOME": str(alias)}):
            with self.assertRaises(PermissionError):
                local_settings.directory()
