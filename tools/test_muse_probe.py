"""Run with python -B -m unittest discover -s tools. No network or account access."""

from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

if __package__:
    from . import muse_probe as probe
else:
    import muse_probe as probe


class ProbeTests(unittest.TestCase):
    def setUp(self):
        # Intercept even a stray attempt by an otherwise offline check.
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(probe, "getproxies", return_value={}))
        self.open = self.enterContext(patch.object(HTTPSHandler, "https_open", autospec=True))
        self.enterContext(patch.object(probe.platform, "system", return_value="Linux"))
        self.enterContext(patch.object(probe.platform, "machine", return_value="x86_64"))
        self.libc = self.enterContext(patch.object(probe.platform, "libc_ver", return_value=("glibc", "2.36")))
        self.which = self.enterContext(patch.object(probe.shutil, "which", return_value="/private/path/hidden"))

    def check(self, *args, code=0):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(probe.main(args), code)
        self.assertNotIn("hidden", output.getvalue())
        return json.loads(output.getvalue())

    def mock_http(self, code, **headers):
        metadata = Message()
        for k, v in headers.items():
            metadata[k] = v
        response = addinfourl(BytesIO(b"hidden"), metadata, probe.ENDPOINT, code)
        response.msg = "mocked"
        self.open.return_value = response

    def test_default_is_local_and_does_not_claim_availability(self):
        result = self.check()
        self.assertFalse(result["uptime_verified"])
        self.assertEqual(result["marker"]["status"], "not_requested")
        self.assertEqual(result["network"]["status"], "not_requested")
        self.assertTrue(result["beijing"].endswith("+08:00"))
        self.open.assert_not_called()

    def test_old_linux_and_missing_binary(self):
        self.libc.return_value = ("glibc", "2.35")
        self.which.return_value = None
        result = self.check(code=1)
        self.assertIn("wx_not_found", result["problems"])
        self.assertIn("native_wx_requires_glibc_2_36", result["problems"])

    def test_windows_has_no_glibc_requirement(self):
        self.which.side_effect = lambda tool: tool != "wx"
        with patch.object(probe.platform, "system", return_value="Windows"), \
                patch.dict(probe.os.environ, {"LOCALAPPDATA": "hidden"}), patch.object(Path, "is_file", return_value=True):
            info = self.check()
        self.assertTrue(info["scheduler_hints"]["schtasks"])
        self.assertTrue(info["wx_found"])
        self.assertFalse(info["wx_on_path"])
        self.assertIsNone(info["glibc"])
        self.libc.assert_not_called()

    def test_marker_cross_run_read_only_and_no_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = ["--marker-dir", str(Path(tmp).resolve())]
            marker = Path(tmp) / probe.MARKER
            result = self.check(*args)
            self.assertEqual(result["marker"]["status"], "created")
            ident = result["marker"]["id"]
            self.assertRegex(ident, "^[0-9a-f]{32}$")
            self.assertEqual(self.check(*args, code=1)["marker"]["status"], "already_exists")
            wrong = ("1" if ident[0] == "0" else "0") + ident[1:]
            self.assertEqual(self.check(*args, "--expect-marker", wrong, code=1)["marker"]["status"], "mismatch")
            self.assertEqual(self.check(*args, "--expect-marker", ident)["marker"]["status"], "matched")
            self.assertEqual(marker.read_bytes(), ident.encode("ascii"))
        self.open.assert_not_called()

    def test_existing_unrelated_file_is_never_replaced_or_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / probe.MARKER
            marker.write_bytes(b"hidden")
            self.check("--marker-dir", tmp, code=1)
            self.check("--marker-dir", tmp, "--expect-marker", "0"*32, code=1)
            self.assertEqual(marker.read_bytes(), b"hidden")

    def test_links_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real = root / "inner"
            real.mkdir()
            target = root / "hidden"
            target.write_bytes(b"0"*32)
            try:
                (real / probe.MARKER).symlink_to(target)
                (root / "alias").symlink_to(real, target_is_directory=True)
            except OSError as e:
                self.skipTest("Cannot create symlinks as current user: " + type(e).__name__)
            for folder in (real, root / "alias"):
                self.check("--marker-dir", str(folder), code=1)
                self.check("--marker-dir", str(folder), "--expect-marker", "0"*32, code=1)
            self.assertEqual(target.read_bytes(), b"0"*32)

    def test_missing_marker_does_not_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.check("--marker-dir", tmp, "--expect-marker", "0"*32, code=1)
            self.assertFalse((Path(tmp) / probe.MARKER).exists())

    def test_invalid_marker_id_requires_directory(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            probe.main(["--expect-marker", "0"*32])
        self.assertEqual(error.exception.code, 2)
        self.open.assert_not_called()

    def test_401_is_the_only_expected_http_result(self):
        self.mock_http(401)
        result = self.check("--network")
        self.assertEqual(result["network"]["http"], 401)
        self.open.assert_called_once()
        req = self.open.call_args.args[-1]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, "https://evcs-data-console.hztgwm.com/daily-sender/v1")
        self.assertEqual(req.data, b"")
        self.assertFalse({"authorization", "proxy-authorization", "cookie"} & {k.lower() for k, _ in req.header_items()})

    def test_reject_redirect_without_followup_request(self):
        self.mock_http(307, Location="https://untrusted.invalid/")
        self.assertEqual(self.check("--network", code=1)["network"]["status"], "redirect_blocked")
        self.open.assert_called_once()

    def test_refuse_credentialed_proxy(self):
        with patch.object(probe, "getproxies", return_value={"https": "http://hidden:example@localhost:9999"}):
            self.assertEqual(self.check("--network", code=1)["network"]["status"], "unsupported_proxy")
        self.open.assert_not_called()

    def test_invalid_clock_access_and_connection_errors(self):
        self.mock_http(401, Date="Fri, 01 Jan 2010 12:00:00 GMT")
        self.assertEqual(self.check("--network", code=1)["network"]["status"], "clock_skew")
        self.mock_http(403)
        self.assertEqual(self.check("--network", code=1)["network"]["status"], "unexpected_http")
        self.open.side_effect = TimeoutError("hidden")
        self.assertEqual(self.check("--network", code=1)["network"]["status"], "connection_failed")
        self.assertEqual(self.open.call_count, 3)


if __name__ == "__main__":
    unittest.main()
