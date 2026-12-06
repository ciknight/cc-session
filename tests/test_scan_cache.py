import builtins
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import monitor
from claude_sessions import config, core, usage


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
        first.scan_once()
        self.assertTrue(self.cache_path.is_file())

        calls = []
        original = monitor.Monitor.handle_line

        def counting(self, sess, line):
            calls.append(sess.id)
            return original(self, sess, line)

        with patch.object(monitor.Monitor, "handle_line", counting):
            second = monitor.Monitor(600)
            second.scan_subagents_once()
            third = monitor.Monitor(600)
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
        """按旧格式落一份扫描缓存：tokens 与 assistant_msgs 是虚高值，没有 usage_v。"""
        data = self.transcript.read_bytes()
        entry = {"offset": len(data),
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

        class BlockingFile:
            def seek(self, offset):
                pass

            def read(self, size=-1):
                started.set()
                gate.wait(5)
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        fake_path = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=10))
        sess = monitor.Session("s1", fake_path)
        mon.sessions[str(fake_path)] = sess
        done = threading.Event()
        real_open = builtins.open

        def fake_open(file, *args, **kwargs):
            if file is fake_path:
                return BlockingFile()
            return real_open(file, *args, **kwargs)

        def run_scan():
            with patch.object(builtins, "open", fake_open):
                mon._scan_path(fake_path, "s1", None, False)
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