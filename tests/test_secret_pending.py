import tempfile
import unittest
from pathlib import Path

from claude_sessions.secret_pending import PendingSecrets


class PendingSecretsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session.jsonl"

    def test_pending_contains_no_plaintext_and_stale_marks_are_not_reapplied(self):
        pending = PendingSecrets()
        raw = b'{"text":"synthetic-test-secret"}\r\n'
        mark = pending.mark_line(12, raw)
        counts = {"token": 2}
        self.assertTrue(pending.remember(self.path, (1, 2), "sid", mark, counts))
        self.assertFalse(pending.remember(self.path, (1, 2), "sid", mark, counts))
        counts["token"] = 3
        entry, = pending.snapshot()
        self.assertEqual(dict(entry.counts), {"token": 2})
        self.assertNotIn(raw, entry.marks[12].tag)
        self.assertNotIn("synthetic-test-secret", repr(entry))
        self.assertNotIn("synthetic-test-secret", repr(pending.__dict__))
        self.assertNotEqual(mark.tag, PendingSecrets().mark_line(12, raw).tag)

        pending.finish(entry, "busy")
        self.assertEqual(pending.snapshot(), (entry,))
        with self.assertLogs("claude_sessions.secret_pending", level="WARNING") as captured:
            pending.finish(entry, "stale")
            pending.finish(entry, "stale")
        self.assertEqual(len(captured.output), 1)
        self.assertNotIn("synthetic-test-secret", captured.output[0])
        self.assertEqual(pending.snapshot(), ())

    def test_pending_is_bounded_and_finish_keeps_new_marks(self):
        pending = PendingSecrets(limit_files=1, limit_lines=2)
        first, second, third = (pending.mark_line(i, b"line\n") for i in range(3))
        counts = {"token": 1}
        self.assertTrue(pending.remember(self.path, (1, 2), "sid", first, counts))
        snapshot, = pending.snapshot()
        self.assertTrue(pending.remember(self.path, (1, 2), "sid", second, counts))
        with self.assertLogs("claude_sessions.secret_pending", level="WARNING") as captured:
            self.assertFalse(pending.remember(self.path, (1, 2), "sid", third, counts))
            self.assertFalse(pending.remember(self.path.with_name("other"), (1, 3),
                                              "other", first, counts))
        self.assertEqual(len(captured.output), 1)
        with self.assertRaises(TypeError):
            snapshot.marks[1] = second
        pending.finish(snapshot, "changed")
        current, = pending.snapshot()
        self.assertEqual(dict(current.marks), {1: second})
        self.assertTrue(pending.remember(self.path, (1, 2), "sid", first, counts))
        pending.finish(snapshot, "unchanged")  # 同一个偏移重新登记，不是旧快照的条目
        self.assertEqual(set(pending.snapshot()[0].marks), {0, 1})

    def test_new_file_identity_does_not_inherit_marks_or_get_removed_by_old_finish(self):
        pending = PendingSecrets(limit_files=1, limit_lines=1)
        mark = pending.mark_line(12, b"line\n")
        counts = {"token": 1}
        self.assertTrue(pending.remember(self.path, (1, 2), "sid", mark, counts))
        previous, = pending.snapshot()
        with self.assertLogs("claude_sessions.secret_pending", level="WARNING"):
            self.assertTrue(pending.remember(self.path, (1, 3), "sid", mark, counts))
        pending.finish(previous, "stale")
        current, = pending.snapshot()
        self.assertEqual(current.identity, (1, 3))
        self.assertEqual(dict(current.marks), {12: mark})
