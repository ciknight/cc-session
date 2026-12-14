"""重新加载会话（Task 2/3）：只登记遍历、历史静默、强制清理与事件。"""
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import config, core


class ReloadSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.mon = core.Monitor(600)
        self.mon.usage_recount_inline = True
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.events = queue.Queue()
        self.mon.subscribers.append(self.events)
        self.mon.scan_thread = threading.current_thread()   # request_reload 的存活校验

    def write(self, path, text="hello", epoch="2026-01-01T00:00:00Z"):
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"type": "user", "cwd": str(self.root / "workspace"),
               "timestamp": epoch, "message": {"role": "user", "content": text}}
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return path

    def write_usage(self, path, values, mid="m1"):
        row = {"type": "assistant", "cwd": str(self.root / "workspace"),
               "timestamp": "2026-01-01T00:00:01Z",
               "message": {"id": mid, "model": "m", "content": [],
                           "usage": {"input_tokens": values[0],
                                     "output_tokens": values[1],
                                     "cache_read_input_tokens": 0,
                                     "cache_creation_input_tokens": 0}}}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def drain_events(self):
        types = []
        while not self.events.empty():
            types.append(self.events.get_nowait())
        return types

    # ---------- Task 2：只登记遍历与历史静默 ----------

    def test_register_only_registers_without_parsing(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        created = self.mon._scan_path(path, "s", None, False, register_only=True)
        self.assertTrue(created)
        sess = self.mon.sessions[str(path)]
        self.assertEqual(sess.offset, 0)
        self.assertEqual(sess.buf, b"")
        self.assertTrue(sess.backfilling)
        self.assertEqual(sess.replay_until, path.stat().st_size)
        self.assertIsNone(sess.title)
        self.mon.scan_once()
        self.assertGreater(self.mon.sessions[str(path)].offset, 0)
        self.assertEqual(self.mon.sessions[str(path)].first_user, "hello")

    def test_register_only_primes_cwd_from_header(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        self.mon._scan_path(path, "s", None, False, register_only=True)
        sess = self.mon.sessions[str(path)]
        self.assertEqual(sess.cwd, str(self.root / "workspace"))
        self.assertEqual(sess.summary(600)["project"], str(self.root / "workspace"))

    def test_history_predating_service_is_silent_on_normal_discovery(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        with patch.object(core.Monitor, "_birth_ns", staticmethod(lambda stat: 0)):
            self.mon.scan_once()
        types = [event["type"] for event in self.drain_events()]
        self.assertNotIn("user_message", types)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "type": "user", "cwd": str(self.root / "workspace"),
                "timestamp": "2026-01-02T00:00:00Z",
                "message": {"role": "user", "content": "live"}}) + "\n")
        self.mon.scan_once()
        types = [event["type"] for event in self.drain_events()]
        self.assertIn("user_message", types)

    def test_register_only_then_append_emits_only_new_line(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        self.mon._scan_path(path, "s", None, False, register_only=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "type": "user", "cwd": str(self.root / "workspace"),
                "timestamp": "2026-01-02T00:00:00Z",
                "message": {"role": "user", "content": "after"}}) + "\n")
        self.mon.scan_once()
        user_events = [event for event in self.drain_events()
                       if event["type"] == "user_message"]
        self.assertEqual(len(user_events), 1)

    # ---------- Task 3：重载请求、强制清理与事件 ----------

    def test_request_reload_waits_for_first_scan_and_wakes(self):
        self.mon.scan_thread = threading.current_thread()
        self.mon.first_scan_done = False
        code, body = self.mon.request_reload()
        self.assertEqual((code, body), (202, {"queued": True, "pending": False}))
        self.assertTrue(self.mon.reload_pending)
        self.assertTrue(self.mon.maintenance_wakeup.is_set())
        code, body = self.mon.request_reload()
        self.assertEqual(body, {"queued": True, "pending": True})
        self.mon.scan_once()                     # 首扫未完成：只消费 pending，不对账
        self.assertTrue(self.mon.reload_pending)
        self.assertTrue(self.events.empty())
        self.mon.first_scan_done = True
        self.mon.scan_once()
        event = self.events.get_nowait()
        self.assertEqual(event["type"], "sessions_reloaded")
        self.assertIn("removed", event["data"])

    def test_request_reload_unavailable(self):
        self.mon.scan_thread = None
        code, body = self.mon.request_reload()
        self.assertEqual(code, 503)
        self.mon.scan_thread = threading.current_thread()
        (self.root / "projects").rmdir()
        code, body = self.mon.request_reload()
        self.assertEqual(code, 503)

    def test_reload_move_does_not_archive_or_double_count(self):
        old = self.write(self.projects / "old" / "s.jsonl")
        self.write_usage(old, (7, 2))
        self.mon.scan_once()
        self.mon.first_scan_done = True
        new = self.projects / "new" / "s.jsonl"
        new.parent.mkdir(parents=True)
        old.replace(new)
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertNotIn(str(old), self.mon.sessions)
        self.assertIn(str(new), self.mon.sessions)
        history = self.root / "claude-sessions" / "usage-history.json"
        if history.exists():
            self.assertNotIn(str(old), json.loads(history.read_text())["merged"])
        report = self.mon.usage_report()
        self.assertEqual(sum(row["input"] for row in report["projects"]), 7)

    def test_force_retire_keeps_running_session_then_removes_it(self):
        from types import SimpleNamespace
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        sess = self.mon.sessions[str(path)]
        path.unlink()
        for guard in ("busy", "cli", "hosted", "secret"):
            if guard == "busy":
                self.mon.busy.add(sess.id)
            elif guard == "cli":
                sess.cli_live = True
            elif guard == "hosted":
                self.mon.hosted_by_sid[sess.id] = SimpleNamespace(alive=lambda: True)
            else:
                self.mon.secret_rewriting.add(sess.id)
            self.mon.request_reload()
            self.mon.scan_once()
            self.assertIn(str(path), self.mon.sessions)
            if guard == "busy":
                self.mon.busy.discard(sess.id)
            elif guard == "cli":
                sess.cli_live = False
            elif guard == "hosted":
                self.mon.hosted_by_sid.pop(sess.id, None)
            else:
                self.mon.secret_rewriting.discard(sess.id)
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertNotIn(str(path), self.mon.sessions)

    def test_reload_removes_inactive_message_cache_only(self):
        a = self.write(self.projects / "p" / "a.jsonl")
        b = self.write(self.projects / "p" / "b.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        self.mon.msg_cache[str(a)] = {"bytes": 1}
        self.mon.msg_cache[str(b)] = {"bytes": 1}
        self.mon.msg_active[str(b)] += 1
        a.unlink()
        b.unlink()
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertNotIn(str(a), self.mon.msg_cache)
        self.assertIn(str(b), self.mon.msg_cache)

    def test_reload_saves_cache_after_prune(self):
        old = self.write(self.projects / "old" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        new = self.projects / "new" / "s.jsonl"
        new.parent.mkdir(parents=True)
        old.replace(new)
        self.mon.request_reload()
        self.mon.scan_once()
        cache = json.loads((self.root / "claude-sessions" / "scan-cache.json").read_text())
        self.assertNotIn(str(old), cache["files"])
        self.assertIn(str(new), cache["files"])

    def test_force_retire_keeps_session_when_stat_fails(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        path.unlink()                         # 不在 glob 里，才会进入强制清理候选
        self.mon.request_reload()
        real = Path.stat

        def guarded(target, *args, **kwargs):
            if target == path:
                raise PermissionError("busy")
            return real(target, *args, **kwargs)

        with patch.object(Path, "stat", guarded):
            self.mon.scan_once()
        self.assertIn(str(path), self.mon.sessions)

    def test_reload_partial_when_archive_fails(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        path.unlink()
        with patch.object(self.mon, "_archive_dead_usage", return_value=False):
            self.mon.request_reload()
            self.mon.scan_once()
        self.assertIn(str(path), self.mon.sessions)
        events = self.drain_events()
        event = next((e for e in events if e["type"] == "sessions_reloaded"), None)
        self.assertIsNotNone(event)
        self.assertTrue(event["data"]["partial"])
        self.assertGreaterEqual(event["data"]["kept"], 1)

    def test_reload_keeps_dead_entries_when_registration_incomplete(self):
        old = self.write(self.projects / "old" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        new = self.projects / "new" / "s.jsonl"
        new.parent.mkdir(parents=True)
        old.replace(new)
        real = self.mon._scan_path

        def blocked(path, sid, parent_id, is_subagent, register_only=False):
            if register_only and path == new:
                return False                 # 模拟暂时 stat/读取失败，未登记
            return real(path, sid, parent_id, is_subagent,
                        register_only=register_only)

        with patch.object(self.mon, "_scan_path", blocked):
            self.mon.request_reload()
            self.mon.scan_once()
        self.assertIn(str(old), self.mon.sessions)      # 保守保留，不归档不删除
        events = self.drain_events()
        event = next((e for e in events if e["type"] == "sessions_reloaded"), None)
        self.assertIsNotNone(event)
        self.assertTrue(event["data"]["partial"])
        self.assertGreaterEqual(event["data"]["kept"], 1)

    def test_reload_partial_when_history_reconcile_fails(self):
        self.write(self.projects / "p" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        with patch.object(core.usage_history, "reconcile_online", return_value=False):
            self.mon.request_reload()
            self.mon.scan_once()
        events = self.drain_events()
        event = next((e for e in events if e["type"] == "sessions_reloaded"), None)
        self.assertIsNotNone(event)
        self.assertTrue(event["data"]["partial"])

    def test_reload_keeps_lazy_subagent_whose_file_exists(self):
        self.write(self.projects / "p" / "s.jsonl")
        agent = self.projects / "p" / "s" / "subagents" / "agent-a.jsonl"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"type": "user", "isSidechain": True,
                                     "message": {"role": "user", "content": "x"}}) + "\n",
                         encoding="utf-8")
        self.mon._scan_path(agent, "s::agent-a", "s", True)
        self.mon.first_scan_done = True
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertIn(str(agent), self.mon.sessions)

    def test_reload_removes_deleted_lazy_subagent(self):
        self.write(self.projects / "p" / "s.jsonl")
        agent = self.projects / "p" / "s" / "subagents" / "agent-b.jsonl"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"type": "user", "isSidechain": True,
                                     "message": {"role": "user", "content": "x"}}) + "\n",
                         encoding="utf-8")
        self.mon._scan_path(agent, "s::agent-b", "s", True)
        self.mon.first_scan_done = True
        agent.unlink()
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertNotIn(str(agent), self.mon.sessions)

    def test_new_reload_request_interrupts_path_loop(self):
        a = self.write(self.projects / "p" / "a.jsonl")
        b = self.write(self.projects / "p" / "b.jsonl")
        self.mon.first_scan_done = True
        real = self.mon._scan_path
        armed = {"once": True}

        def wrapped(path, sid, parent_id, is_subagent, register_only=False):
            result = real(path, sid, parent_id, is_subagent,
                          register_only=register_only)
            if not register_only and armed["once"]:
                armed["once"] = False
                self.mon.reload_pending = True
            return result

        with patch.object(self.mon, "_scan_path", wrapped):
            self.mon.scan_once()
        registered = set(self.mon.sessions) & {str(a), str(b)}
        self.assertEqual(len(registered), 1)
        self.mon.scan_once()                    # 下一轮先对账，再补扫
        self.assertIn(str(a), self.mon.sessions)
        self.assertIn(str(b), self.mon.sessions)

    # ---------- 归档回归 ----------

    def test_normal_retire_does_not_archive_moved_sid(self):
        old = self.write(self.projects / "old" / "s.jsonl")
        self.mon.scan_once()
        new = self.projects / "new" / "s.jsonl"
        new.parent.mkdir(parents=True)
        old.replace(new)
        self.mon.missing_since[str(old)] = 0
        self.mon.scan_once()
        history = self.root / "claude-sessions" / "usage-history.json"
        if history.exists():
            data = json.loads(history.read_text())
            self.assertNotIn(str(old), data["merged"])
            self.assertNotIn(str(old), data["files"])

    def test_duplicate_dead_sids_archive_once(self):
        first = self.write(self.projects / "a" / "s.jsonl")
        second = self.write(self.projects / "b" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        first.unlink()
        second.unlink()
        self.mon.request_reload()
        self.mon.scan_once()
        history = self.root / "claude-sessions" / "usage-history.json"
        self.assertTrue(history.exists())
        self.assertEqual(len(json.loads(history.read_text())["files"]), 1)

    def test_normal_retire_keeps_old_path_when_new_file_is_unreadable(self):
        old = self.write(self.projects / "old" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        new = self.projects / "new" / "s.jsonl"
        new.parent.mkdir(parents=True)
        old.replace(new)
        self.mon.missing_since[str(old)] = 0      # 宽限已过
        real = self.mon._scan_path
        def blocked(path, sid, parent_id, is_subagent, register_only=False):
            if path == new:
                return False                      # 新路径在枚举里，但暂时读不到
            return real(path, sid, parent_id, is_subagent,
                        register_only=register_only)
        with patch.object(self.mon, "_scan_path", blocked):
            self.mon.scan_once()
        self.assertIn(str(old), self.mon.sessions)
        self.assertNotIn(str(new), self.mon.sessions)

    def test_reload_event_is_transient(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.scan_once()
        self.mon.first_scan_done = True
        self.mon.webhook = "unused"
        self.mon.webhook_queue = queue.Queue()
        self.mon.request_reload()
        self.mon.scan_once()
        events = self.drain_events()
        self.assertTrue(any(e["type"] == "sessions_reloaded" for e in events))
        self.assertTrue(self.mon.webhook_queue.empty())
        self.assertFalse(any(e["type"] == "sessions_reloaded"
                             for s in self.mon.sessions.values() for e in s.recent))

    def test_run_throttles_failed_scan_with_pending_reload(self):
        self.mon.first_scan_done = True
        self.mon.reload_pending = True
        calls = []
        def fail():
            calls.append(1)
            raise RuntimeError("boom")
        with patch.object(self.mon, "scan_once", fail):
            thread = threading.Thread(target=self.mon.run, args=(0.02,), daemon=True)
            thread.start()
            time.sleep(0.2)
            self.mon.shutdown_event.set()
            self.mon.maintenance_wakeup.set()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertLess(len(calls), 30)   # 未节流时会瞬间空转成千上万次


if __name__ == "__main__":
    unittest.main()