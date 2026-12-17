import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
from example import synthetic
from publish import publish
from settings import BEIJING


class Publish(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime.now(BEIJING)
        self.day = self.now.date() - timedelta(days=1)
        self.doc = synthetic(self.day, int(self.now.timestamp() * 1000))

    @unittest.skipUnless(
        hasattr(os, "geteuid") and os.geteuid() == 0, "Linux root in isolated test"
    )
    def test_preserve_original(self):
        raw = json.dumps(self.doc).encode()
        publish(raw, self.day, self.now, self.root)
        p = self.root / (str(self.day) + ".json")
        self.assertEqual(p.read_bytes(), raw)
        self.assertEqual(
            (p.stat().st_uid, p.stat().st_gid, p.stat().st_mode & 0o777), (24362, 1000, 0o640)
        )

    def test_untrusted_inputs_never_written(self):
        for extra in [
            dict(changed=True),
            dict(asOfMs=10),
            dict(example=True),
            dict(text="changed"),
        ]:
            with self.assertRaises(ValueError):
                publish(json.dumps(self.doc | extra).encode(), self.day, self.now, self.root)
        self.assertFalse(list(self.root.iterdir()))
