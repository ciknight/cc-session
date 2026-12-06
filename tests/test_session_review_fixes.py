"""会话审查后的后端修复：续跑记录放回、清理后的用量按同一批与历史里的项目归并。"""
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import config, hosted, util


class ResumeSourceTests(unittest.TestCase):
    """续跑的记录在续跑消息真正写进命令行之前都算"没交接出去"。"""

    def setUp(self):
        try:
            # Windows 上后台线程可能仍在关闭文件，清理失败不应让测试失败
            self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        except TypeError:   # Python 3.9
            self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.patch.start()
        self.mon = monitor.Monitor(600, permission_timeout=0.3)
        self.sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        self.sess.cwd = str(self.root)
        self.mon.sessions[str(self.sess.path)] = self.sess
        self.hosts = []

    def tearDown(self):
        for host in self.hosts:
            host.stop(kill=True)
            if host.proc:
                try:
                    host.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        self.patch.stop()
        self.tmp.cleanup()

    def fake_popen(self):
        """与 test_interactions 相同的 Popen 替换：续跑接口内部自己启动进程，不能真的拉起 claude。"""
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        return patch.object(hosted.subprocess, "Popen", side_effect=popen)

    def resume(self, sid):
        with self.fake_popen():
            code, resp = self.mon.resume_interrupted(sid)
        if code == 202:
            self.hosts.append(self.mon.hosted[resp["hosted_id"]])
        return code, resp

    def wait_for(self, cond, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def seed(self):
        """登记一条"被打断"的回合。"""
        self.mon.turn_ledger.begin("fake-session", {
            "cwd": str(self.root), "started_at": util.now_ts() - 3600,
            "prompt": "cut", "approval": "full"})

    def record(self):
        """等放回的记录出现（收尾与放回之间有一次落盘，不能在看到 job 终态时就断言）。"""
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session") is not None),
                        "被打断的记录没有放回去")
        return self.mon.turn_ledger.get("fake-session")

    def test_record_returns_when_resumed_process_dies_before_the_turn_starts(self):
        self.seed()
        original = subprocess.Popen

        def popen(cmd, **kwargs):       # 命令行启动即退出（参数非法、握手被拒、--claude-bin 指错）
            return original([sys.executable, "-c", "import sys; sys.exit(3)"], **kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.resume_interrupted("fake-session")
        self.assertEqual(code, 202)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[resp["job_id"]]["status"] == "failed"))
        self.assertEqual(self.record()["prompt"], "cut")
        self.assertTrue(self.mon.interrupted_info(self.sess))

    def test_record_stays_gone_after_a_successful_resume(self):
        self.seed()
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[resp["job_id"]]["status"] == "done"))
        host = next(h for h in self.mon.hosted.values() if h.resume_id == "fake-session")
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.status == "exited"))
        self.assertIsNone(self.mon.turn_ledger.get("fake-session"))
        self.assertFalse(self.mon.interrupted_info(self.sess))

    def test_record_returns_when_the_resume_message_cannot_be_written(self):
        self.seed()
        original = hosted.Hosted._write

        def broken(self_, obj):
            if obj.get("type") == "user":
                raise RuntimeError("write failed")   # 不是控制失败：进程还活着
            return original(self_, obj)
        # 发送线程要等命令行回应 initialize 之后才写续跑消息：补丁得留到这条消息收尾
        with patch.object(hosted.Hosted, "_write", broken):
            code, resp = self.resume("fake-session")
            self.assertEqual(code, 202)
            job = self.mon.jobs[resp["job_id"]]
            self.assertTrue(self.wait_for(lambda: job["status"] == "failed"))
        self.assertIn("write failed", job["error"])
        self.assertEqual(self.record()["prompt"], "cut")

    def _resume_with_initialize_held(self):
        """续跑，但卡住 initialize 握手：发送线程领取续跑消息之前的状态由用例决定。"""
        gate = threading.Event()
        original = hosted.Hosted._control

        def gated(self_, subtype, *args, **kwargs):
            if subtype == "initialize":
                gate.wait(5)
            return original(self_, subtype, *args, **kwargs)
        context = patch.object(hosted.Hosted, "_control", gated)
        context.start()
        self.addCleanup(context.stop)
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        return gate, self.mon.hosted[resp["hosted_id"]], self.mon.jobs[resp["job_id"]]

    def test_record_returns_when_the_resume_message_is_cancelled_before_it_is_claimed(self):
        # 握手还没完成时用户取消了排队的续跑消息：进程还活着，记录也要立刻放回去，
        # 不能等到进程退出
        self.seed()
        gate, host, job = self._resume_with_initialize_held()
        self.assertEqual(host.cancel_queued(job, "fake-session")[0], 200)
        gate.set()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(self.record()["prompt"], "cut")

    def test_record_returns_when_interrupt_cancels_the_unclaimed_resume_message(self):
        self.seed()
        gate, host, job = self._resume_with_initialize_held()
        self.assertEqual(self.mon.interrupt_session("fake-session")[0], 200)
        gate.set()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(self.record()["prompt"], "cut")


if __name__ == "__main__":
    unittest.main()
