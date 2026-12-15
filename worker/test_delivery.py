"""Offline delivery journal tests. All state is local to a temporary directory."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock

from agent_wechat import AgentWechatError
from delivery import Journal, digest


KEY = "offline:20400101"
TEXT = "模拟日报"
ACCEPTED = {"state": "accepted", "id": "stub01"}


def fake_client():
    client = Mock(spec_set=["check_target", "send_text", "lookup"])
    client.send_text.return_value = ACCEPTED
    client.lookup.return_value = None
    return client


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "offline.sqlite"
        self.client = fake_client()

    def submit(self, text=TEXT, **kwargs):
        # Use a fresh SQLite connection on each call, as after a restart.
        with closing(Journal(self.path)) as journal:
            return journal.submit_once(self.client, KEY, text, **kwargs)

    def row(self):
        with closing(Journal(self.path)) as journal:
            return journal.read(KEY)

    def test_restart_does_not_resubmit_terminal_states(self):
        for state in ("accepted", "failed", "cancelled", "needs_review"):
            with self.subTest(state=state):
                self.path = self.path.with_name(state + ".sqlite")
                self.client = fake_client()
                self.client.send_text.return_value = dict(ACCEPTED, state=state)
                self.assertEqual(self.submit(), state)
                self.assertEqual(self.row(), (state, digest(TEXT), "stub01"))
                self.assertEqual(self.submit(), state)
                self.client.send_text.assert_called_once()
                self.client.lookup.assert_not_called()

    def test_lost_response_only_looks_up_the_original_key(self):
        def lost_response(text, key, valid=lambda: True):
            self.assertTrue(valid())
            self.assertEqual((text, key), (TEXT, KEY))
            # A different process must see the committed intent before submission.
            self.assertEqual(self.row(), ("unconfirmed", digest(TEXT), None))
            raise AgentWechatError("simulated timeout")

        self.client.send_text.side_effect = lost_response
        with self.assertRaises(AgentWechatError):
            self.submit()
        self.assertEqual(self.submit(), "unconfirmed")
        self.client.lookup.return_value = ACCEPTED
        self.assertEqual(self.submit(), "accepted")
        self.assertEqual(self.row(), ("accepted", digest(TEXT), "stub01"))
        self.client.send_text.assert_called_once()
        self.assertEqual([c.args for c in self.client.lookup.call_args_list], [(KEY,), (KEY,)])

    def test_changed_text_is_blocked_for_the_same_key(self):
        self.assertEqual(self.submit(), "accepted")
        with self.assertRaises(AgentWechatError):
            self.submit(TEXT + "修订")
        self.assertEqual(self.row(), ("accepted", digest(TEXT), "stub01"))
        self.client.send_text.assert_called_once()

    def test_target_mismatch_blocks_submission(self):
        self.client.check_target.side_effect = AgentWechatError("wrong target")
        with self.assertRaises(AgentWechatError):
            self.submit()
        self.assertIsNone(self.row())
        self.client.send_text.assert_not_called()

    def test_expired_before_reservation(self):
        with self.assertRaises(AgentWechatError):
            self.submit(valid=lambda: False)
        self.assertIsNone(self.row())
        self.client.send_text.assert_not_called()

    def test_expired_after_reservation_cannot_retry_blindly(self):
        with self.assertRaises(AgentWechatError):
            self.submit(valid=Mock(side_effect=[True, False]))
        self.assertEqual(self.row(), ("unconfirmed", digest(TEXT), None))
        self.assertEqual(self.submit(), "unconfirmed")
        self.client.send_text.assert_not_called()
        self.client.lookup.assert_called_once_with(KEY)

    def test_mismatched_receipt_cannot_replace_pending_receipt(self):
        self.client.send_text.return_value = dict(ACCEPTED, state="queued")
        self.assertEqual(self.submit(), "queued")
        self.client.lookup.return_value = dict(ACCEPTED, id="other")
        self.assertEqual(self.submit(), "queued")
        self.assertEqual(self.row(), ("queued", digest(TEXT), "stub01"))
        self.client.lookup.return_value = ACCEPTED
        self.assertEqual(self.submit(), "accepted")
        self.client.send_text.assert_called_once()

    def concurrent(self, texts):
        self.assertIsNone(self.row())
        clients = [fake_client() for _ in texts]
        both_checked = Barrier(len(clients), timeout=5)

        def submit(client, text):
            # Both readers see an empty table before either can reserve the key.
            client.check_target.side_effect = both_checked.wait
            with closing(Journal(self.path)) as journal:
                try:
                    return journal.submit_once(client, KEY, text)
                except AgentWechatError:
                    return "blocked"

        with ThreadPoolExecutor(max_workers=len(clients)) as workers:
            results = list(workers.map(submit, clients, texts))
        self.assertEqual(sum(c.send_text.call_count for c in clients), 1)
        return results

    def test_concurrent_callers_submit_once(self):
        results = self.concurrent([TEXT, TEXT])
        self.assertIn("accepted", results)
        self.assertLessEqual(set(results), {"unconfirmed", "accepted"})
        self.assertEqual(self.row(), ("accepted", digest(TEXT), "stub01"))

    def test_concurrent_different_content_cannot_claim_another_receipt(self):
        texts = [TEXT, TEXT + "修订"]
        results = self.concurrent(texts)
        self.assertCountEqual(results, ["accepted", "blocked"])
        winner = texts[results.index("accepted")]
        self.assertEqual(self.row(), ("accepted", digest(winner), "stub01"))


if __name__ == "__main__":
    unittest.main()
