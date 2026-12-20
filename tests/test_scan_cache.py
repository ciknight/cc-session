import builtins
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import config, core, usage, util


def _ts(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


class ScanCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.patch.start()
        self.proj = self.root / "config" / "projects" / "p1"
        self.proj.mkdir(parents=True)
        self.transcript = self.proj / "sid-1.jsonl"
        self.cache_path = self.root / "config" / "claude-sessions" / "scan-cache.json"

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    @staticmethod
    def user_line(text, epoch=1_700_000_000):
        return {"type": "user", "timestamp": _ts(epoch),
                "message": {"content": text}}

    @staticmethod
    def assistant_line(text, message_id, input_tokens, output_tokens, epoch=1_700_000_001):
        return {"type": "assistant", "timestamp": _ts(epoch),
                "message": {"id": message_id, "content": [{"type": "text", "text": text}],
                            "usage": {"input_tokens": input_tokens,
                                      "output_tokens": output_tokens,
                                      "cache_read_input_tokens": 0,
                                      "cache_creation_input_tokens": 0}}}

    def write(self, lines):
        self.transcript.write_text(
            "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines),
            encoding="utf-8")

    def append(self, line):
        with self.transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    # ---- 独立子代理转录的用量：projects/<proj>/sid-1/subagents/agent-*.jsonl ----
    def agent_dir(self):
        d = self.transcript.parent / "sid-1" / "subagents"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def agent_line(self, text, message_id, input_tokens, output_tokens, epoch=1_700_000_001):
        line = self.assistant_line(text, message_id, input_tokens, output_tokens, epoch)
        line["isSidechain"] = True         # 子代理转录的每一行都是 sidechain
        return line

    @staticmethod
    def encoded(line):
        return json.dumps(line, ensure_ascii=False) + "\n"

    def write_agent(self, name, lines):
        path = self.agent_dir() / name
        path.write_text("".join(self.encoded(x) for x in lines), encoding="utf-8")
        return path

    def append_agent(self, name, line):
        with (self.agent_dir() / name).open("a", encoding="utf-8") as f:
            f.write(self.encoded(line))

    def agent_input(self, mon):
        return mon.by_sid("sid-1").summary(600)["subagent_tokens"]["input"]

    def scan_with_count(self, mon):
        calls = []
        original = monitor.Monitor.handle_line

        def counting(self, sess, line):
            calls.append(line)
            return original(self, sess, line)

        with patch.object(monitor.Monitor, "handle_line", counting):
            mon.scan_once()
        return calls

    def test_restart_restores_state_without_reparsing(self):
        self.write([self.user_line("hello"),
                    self.assistant_line("hi", "m1", 10, 2)])
        first = monitor.Monitor(600)
        first.scan_once()
        self.assertTrue(self.cache_path.is_file())

        second = monitor.Monitor(600)
        calls = self.scan_with_count(second)
        self.assertEqual(calls, [])
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 1)
        self.assertEqual(sess.assistant_msgs, 1)
        self.assertEqual(sess.tokens["input"], 10)
        self.assertEqual(sess.last_user, "hello")
        self.assertEqual(sess.last_assistant, "hi")

    def test_migrated_cwd_follows_storage_directory(self):
        new_cwd = self.root / "moved" / "app"
        new_cwd.mkdir(parents=True)
        old_cwd = self.root / "old" / "app"          # 旧目录已迁走，不存在
        folder = (self.root / "config" / "projects"
                  / re.sub(r"[^A-Za-z0-9]", "-", str(new_cwd)))
        folder.mkdir(parents=True)
        old_path = folder / "old.jsonl"
        new_path = folder / "new.jsonl"
        old_path.write_text(json.dumps({**self.user_line("old"), "cwd": str(old_cwd)}) + "\n",
                            encoding="utf-8")
        new_path.write_text(json.dumps({**self.user_line("new"), "cwd": str(new_cwd)}) + "\n",
                            encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        old = mon.by_sid("old")
        self.assertEqual(old.cwd, str(new_cwd))
        self.assertEqual(old.summary(600)["project"], str(new_cwd))
        self.assertEqual(mon.by_sid("new").cwd, str(new_cwd))

    def _project_dir_for(self, cwd):
        folder = (self.root / "config" / "projects"
                  / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)))
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_subdir_cwd_drift_keeps_project_cwd(self):
        root = self.root / "proj"
        sub = root / "videos" / ".cache" / "hot-topics"
        sub.mkdir(parents=True)
        folder = self._project_dir_for(root)
        path = folder / "drift.jsonl"
        path.write_text(
            json.dumps({**self.user_line("a"), "cwd": str(root)}) + "\n" +
            json.dumps({**self.user_line("b"), "cwd": str(sub)}) + "\n",
            encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        sess = mon.by_sid("drift")
        self.assertEqual(sess.cwd, str(root))
        self.assertEqual(sess.summary(600)["cwd"], str(root))
        self.assertEqual(sess.summary(600)["project"], str(root))

    def test_drifted_cwd_is_anchored_to_project_root(self):
        root = self.root / "proj"
        sub = root / "videos" / ".cache" / "hot-topics"
        sub.mkdir(parents=True)
        folder = self._project_dir_for(root)
        path = folder / "old-cache.jsonl"
        # 模拟旧缓存恢复后 cwd 已经是子目录（没有新行触发 handle_line）
        path.write_text(json.dumps({**self.user_line("a"), "cwd": str(sub)}) + "\n",
                        encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        self.assertEqual(mon.by_sid("old-cache").cwd, str(root))

    def test_restored_drifted_cache_is_anchored(self):
        root = self.root / "proj"
        sub = root / "videos" / ".cache" / "hot-topics"
        sub.mkdir(parents=True)
        folder = self._project_dir_for(root)
        path = folder / "restored.jsonl"
        path.write_text(json.dumps({**self.user_line("a"), "cwd": str(sub)}) + "\n",
                        encoding="utf-8")
        first = monitor.Monitor(600)
        with patch.object(first, "_repair_drifted_cwd"):
            first.scan_once()
        self.assertEqual(first.by_sid("restored").cwd, str(sub))

        second = monitor.Monitor(600)
        second.scan_once()

        self.assertEqual(second.by_sid("restored").cwd, str(root))

    def test_missing_project_root_does_not_anchor(self):
        missing = self.root / "ghost"
        sub = missing / "sub"
        folder = self._project_dir_for(missing)
        path = folder / "missing-root.jsonl"
        path.write_text(json.dumps({**self.user_line("a"), "cwd": str(sub)}) + "\n",
                        encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        self.assertEqual(mon.by_sid("missing-root").cwd, str(sub))

    def test_non_descendant_cwd_change_is_accepted(self):
        root = self.root / "proj"
        other = self.root / "other"
        root.mkdir()
        other.mkdir()
        folder = self._project_dir_for(root)
        path = folder / "moved.jsonl"
        path.write_text(
            json.dumps({**self.user_line("a"), "cwd": str(root)}) + "\n" +
            json.dumps({**self.user_line("b"), "cwd": str(other)}) + "\n",
            encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        self.assertEqual(mon.by_sid("moved").cwd, str(other))

    def test_subagent_cwd_drift_is_anchored(self):
        root = self.root / "proj"
        sub = root / "videos" / ".cache"
        sub.mkdir(parents=True)
        folder = self._project_dir_for(root)
        (folder / "parent-sid.jsonl").write_text(
            json.dumps({**self.user_line("parent"), "cwd": str(root)}) + "\n",
            encoding="utf-8")
        agent_dir = folder / "parent-sid" / "subagents"
        agent_dir.mkdir(parents=True)
        (agent_dir / "agent-abc.jsonl").write_text(
            json.dumps({**self.user_line("sub"), "cwd": str(sub)}) + "\n",
            encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()
        self.assertTrue(mon.ensure_subagent("parent-sid::agent-abc"))
        self.assertEqual(mon.by_sid("parent-sid::agent-abc").cwd, str(root))

    def test_worktree_cwd_change_is_accepted(self):
        root = self.root / "proj"
        worktree = root / ".claude" / "worktrees" / "feature"
        worktree.mkdir(parents=True)
        folder = self._project_dir_for(root)
        path = folder / "worktree.jsonl"
        path.write_text(
            json.dumps({**self.user_line("a"), "cwd": str(root)}) + "\n" +
            json.dumps({**self.user_line("b"), "cwd": str(worktree)}) + "\n",
            encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        self.assertEqual(mon.by_sid("worktree").cwd, str(worktree))

    @unittest.skipUnless(os.name == "nt", "Windows 项目存储目录名大小写不敏感")
    def test_drifted_cwd_anchors_with_lowercase_slug_folder(self):
        root = self.root / "Proj"
        sub = root / "web"
        sub.mkdir(parents=True)
        folder = (self.root / "config" / "projects"
                  / re.sub(r"[^A-Za-z0-9]", "-", str(root)).lower())
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "case.jsonl"
        path.write_text(json.dumps({**self.user_line("a"), "cwd": str(sub)}) + "\n",
                        encoding="utf-8")

        mon = monitor.Monitor(600)
        mon.scan_once()

        self.assertEqual(mon.by_sid("case").cwd, str(root))

    def test_scan_budget_splits_large_backlog(self):
        lines = [self.user_line("hello")]
        lines += [self.assistant_line(f"m{i}", f"id{i}", 1, 1,
                                      epoch=1_700_000_001 + i)
                  for i in range(25)]
        self.write(lines)
        mon = monitor.Monitor(600)
        with patch.object(config, "SCAN_MAX_LINES_PER_TICK", 10):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual(sess.assistant_msgs, 9)   # 首轮解析 user + 9 条
            self.assertTrue(sess.buf)                  # 剩余整行留待下一轮
            mon.scan_once()
            mon.scan_once()
        self.assertEqual(sess.assistant_msgs, 25)
        self.assertFalse(sess.buf)
        self.assertIsNone(sess.scan_baseline)

    def test_scan_reads_at_most_byte_budget(self):
        lines = [self.user_line("hello")]
        lines += [self.assistant_line(f"m{i}", f"id{i}", 1, 1,
                                      epoch=1_700_000_001 + i)
                  for i in range(40)]
        self.write(lines)
        mon = monitor.Monitor(600)
        with patch.object(config, "SCAN_MAX_BYTES_PER_TICK", 160):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            # 首轮只读 160 字节，剩余内容留在文件里，不进入内存 buf
            self.assertLess(len(sess.buf), 1024)
            for _ in range(500):
                mon.scan_once()
                if sess.assistant_msgs == 40 and not sess.buf:
                    break
        self.assertEqual(sess.assistant_msgs, 40)
        self.assertFalse(sess.buf)

    def test_scan_backlog_buffer_stays_bounded(self):
        lines = [self.user_line("hello")]
        lines += [self.assistant_line(f"m{i}", f"id{i}", 1, 1,
                                      epoch=1_700_000_001 + i)
                  for i in range(200)]
        self.write(lines)
        mon = monitor.Monitor(600)
        peak = 0
        with patch.object(config, "SCAN_MAX_LINES_PER_TICK", 2), \
                patch.object(config, "SCAN_MAX_BYTES_PER_TICK", 1024):
            for _ in range(2000):
                mon.scan_once()
                sess = mon.by_sid("sid-1")
                peak = max(peak, len(sess.buf))
                if sess.assistant_msgs == 200 and not sess.buf:
                    break
        self.assertEqual(sess.assistant_msgs, 200)
        self.assertFalse(sess.buf)
        # 解析速度跟不上读取时会暂停读新字节，缓冲不会无限累积
        self.assertLess(peak, 8192)

    def test_large_partial_line_keeps_previous_cache_entry(self):
        self.write([self.user_line("hello")])
        mon = monitor.Monitor(600)
        mon.scan_once()
        key = str(self.transcript)
        before = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"][key]

        sess = mon.by_sid("sid-1")
        sess.buf = b"x" * 200                       # 模拟超长未完成行
        mon.cache_dirty = True
        with patch.object(config, "SCAN_CACHE_BUF_LIMIT", 100):
            mon.maybe_save_cache(force=True)
        after = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"][key]
        self.assertEqual(after, before)

    def test_malformed_line_does_not_block_remaining_lines(self):
        self.write([
            self.user_line("before"),
            {"type": "assistant", "timestamp": _ts(1_700_000_002),
             "message": {"role": "assistant", "content": [
                 {"type": "tool_use", "id": "bad", "name": "Bash",
                  "input": "not-a-dict"}]}},
            self.user_line("after", epoch=1_700_000_003),
        ])
        mon = monitor.Monitor(600)
        mon.scan_once()   # 坏行被跳过，不能抛到 run() 导致整轮回放
        sess = mon.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 2)
        self.assertEqual(sess.last_user, "after")
        self.assertFalse(sess.buf)

    def test_append_parses_only_new_bytes(self):
        self.write([self.user_line("hello"),
                    self.assistant_line("hi", "m1", 10, 2)])
        monitor.Monitor(600).scan_once()

        self.append(self.user_line("again", epoch=1_700_000_002))
        self.append(self.assistant_line("ok", "m2", 20, 4, epoch=1_700_000_003))
        second = monitor.Monitor(600)
        calls = self.scan_with_count(second)
        self.assertEqual(len(calls), 2)
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 2)
        self.assertEqual(sess.assistant_msgs, 2)
        self.assertEqual(sess.tokens["input"], 30)
        self.assertEqual(sess.tokens["output"], 6)

    def test_truncate_resets_derived_state(self):
        self.write([self.user_line("one", 1_700_000_000),
                    self.user_line("two", 1_700_000_001)])
        monitor.Monitor(600).scan_once()

        self.write([self.user_line("new", 1_700_000_002)])
        second = monitor.Monitor(600)
        calls = self.scan_with_count(second)
        self.assertEqual(len(calls), 1)
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 1)
        self.assertEqual(sess.last_user, "new")

    def test_same_size_rewrite_is_reparsed(self):
        self.write([self.user_line("aaaa")])
        monitor.Monitor(600).scan_once()

        self.write([self.user_line("bbbb")])
        second = monitor.Monitor(600)
        calls = self.scan_with_count(second)
        self.assertEqual(len(calls), 1)
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 1)
        self.assertEqual(sess.last_user, "bbbb")

    def test_on_demand_subagent_uses_cache_before_main_scan(self):
        sub = self.proj / "parent-sid" / "subagents"
        sub.mkdir(parents=True)
        (self.proj / "parent-sid.jsonl").write_text(
            json.dumps(self.user_line("parent"), ensure_ascii=False) + "\n", encoding="utf-8")
        (sub / "agent-abc.jsonl").write_text(
            json.dumps(self.user_line("sub"), ensure_ascii=False) + "\n", encoding="utf-8")
        first = monitor.Monitor(600)
        first.scan_subagents = True
        # 父会话会把这份转录当子代理用量来源首读：同步执行，免得后台线程在
        # 清理临时目录时还占着文件
        first.usage_recount_inline = True
        first.scan_once()
        self.assertTrue(self.cache_path.is_file())

        calls = []
        original = monitor.Monitor.handle_line

        def counting(self, sess, line):
            calls.append(sess.id)
            return original(self, sess, line)

        with patch.object(monitor.Monitor, "handle_line", counting):
            second = monitor.Monitor(600)
            second.usage_recount_inline = True
            second.scan_subagents_once()
            third = monitor.Monitor(600)
            third.usage_recount_inline = True
            self.assertTrue(third.ensure_subagent("parent-sid::agent-abc"))
        self.assertEqual(calls, [])

    def test_truncate_to_zero_updates_cache(self):
        self.write([self.user_line("hello")])
        first = monitor.Monitor(600)
        first.scan_once()
        before = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertGreater(before["files"][str(self.transcript)]["offset"], 0)

        self.transcript.write_text("", encoding="utf-8")
        second = monitor.Monitor(600)
        second.scan_once()
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.offset, 0)
        self.assertEqual(sess.user_msgs, 0)
        after = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(after["files"][str(self.transcript)]["offset"], 0)

    def test_empty_task_dir_clears_tasks(self):
        self.write([self.user_line("hello")])
        task_dir = self.root / "config" / "tasks" / "sid-1"
        task_dir.mkdir(parents=True)
        task_file = task_dir / "1.json"
        task_file.write_text(json.dumps({"id": "1", "subject": "任务", "status": "pending"},
                                        ensure_ascii=False), encoding="utf-8")
        mon = monitor.Monitor(600)
        mon.scan_once()
        self.assertEqual(mon.by_sid("sid-1").tasks["1"]["subject"], "任务")
        task_file.unlink()
        mon.scan_once()
        self.assertEqual(mon.by_sid("sid-1").tasks, {})

    def test_open_error_is_skipped(self):
        self.write([self.user_line("hello")])
        other = self.proj / "sid-2.jsonl"
        other.write_text(json.dumps(self.user_line("other"), ensure_ascii=False) + "\n",
                         encoding="utf-8")
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == str(self.transcript):
                raise OSError("gone")
            return real_open(path, *args, **kwargs)

        mon = monitor.Monitor(600)
        with patch.object(core, "open", fake_open, create=True):
            mon.scan_once()   # 不应抛出
        self.assertEqual(mon.by_sid("sid-1").offset, 0)
        self.assertEqual(mon.by_sid("sid-2").user_msgs, 1)

    def test_corrupt_cache_falls_back_to_full_scan(self):
        self.write([self.user_line("hello")])
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text("{broken", encoding="utf-8")

        mon = monitor.Monitor(600)
        calls = self.scan_with_count(mon)
        self.assertEqual(len(calls), 1)
        self.assertEqual(mon.by_sid("sid-1").user_msgs, 1)
        # 扫描完成后用有效内容覆盖损坏缓存
        self.assertIsInstance(json.loads(self.cache_path.read_text(encoding="utf-8")), dict)

    def test_usage_seen_survives_restart_across_split_message(self):
        u = {"input_tokens": 10, "output_tokens": 2,
             "cache_read_input_tokens": 30, "cache_creation_input_tokens": 0}

        def part(text, epoch):
            return {"type": "assistant", "timestamp": _ts(epoch),
                    "message": {"id": "m1", "content": [{"type": "text", "text": text}],
                                "usage": u}}
        self.write([self.user_line("hello"), part("part 1", 1_700_000_001)])
        monitor.Monitor(600).scan_once()
        self.append(part("part 2", 1_700_000_002))
        second = monitor.Monitor(600)
        second.scan_once()
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.assistant_msgs, 1)
        self.assertEqual(sess.tokens["input"], 10)
        self.assertEqual(sess.usage_v, config.USAGE_VERSION)

    def legacy_line(self, mid, text, epoch):
        return {"type": "assistant", "timestamp": _ts(epoch),
                "message": {"id": mid, "content": [{"type": "text", "text": text}], "usage": {
                    "input_tokens": 10, "output_tokens": 2,
                    "cache_read_input_tokens": 30, "cache_creation_input_tokens": 0}}}

    def write_legacy_cache(self):
        """模拟已标记文件身份、但用量仍用旧格式的缓存条目。"""
        data = self.transcript.read_bytes()
        stat = self.transcript.stat()
        entry = {"offset": len(data), "file_identity": [stat.st_dev, stat.st_ino],
                 "tail_sha256": hashlib.sha256(data[-config.SCAN_TAIL_SAMPLE_BYTES:]).hexdigest(),
                 "buf": "", "session": {
                     "tokens": {"input": 90, "output": 18, "cache_read": 270, "cache_creation": 0},
                     "user_msgs": 1, "assistant_msgs": 9, "state": "idle"}}
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(
            {"version": 1, "files": {str(self.transcript): entry}}), encoding="utf-8")

    def legacy_setup(self):
        # 两条不同的消息：重算后应是 (input 20, 2 条)，旧条目里的 90/9 是虚高值
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    self.legacy_line("m2", "b", 1_700_000_002)])
        self.write_legacy_cache()

    def split_setup(self):
        """旧缓存停在 m2 的第一行之后，重启后又追加了两行：m2 被缓存边界劈开。"""
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    self.legacy_line("m1", "b", 1_700_000_002),
                    self.legacy_line("m2", "c", 1_700_000_003)])
        self.write_legacy_cache()
        self.append(self.legacy_line("m2", "d", 1_700_000_004))
        self.append(self.legacy_line("m3", "e", 1_700_000_005))

    def test_legacy_cache_is_recounted_before_new_lines(self):
        self.split_setup()
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(sess.usage_v, config.USAGE_VERSION)
        self.assertEqual(sess.tokens,
                         {"input": 30, "output": 6, "cache_read": 90, "cache_creation": 0})
        self.assertEqual(sess.assistant_msgs, 3)
        self.assertEqual(sess.subagent_tokens["input"], 0)
        self.append(self.legacy_line("m2", "f", 1_700_000_006))
        mon.scan_once()
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (30, 3),
                         "跨边界消息的后续行不再重复计")

    def test_straddling_message_is_removed_from_post_restore_delta(self):
        self.split_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (110, 11),
                         "重算前：旧值加上重启后新增")
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        self.assertEqual(sess.tokens,
                         {"input": 30, "output": 6, "cache_read": 90, "cache_creation": 0})
        self.assertEqual(sess.assistant_msgs, 3)
        self.append(self.legacy_line("m2", "f", 1_700_000_006))
        mon.scan_once()
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (30, 3))

    def test_straddling_sidechain_line_does_not_reduce_message_count(self):
        # 旧格式的主转录里夹着内联 sidechain 行：它本就不计 assistant_msgs，
        # 被缓存边界劈开时只扣用量，不能把消息数也扣掉
        def side(text, epoch):
            line = self.legacy_line("s1", text, epoch)
            line["isSidechain"] = True
            return line
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    side("x", 1_700_000_002)])
        self.write_legacy_cache()
        self.append(side("y", 1_700_000_003))
        self.append(self.legacy_line("m3", "e", 1_700_000_004))
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.subagent_tokens["input"],
                          sess.assistant_msgs), (100, 10, 10), "重算前")
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        # 主链：区域内的 m1 加重启后的 m3；子代理 s1 被边界劈开，只算一次
        self.assertEqual((sess.tokens["input"], sess.subagent_tokens["input"]), (20, 10))
        self.assertEqual(sess.assistant_msgs, 2, "主链消息 m1 与 m3 各一条")

    def test_legacy_entry_stays_frozen_until_recount_applies(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        mon.save_scan_cache()
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        saved = saved[str(self.transcript)]["session"]
        self.assertNotIn("usage_v", saved, "重算完成前沿用旧条目")
        self.assertEqual(saved["assistant_msgs"], 9)
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        mon.save_scan_cache()
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        saved = saved[str(self.transcript)]["session"]
        self.assertEqual(saved["usage_v"], config.USAGE_VERSION)
        self.assertEqual((saved["tokens"]["input"], saved["assistant_msgs"]), (20, 2))

    def test_recount_leaves_session_untouched_on_abort_and_gives_up_on_read_error(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        job = mon.usage_recount_queue.get_nowait()
        self.assertFalse(mon._apply_usage_recount(job, usage.RECOUNT_ABORTED))
        self.assertEqual(sess.usage_v, 1, "服务关闭时不改动会话，下次重来")
        self.assertFalse(mon._apply_usage_recount(job, None))
        self.assertEqual(sess.usage_v, config.USAGE_VERSION, "读取失败：放弃校正但推进版本")
        self.assertEqual(sess.tokens["input"], 90, "旧值保留")

    def test_recount_skips_session_reset_by_truncation(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        fresh = monitor.Session("sid-1", self.transcript)   # 模拟截断重置换出的新会话
        mon.sessions[str(self.transcript)] = fresh
        job = mon.usage_recount_queue.get_nowait()
        self.assertFalse(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        self.assertIs(mon.sessions[str(self.transcript)], fresh)
        self.assertEqual((fresh.tokens["input"], mon.usage_recounted), (0, 0))

    def test_background_worker_corrects_legacy_session(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        self.addCleanup(mon.shutdown_event.set)
        mon.scan_once()
        mon.usage_recount_queue.join()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (20, 2))
        self.assertEqual((sess.usage_v, mon.usage_recounted), (config.USAGE_VERSION, 1))

    def test_truncated_legacy_cache_reparses_from_scratch(self):
        self.legacy_setup()
        # 文件被换成更短的新内容：旧条目的 offset 比文件还长
        self.write([self.user_line("new", 1_700_000_009),
                    self.legacy_line("m9", "z", 1_700_000_010)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (10, 1))
        self.assertEqual((sess.usage_v, mon.usage_recounted),
                         (config.USAGE_VERSION, 0))
        self.assertTrue(mon.usage_recount_queue.empty(), "截断分支不登记重算")

    # ---- 独立子代理转录的用量并入父会话 ----
    def test_agent_transcripts_are_backfilled_and_followed(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        self.write_agent("agent-b.jsonl", [self.agent_line("b1", "b1", 100, 10),
                                           self.agent_line("b2", "b2", 200, 20, 1_700_000_002)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(sess.summary(600)["subagent_tokens"],
                         {"input": 330, "output": 33, "cache_read": 0, "cache_creation": 0})
        self.assertEqual((mon.agent_usage_scanned, sess.agent_pending),
                         (2, set()))
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        self.assertEqual([item[0] for item in saved[str(self.transcript)]["session"]["agent_usage"]],
                         ["agent-a.jsonl", "agent-b.jsonl"], "首读结果随父会话落盘")

        self.append_agent("agent-a.jsonl", self.agent_line("a3", "a3", 5, 3, 1_700_000_003))
        sess.agent_checked_at = 0                      # 强制看目录
        mon.scan_once()
        self.assertEqual((self.agent_input(mon), mon.agent_usage_scanned), (335, 2),
                         "已有状态的文件增量跟读，不重新首读")

    def test_agent_atomic_replacement_rebuilds_usage_when_new_size_exceeds_old_offset(self):
        self.write([self.user_line("hello")])
        first = self.agent_line("合成敏感片段" * 13, "first", 3, 1)
        latest = self.agent_line("合成敏感片段" * 100, "latest", 7, 2)
        path = self.write_agent("agent-a.jsonl", [first, latest])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 10)
        clean_first = self.agent_line("<redacted-token>", "first", 3, 1)
        clean_latest = self.agent_line("<redacted-token>", "latest", 7, 2)
        stage = path.with_suffix(".stage")
        stage.write_text(self.encoded(clean_first) + self.encoded(clean_latest), encoding="utf-8")
        self.assertLess(stage.stat().st_size, path.stat().st_size)
        stage.replace(path)
        mon.by_sid("sid-1").agent_checked_at = 0.0
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 10)
        restarted = monitor.Monitor(600)
        restarted.usage_recount_inline = True
        restarted.scan_once()
        self.assertEqual(self.agent_input(restarted), 10)

    def test_agent_usage_restart_does_not_recount_open_message(self):
        self.write([self.user_line("hello")])
        first_line = self.agent_line("a1", "a1", 10, 1)
        self.write_agent("agent-a.jsonl", [first_line,
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        first = monitor.Monitor(600)
        first.usage_recount_inline = True
        first.scan_once()
        self.assertEqual(self.agent_input(first), 30)

        second = monitor.Monitor(600)
        second.usage_recount_inline = True
        second.scan_once()
        sess = second.by_sid("sid-1")
        self.assertEqual(self.agent_input(second), 30, "未封口的 a2 从 offset 重读，不翻倍")
        data = (self.agent_dir() / "agent-a.jsonl").read_bytes()
        self.assertEqual(sess.agent_usage["agent-a.jsonl"].state(),
                         [data.index(b"\n") + 1, 10, 1, 0, 0], "offset 停在 a2 第一行的起点")
        self.assertEqual(second.agent_usage_scanned, 0, "缓存里有状态的文件不再首读")

        self.append_agent("agent-a.jsonl",
                          self.agent_line("a2 more", "a2", 25, 2, 1_700_000_003))
        sess.agent_checked_at = 0
        second.scan_once()
        self.assertEqual(self.agent_input(second), 35, "同 id 的续行取最大：20 与 25 只计 25")

    def test_agent_backfill_runs_in_background_worker(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        mon = monitor.Monitor(600)
        self.addCleanup(mon.shutdown_event.set)
        log = io.StringIO()
        with patch.object(config, "USAGE_RECOUNT_IDLE_SECONDS", 0.3), patch("sys.stdout", log):
            mon.scan_once()
            mon.usage_recount_queue.join()
            sess = mon.by_sid("sid-1")
            self.assertEqual((self.agent_input(mon), mon.agent_usage_scanned), (30, 1))
            self.assertEqual((sess.agent_pending, mon.usage_recount_queue.qsize()), (set(), 0))
            mon.usage_recount_thread.join(2)
            self.assertFalse(mon.usage_recount_thread.is_alive())
        self.assertIn("[usage] 已统计 1 份子代理转录的用量", log.getvalue(), "线程退出前报告份数")

    def test_agent_backfill_read_failure_is_registered_once(self):
        self.write([self.user_line("hello")])
        locked = self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1)])
        self.write_agent("agent-b.jsonl", [self.agent_line("b1", "b1", 100, 10)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        real_open = builtins.open

        def fake_open(path, *args, **kwargs):
            if str(path) == str(locked):
                raise PermissionError("locked")
            return real_open(path, *args, **kwargs)

        log = io.StringIO()
        with patch.object(usage, "open", fake_open, create=True), patch("sys.stdout", log):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual((self.agent_input(mon), mon.agent_usage_scanned), (100, 1))
            self.assertEqual(sess.agent_pending, {"agent-a.jsonl"}, "读失败：保持已登记")
            sess.agent_checked_at = 0
            mon.scan_once()
            mon.scan_once()
        self.assertEqual((sess.agent_pending, mon.agent_usage_scanned), ({"agent-a.jsonl"}, 1),
                         "读失败的文件不再重试")
        self.assertEqual(log.getvalue().count("[usage] 子代理用量统计失败"), 1)

    def test_truncated_agent_file_is_rebuilt_and_deleted_one_dropped(self):
        self.write([self.user_line("hello")])
        # 第一行很长：换成短内容后文件比已封口的 offset 还短，按截断处理
        self.write_agent("agent-a.jsonl", [self.agent_line("x" * 2000, "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        self.write_agent("agent-b.jsonl", [self.agent_line("b1", "b1", 100, 10)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(self.agent_input(mon), 130)
        old = sess.agent_usage["agent-a.jsonl"]

        self.write_agent("agent-a.jsonl", [self.agent_line("short", "x1", 7, 1)])
        sess.agent_checked_at = 0
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 107, "更短的内容：丢掉状态按新内容重算")
        self.assertIsNot(sess.agent_usage["agent-a.jsonl"], old)
        self.assertEqual(mon.agent_usage_scanned, 3)

        (self.agent_dir() / "agent-b.jsonl").unlink()
        sess.agent_checked_at = 0
        mon.scan_once()
        self.assertEqual((self.agent_input(mon), set(sess.agent_usage)), (7, {"agent-a.jsonl"}))

    def test_agent_dir_is_checked_every_tick_when_working_and_periodically_otherwise(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1)])
        clock = [1_700_000_100.0]
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        looks = []
        original = monitor.Monitor._scan_agent_usage

        def counting(self, sess, path):
            looks.append(sess.id)
            return original(self, sess, path)

        with patch.object(util, "now_ts", lambda: clock[0]), \
                patch.object(monitor.Monitor, "_scan_agent_usage", counting):
            mon.scan_once()                  # 首轮解析新增行：看一次
            self.assertEqual(len(looks), 1)
            mon.scan_once()                  # working 且时间不前进：仍看
            self.assertEqual(len(looks), 2)
            done = self.assistant_line("done", "m1", 1, 1, epoch=1_700_000_002)
            done["message"]["stop_reason"] = "end_turn"
            self.append(done)
            mon.scan_once()                  # 解析新增行：看一次
            self.assertEqual(len(looks), 3)
            sess = mon.by_sid("sid-1")
            self.assertEqual(sess.state, "idle")
            for _ in range(5):               # 25 秒：不满 30 秒不看
                clock[0] += 5
                mon.scan_once()
            self.assertEqual(len(looks), 3, "idle 未满 30 秒不看")
            clock[0] += 5                    # 距上次看目录 30 秒
            mon.scan_once()
            self.assertEqual(len(looks), 4)

    def test_agent_line_longer_than_incremental_window_still_progresses(self):
        # 单行比每轮的增量窗口还长：窗口里没有完整行，要放大窗口再读，不能永远停在这里
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("short", "a1", 10, 1)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 10)
        self.append_agent("agent-a.jsonl", self.agent_line("y" * 2000, "a2", 5, 1, 1_700_000_005))
        with patch.object(config, "AGENT_USAGE_CHUNK_BYTES", 100):
            sess = mon.by_sid("sid-1")
            sess.agent_checked_at = 0
            mon.scan_once()
        self.assertEqual(self.agent_input(mon), 15)

    def test_agent_catch_up_is_budgeted_per_tick(self):
        # 追赶的量按轮分摊：每轮读满额度就停，下一轮接着读，读完后才恢复 30 秒一次的节奏
        names = ("agent-a.jsonl", "agent-b.jsonl", "agent-c.jsonl")
        self.write([self.user_line("hello")])
        for name in names:
            self.write_agent(name, [self.agent_line("x", name[6], 10, 1)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        for name in names:
            self.append_agent(name, self.agent_line("y", name[6] + "9", 5, 1, 1_700_000_005))
        line_len = len(self.encoded(self.agent_line("y", "a9", 5, 1, 1_700_000_005)))
        sess = mon.by_sid("sid-1")
        with patch.object(config, "AGENT_USAGE_TICK_BYTES", line_len * 2):
            sess.agent_checked_at = 0
            mon.scan_once()
            self.assertEqual(self.agent_input(mon), 40, "第一轮只跟得上前两份")
            self.assertEqual(sess.agent_checked_at, 0, "没读完：下一轮接着读")
            mon.scan_once()
            self.assertEqual(self.agent_input(mon), 45)
            self.assertNotEqual(sess.agent_checked_at, 0, "读完后恢复正常节奏")

    def test_agent_backfill_result_is_marked_dirty_for_the_next_save(self):
        # 服务跑了一阵之后（首轮已落盘、缓存是干净的）子代理目录里才出现新文件：父转录没有
        # 新行，首读结果只在内存里。必须标脏，下一次定时落盘才会把它写进缓存；否则要等别的
        # 会话有新行才落盘，这期间重启会把整批子代理转录重读一遍
        self.write([self.user_line("hello")])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.first_scan_done = True              # 首轮已过：之后的扫描不再强制落盘
        self.assertFalse(mon.cache_dirty)
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1)])
        sess = mon.by_sid("sid-1")
        with patch.object(config, "SCAN_CACHE_SAVE_SECONDS", 3600):    # 定时落盘的间隔还没到
            sess.agent_checked_at = 0
            mon.scan_once()
            self.assertEqual((self.agent_input(mon), sess.agent_pending), (10, set()))
            self.assertTrue(mon.cache_dirty, "首读结果应用后缓存要标脏")
            with patch.object(config, "SCAN_CACHE_SAVE_SECONDS", 0):
                mon.maybe_save_cache()
        self.assertFalse(mon.cache_dirty)
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        self.assertEqual([row[0] for row in saved[str(self.transcript)]["session"]["agent_usage"]],
                         ["agent-a.jsonl"], "下一次定时落盘把首读结果写进缓存")

    def test_agent_file_shrinking_inside_open_message_rereads_from_offset(self):
        # 未封口的消息之内变短（仍不短于 offset）：不是截断，不丢状态——从 offset 重读，
        # 已封口的用量原样保留；之后读到的位置仍对齐行首
        self.write([self.user_line("hello")])
        first = [self.agent_line("a1", "a1", 10, 1),
                 self.agent_line("a2", "a2", 20, 2, 1_700_000_002)]
        self.write_agent("agent-a.jsonl", first + [self.agent_line("x" * 400, "a2", 25, 2, 1_700_000_003)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(self.agent_input(mon), 35)
        offset = sess.agent_usage["agent-a.jsonl"].offset
        # 最后一行被改写成更短、数值更大的一行：文件比已读到的位置短，但仍不短于 offset
        self.write_agent("agent-a.jsonl", first + [self.agent_line("y", "a2", 27, 2, 1_700_000_003)])
        size = (self.agent_dir() / "agent-a.jsonl").stat().st_size
        self.assertTrue(offset <= size < sess.agent_usage["agent-a.jsonl"].pos, "场景：在未封口消息之内变短")
        sess.agent_checked_at = 0
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 37, "从 offset 重读：a1 不丢，a2 取各行的最大值")
        self.assertEqual(mon.agent_usage_scanned, 1, "不是丢掉状态从头重读")
        self.append_agent("agent-a.jsonl", self.agent_line("a2 more", "a2", 30, 2, 1_700_000_004))
        sess.agent_checked_at = 0
        mon.scan_once()
        self.assertEqual(self.agent_input(mon), 40, "之后新增的行照常从行首读到")
        mon.save_scan_cache()
        again = monitor.Monitor(600)            # 重启：落盘的 offset 没动，未封口的 a2 仍只计一份
        again.usage_recount_inline = True
        again.scan_once()
        self.assertEqual((self.agent_input(again), again.agent_usage_scanned), (40, 0),
                         "重启后沿用这份状态，不当成截断从头重读")

    def test_subagent_session_itself_has_no_agent_scan(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-abc.jsonl", [self.agent_line("s1", "s1", 10, 1)])
        mon = monitor.Monitor(600)
        mon.scan_subagents = True
        mon.usage_recount_inline = True
        scanned = []
        original = monitor.Monitor._scan_agent_usage

        def recording(self, sess, path):
            scanned.append(sess)
            return original(self, sess, path)

        with patch.object(monitor.Monitor, "_scan_agent_usage", recording):
            mon.scan_once()
        self.assertTrue(scanned)
        self.assertTrue(all(not s.is_subagent for s in scanned), "子代理会话自己不看子代理目录")
        sub = mon.by_sid("sid-1::agent-abc")
        self.assertEqual((sub.agent_usage, sub.agent_pending, sub.agent_checked_at),
                         ({}, set(), 0.0))
        self.assertEqual(self.agent_input(mon), 10, "父会话照常并入这份转录的用量")

    # ---- 用量桶：旧条目补桶、跨边界消息只算一次 ----
    def test_old_entry_gets_buckets_from_recount(self):
        self.legacy_setup()
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [20, 4, 60, 0, 2]})
            self.assertEqual(sess.usage_v, config.USAGE_VERSION)

    def test_straddling_message_is_counted_once_in_buckets(self):
        self.split_setup()
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
                mon.scan_once()
                sess = mon.by_sid("sid-1")
                self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [20, 4, 60, 0, 2]},
                                 "重算前：重启后的两行各算一条")
                job = mon.usage_recount_queue.get_nowait()
                self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
            self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [30, 6, 90, 0, 3]},
                             "被边界劈开的 m2 在桶里只算一次")

    def test_deduped_entry_without_buckets_is_recounted_unchanged(self):
        # 上一版的缓存：已经按消息去重、没有桶（usage_v == 2）。重算后总数一字不变，只多出桶
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.save_scan_cache()
        data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        state = data["files"][str(self.transcript)]["session"]
        state["usage_v"] = 2
        state.pop("usage_buckets")
        state["usage_seen"] = [item[:6] for item in state["usage_seen"]]
        self.cache_path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            again = monitor.Monitor(600)
            again.usage_recount_inline = True
            again.scan_once()
        sess = again.by_sid("sid-1")
        self.assertEqual((sess.tokens, sess.assistant_msgs, sess.usage_v),
                         ({"input": 10, "output": 2, "cache_read": 30, "cache_creation": 0}, 1,
                          config.USAGE_VERSION))
        self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [10, 2, 30, 0, 1]})

    def test_agent_state_without_buckets_is_reread_once(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.save_scan_cache()
        data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        agents = data["files"][str(self.transcript)]["session"]["agent_usage"]
        self.assertIsInstance(agents[0][6], list, "新写入的状态带桶")
        self.assertEqual(len(agents[0][8]), 2, "新写入的状态带文件身份")
        data["files"][str(self.transcript)]["session"]["agent_usage"] = [item[:6] for item in agents]
        self.cache_path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            again = monitor.Monitor(600)
            again.usage_recount_inline = True
            again.scan_once()
            sess = again.by_sid("sid-1")
            state = sess.agent_usage["agent-a.jsonl"]
            self.assertIs(state.has_buckets, True)
            self.assertEqual((state.buckets, state.total()), ({"2023-11-14|?": [10, 1, 0, 0, 1]}, [30, 3, 0, 0]))
            self.assertEqual(again.agent_usage_scanned, 1)
            again.scan_once()
            self.assertEqual(again.agent_usage_scanned, 1, "补过一次就不再重读")

    # ---- 旧缓存重算：读失败重试、hold、线程空闲退出 ----
    def test_recount_retries_transient_read_failure(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        calls = []
        real_recount = usage.recount

        def flaky(path, limit, **kwargs):
            calls.append(Path(path).exists())
            return None if len(calls) < 3 else real_recount(path, limit, **kwargs)

        with patch.object(usage, "recount", flaky), \
                patch.object(mon.shutdown_event, "wait", lambda timeout=None: True):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(calls, [True, True, True], "文件还在：读失败后重试到成功")
        self.assertEqual((sess.usage_v, sess.tokens["input"], sess.assistant_msgs,
                          mon.usage_recounted), (config.USAGE_VERSION, 20, 2, 1))

    def test_recount_gives_up_after_retries_or_when_file_is_gone(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        calls = []
        with patch.object(usage, "recount", lambda *a, **k: calls.append(a) or None), \
                patch.object(mon.shutdown_event, "wait", lambda timeout=None: True):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(len(calls), config.USAGE_RECOUNT_ATTEMPTS, "重试耗尽才放弃")
        self.assertEqual((sess.usage_v, sess.tokens["input"], mon.usage_recounted),
                         (config.USAGE_VERSION, 90, 0), "推进版本、旧值保留")
        self.assertIs(sess.usage_seen.hold, False)

        # 文件已不存在：不重试，直接放弃校正
        self.write_legacy_cache()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertIs(sess.usage_seen.hold, True)
        job = mon.usage_recount_queue.get_nowait()
        self.transcript.unlink()
        calls = []
        with patch.object(usage, "recount", lambda *a, **k: calls.append(a) or None), \
                patch.object(mon.shutdown_event, "wait", lambda timeout=None: True):
            self.assertFalse(mon._run_usage_recount(job))
        self.assertEqual(len(calls), 1)
        self.assertEqual((sess.usage_v, sess.usage_seen.hold), (config.USAGE_VERSION, False))

    def test_usage_seen_holds_ids_until_recount_applies(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(config, "USAGE_SEEN_LIMIT", 2), \
                patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertIs(sess.usage_seen.hold, True, "重算登记后不淘汰")
            for i in range(5):
                self.append(self.legacy_line(f"n{i}", f"new {i}", 1_700_000_010 + i))
            mon.scan_once()
            self.assertEqual([mid for mid, _ in sess.usage_seen.items.items()],
                             [f"n{i}" for i in range(5)])
            job = mon.usage_recount_queue.get_nowait()
            self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
            self.assertIs(sess.usage_seen.hold, False)
            self.assertLessEqual(len(sess.usage_seen.items), 2)
            self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (70, 7))

    def test_straddling_message_is_still_deducted_after_many_newer_messages(self):
        # 重算还没应用时，重启后又来了超过 USAGE_SEEN_LIMIT 条新消息：跨缓存边界的那条
        # 不能被挤出去，应用后仍要从重启后的增量里扣回，否则它被计两次
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    self.legacy_line("m1", "b", 1_700_000_002),
                    self.legacy_line("m2", "c", 1_700_000_003)])
        self.write_legacy_cache()
        self.append(self.legacy_line("m2", "d", 1_700_000_004))
        for i in range(6):
            self.append(self.legacy_line(f"n{i}", f"new {i}", 1_700_000_010 + i))
        mon = monitor.Monitor(600)
        with patch.object(config, "USAGE_SEEN_LIMIT", 4), \
                patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None), \
                patch.object(usage.time, "localtime", time.gmtime):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual([mid for mid, _ in sess.usage_seen.items.items()],
                             ["m2", "n0", "n1", "n2", "n3", "n4", "n5"],
                             "登记到应用之间不淘汰：跨边界的 m2 排在最前，后面已有 6 条新消息")
            self.assertEqual(sess.tokens["input"], 160, "重算前：旧值 90 加重启后的 7 行")
            job = mon.usage_recount_queue.get_nowait()
            self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
            report = mon.usage_report()
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (80, 8),
                         "m1、m2 各计一次，再加六条新消息")
        self.assertEqual((report["pending"], report["days"]),
                         (0, [self.usage_row("day", ["2023-11-14", 80, 16, 240, 0, 8])]),
                         "桶与数字同一个口径")
        self.assertLessEqual(len(sess.usage_seen.items), 4, "应用后恢复淘汰")

    def test_worker_exits_after_idle_and_restarts(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        self.addCleanup(mon.shutdown_event.set)
        with patch.object(config, "USAGE_RECOUNT_IDLE_SECONDS", 0.3):
            mon.scan_once()
            first = mon.usage_recount_thread
            self.assertIsNotNone(first)
            mon.usage_recount_queue.join()
            first.join(2)                   # 名义上约 0.6 秒：两次 0.3 秒的取空
            self.assertFalse(first.is_alive(), "队列连续空闲 0.3 秒后线程退出")
            self.assertEqual(mon.by_sid("sid-1").tokens["input"], 20)
            # 再次登记能起新线程并完成
            sess = mon.by_sid("sid-1")
            sess.usage_v = 1
            mon._schedule_usage_recount(sess, sess.offset)
            mon.usage_recount_queue.join()
            second = mon.usage_recount_thread
            self.assertIsNot(second, first)
            self.assertEqual((sess.usage_v, mon.usage_recounted), (config.USAGE_VERSION, 2))
            second.join(2)
            self.assertFalse(second.is_alive())

    # ---- 用量汇总与历史 ----
    def usage_line(self, mid, model, vals, epoch):
        row = self.assistant_line(mid, mid, vals[0], vals[1], epoch)
        row["message"]["model"] = model
        row["message"]["usage"].update(cache_read_input_tokens=vals[2],
                                       cache_creation_input_tokens=vals[3])
        return row

    @staticmethod
    def usage_row(key, vals):
        return {key: vals[0], "input": vals[1], "output": vals[2], "cache_read": vals[3],
                "cache_creation": vals[4], "messages": vals[5]}

    def test_usage_report_sums_days_models_and_projects(self):
        a, b = str(self.root / "a"), str(self.root / "b")
        # 项目 a：主对话跨两天、两个模型，另有一份子代理转录（模型 haiku）
        self.write([dict(self.user_line("hello"), cwd=a),
                    self.usage_line("m1", "gpt", (10, 1, 100, 0), 1_700_000_001),
                    self.usage_line("m2", "glm", (20, 2, 0, 5), 1_700_090_001)])
        agent = self.agent_line("s1", "s1", 50, 5, 1_700_000_002)
        agent["message"]["model"] = "haiku"
        open_msg = self.agent_line("s2", "s2", 1, 1, 1_700_000_002)
        open_msg["message"]["model"] = "haiku"
        self.write_agent("agent-a.jsonl", [agent, open_msg])
        # 项目 b：另一个会话，在第二天
        other = self.proj.parent / "p2" / "sid-2.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text(self.encoded(dict(self.user_line("hi"), cwd=b)) + self.encoded(
            self.usage_line("q1", "kimi", (100, 5, 300, 20), 1_700_090_001)), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime), \
                patch.object(util, "now_ts", lambda: 1_700_090_500.0):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            report, week, everything = mon.usage_report(), mon.usage_report(days=1), mon.usage_report(days=None)
        self.assertEqual((report["today"], report["first_day"], report["pending"]), ("2023-11-15", "2023-11-14", 0))
        self.assertEqual(report["days"], [self.usage_row("day", ["2023-11-14", 61, 7, 100, 0, 3]),
                                          self.usage_row("day", ["2023-11-15", 120, 7, 300, 25, 2])])
        self.assertEqual(report["models"], [
            self.usage_row("model", ["kimi", 100, 5, 300, 20, 1]),
            self.usage_row("model", ["haiku", 51, 6, 0, 0, 2]),
            self.usage_row("model", ["glm", 20, 2, 0, 5, 1]),
            self.usage_row("model", ["gpt", 10, 1, 100, 0, 1])])
        self.assertEqual(report["projects"], [self.usage_row("project", [b, 100, 5, 300, 20, 1]),
                                              self.usage_row("project", [a, 81, 9, 100, 5, 4])])
        self.assertEqual([r["day"] for r in week["days"]], ["2023-11-15"], "最近 1 天只含今天")
        self.assertEqual([m["model"] for m in week["models"]], ["kimi", "glm"], "范围管到全部三张表")
        self.assertEqual(len(everything["days"]), 2, "不给 days 就是全部")

    def test_usage_report_marks_sessions_still_migrating(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
            self.assertEqual(mon.usage_report()["pending"], 1)
            job = mon.usage_recount_queue.get_nowait()
            mon._apply_usage_recount(job, usage.recount(self.transcript, job[2]))
            self.assertEqual(mon.usage_report()["pending"], 0)

    def test_usage_report_counts_session_whose_agent_first_read_is_unfinished(self):
        # 子代理转录的首读已登记、还没执行：它的用量还没读进来，这样的会话也计入未补齐
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1)])
        mon = monitor.Monitor(600)
        with patch.object(usage.time, "localtime", time.gmtime), \
                patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual(sess.agent_pending, {"agent-a.jsonl"})
            report = mon.usage_report()
            self.assertEqual((report["pending"], report["days"]), (1, []), "首读没完成：计入未补齐")
            self.assertTrue(mon._run_agent_backfill(mon.usage_recount_queue.get_nowait()))
            self.assertEqual(sess.agent_pending, set())
            report = mon.usage_report()
        self.assertEqual((report["pending"], report["days"]),
                         (0, [self.usage_row("day", ["2023-11-14", 10, 1, 0, 0, 1])]),
                         "首读并入后不再计入，数字进报表")

    def test_usage_report_counts_session_whose_agent_state_has_no_buckets(self):
        # 上一版落盘的子代理用量只有 6 个数：用量在、桶还没有（补桶的重读登记之前、或登记
        # 被撤回之后，它不在待首读名单里）。没有桶的行进不了报表，这样的会话同样算未补齐
        self.write([self.user_line("hello")])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        with patch.object(usage.time, "localtime", time.gmtime):
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual((sess.agent_pending, mon.usage_report()["pending"]), (set(), 0))
            sess.agent_usage["agent-a.jsonl"] = usage.AgentUsage.from_list(
                [["agent-a.jsonl", 0, 5, 1, 0, 0]])["agent-a.jsonl"]
            report = mon.usage_report()
        self.assertEqual((report["pending"], report["days"]), (1, []))

    def test_usage_report_range_keeps_first_day_and_skips_undated_rows(self):
        # 带 days 时三张表只算范围内的天；first_day 仍是全部数据里最早的一天（不受范围影响）。
        # 缺时间戳的行日期记 ?：有范围时不计（不知道落在哪天），无范围时照常计入
        undated = self.usage_line("m3", "kimi", (5, 3, 0, 0), 1_700_000_001)
        del undated["timestamp"]
        self.write([self.usage_line("m1", "gpt", (10, 1, 100, 0), 1_700_000_001),
                    self.usage_line("m2", "glm", (20, 2, 0, 5), 1_700_090_001), undated])
        history = self.cache_path.parent / "usage-history.json"
        with patch.object(usage.time, "localtime", time.gmtime), \
                patch.object(util, "now_ts", lambda: 1_700_090_500.0):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            # 只有在线会话：昨天在最近 1 天的范围之外，first_day 仍是它
            week, everything = mon.usage_report(days=1), mon.usage_report(days=None)
            self.assertEqual((week["today"], week["first_day"]), ("2023-11-15", "2023-11-14"))
            self.assertEqual((week["days"], week["models"]),
                             ([self.usage_row("day", ["2023-11-15", 20, 2, 0, 5, 1])],
                              [self.usage_row("model", ["glm", 20, 2, 0, 5, 1])]))
            self.assertEqual((everything["first_day"], everything["days"]),
                             ("2023-11-14", [self.usage_row("day", ["2023-11-14", 10, 1, 100, 0, 1]),
                                             self.usage_row("day", ["2023-11-15", 20, 2, 0, 5, 1]),
                                             self.usage_row("day", ["?", 5, 3, 0, 0, 1])]),
                             "不给范围：缺时间戳的行照常计入")
            self.assertEqual([m["model"] for m in everything["models"]], ["glm", "gpt", "kimi"])
            # 再加被清理的转录留在历史文件里的行（含一行日期未知的）
            history.parent.mkdir(parents=True, exist_ok=True)
            history.write_text(json.dumps({"version": 1, "merged": [], "projects": [], "rows": [
                ["2023-11-01", "old", "p1", 7, 1, 0, 0, 1], ["?", "anc", "p1", 3, 1, 0, 0, 1]]}),
                encoding="utf-8")
            two_days, everything = mon.usage_report(days=2), mon.usage_report(days=None)
            self.assertEqual((two_days["first_day"], two_days["days"]),
                             ("2023-11-01", [self.usage_row("day", ["2023-11-14", 10, 1, 100, 0, 1]),
                                             self.usage_row("day", ["2023-11-15", 20, 2, 0, 5, 1])]),
                             "历史里更早的一天：不在范围内，first_day 仍是它；? 行不计")
            self.assertEqual((everything["first_day"], everything["days"]),
                             ("2023-11-01", [self.usage_row("day", ["2023-11-01", 7, 1, 0, 0, 1]),
                                             self.usage_row("day", ["2023-11-14", 10, 1, 100, 0, 1]),
                                             self.usage_row("day", ["2023-11-15", 20, 2, 0, 5, 1]),
                                             self.usage_row("day", ["?", 8, 4, 0, 0, 2])]),
                             "不给范围：在线与历史里的 ? 行都计入")
            self.assertEqual(everything["projects"], [self.usage_row("project", ["p1", 45, 8, 100, 5, 5])])

    def test_cleaned_transcript_usage_is_archived_once(self):
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            before = mon.usage_report()
            # Claude 清理了转录（连同子代理目录；项目目录本身还在）：缓存条目还在
            shutil.rmtree(self.transcript.parent / "sid-1")
            self.transcript.unlink()
            for _ in range(2):                      # 之后每次启动都只并一次
                again = monitor.Monitor(600)
                again.scan_once()
                report = again.usage_report()
                self.assertEqual((report["days"], report["models"], report["projects"]),
                                 (before["days"], before["models"], before["projects"]))
            self.assertEqual(report["pending"], 0)
        history = json.loads((self.cache_path.parent / "usage-history.json").read_text(encoding="utf-8"))
        self.assertEqual(history["merged"], [str(self.transcript)])
        self.assertEqual(len(history["rows"]), 1)

    def test_cleaned_transcript_waits_for_history_when_write_fails(self):
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        with patch.object(usage.time, "localtime", time.gmtime):
            monitor.Monitor(600).scan_once()
        self.transcript.unlink()
        blocked = self.root / "blocked"            # 历史文件的目录被一个同名文件占住：写不进去
        blocked.write_text("not a directory", encoding="utf-8")
        log = io.StringIO()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_usage_history_path",
                          lambda self: blocked / "usage-history.json"), patch("sys.stdout", log):
            mon.scan_once()
            mon.save_scan_cache()
        self.assertIn("[usage] 用量历史保存失败", log.getvalue())
        self.assertFalse((self.cache_path.parent / "usage-history.json").exists())
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        self.assertIn(str(self.transcript), saved, "没并进历史的条目留在缓存里，下次启动再并")

        again = monitor.Monitor(600)               # 下次启动写得进了：并入后摘掉
        again.scan_once()
        history = json.loads((self.cache_path.parent / "usage-history.json").read_text(encoding="utf-8"))
        self.assertEqual(history["merged"], [str(self.transcript)])
        self.assertEqual(history["rows"], [["2023-11-14", "?", "p1", 10, 2, 30, 0, 1]])
        self.assertEqual(list(json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]), [])

    def test_cleaned_session_stays_in_the_merged_project_row(self):
        # 子目录里的会话在线时归并到祖先项目：被清理后也要落在同一行，而不是换成自己的目录名
        root, sub = str(self.root / "big"), str(self.root / "big" / "web")
        self.write([dict(self.user_line("hello"), cwd=root), self.legacy_line("m1", "a", 1_700_000_001)])
        other = self.proj / "sid-2.jsonl"
        other.write_text(self.encoded(dict(self.user_line("hi"), cwd=sub)) + self.encoded(
            self.legacy_line("n1", "b", 1_700_000_001)), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            live = mon.usage_report()["projects"]
            other.unlink()                          # 只清理了子目录那个会话的转录
            again = monitor.Monitor(600)
            again.scan_once()
            after = again.usage_report()["projects"]
        self.assertEqual([(r["project"], r["input"]) for r in live], [(root, 20)], "在线时归并到祖先项目")
        self.assertEqual([(r["project"], r["input"]) for r in after], [(root, 20)], "清理后仍在同一行")

    def test_transcripts_on_an_unavailable_drive_are_not_archived(self):
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            content = self.transcript.read_bytes()
            shutil.rmtree(self.proj.parent)         # 整个 projects 目录暂时不可见（盘没挂上）
            again = monitor.Monitor(600)
            again.scan_once()
            self.assertFalse((self.cache_path.parent / "usage-history.json").exists(),
                             "项目目录本身都不在：不算清理")
            saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
            self.assertIn(str(self.transcript), saved, "缓存条目原样留着")
            self.proj.mkdir(parents=True)
            self.transcript.write_bytes(content)    # 盘回来了：沿用缓存，不重复计
            again.scan_once()
            report = again.usage_report()
        self.assertEqual([(r["day"], r["input"]) for r in report["days"]], [("2023-11-14", 10)])
        self.assertFalse((self.cache_path.parent / "usage-history.json").exists())

    def test_missing_project_dir_is_not_cleanup_while_projects_root_exists(self):
        # projects/ 还在、只是其中一个项目目录整个不在（目录被挪走）：扫描照常进行，这时
        # 也不能把它的条目并进历史——目录回来后转录重新扫一遍，并了就重复计
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        other = self.proj.parent / "p2" / "sid-2.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text(self.encoded(self.legacy_line("n1", "b", 1_700_000_001)), encoding="utf-8")
        history = self.cache_path.parent / "usage-history.json"
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            content = self.transcript.read_bytes()
            shutil.rmtree(self.proj)
            again = monitor.Monitor(600)
            again.scan_once()
            self.assertFalse(history.exists(), "项目目录不在：不算清理，不并入历史")
            self.assertEqual([(r["project"], r["input"]) for r in again.usage_report()["projects"]],
                             [("p2", 10)])
            self.proj.mkdir(parents=True)
            self.transcript.write_bytes(content)    # 目录回来了
            again.scan_once()
            report = again.usage_report()
        self.assertEqual([(r["project"], r["input"]) for r in report["projects"]],
                         [("p1", 10), ("p2", 10)], "重新扫描只计一次，历史里没有它")
        self.assertFalse(history.exists())


class ScanLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def assert_lock_free_during(self, mon, started):
        acquired = threading.Event()

        def grab():
            with mon.lock:
                acquired.set()

        threading.Thread(target=grab, daemon=True).start()
        self.assertTrue(acquired.wait(0.5), "磁盘读取阻塞时 mon.lock 应可获取")

    def test_transcript_read_does_not_hold_monitor_lock(self):
        mon = monitor.Monitor(300)
        gate = threading.Event()
        started = threading.Event()

        path = self.root / "config" / "projects" / "p1" / "s1.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{}\n')
        done = threading.Event()
        real_open = builtins.open

        class BlockingFile:
            def __init__(self, file):
                self.file = file

            def fileno(self):
                return self.file.fileno()

            def seek(self, offset):
                return self.file.seek(offset)

            def read(self, size=-1):
                started.set()
                gate.wait(5)
                return self.file.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.file.close()

        def fake_open(file, *args, **kwargs):
            stream = real_open(file, *args, **kwargs)
            return BlockingFile(stream) if file == path else stream

        def run_scan():
            with patch.object(builtins, "open", fake_open):
                mon._scan_path(path, "s1", None, False)
            done.set()

        threading.Thread(target=run_scan, daemon=True).start()
        self.assertTrue(started.wait(2))
        self.assert_lock_free_during(mon, started)
        gate.set()
        self.assertTrue(done.wait(2))

    def test_scan_path_serializes_with_scan_lock(self):
        # 解析期间必须持有该路径的 scan_lock（读取-提交串行化）：
        # 轮询线程与 ensure_subagent 的 HTTP 线程可能并发扫同一文件
        proj = self.root / "config" / "projects" / "p1"
        proj.mkdir(parents=True)
        (proj / "s1.jsonl").write_text(
            json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n",
            encoding="utf-8")
        mon = monitor.Monitor(300)
        seen = []
        original = mon.handle_line

        def checking(sess, line):
            seen.append(mon.scan_locks[str(sess.path)].locked())
            return original(sess, line)

        mon.handle_line = checking
        mon.scan_once()
        self.assertTrue(seen)
        self.assertTrue(all(seen), "handle_line 期间应持有该路径的 scan_lock")

    def test_task_dir_read_does_not_hold_monitor_lock_and_merges(self):
        tasks = self.root / "config" / "tasks" / "s1"
        tasks.mkdir(parents=True)
        (tasks / "1.json").write_text(
            json.dumps({"id": 1, "subject": "t", "status": "pending"}),
            encoding="utf-8")
        mon = monitor.Monitor(300)
        sess = monitor.Session("s1", self.root / "config" / "projects" / "s1.jsonl")
        mon.sessions[str(sess.path)] = sess
        gate = threading.Event()
        started = threading.Event()
        real_read = Path.read_text

        def gated_read(self, *args, **kwargs):
            if self.name == "1.json":
                started.set()
                gate.wait(5)
                return json.dumps({"id": 1, "subject": "t", "status": "pending"})
            return real_read(self, *args, **kwargs)

        result = {}

        def run_merge():
            result["changed"] = mon._merge_task_dirs()
            result["done"] = True

        with patch.object(Path, "read_text", gated_read):
            thread = threading.Thread(target=run_merge, daemon=True)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assert_lock_free_during(mon, started)
            gate.set()
            thread.join(5)

        self.assertTrue(result.get("done"))
        self.assertTrue(result["changed"])
        self.assertEqual(sess.tasks, {"1": {"id": "1", "subject": "t",
                                            "description": "", "status": "pending"}})


if __name__ == "__main__":
    unittest.main()