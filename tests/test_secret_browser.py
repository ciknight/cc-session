"""浏览器事件投影：正文打码、去原始输入、流式文本不二次判断。"""
import queue
import threading
import unittest
from collections import deque
from types import SimpleNamespace
from unittest import mock

from claude_sessions import core
from claude_sessions.interactions import Interaction
from claude_sessions.secret_browser import browser_event, browser_interaction
from claude_sessions.secret_display import HIDDEN_TEXT

TOKEN = "ghp_" + "U" * 36


class EmitBrowserCopyTests(unittest.TestCase):
    def _monitor(self):
        mon = core.Monitor.__new__(core.Monitor)
        mon.event_lock = threading.Lock()
        mon.event_seq = 0
        mon.subscribers = []
        mon.first_scan_done = True
        mon.replay = SimpleNamespace(active=False)
        mon.webhook = "http://hook.invalid"
        mon.webhook_queue = queue.Queue()
        return mon

    def test_browser_stream_and_recent_are_masked_webhook_keeps_source(self):
        mon = self._monitor()
        q = queue.Queue()
        mon.subscribers.append(q)
        sess = SimpleNamespace(id="sid-1", recent=deque(maxlen=50))
        data = {"text": "key " + TOKEN, "n": 1}
        mon.emit(sess, "user_message", data)
        browser_ev = q.get_nowait()
        self.assertEqual(browser_ev["data"], {"text": "key <redacted-token>", "n": 1})
        self.assertNotIn(TOKEN, repr(browser_ev))
        # recent 只存展示副本：首屏/详情里不能再出现原值
        self.assertNotIn(TOKEN, repr(list(sess.recent)))
        # webhook 协议保持原样
        self.assertIn(TOKEN, repr(mon.webhook_queue.get_nowait()["data"]))
        # 源对象不被原地改动
        self.assertEqual(data["text"], "key " + TOKEN)

    def test_transient_event_skips_recent_and_webhook(self):
        mon = self._monitor()
        q = queue.Queue()
        mon.subscribers.append(q)
        sess = SimpleNamespace(id="sid-1", recent=deque(maxlen=50))
        mon.emit(sess, "turn_delta", {"text": "x"}, transient=True)
        self.assertEqual(len(sess.recent), 0)
        self.assertTrue(mon.webhook_queue.empty())
        self.assertEqual(q.get_nowait()["data"], {"text": "x"})

    def test_explicit_browser_data_overrides_projection(self):
        mon = self._monitor()
        q = queue.Queue()
        mon.subscribers.append(q)
        sess = SimpleNamespace(id="sid-1", recent=deque(maxlen=50))
        mon.emit(sess, "user_message", {"text": TOKEN},
                 browser_data={"text": "<already-safe>"})
        self.assertEqual(q.get_nowait()["data"], {"text": "<already-safe>"})


class BrowserEventTests(unittest.TestCase):
    def test_user_message_text_is_masked_and_other_fields_kept(self):
        ev = browser_event("user_message", {"text": "key " + TOKEN, "at": 1})
        self.assertEqual(ev["text"], "key <redacted-token>")
        self.assertEqual(ev["at"], 1)

    def test_nested_task_fields_are_masked(self):
        ev = browser_event("task_updated", {
            "id": "t1", "subject": TOKEN, "status": "running",
            "extra": {"note": "x " + TOKEN}})
        self.assertEqual(ev["subject"], "<redacted-token>")
        self.assertEqual(ev["extra"]["note"], "x <redacted-token>")
        self.assertEqual(ev["id"], "t1")
        self.assertEqual(ev["status"], "running")

    def test_pre_masked_stream_text_is_not_rewritten(self):
        # 产生侧已按连续字符打码；浏览器投影不能拿截断后的尾巴重跑规则
        ev = browser_event("turn_delta", {"text": "partial ghp_", "job": "j1"})
        self.assertEqual(ev["text"], "partial ghp_")

    def test_tool_output_masks_input_but_keeps_pre_masked_text(self):
        ev = browser_event("tool_output", {
            "text": "echo <redacted-token>",
            "input": "export KEY=" + TOKEN, "bytes": 42})
        self.assertEqual(ev["text"], "echo <redacted-token>")
        self.assertEqual(ev["input"], "export KEY=<redacted-token>")
        self.assertEqual(ev["bytes"], 42)

    def test_interaction_drops_tool_input_and_marks_indexed_answers(self):
        question = {"question": "密钥 " + TOKEN, "multiSelect": False,
                    "options": [{"label": TOKEN, "description": "desc " + TOKEN}]}
        ev = browser_event("interaction_pending", {
            "id": "i1", "kind": "choice", "state": "pending",
            "tool_name": "AskUserQuestion", "tool_input": {"secret": TOKEN},
            "questions": [question], "preview": {"kind": "text", "text": TOKEN},
            "reason": "reason " + TOKEN})
        self.assertNotIn("tool_input", ev)
        self.assertTrue(ev["answers_indexed"])
        self.assertEqual(ev["questions"][0]["question"], "密钥 <redacted-token>")
        self.assertEqual(ev["questions"][0]["options"][0]["label"],
                         "<redacted-token>")
        self.assertEqual(ev["questions"][0]["options"][0]["description"],
                         "desc <redacted-token>")
        self.assertEqual(ev["preview"]["text"], "<redacted-token>")
        self.assertEqual(ev["reason"], "reason <redacted-token>")
        self.assertNotIn(TOKEN, repr(ev))

    def test_permission_interaction_has_no_indexed_marker(self):
        ev = browser_event("interaction_pending", {
            "id": "i2", "kind": "permission",
            "preview": {"kind": "text", "text": "ls"}})
        self.assertNotIn("answers_indexed", ev)

    def test_masking_failure_yields_fixed_notice_not_original(self):
        data = {"id": "i3", "kind": "permission", "tool_name": "Bash",
                "tool_input": {"command": "curl -H 'x: " + TOKEN + "'"},
                "preview": {"kind": "text", "text": "curl " + TOKEN}}
        with mock.patch("claude_sessions.secret_browser.mask_text",
                        side_effect=RuntimeError("boom")):
            ev = browser_interaction(data)
        self.assertTrue(ev["preview"]["unavailable"])
        self.assertEqual(ev["preview"]["text"], HIDDEN_TEXT)
        self.assertNotIn(TOKEN, repr(ev))
        self.assertNotIn("tool_input", ev)

    def test_non_dict_data_is_returned_as_is(self):
        self.assertIsNone(browser_event("queue_changed", None))

    def test_metadata_alias_is_masked_in_list_projection(self):
        ev = browser_event("session_metadata_changed",
                           {"id": "s1", "alias": "key " + TOKEN, "revision": 2})
        self.assertEqual(ev["alias"], "key <redacted-token>")
        mon = core.Monitor.__new__(core.Monitor)
        mon.metadata = SimpleNamespace(get=lambda sid: {"alias": "key " + TOKEN,
                                                        "revision": 2})
        summary = {"id": "s1"}
        core.Monitor.with_metadata(mon, summary)
        self.assertEqual(summary["alias"], "key <redacted-token>")
        self.assertEqual(summary["revision"], 2)


class InteractionBrowserTests(unittest.TestCase):
    def test_browser_view_masks_display_values_and_keeps_original(self):
        question = {"question": "选 " + TOKEN,
                    "options": [{"label": "用 " + TOKEN}]}
        inter = Interaction("i9", None, {
            "tool_name": "AskUserQuestion",
            "input": {"questions": [question]}}, session_id="sid-1",
            kind="choice", questions=[question])
        view = inter.browser()
        self.assertTrue(view["answers_indexed"])
        self.assertEqual(view["questions"][0]["question"], "选 <redacted-token>")
        self.assertNotIn("tool_input", view)
        # 原始交互对象不动：CLI 回写与服务器映射仍用原值
        self.assertIs(inter.tool_input["questions"][0], question)
        self.assertEqual(inter.questions[0]["question"], "选 " + TOKEN)


if __name__ == "__main__":
    unittest.main()