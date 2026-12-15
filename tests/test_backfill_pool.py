import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import CancelledError
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import backfill, config, core, usage


def _ts(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _user(text, epoch=1_700_000_000):
    return {"type": "user", "timestamp": _ts(epoch), "message": {"content": text}}


def _assistant(text, message_id, tokens=10, epoch=1_700_000_001, **extra):
    message = {"id": message_id, "content": [{"type": "text", "text": text}],
               "usage": {"input_tokens": tokens, "output_tokens": 2,
                         "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
    message.update(extra)
    return {"type": "assistant", "timestamp": _ts(epoch), "message": message}


def _encoded(line):
    return json.dumps(line, ensure_ascii=False) + "\n"


_UNSET = object()


class FakePool:
    """进程池替身：记下提交的任务，由测试决定何时完成；任务函数仍在测试进程里真实执行。"""

    def __init__(self, available=True):
        self.available = available
        self.jobs = []          # (函数, 参数, 回调)
        self.closed = False

    def submit(self, fn, args, callback):
        if not self.available:
            return False
        self.jobs.append((fn, args, callback))
        return True

    def close(self):
        """与真实进程池一致：关闭时未完成的任务按“取消”交回。"""
        self.closed = True
        jobs, self.jobs = self.jobs, []
        for _, _, callback in jobs:
            callback(CancelledError())

    def finish(self, index=0, result=_UNSET, error=None):
        """完成第 index 个任务：没给结果就真实执行任务函数。"""
        fn, args, callback = self.jobs.pop(index)
        if error is None and result is _UNSET:
            result = fn(*args)
        callback(result if error is None else error)


class BackfillDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # 文件创建时间早于服务启动：整份历史都是静音回填（冷启动时的实际情况）
        self.birth_patch = patch.object(core.Monitor, "_birth_ns", staticmethod(lambda stat: 1))
        self.patches = [patch.object(config, "CLAUDE_DIR", self.root / "config"),
                        patch.object(config, "BACKFILL_MIN_BYTES", 120), self.birth_patch]
        for p in self.patches:
            p.start()
        self.proj = self.root / "config" / "projects" / "p1"
        self.proj.mkdir(parents=True)
        self.path = self.proj / "sid-1.jsonl"
        self.mon = monitor.Monitor(600)
        self.pool = FakePool()
        self.mon.backfill_pool = self.pool
        self.key = str(self.path)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write(self, *lines, newline=True):
        data = "".join(_encoded(x) for x in lines)
        # newline=False 时去掉最后的换行，留下一条未完成的尾行
        self.path.write_bytes((data if newline else data[:-1]).encode("utf-8"))

    def append(self, line):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(_encoded(line))

    def scan_counting_lines(self):
        calls = []
        original = core.Monitor.handle_line

        def counting(mon, sess, line):
            calls.append(line)
            return original(mon, sess, line)

        with patch.object(core.Monitor, "handle_line", counting):
            self.mon.scan_once()
        return calls

    def test_cold_transcript_is_handed_to_the_pool_instead_of_the_scan_thread(self):
        first = _user("hello")
        first["cwd"] = "F:/work/app"
        self.write(first, _assistant("hi", "m1"))
        calls = self.scan_counting_lines()
        self.assertEqual(calls, [])                        # 轮询线程没有逐行解析
        sess = self.mon.by_sid("sid-1")
        self.assertTrue(sess.remote_pending)
        self.assertTrue(sess.backfilling)
        self.assertIsNone(self.mon.interrupted_info(sess))  # 回填中不判断中断
        self.assertEqual(sess.cwd, "F:/work/app")          # 登记时先从文件头补出项目目录
        self.assertEqual(sess.user_msgs, 0)                # 统计要等结果回来
        fn, args, _ = self.pool.jobs[0]
        self.assertIs(fn, backfill.parse_transcript)
        self.assertEqual(args[:2], (self.key, "sid-1"))
        self.assertEqual(args[4], self.path.stat().st_size)  # 只解析登记时的长度
        identity = args[5]
        self.assertEqual(identity, [self.path.stat().st_dev, self.path.stat().st_ino])

        self.pool.finish()
        sess = self.mon.by_sid("sid-1")
        self.assertFalse(sess.remote_pending)
        self.assertFalse(sess.backfilling)
        self.assertEqual((sess.user_msgs, sess.tokens["input"]), (1, 10))
        self.assertEqual(sess.last_assistant, "hi")
        self.assertEqual((sess.offset, sess.buf), (self.path.stat().st_size, b""))
        self.assertEqual(sess.cwd, "F:/work/app")
        # 之后的轮询只读增量：没有新增就不解析任何行
        self.assertEqual(self.scan_counting_lines(), [])

    def test_pending_state_is_not_parsed_twice_across_ticks(self):
        self.write(_user("x" * 200))
        self.mon.scan_once()
        self.mon.scan_once()
        self.assertEqual(len(self.pool.jobs), 1)

    def test_lines_appended_during_backfill_are_scanned_normally(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        self.append(_user("live", epoch=1_700_000_500))
        self.pool.finish()
        self.mon.first_scan_done = True
        events = []
        self.mon.subscribers.append(_Collector(events))
        calls = self.scan_counting_lines()
        sess = self.mon.by_sid("sid-1")
        self.assertEqual([json.loads(c)["message"]["content"] for c in calls], ["live"])
        self.assertEqual(sess.user_msgs, 2)
        self.assertEqual(sess.last_user, "live")
        self.assertEqual([e["type"] for e in events], ["user_message"])

    def test_unfinished_tail_line_is_kept_for_the_next_scan(self):
        self.write(_user("hello" + "x" * 200))
        self.write(_user("hello"), _assistant("partial", "m1"), newline=False)
        size = self.path.stat().st_size
        self.mon.scan_once()
        self.pool.finish()
        sess = self.mon.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 1)
        self.assertFalse(sess.remote_pending)
        self.assertEqual(sess.offset, size)
        self.assertTrue(sess.buf.endswith(b"}"))
        with open(self.path, "ab") as f:
            f.write(b"\n")
        self.mon.first_scan_done = True
        self.scan_counting_lines()
        self.assertEqual(self.mon.by_sid("sid-1").assistant_msgs, 1)

    def test_rewritten_file_is_registered_again_at_once(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        # 原子替换：新文件有不同的文件号
        replacement = self.proj / "replacement.tmp"
        replacement.write_text(_encoded(_user("replacement" + "x" * 200)), encoding="utf-8")
        os.replace(replacement, self.path)
        self.pool.finish()
        # 撤销登记后立即重新登记：会话不在列表里消失，也不会被当成“转录已不在”
        sess = self.mon.by_sid("sid-1")
        self.assertIsNotNone(sess)
        self.assertFalse(sess.remote_pending)
        self.assertEqual(sess.user_msgs, 0)                # 只登记，正文留给下一轮
        self.scan_counting_lines()
        self.assertEqual(len(self.pool.jobs), 1)          # 下一轮再次交给进程池
        self.pool.finish()
        self.assertEqual(self.mon.by_sid("sid-1").last_user, "replacement" + "x" * 200)
        self.assertEqual(self.mon.by_sid("sid-1").user_msgs, 1)

    def test_in_place_rewrite_of_same_length_is_not_accepted(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        # 原地改写、长度不变：文件号不变，只有修改时间能说明内容换过
        data = self.path.read_bytes()
        self.path.write_bytes(data.replace(b"hello", b"HELLO"))
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns + 5_000_000_000, st.st_mtime_ns + 5_000_000_000))
        self.pool.finish()
        sess = self.mon.by_sid("sid-1")
        self.assertEqual(sess.user_msgs, 0)                # 旧内容的状态没有被采信
        self.scan_counting_lines()
        self.pool.finish()
        self.assertEqual(self.mon.by_sid("sid-1").last_user, "HELLO" + "x" * 200)

    def test_closing_during_backfill_releases_sessions_without_failure_logs(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        out = io.StringIO()
        with patch.object(sys, "stdout", out):
            self.pool.close()
        self.assertFalse(self.mon.by_sid("sid-1").remote_pending)
        self.assertEqual(self.mon.remote_finished, 0)
        self.assertNotIn("失败", out.getvalue())
        self.assertNotIn("并行回填", out.getvalue())       # 没有一份真正回填完成，不打汇总

    def test_worker_crash_falls_back_without_per_session_logs(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        out = io.StringIO()
        with patch.object(sys, "stdout", out):
            self.pool.finish(error=BrokenProcessPool())   # 进程池自己已经打过一行日志
        self.assertFalse(self.mon.by_sid("sid-1").remote_pending)
        self.assertNotIn("并行解析失败", out.getvalue())
        self.assertNotIn("并行回填 1 份", out.getvalue())

    def test_worker_failure_falls_back_to_the_serial_scan(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        self.pool.finish(error=OSError("disk"))
        sess = self.mon.by_sid("sid-1")
        self.assertFalse(sess.remote_pending)
        self.assertEqual(len(self.scan_counting_lines()), 1)   # 轮询线程自己解析
        self.assertEqual(self.pool.jobs, [])                    # 不再重复派发
        self.assertEqual(self.mon.by_sid("sid-1").last_user, "hello" + "x" * 200)

    def test_unavailable_pool_keeps_the_serial_scan(self):
        self.mon.backfill_pool = FakePool(available=False)
        self.write(_user("hello" + "x" * 200))
        self.assertEqual(len(self.scan_counting_lines()), 1)
        self.assertEqual(self.mon.by_sid("sid-1").last_user, "hello" + "x" * 200)

    def test_small_transcripts_are_not_sent_to_the_pool(self):
        with patch.object(config, "BACKFILL_MIN_BYTES", 256 * 1024):
            self.write(_user("hello"), _assistant("hi", "m1"))
            self.assertEqual(len(self.scan_counting_lines()), 2)
        self.assertEqual(self.pool.jobs, [])

    def test_transcripts_created_after_startup_are_not_sent(self):
        # 服务启动之后才出现的文件：新行要做密钥检测，仍由轮询线程按实时规则处理
        self.birth_patch.stop()
        try:
            # 文件时间戳的精度约 15 毫秒：稍等一下，确保创建时间确实晚于服务启动
            time.sleep(0.05)
            self.write(_user("hello" + "x" * 200))
            calls = self.scan_counting_lines()
        finally:
            self.birth_patch.start()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.pool.jobs, [])

    def test_restored_sessions_and_subagents_are_not_sent(self):
        self.write(_user("hello" + "x" * 200))
        self.mon.scan_once()
        self.pool.finish()
        self.mon.first_scan_done = True
        self.mon.save_scan_cache()
        second = monitor.Monitor(600)
        second.backfill_pool = self.pool
        second.scan_once()
        self.assertEqual(self.pool.jobs, [])               # 缓存命中：没有需要回填的正文
        child = self.proj / "sid-1" / "subagents" / "agent-a.jsonl"
        child.parent.mkdir(parents=True)
        child.write_text(_encoded(_user("child")) * 50, encoding="utf-8")
        second.scan_subagents_once()
        self.assertEqual(self.pool.jobs, [])               # 懒加载的子代理仍由请求线程解析
        self.assertIsNotNone(second.by_sid("sid-1::agent-a"))


class _Collector:
    def __init__(self, events):
        self.events = events

    def put_nowait(self, ev):
        self.events.append(ev)


class BackfillAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patches = [patch.object(config, "CLAUDE_DIR", self.root / "config"),
                        patch.object(config, "BACKFILL_MIN_BYTES", 120)]
        for p in self.patches:
            p.start()
        self.proj = self.root / "config" / "projects" / "p1"
        self.proj.mkdir(parents=True)
        self.parent = self.proj / "sid-1.jsonl"
        self.parent.write_text(_encoded(_user("parent")), encoding="utf-8")
        self.agent_dir = self.proj / "sid-1" / "subagents"
        self.agent_dir.mkdir(parents=True)
        self.agent = self.agent_dir / "agent-a.jsonl"
        self.agent.write_text("".join(_encoded(_assistant(f"t{i}", f"m{i}", tokens=3))
                                      for i in range(20)), encoding="utf-8")
        self.mon = monitor.Monitor(600)
        self.mon.started_monotonic = time.monotonic()    # 轮询线程已开始运行：启动后的并行窗口
        self.pool = FakePool()
        self.mon.backfill_pool = self.pool
        self.mon.scan_once()
        self.sess = self.mon.by_sid("sid-1")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def agent_input(self):
        return self.sess.summary(600)["subagent_tokens"]["input"]

    def test_agent_transcript_usage_is_scanned_by_the_pool(self):
        self.assertEqual(len(self.pool.jobs), 1)
        self.assertIs(self.pool.jobs[0][0], backfill.scan_agent)
        self.assertEqual(self.agent_input(), 0)           # 结果回来之前不计数
        self.assertIn("agent-a.jsonl", self.sess.agent_pending)
        self.pool.finish()
        self.assertEqual(self.agent_input(), 60)
        self.assertNotIn("agent-a.jsonl", self.sess.agent_pending)
        state = self.sess.agent_usage["agent-a.jsonl"]
        self.assertEqual(state.pos, self.agent.stat().st_size)
        # 最后一条消息还没封口：只算进合计，不进已封口的桶（与后台线程首读一致）
        self.assertEqual(state.bucket_list()[0][1:], [57, 38, 0, 0, 19])
        self.assertIsNotNone(state.pending_row())
        # 之后的增量跟读照常：从进程池读到的位置继续
        with self.agent.open("a", encoding="utf-8") as f:
            f.write(_encoded(_assistant("more", "m99", tokens=7)))
        self.mon._follow_agent_usage(self.sess, self.parent, force=True)
        self.assertEqual(self.agent_input(), 67)

    def test_failed_agent_scan_is_not_counted_and_is_not_retried(self):
        self.pool.finish(result=None)
        self.assertEqual(self.agent_input(), 0)
        self.mon._follow_agent_usage(self.sess, self.parent, force=True)
        self.assertEqual(self.pool.jobs, [])

    def test_agent_scan_of_a_replaced_file_is_discarded(self):
        fn, args, _ = self.pool.jobs[0]
        row, end = fn(*args)
        row[-1] = [row[-1][0], row[-1][1] + 1]            # 文件号对不上：读的是换代前的文件
        self.pool.jobs[0][2]((row, end))
        self.assertEqual(self.agent_input(), 0)
        self.assertNotIn("agent-a.jsonl", self.sess.agent_usage)

    def test_agent_transcripts_are_still_scanned_in_process_without_a_pool(self):
        self.pool.finish()                                # 先并回首读占位，再模拟没有进程池
        self.mon.backfill_pool = FakePool(available=False)
        self.sess.agent_usage.clear()
        self.mon._follow_agent_usage(self.sess, self.parent, force=True)
        self.mon.usage_recount_queue.join()
        self.assertEqual(self.agent_input(), 60)

    def test_closing_during_agent_scan_is_quiet(self):
        out = io.StringIO()
        with patch.object(sys, "stdout", out):
            self.pool.close()
        self.assertNotIn("统计失败", out.getvalue())
        self.assertNotIn("agent-a.jsonl", self.sess.agent_pending)
        self.assertEqual(self.agent_input(), 0)

    def test_agent_transcripts_new_after_startup_are_read_by_the_background_thread(self):
        # 运行期间新出现的子代理转录只有一两份：不为它们启动子进程
        self.pool.finish()
        self.mon.started_monotonic -= config.BACKFILL_AGENT_WINDOW_SECONDS + 1
        self.sess.agent_usage.clear()
        self.mon._follow_agent_usage(self.sess, self.parent, force=True)
        self.assertEqual(self.pool.jobs, [])
        self.mon.usage_recount_queue.join()
        self.assertEqual(self.agent_input(), 60)


class BackfillPoolProcessTests(unittest.TestCase):
    """真实子进程：验证任务函数能被派发、结果能回来、异常能传回。"""

    def test_jobs_run_in_worker_processes_and_report_back(self):
        pool = backfill.BackfillPool(workers=1)
        try:
            results = []
            done = threading.Event()

            def collect(res):
                results.append(res)
                done.set()

            self.assertTrue(pool.submit(_identity_of_process, (), collect))
            self.assertTrue(done.wait(60), "子进程没有返回结果")
            self.assertNotIsInstance(results[0], BaseException)
            self.assertNotEqual(results[0], os.getpid())
        finally:
            pool.close()

    def test_job_exception_reaches_the_callback(self):
        pool = backfill.BackfillPool(workers=1)
        try:
            results = []
            done = threading.Event()
            pool.submit(_raise_in_worker, (OSError, "boom"), lambda res: (results.append(res), done.set()))
            self.assertTrue(done.wait(60))
            self.assertIsInstance(results[0], OSError)
        finally:
            pool.close()

    def test_workers_exit_after_the_pool_goes_idle(self):
        pool = backfill.BackfillPool(workers=1, idle_seconds=0.5)
        try:
            results = []
            done = threading.Event()
            pool.submit(_identity_of_process, (), lambda res: (results.append(res), done.set()))
            self.assertTrue(done.wait(60))
            deadline = time.monotonic() + 30
            while pool.worker_processes() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(pool.worker_processes(), [], "闲置后子进程仍在运行")
            # 闲置关闭之后仍可再次派发：进程池重新启动
            done.clear()
            pool.submit(_identity_of_process, (), lambda res: (results.append(res), done.set()))
            self.assertTrue(done.wait(60))
            self.assertNotIsInstance(results[1], BaseException)
            self.assertNotEqual(results[0], os.getpid())
        finally:
            pool.close()

    def test_worker_crash_fails_pending_jobs_and_the_pool_recovers_later(self):
        pool = backfill.BackfillPool(workers=1)
        try:
            results = []
            done = threading.Event()
            with patch.object(config, "BACKFILL_RETRY_SECONDS", 0.2), \
                    patch.object(sys, "stdout", io.StringIO()):
                pool.submit(_exit_worker, (), results.append)
                pool.submit(_identity_of_process, (), lambda r: (results.append(r), done.set()))
                self.assertTrue(done.wait(60))
                self.assertEqual(len(results), 2)
                self.assertTrue(all(isinstance(r, BaseException) for r in results), results)
                self.assertFalse(pool.submit(_identity_of_process, (), results.append),
                                 "刚崩溃过：这段时间内不派发")
                time.sleep(0.4)
                done.clear()
                self.assertTrue(pool.submit(_identity_of_process, (),
                                            lambda r: (results.append(r), done.set())))
                self.assertTrue(done.wait(60))
            self.assertNotIsInstance(results[-1], BaseException)
        finally:
            pool.close()

    def test_collector_error_fails_pending_jobs_and_the_thread_restarts(self):
        pool = backfill.BackfillPool(workers=1)
        try:
            results = []
            done = threading.Event()
            real_wait = backfill.wait
            calls = []

            def flaky(futures, return_when):
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("collector broke")    # 收集线程自身出错
                return real_wait(futures, return_when=return_when)

            with patch.object(backfill, "wait", flaky), patch.object(sys, "stdout", io.StringIO()):
                # 收集线程出错时，任务的回调在它“还活着、但已经不再处理任务”的
                # 瞬间被调用；此刻（在回调里）再提交的任务必须有人接收
                def first(result):
                    results.append(result)
                    pool.submit(_identity_of_process, (), results.append)

                pool.submit(_identity_of_process, (), first)
                deadline = time.monotonic() + 60
                while len(results) < 2 and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(results), 2, "收集线程出错后提交的任务没有人接收")
                self.assertIsInstance(results[0], BaseException)   # 没完成的任务按失败交回
                self.assertNotIsInstance(results[1], BaseException)
        finally:
            pool.close()

    def test_close_reports_cancellation_and_stops_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "started"
            pool = backfill.BackfillPool(workers=1)
            try:
                results = []
                pool.submit(_sleep_and_flag, (5.0, str(marker)), results.append)
                deadline = time.monotonic() + 60
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "子进程没有开始执行任务")
                workers = pool.worker_processes()
                self.assertEqual(len(workers), 1)
                begin = time.monotonic()
                pool.close()
                deadline = time.monotonic() + 20
                while not results and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(results), 1)
                self.assertIsInstance(results[0], BaseException)
                self.assertLess(time.monotonic() - begin, 4, "关闭时等任务做完了")
                self.assertTrue(all(not p.is_alive() for p in workers),
                                "关闭后子进程仍在运行")
            finally:
                pool.close()


def _identity_of_process():
    return os.getpid()


def _raise_in_worker(exc_type, message):
    raise exc_type(message)


def _exit_worker():
    os._exit(1)


def _sleep_and_flag(seconds, marker):
    Path(marker).write_text("started", encoding="utf-8")
    time.sleep(seconds)
    return "finished"


if __name__ == "__main__":
    unittest.main()
