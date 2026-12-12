"""全项目审查回归：执行入口、恢复边界、扫描与维护线程。"""
import io
import json
import queue
import sys
import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claude_sessions import config, core, system, util
from claude_sessions.session import Session


class MonitorInvariantTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.path = self.root / "projects" / "p" / "s.jsonl"
        self.path.parent.mkdir(parents=True)
        self.mon = core.Monitor(300)
        self.mon.usage_recount_inline = True
        self.sess = Session("s", self.path)
        self.sess.cwd = str(self.root)
        self.mon.sessions[str(self.path)] = self.sess

    def record(self, started=1):
        self.mon.turn_ledger.begin("s", {"cwd": str(self.root), "started_at": started,
                                       "prompt": "task", "approval": "ask"})

    @staticmethod
    def row(role, text, **extra):
        return (json.dumps({"type": role, "timestamp": "2026-01-01T00:00:00Z",
                            "message": {"content": [{"type": "text", "text": text}], **extra}})
                + "\n").encode()

    def test_damaged_approval_store_does_not_default_to_full(self):
        path = self.mon.approvals.path
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"{")
        mon = core.Monitor(300)
        mon.sessions[str(self.path)] = self.sess
        with patch.object(core.Hosted, "start") as start:
            self.assertEqual(mon.approvals.get("s"), "ask")
            self.assertEqual(mon.host_session(None, "s", "hi", approval="full")[0], 503)
            self.assertEqual(mon.set_approval("s", "full")[0], 503)
            start.assert_not_called()
        self.assertEqual(path.read_bytes(), b"{")

    def test_stale_approval_cannot_overwrite_saved_policy(self):
        self.mon.approvals.set("s", "plan")
        with patch.object(core.Hosted, "start") as start:
            self.assertEqual(self.mon.host_session(None, "s", "hi", approval="full")[0], 409)
            start.assert_not_called()
        host = core.Hosted(self.mon, str(self.root), "s", approval="ask")
        self.mon.hosted_by_sid["s"] = host
        with patch.object(host, "alive", return_value=True), \
                patch.object(self.mon.approvals, "set", side_effect=ValueError("disk")):
            self.assertEqual(self.mon.set_approval("s", "full")[0], 500)
            self.assertEqual(host.approval, "ask")

    def test_sid_reservation_excludes_other_cwd_and_oneshot(self):
        entered, release = threading.Event(), threading.Event()
        results = []

        def start(_host, _text):
            entered.set()
            release.wait(5)
            return 202, {}

        with patch.object(core.Hosted, "start", start), patch.object(self.mon, "_exec") as execute:
            thread = threading.Thread(target=lambda: results.append(self.mon.host_session(None, "s", "A")))
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.mon.host_session(str(self.path.parent), "s", "B")[0], 409)
                self.assertEqual(self.mon.send_message("s", "C", force=True)[0], 409)
                execute.assert_not_called()
            finally:
                release.set()
                thread.join(3)
        self.assertEqual(results[0][0], 202)
        self.assertEqual(len(self.mon.hosted), 1)
        self.assertFalse(self.mon.starting_sids)

    def test_changed_owner_cannot_downgrade_to_oneshot(self):
        with patch.object(self.mon, "_exec") as execute:
            self.assertEqual(self.mon.send_message("s", "hi", expected_hosted_id="old")[0], 409)
            execute.assert_not_called()
        self.mon.hosted_by_sid["s"] = SimpleNamespace(status="running", cwd=str(self.root),
                                                    hid="new", alive=lambda: True)
        for expected in (None, "old"):
            self.assertEqual(self.mon.send_message("s", "hi", expected_hosted_id=expected)[0], 409)

    def test_preference_targets_and_failed_start_release(self):
        self.assertEqual(self.mon.host_session(None, "missing", "hi")[0], 404)
        self.assertEqual(self.mon.set_effort("missing", "high")[0], 404)
        self.assertEqual(self.mon.set_approval("missing", "ask")[0], 404)
        self.sess.is_subagent = True
        self.assertEqual(self.mon.set_approval("s", "ask")[0], 400)
        self.sess.is_subagent = False
        with patch.object(core.Hosted, "start", side_effect=OSError("not started")):
            self.assertEqual(self.mon.host_session(None, "s", "hi")[0], 500)
        self.assertFalse(self.mon.starting_sids)

    def test_stale_dismiss_and_resume_cannot_touch_new_or_running_turn(self):
        self.record(2)
        self.assertEqual(self.mon.dismiss_interrupted("s", started_at=1)[0], 409)
        self.assertEqual(self.mon.resume_interrupted("s", started_at=1)[0], 409)
        self.mon.hosted_by_sid["s"] = SimpleNamespace(alive=lambda: True)
        self.assertEqual(self.mon.dismiss_interrupted("s", started_at=2)[0], 409)
        self.assertEqual(self.mon.turn_ledger.get("s")["started_at"], 2)
        self.mon.hosted_by_sid.clear()
        self.assertEqual(self.mon.dismiss_interrupted("s", started_at=2)[0], 200)

    def test_startup_backfill_hides_interruption_and_preserves_live_appends(self):
        self.mon.sessions.clear()
        self.record()
        self.path.write_bytes(self.row("user", "history") + self.row("assistant", "old", stop_reason="end_turn"))
        events = queue.Queue()
        self.mon.subscribers.append(events)
        with patch.object(config, "SCAN_MAX_LINES_PER_TICK", 1):
            self.mon.scan_once()
            self.mon.first_scan_done = True
            s = self.mon.by_sid("s")
            self.assertTrue(s.backfilling)
            self.assertIsNone(self.mon.interrupted_info(s))
            self.assertEqual(self.mon.resume_interrupted("s")[0], 409)
            self.assertIsNotNone(self.mon.turn_ledger.get("s"))
            with self.path.open("ab") as f:
                f.write(self.row("user", "live"))
            self.mon.scan_once()
            self.assertTrue(events.empty())
            self.mon.scan_once()
        self.assertFalse(s.backfilling)
        self.assertIsNone(self.mon.interrupted_info(s))
        self.assertIsNone(self.mon.turn_ledger.get("s"))
        self.assertEqual([e["type"] for e in events.queue], ["user_message"])
        self.assertEqual(s.last_user, "live")

    def test_same_size_overwrite_and_truncate_regrow_reset_state(self):
        self.path.write_bytes(self.row("user", "aaaa"))
        self.mon.scan_once()
        self.path.write_bytes(self.row("user", "bbbb"))
        # 显式改变 mtime，即使测试目录的文件系统时间精度较低也能稳定覆盖同大小重写。
        import os
        t = self.path.stat().st_mtime + 2
        os.utime(self.path, (t, t))
        self.mon.scan_once()
        self.assertEqual(self.mon.by_sid("s").last_user, "bbbb")
        self.path.write_bytes(self.row("user", "third-longer"))
        self.mon.scan_once()
        self.assertEqual(self.mon.by_sid("s").last_user, "third-longer")
        self.assertEqual(self.mon.by_sid("s").user_msgs, 1)

    def test_lazy_subagent_is_retired_with_deleted_directory(self):
        self.path.write_bytes(self.row("user", "parent"))
        child = self.path.parent / "s" / "subagents" / "agent-a.jsonl"
        child.parent.mkdir(parents=True)
        child.write_bytes(self.row("user", "child"))
        self.assertTrue(self.mon.ensure_subagent("s::agent-a"))
        child.unlink()
        child.parent.rmdir()
        with patch.object(config, "TRANSCRIPT_MISSING_GRACE", 0):
            self.mon.scan_once()
        self.assertIsNone(self.mon.by_sid("s::agent-a"))
        self.assertFalse(self.mon._usage_history_path().exists())

    def test_runtime_removal_retries_history_and_forgets_cache(self):
        self.mon.sessions.clear()
        self.path.write_bytes(self.row("assistant", "text", usage={"input_tokens": 3}, model="m"))
        self.mon.scan_once()
        self.mon.first_scan_done = True
        key = str(self.path)
        self.mon.msg_cache[key] = {}
        before = self.mon.usage_report()["days"]
        self.path.unlink()
        self.mon.scan_once()
        self.assertIsNotNone(self.mon.by_sid("s"))
        with patch.object(config, "TRANSCRIPT_MISSING_GRACE", 0):
            with patch.object(self.mon, "_archive_dead_usage", return_value=False):
                self.mon.scan_once()
                self.assertIsNotNone(self.mon.by_sid("s"))
            self.mon.scan_once()
        self.assertIsNone(self.mon.by_sid("s"))
        self.assertNotIn(key, self.mon.msg_cache)
        self.assertEqual(self.mon.usage_report()["days"], before)

    def test_oneshot_exception_releases_busy_and_dispatches_next_even_with_gbk_log(self):
        first = self.mon._new_job("s", "🎈")
        second = self.mon._new_job("s", "again")
        self.mon.busy.add("s")
        self.mon.remote_queues["s"] = deque([(second, "again", None)])

        def execute(job, *_):
            if job is first:
                raise RuntimeError("🎈")
            with self.mon.lock:
                self.mon._terminal_job_locked(job, "done", result="🎈")

        with patch.object(self.mon, "_exec", execute), io.TextIOWrapper(io.BytesIO(), encoding="gbk") as out, \
                patch.object(sys, "stdout", out):
            util.safe_log("🎈")
            self.mon._run_job(self.sess, first, "🎈")
        self.assertEqual((first["status"], second["status"]), ("failed", "done"))
        self.assertFalse(self.mon.busy or self.mon.remote_queues)

    def test_wake_switch_only_signals_worker_and_honors_long_tool(self):
        self.sess.last_event_ts = util.now_ts() - 600
        self.sess.state = "working"
        self.sess.cli_live = self.sess.seen_live = True
        self.sess.pending_tools.add("long")
        calls = []
        with patch.object(system, "keep_awake_supported", return_value=True), \
                patch.object(system, "set_keep_awake", side_effect=lambda on: calls.append((threading.get_ident(), on))):
            for on in (True, False):
                thread = threading.Thread(target=self.mon.set_keep_awake, args=(on,))
                thread.start()
                thread.join(2)
                self.assertTrue(self.mon.maintenance_wakeup.is_set())
                self.mon._apply_keep_awake()
        self.assertEqual(calls, [(threading.get_ident(), True), (threading.get_ident(), False)])

    def test_orphan_sampling_uses_snapshot_and_fault_does_not_kill_scanner(self):
        calls = []

        def scan():
            calls.append(1)
            if len(calls) == 2:
                self.mon.shutdown_event.set()

        def sample(snapshot):
            self.assertIsNot(snapshot, self.mon.hosted)
            self.mon.hosted["new"] = object()
            raise RuntimeError("sampling failed")

        with patch.object(self.mon, "scan_once", scan), patch.object(self.mon.orphans, "sample", sample):
            self.mon.run(0)
        self.assertEqual(len(calls), 2)
        self.assertIn("new", self.mon.hosted)
        self.assertIsNotNone(self.mon.last_scan_success)

    def test_retiring_old_host_preserves_new_route(self):
        for hid in ("a", "b", "c"):
            self.mon.hosted[hid] = SimpleNamespace(hid=hid, session_id="s", status="exited")
        self.mon.hosted_by_sid["s"] = self.mon.hosted["c"]
        with patch.object(config, "EXITED_HOST_LIMIT", 1):
            self.mon._sample_processes()
        self.assertEqual(list(self.mon.hosted), ["c"])
        self.assertEqual(self.mon.hosted_by_sid["s"].hid, "c")

    def test_concurrent_event_order_and_task_snapshots(self):
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        gate = threading.Barrier(4)

        def send():
            gate.wait(3)
            for _ in range(100):
                self.mon.emit(self.sess, "event", {})

        threads = [threading.Thread(target=send) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual([e["seq"] for e in q.queue], list(range(1, 401)))
        self.mon._on_tool_use(self.sess, {"name": "TaskCreate", "id": "t", "input": {"subject": "task"}})
        self.mon._on_tool_use(self.sess, {"name": "TaskUpdate", "id": "u", "input": {"taskId": "1", "status": "completed"}})
        created = next(e for e in q.queue if e["type"] == "task_created")
        self.assertEqual(created["data"]["status"], "pending")

    def test_late_hosted_end_does_not_change_future_terminal_policy(self):
        self.sess.saw_turn_duration = True
        self.sess.state = "working"
        end = json.loads(self.row("assistant", "reply", stop_reason="end_turn"))
        stamp = util._parse_iso(end["timestamp"])
        h = core.Hosted(self.mon, str(self.root), "s")
        h.started_at, h.exited_at, h.status = stamp - 2, stamp + 2, "exited"
        self.mon.hosted_by_sid["s"] = h
        self.mon.handle_line(self.sess, json.dumps(end))
        self.assertEqual((self.sess.state, self.sess.last_reply_ts), ("idle", stamp))
        self.mon.handle_line(self.sess, self.row("user", "terminal"))
        self.mon.handle_line(self.sess, json.dumps(dict(end, timestamp="2026-01-01T00:01:00Z")))
        self.assertEqual((self.sess.state, self.sess.last_reply_ts), ("working", stamp))

    def test_sdk_after_terminal_and_standalone_sidechain_finish(self):
        self.sess.saw_turn_duration = True
        self.sess.state = "working"
        end = json.loads(self.row("assistant", "reply", model="m", stop_reason="end_turn"))
        self.mon.handle_line(self.sess, json.dumps(dict(end, entrypoint="sdk-cli")))
        self.assertEqual(self.sess.state, "idle")
        self.assertIsNotNone(self.sess.summary(300)["last_turn_end_at"])
        self.mon.handle_line(self.sess, json.dumps({"type": "system", "subtype": "api_retry", "isSidechain": True}))
        self.assertIsNone(self.sess.last_api_error)
        self.sess.is_subagent = True
        self.sess.state = "working"
        self.sess.model = None
        self.mon.handle_line(self.sess, json.dumps(dict(end, isSidechain=True)))
        self.assertEqual((self.sess.state, self.sess.model), ("idle", "m"))
