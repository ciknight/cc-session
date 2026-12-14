"""新增命中的项目提示，以及实验性写入守卫与缓存换代验证。"""
import hashlib
import json
import os
import posixpath
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claude_sessions import config, core, http_api
from claude_sessions.transcript import read_tool_result


OLD = "ghp_" + "A" * 36
NEW = "ghp_" + "B" * 36


class ReadOnlySecretProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.mon = core.Monitor(600)
        self.mon.usage_recount_inline = True
        # 这些用例只验证已登记文件的追加，不依赖 Windows 创建时间与时钟精度。
        self.mon.secret_started_ns = 10**30
        self.projects = self.root / "projects"
        self.a = str(self.root / "workspace-a")
        self.b = str(self.root / "workspace-b")
        self.path = self.projects / "a" / "sid.jsonl"
        self.write(self.path, self.a, OLD)
        self.mon.scan_once()
        self.mon.first_scan_done = True
        self.events = queue.Queue()
        self.mon.subscribers.append(self.events)
        # 用真实队列观测 webhook 投递，不启动网络 worker。
        self.mon.webhook = "unused"
        self.mon.webhook_queue = queue.Queue()

    def write(self, path, cwd, text, *, append=False, newline=True, year=2026):
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"type": "user", "cwd": cwd, "timestamp": f"{year}-01-01T00:00:00Z",
               "message": {"role": "user", "content": text}}
        with path.open("ab" if append else "wb") as f:
            f.write(json.dumps(row).encode() + (b"\n" if newline else b""))

    def detected_projects(self, mon=None):
        mon = self.mon if mon is None else mon
        with mon.lock:
            return mon.secret_projects_locked(mon.project_map())

    def secret_events(self):
        events = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if event["type"] == "project_secret_detected":
                events.append(event)
        return events

    def test_only_new_complete_lines_mark_project(self):
        self.assertEqual(self.detected_projects(), set())
        self.write(self.path, self.a, NEW, append=True, newline=False)
        self.mon.scan_once()
        self.assertEqual(self.detected_projects(), set())
        self.assertEqual(self.secret_events(), [])

        with self.path.open("ab") as f:
            f.write(b"\n")
        self.mon.scan_once()
        self.assertEqual(self.detected_projects(), {self.a})

    def test_first_hit_emits_once_without_session_data_or_webhook(self):
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        events = self.secret_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsNone(event["session"])
        self.assertEqual(event["data"], {})
        self.assertNotIn("project_secret_detected",
                         [ev["type"] for ev in self.mon.by_sid("sid").recent])
        self.assertNotIn("project_secret_detected",
                         [ev["type"] for ev in self.mon.webhook_queue.queue])
        self.assertFalse(self.mon.secret_pending.snapshot())

    def test_startup_silence_keeps_mark_for_snapshot(self):
        self.mon.first_scan_done = False
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        self.mon.first_scan_done = True
        self.assertEqual(self.detected_projects(), {self.a})
        self.assertEqual(self.secret_events(), [])

    def test_hidden_duplicate_marks_only_its_own_project(self):
        sibling = self.path.with_name("other.jsonl")
        duplicate = self.projects / "b" / self.path.name
        self.write(sibling, self.a, "项目 A 可见会话")
        self.write(duplicate, self.b, "项目 B 的同 SID 会话", year=2027)
        worktree = str(Path(self.a) / "nested" / ".claude" / "worktrees" / "branch")
        self.write(self.path, worktree, NEW, append=True)
        self.mon.scan_once()
        self.assertNotIn(self.path, {sess.path for sess in self.mon.unique_sessions()})
        self.assertEqual(self.detected_projects(), {self.a})

    def test_subagent_waits_for_actual_parent_and_survives_lazy_prune(self):
        # 子代理的 cwd 也不能替代父项目；同裸 SID 的另一个父文件已经登记。
        child = self.projects / "b" / "sid" / "subagents" / "agent-synthetic.jsonl"
        self.write(child, self.a, OLD)
        self.mon.scan_subagents_once(force=True)
        self.write(child, self.a, NEW, append=True)
        self.mon.scan_subagents_once(force=True)
        self.assertEqual(self.detected_projects(), set())

        parent = self.projects / "b" / "sid.jsonl"
        self.write(parent, self.b, "实际父会话")
        self.mon.scan_once()
        self.assertEqual(self.detected_projects(), {self.b})
        child.unlink()
        with patch.object(core.util, "now_ts", return_value=2_000_000_000):
            self.mon.scan_once(include_subagents=True)
        with patch.object(core.util, "now_ts", return_value=2_000_000_001 +
                          config.TRANSCRIPT_MISSING_GRACE):
            self.mon.scan_once(include_subagents=True)
        self.assertIsNone(self.mon.by_sid("sid::agent-synthetic"))
        self.assertEqual(self.detected_projects(), {self.b})

    def test_pruned_parent_remembers_its_project_for_other_visible_sessions(self):
        parent = self.projects / "b" / "sid.jsonl"
        child = self.projects / "b" / "sid" / "subagents" / "agent-synthetic.jsonl"
        parent_cwd = str(Path(self.b) / "nested")
        self.write(parent, parent_cwd, "实际父会话")
        self.write(parent.with_name("other.jsonl"), self.b, "项目 B 仍有可见会话")
        self.write(child, self.a, "旧子代理记录")
        self.mon.scan_once(include_subagents=True)
        self.write(child, self.a, NEW, append=True)
        self.mon.scan_once(include_subagents=True)
        parent.unlink()
        with patch.object(core.util, "now_ts", return_value=2_000_000_000):
            self.mon.scan_once(include_subagents=True)
        with patch.object(core.util, "now_ts", return_value=2_000_000_001 +
                          config.TRANSCRIPT_MISSING_GRACE):
            self.mon.scan_once(include_subagents=True)
        self.assertNotIn(str(parent), self.mon.sessions)
        self.assertEqual(self.detected_projects(), {self.b})

    def test_pruned_root_cannot_fall_back_to_case_or_separator_neighbor_on_posix(self):
        cases = [("/workspace/Alpha/nested", "/workspace/alpha"),
                 (r"/workspace/alpha\literal/nested", "/workspace/alpha")]
        for index, (parent_cwd, neighbor_cwd) in enumerate(cases):
            with self.subTest(parent_cwd=parent_cwd):
                parent = self.projects / "b" / f"parent-{index}.jsonl"
                neighbor = self.projects / "b" / f"neighbor-{index}.jsonl"
                self.write(parent, parent_cwd, "旧记录")
                self.write(neighbor, neighbor_cwd, "邻项目")
                self.mon.scan_once()
                self.write(parent, parent_cwd, NEW, append=True)
                self.mon.scan_once()
                parent.unlink()
                with patch.object(core.util, "now_ts", return_value=2_000_000_000):
                    self.mon.scan_once()
                with patch.object(core.util, "now_ts", return_value=2_000_000_001 +
                                  config.TRANSCRIPT_MISSING_GRACE):
                    self.mon.scan_once()
                # Windows CI 同样按 POSIX 路径组件规则运行这个纯内存投影。
                with patch.object(core, "os", SimpleNamespace(path=posixpath)):
                    self.assertEqual(self.detected_projects(), set())

    def test_clean_replacement_does_not_move_old_mark_but_new_project_hit_notifies(self):
        self.write(self.path.with_name("visible-a.jsonl"), self.a, "项目 A 仍可见")
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        self.assertEqual(self.detected_projects(), {self.a})
        self.assertEqual(len(self.secret_events()), 1)

        stage = self.path.with_suffix(".stage")
        self.write(stage, self.b, "替换后的干净转录")
        os.replace(stage, self.path)
        self.mon.scan_once()
        self.assertEqual(self.mon.by_sid("sid").cwd, self.b)
        self.assertEqual(self.detected_projects(), {self.a})
        self.assertEqual(self.secret_events(), [])

        for _ in range(2):
            self.write(self.path, self.b, NEW, append=True)
            self.mon.scan_once()
        self.assertEqual(self.detected_projects(), {self.a, self.b})
        self.assertEqual(len(self.secret_events()), 1)

    def test_same_path_replacement_keeps_mark_without_new_event_but_restart_clears_it(self):
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        self.assertEqual(self.detected_projects(), {self.a})
        self.assertEqual(len(self.secret_events()), 1)
        old_session = self.mon.by_sid("sid")
        stage = self.path.with_suffix(".stage")
        self.write(stage, self.a, "同路径替换")
        os.replace(stage, self.path)
        self.mon.scan_once()
        self.assertIsNot(self.mon.by_sid("sid"), old_session)
        self.assertEqual(self.detected_projects(), {self.a})
        self.write(self.path, self.a, NEW, append=True)
        self.mon.scan_once()
        self.assertEqual(self.secret_events(), [])

        self.mon.save_scan_cache()
        restarted = core.Monitor(600)
        restarted.scan_once()
        self.assertEqual(self.detected_projects(restarted), set())


class SecretMonitorTests(unittest.TestCase):
    def setUp(self):
        # 真正转录默认不可写；只在本类合成目录中验证候选实现。
        gate = patch.object(config, "SECRET_TRANSCRIPT_WRITES", True)
        gate.start()
        self.addCleanup(gate.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.path = self.root / "projects" / "project" / "sid.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.row(OLD))
        self.mon = core.Monitor(600)
        self.mon.usage_recount_inline = True
        self.mon.scan_once()
        self.mon.first_scan_done = True

    def row(self, text):
        return (json.dumps({"type": "user", "cwd": str(self.root),
                            "message": {"role": "user", "content": text}}) + "\n").encode()

    def append(self, raw):
        with self.path.open("ab") as f:
            f.write(raw)

    def test_poll_does_not_report_replay_or_partial_lines(self):
        self.assertFalse(self.mon.secret_pending.snapshot())
        new = self.row(NEW)
        self.append(new[:-1])
        self.mon.scan_once()
        self.assertFalse(self.mon.secret_pending.snapshot())
        self.append(new[-1:])
        with patch.object(core.util, "safe_log") as log:
            self.mon.scan_once()
            self.mon.scan_once()
        pending, = self.mon.secret_pending.snapshot()
        self.assertEqual(tuple(pending.marks), (len(self.row(OLD)),))
        self.assertNotIn(NEW, repr(log.call_args_list))

    @unittest.skipUnless(os.name == "nt", "依赖 Windows 文件创建时间")
    def test_new_transcript_created_during_first_poll_is_not_treated_as_history(self):
        self.mon.first_scan_done = False
        fresh = self.path.with_name("fresh.jsonl")
        fresh.write_bytes(self.row(NEW))
        self.mon.scan_once()
        pending, = self.mon.secret_pending.snapshot()
        self.assertEqual(pending.path, fresh)

    def test_parse_exception_does_not_log_untrusted_transcript_name(self):
        name = "ghp_" + "D" * 36
        path = self.path.with_name(name + ".jsonl")
        path.write_bytes(self.row("合成转录"))
        with patch.object(self.mon, "handle_line", side_effect=ValueError(NEW)), \
                patch.object(core.util, "safe_log") as log:
            self.mon._scan_path(path, name, None, False)
        text = repr(log.call_args_list)
        self.assertIn("解析转录行失败", text)
        self.assertNotIn(name, text)
        self.assertNotIn(NEW, text)

    def test_release_polls_and_reports_but_does_not_attempt_any_rewrite(self):
        self.append(self.row(NEW))
        original = self.path.read_bytes()
        with patch.object(config, "SECRET_TRANSCRIPT_WRITES", False), \
                patch.object(core, "rewrite_file") as rewrite, \
                patch.object(core.util, "safe_log") as log:
            self.mon.scan_once()
            self.mon._schedule_secret_work()
        rewrite.assert_not_called()
        self.assertIn("暂不自动写入", repr(log.call_args_list))
        self.assertNotIn(NEW, repr(log.call_args_list))
        self.assertFalse(self.mon.secret_pending.snapshot())
        self.assertEqual(self.path.read_bytes(), original)

    def test_poll_rewrites_only_new_hits_after_real_exit_and_exclusive_guard(self):
        self.append(self.row(NEW))
        self.mon.scan_once()
        original = self.path.read_bytes()
        with patch.object(self.mon, "_secret_writer_state", return_value="unknown"):
            self.mon._drain_secret_candidates()
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(self.mon, "_secret_writer_state", return_value="alive"):
            self.mon._drain_secret_candidates()
        self.assertEqual(self.path.read_bytes(), original)
        if os.name == "nt":
            with patch.object(self.mon, "_secret_writer_state", return_value="exited"):
                with self.path.open("ab"):
                    self.mon._drain_secret_candidates()
                self.assertEqual(self.path.read_bytes(), original)
                self.mon._drain_secret_candidates()
            old_line, new_line = self.path.read_bytes().splitlines(keepends=True)
            self.assertEqual(old_line, self.row(OLD))
            self.assertEqual(json.loads(new_line)["message"]["content"], "<redacted-token>")
            self.assertFalse(self.mon.secret_pending.snapshot())

    @unittest.skipUnless(os.name == "nt", "需 Windows 文件守卫和进程实例句柄")
    def test_external_writer_exit_then_resume_in_isolated_profile(self):
        # 两个独立进程通过 stdin 握手，模拟同 SID 首次写入、退出、恢复后继续写入。
        child = (
            "import ctypes, os, pathlib, sys; "
            "from ctypes import wintypes as w; "
            "k = ctypes.WinDLL('kernel32', use_last_error=True); "
            "k.GetCurrentProcess.restype = w.HANDLE; "
            "k.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4; "
            "ts = [w.FILETIME() for _ in range(4)]; "
            "assert k.GetProcessTimes(k.GetCurrentProcess(), *(ctypes.byref(x) for x in ts)); "
            "path = pathlib.Path(sys.argv[1]); "
            "f = path.open('ab'); f.write(sys.stdin.buffer.readline()); f.flush(); "
            "print(os.getpid(), (ts[0].dwHighDateTime << 32) | ts[0].dwLowDateTime, flush=True); "
            "sys.stdin.buffer.read(1); f.close()"
        )
        registrations = self.root / "sessions"
        registrations.mkdir()
        self.addCleanup(self.mon.secret_exit.close)

        def register(proc, row):
            proc.stdin.write(row)
            proc.stdin.flush()
            writer_pid, start = map(int, proc.stdout.readline().split())
            marker = registrations / f"{writer_pid}.json"
            marker.write_text(json.dumps({"sessionId": "sid", "pid": writer_pid,
                                          "procStart": str(start)}), encoding="utf-8")
            return marker

        for text in (NEW, "恢复后追加"):
            with subprocess.Popen([sys.executable, "-I", "-c", child, str(self.path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                marker = register(proc, self.row(text))
                try:
                    self.mon.scan_once()
                    self.mon._drain_secret_candidates()
                    if text == NEW:
                        self.assertEqual(self.mon.secret_exit.state("sid"), "alive")
                    self.assertEqual(json.loads(self.path.read_bytes().splitlines()[-1])
                                     ["message"]["content"], text)
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=10)
                    marker.unlink()
            if text == NEW:
                self.assertEqual(self.mon._secret_writer_state("sid"), "exited")
            self.mon._drain_secret_candidates()
            self.assertNotIn(NEW.encode(), self.path.read_bytes())
        rows = [json.loads(line)["message"]["content"] for line in self.path.read_bytes().splitlines()]
        self.assertEqual(rows, [OLD, "<redacted-token>", "恢复后追加"])

    @unittest.skipUnless(os.name == "nt", "需 Windows 文件守卫")
    def test_worker_uses_latest_marks_before_replacing_the_file(self):
        self.append(self.row(NEW))
        self.mon.scan_once()
        old_snapshot, = self.mon.secret_pending.snapshot()
        another = "ghp_" + "C" * 36
        self.append(self.row(another))
        self.mon.scan_once()
        with patch.object(self.mon, "_secret_writer_state", return_value="exited"):
            finished = self.mon._rewrite_secret_candidate(old_snapshot)
        self.assertEqual(finished, "changed")
        rows = [json.loads(line)["message"]["content"] for line in self.path.read_bytes().splitlines()]
        self.assertEqual(rows, [OLD, "<redacted-token>", "<redacted-token>"])
        self.assertFalse(self.mon.secret_pending.snapshot())

    def test_host_started_but_missed_by_sampler_cannot_use_previous_exit_evidence(self):
        proc = SimpleNamespace(poll=lambda: 0)
        self.mon.hosted_by_sid["sid"] = SimpleNamespace(
            proc=proc, session_id="sid", status="exited")
        with patch.object(self.mon.secret_exit, "sample", return_value="exited"):
            self.assertEqual(self.mon._secret_writer_state("sid"), "unknown")

    def test_resume_reservation_beats_background_write(self):
        self.mon.starting_sids.add("sid")
        self.assertFalse(self.mon._reserve_secret_rewrite("sid"))
        self.mon.starting_sids.clear()
        self.assertTrue(self.mon._reserve_secret_rewrite("sid"))
        try:
            self.assertEqual(self.mon.send_message("sid", "合成输入", force=True)[0], 409)
            self.assertEqual(self.mon.host_session(None, "sid", "合成输入")[0], 409)
        finally:
            self.mon._release_secret_rewrite("sid")
        self.assertTrue(self.mon._reserve_secret_rewrite("sid"))
        self.mon._release_secret_rewrite("sid")

    @unittest.skipUnless(os.name == "nt", "需 Windows 文件守卫")
    def test_committed_rewrite_reloads_projections_and_offsets(self):
        self.append(self.row(NEW))
        self.mon.scan_once()
        payload = "y" * (config.TOOL_RESULT_PREVIEW_CHARS + 1) + " " + NEW
        tool = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tool-01", "content": payload}]}}
        tool_base = self.path.stat().st_size
        tool_raw = json.dumps(tool).encode()
        self.append(tool_raw + b"\n")
        self.mon.scan_once()
        cache, _, _ = http_api._read_message_window(self.path, None, None, False)
        # 展示投影只出打码后的文本；全文引用仍按原始行偏移与哈希核对
        self.assertNotIn(NEW, str(cache["msgs"]))
        self.assertIn("<redacted-token>", str(cache["msgs"]))
        ref = f"{tool_base}-0-{hashlib.sha256(tool_raw).hexdigest()}"
        self.assertEqual(read_tool_result(self.path, ref),
                         "y" * (config.TOOL_RESULT_PREVIEW_CHARS + 1) + " <redacted-token>")
        self.mon.save_scan_cache()
        with patch.object(self.mon, "_secret_writer_state", return_value="exited"):
            self.mon._drain_secret_candidates()
        session = self.mon.by_sid("sid")
        self.assertEqual(session.user_msgs, 2)
        self.assertEqual(session.last_user, "<redacted-token>")
        new_cache, _, _ = http_api._read_message_window(self.path, cache, None, False)
        self.assertNotEqual(cache["generation"], new_cache["generation"])
        self.assertNotIn(NEW, str(new_cache["msgs"]))
        self.assertIsNone(read_tool_result(self.path, ref))
        self.append(self.row("恢复后追加"))
        self.mon.scan_once()
        self.assertEqual(self.mon.by_sid("sid").user_msgs, 3)

    def test_message_window_never_attributes_new_handle_to_old_file(self):
        filler = self.row("x" * 5000)
        self.append(filler)
        cache, _, _ = http_api._read_message_window(self.path, None, None, False)
        old_stat = self.path.stat()
        stage = self.path.with_suffix(".stage")
        clean = "<redacted-token>" + "x" * (len(OLD) - len("<redacted-token>"))
        stage.write_bytes(self.row(clean) + filler)
        os.replace(stage, self.path)
        # 即使路径层采样是旧 stat，也应该以真正打开的句柄为准。
        with patch.object(type(self.path), "stat", return_value=old_stat):
            after, _, _ = http_api._read_message_window(self.path, cache, None, False)
        self.assertNotEqual(after["generation"], cache["generation"])
        self.assertNotIn(OLD, str(after["msgs"]))

    def test_scan_cache_restored_before_file_swap_cannot_be_rebound_to_new_inode(self):
        self.append(self.row("x" * 5000))
        self.mon.scan_once()
        self.mon.save_scan_cache()
        self.append(self.row("追加"))  # 恢复后有新字节，扫描器必须实际打开文件。
        clean = "<redacted-token>" + "x" * (len(OLD) - len("<redacted-token>"))
        stage = self.path.with_suffix(".stage")
        stage.write_bytes(self.row(clean) + self.row("x" * 5000) + self.row("追加"))
        restarted = core.Monitor(600)
        restore = restarted._restore_or_new

        def swap_after_restore(*args):
            result = restore(*args)
            os.replace(stage, self.path)
            return result

        with patch.object(restarted, "_restore_or_new", side_effect=swap_after_restore):
            restarted.scan_once()
        restarted.scan_once()
        self.assertEqual(restarted.by_sid("sid").first_user, clean)
        self.assertEqual(restarted.by_sid("sid").user_msgs, 3)

    def test_restart_reloads_equal_length_rewrite_outside_tail_sample(self):
        clean = "<redacted-token>" + "x" * (len(OLD) - len("<redacted-token>"))
        filler = self.row("x" * 5000)
        self.append(filler)
        self.mon.scan_once()
        self.mon.save_scan_cache()
        stage = self.path.with_suffix(".stage")
        stage.write_bytes(self.row(clean) + filler)
        self.assertEqual(stage.stat().st_size, self.path.stat().st_size)
        os.replace(stage, self.path)
        restarted = core.Monitor(600)
        restarted.scan_once()
        self.assertEqual(restarted.by_sid("sid").first_user, clean)


class JobDisplayMaskTests(unittest.TestCase):
    """作业摘要/结果会进网页与中断横幅：展示副本必须打码。"""

    TOKEN = "ghp_" + "V" * 36

    def test_new_job_masks_before_the_200_char_cut(self):
        mon = core.Monitor.__new__(core.Monitor)
        mon.lock = threading.Lock()
        mon.jobs = {}
        job = mon._new_job("sid", "前缀 " + self.TOKEN + " " + "长" * 300)
        self.assertNotIn(self.TOKEN, job["text"])
        self.assertIn("<redacted-token>", job["text"])
        self.assertLessEqual(len(job["text"]), 201)

    def test_public_and_summary_copies_mask_result_and_error(self):
        job = {"id": "j1", "status": "done", "text": "t",
               "result": "ok " + self.TOKEN, "error": "boom " + self.TOKEN,
               "requested_model": None, "started_at": 1, "finished_at": 2,
               "_owner": None}
        public = core.Monitor._job_public(job)
        summary = core.Monitor._job_summary(job)
        self.assertEqual(public["result"], "ok <redacted-token>")
        self.assertEqual(summary["error"], "boom <redacted-token>")
        # 内部源对象不动：CLI 侧/日志仍按原值。
        self.assertIn(self.TOKEN, job["result"])
