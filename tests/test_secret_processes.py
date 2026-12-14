import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions.secret_processes import ExitEvidence, hosted_writer, probe_registered_writers


class RegistryFixture:

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sessions = self.root / "sessions"

    def register(self, pid, **fields):
        path = self.sessions / f"{pid}.json"
        path.write_text(json.dumps({"pid": pid, "sessionId": "sid", **fields}), encoding="utf-8")
        return path


class RegistryTests(RegistryFixture, unittest.TestCase):
    def test_absence_is_distinct_from_failed_registry_reads(self):
        with probe_registered_writers(self.root, "sid") as probe:
            self.assertTrue(probe.reliable)
            self.assertEqual(probe.processes, ())
        self.sessions.write_text("not a directory", encoding="utf-8")
        with probe_registered_writers(self.root, "sid") as probe:
            self.assertFalse(probe.reliable)
        self.sessions.unlink()
        self.sessions.mkdir()
        (self.sessions / "123.json").write_text("{", encoding="utf-8")
        with probe_registered_writers(self.root, "sid") as probe:
            self.assertFalse(probe.reliable)

    def test_missing_identity_cannot_prove_no_writer(self):
        self.sessions.mkdir()
        self.register(123)
        with probe_registered_writers(self.root, "sid") as probe:
            self.assertFalse(probe.reliable)
            self.assertEqual(probe.processes, ())
        with probe_registered_writers(self.root, "unrelated") as probe:
            self.assertTrue(probe.reliable)


@unittest.skipUnless(os.name == "nt", "需要 Windows 进程同步句柄")
class WindowsExitEvidenceTests(RegistryFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.evidence = ExitEvidence()
        self.addCleanup(self.evidence.close)

    def spawn(self, code="import sys; sys.stdin.readline()"):
        # Windows venv 重定向器会多出一层进程，使用基础解释器直接观察被测实例。
        proc = subprocess.Popen([sys._base_executable, "-I", "-c", code], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, cwd=self.root, text=True)
        self.addCleanup(self.stop, proc)
        return proc

    def stop(self, proc):
        if not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()  # 只清理本测试自己启动的 Popen
                proc.wait(timeout=5)
            proc.stdout.close()

    @staticmethod
    def proc_start(proc):
        from ctypes import wintypes

        get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
        get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        get_times.restype = wintypes.BOOL
        stamps = [wintypes.FILETIME() for _ in range(4)]
        if not get_times(int(proc._handle), *(ctypes.byref(stamp) for stamp in stamps)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime

    def test_exit_gate_rejects_missing_or_ambiguous_identity_and_live_writers(self):
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        self.sessions.mkdir()
        corrupt = self.sessions / "123.json"
        corrupt.write_text("{", encoding="utf-8")
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        corrupt.unlink()

        first, second = self.spawn(), self.spawn()
        start = self.proc_start(first)
        wrong = self.register(first.pid, procStart=str(start - 5000))
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        self.stop(first)
        wrong.unlink()
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")

        first = self.spawn()
        first_record = self.register(first.pid, procStart=str(self.proc_start(first)))
        # 数值登记也可能经 JS Number 舍入，但不能用秒级宽松匹配。
        second_record = self.register(second.pid, procStart=int(float(self.proc_start(second))))
        with probe_registered_writers(self.root, "sid") as probe:
            self.assertTrue(probe.reliable)
            self.assertEqual({p.identity for p in probe.processes},
                             {(first.pid, self.proc_start(first)), (second.pid, self.proc_start(second))})
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        first_record.unlink()
        second_record.unlink()  # 登记突然消失，保留的实例仍必须活到真正退出
        self.stop(first)
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        self.stop(second)
        self.assertEqual(self.evidence.sample(self.root, "sid"), "exited")

        owner = self.spawn()
        record = self.register(owner.pid, procStart=str(self.proc_start(owner)))
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        self.stop(owner)
        # 已核验的实例有退出信号，即使它的登记还没删除，也不算活着。
        self.assertEqual(self.evidence.sample(self.root, "sid"), "exited")
        record.unlink()

    def test_unobserved_owner_takeover_cannot_reuse_previous_owner_exit(self):
        self.sessions.mkdir()
        first = self.spawn()
        old = self.register(first.pid, procStart=str(self.proc_start(first)))
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        old.unlink()
        self.stop(first)
        self.assertEqual(self.evidence.sample(self.root, "sid"), "exited")

        owner = self.spawn()
        newer = self.register(owner.pid, procStart=str(self.proc_start(owner)))
        self.stop(owner)  # 借 Popen 保持句柄，登记仍能核验，但从未观察过活的新 owner。
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        newer.unlink()
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")

    def test_unverified_takeover_remains_unsafe_when_its_registration_disappears(self):
        self.sessions.mkdir()
        first = self.spawn()
        old = self.register(first.pid, procStart=str(self.proc_start(first)))
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        old.unlink()
        self.stop(first)
        self.assertEqual(self.evidence.sample(self.root, "sid"), "exited")

        newer = self.register(123)  # SID 已知，但身份字段缺失
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        newer.unlink()
        self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")

    def test_new_registration_during_descendant_check_is_not_missed(self):
        from claude_sessions import secret_processes

        self.sessions.mkdir()
        first, next_owner = self.spawn(), self.spawn()
        old = self.register(first.pid, procStart=str(self.proc_start(first)))
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")
        old.unlink()
        self.stop(first)
        start = self.proc_start(next_owner)
        parent_map = secret_processes._windows_parent_map

        def register_while_sampling():
            self.register(next_owner.pid, procStart=str(start))
            return parent_map()

        with patch.object(secret_processes, "_windows_parent_map", side_effect=register_while_sampling):
            self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")

    def test_unknown_win32_open_or_wait_does_not_grant_exit(self):
        self.sessions.mkdir()
        proc = self.spawn()
        self.register(proc.pid, procStart=str(self.proc_start(proc)))
        for operation in ("_open_windows", "_wait_windows"):
            with self.subTest(operation=operation), patch(
                    f"claude_sessions.secret_processes.{operation}", side_effect=PermissionError):
                self.assertEqual(self.evidence.sample(self.root, "sid"), "unknown")
        self.assertEqual(self.evidence.sample(self.root, "sid"), "alive")

    def test_hosted_parent_exit_does_not_grant_exit_before_late_child_exits(self):
        parent = self.spawn("""
import subprocess, sys
sys.stdin.readline()
subprocess.Popen([sys.executable, '-I', '-c',
    'import sys; print("ready", flush=True); sys.stdin.readline()'],
    stdin=sys.stdin, stdout=sys.stdout)
""")
        try:
            writer = hosted_writer(parent)
            self.assertIsNotNone(writer)
            self.evidence.observe("sid", writer)
            self.assertEqual(self.evidence.state("sid"), "alive")
            parent.stdin.write("start\n")
            parent.stdin.flush()
            self.assertEqual(parent.stdout.readline().strip(), "ready")
            parent.wait(timeout=5)  # 后代在父退出后才被第一次采样
            self.assertEqual(self.evidence.state("sid"), "alive")
        finally:
            parent.stdin.close()
            # 等继承的 stdout 关闭，不靠睡眠猜测后代是否结束。
            parent.stdout.read()
        # stdout 在进程对象进入 signaled 之前也可能关闭；短暂轮询退出证据。
        import time
        deadline = time.monotonic() + 5
        while self.evidence.state("sid") == "alive" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.evidence.state("sid"), "exited")

    def test_hosted_process_that_was_not_seen_alive_does_not_grant_exit(self):
        proc = self.spawn()
        self.stop(proc)
        self.assertIsNone(hosted_writer(proc))
        self.assertEqual(self.evidence.state("sid"), "unknown")

    def test_child_already_signaled_when_first_opened_does_not_prove_exit(self):
        from claude_sessions import secret_processes

        root, child = self.spawn(), self.spawn()
        self.evidence.observe("sid", hosted_writer(root))
        self.stop(root)
        self.stop(child)
        # 模拟快照已抓到孩子，但打开其句柄前它刚退出；未验证活实例。
        snapshot = (self.proc_start(child), {root.pid: [child.pid]})
        with patch.object(secret_processes, "_windows_parent_map", return_value=snapshot):
            self.assertEqual(self.evidence.state("sid"), "unknown")

    def test_unverified_descendant_or_tree_failure_blocks_positive_root_exit(self):
        proc = self.spawn()
        with patch("claude_sessions.secret_processes._windows_parent_map", side_effect=OSError):
            self.evidence.observe("sid", hosted_writer(proc))
        self.stop(proc)
        self.assertEqual(self.evidence.state("sid"), "unknown")
        self.evidence.block("another")
        self.assertEqual(self.evidence.state("another"), "unknown")
