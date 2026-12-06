import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import turn_ledger


def record(cwd="/w", started_at=1.0, prompt="跑到一半", approval="full", effort=None, model=None,
           hosted_id="h-1"):
    return {"cwd": cwd, "started_at": started_at, "prompt": prompt, "approval": approval,
            "effort": effort, "model": model, "hosted_id": hosted_id}


class TurnLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "claude-sessions" / "hosted-turns.json"

    def test_begin_persists_and_finish_removes(self):
        book = turn_ledger.TurnLedger(self.path)
        self.assertEqual((book.all(), book.error), ({}, None))
        book.begin("sid-1", record())
        book.begin("sid-2", record(prompt="另一条"))
        self.assertEqual(turn_ledger.TurnLedger(self.path).get("sid-1")["prompt"], "跑到一半")
        self.assertTrue(book.finish("sid-1"))
        self.assertFalse(book.finish("sid-1"))
        self.assertEqual(list(turn_ledger.TurnLedger(self.path).all()), ["sid-2"])
        self.assertTrue(book.discard("sid-2"))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"version": 1, "turns": {}})

    def test_begin_trims_prompt_and_overwrites_same_session(self):
        book = turn_ledger.TurnLedger(self.path)
        book.begin("sid-1", record(prompt="x" * 500, effort="high"))
        self.assertEqual((len(book.get("sid-1")["prompt"]), book.get("sid-1")["effort"]), (200, "high"))
        book.begin("sid-1", record(cwd="/w2", started_at=2.0, prompt="again", hosted_id="h-2"))
        self.assertEqual((book.get("sid-1")["cwd"], book.get("sid-1")["started_at"],
                          book.get("sid-1")["hosted_id"]), ("/w2", 2.0, "h-2"))

    def test_load_keeps_good_records_only(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 1, "turns": {
            "sid-1": record(), "bad": "x", "sid-2": dict(record(), started_at="soon"),
            "sid-3": dict(record(), cwd="")}}), encoding="utf-8")
        book = turn_ledger.TurnLedger(self.path)
        self.assertEqual(list(book.all()), ["sid-1"])
        self.path.write_text("{broken", encoding="utf-8")
        broken = turn_ledger.TurnLedger(self.path)
        self.assertEqual((broken.all(), bool(broken.error)), ({}, True))

    def test_write_failure_keeps_memory_and_reports(self):
        book = turn_ledger.TurnLedger(self.path)
        book.begin("sid-1", record())
        saved = self.path.read_text(encoding="utf-8")
        with patch.object(turn_ledger.os, "replace", side_effect=OSError("disk full")):
            book.begin("sid-2", record())
        self.assertEqual(book.get("sid-2")["prompt"], "跑到一半")
        self.assertIn("disk full", book.error)
        self.assertEqual(self.path.read_text(encoding="utf-8"), saved)


if __name__ == "__main__":
    unittest.main()
