import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import monitor
from claude_sessions import config, hosted, util


class InteractionTests(unittest.TestCase):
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
        """与 start_host 相同的 Popen 替换：续跑接口内部自己启动进程，不能真的拉起 claude。"""
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        return patch.object(hosted.subprocess, "Popen", side_effect=popen)

    def resume(self, sid):
        with self.fake_popen():
            return self.mon.resume_interrupted(sid)

    def start_host(self, text="first", approval="ask"):
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **kwargs):
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.host_session(str(self.root), None, text,
                                               model="opus", approval=approval)
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        return host, resp["job_id"]

    def start_queued_host(self, text):
        """排队模式的假命令行：前一条没有终态，后一条不发 queued / started。"""
        with patch.dict(os.environ, {"FAKE_QUEUE": "1"}):
            return self.start_host(text)

    def written(self, host, job_id):
        """这条托管消息是否已经交给命令行（写进它的 stdin）。"""
        with host.ready:
            return bool(self.mon.jobs[job_id].get("_written"))

    def wait_for(self, cond, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_permission_allow_once(self):
        host, job = self.start_host("permission please")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["tool_name"], "Edit")
        self.assertIn("-old", pending["preview"]["text"])
        code, _ = self.mon.respond_interaction(pending["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")

    def test_permission_timeout_denies(self):
        host, job = self.start_host("permission please")
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[job]["status"] in ("done", "failed", "cancelled")))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:deny")

    def test_full_mode_auto_allows(self):
        host, job = self.start_host("permission please", approval="full")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")

    def test_full_mode_does_not_emit_approval_events(self):
        # full 模式由服务在微秒级自动放行，用户看不到审批卡；广播
        # interaction_pending 会让网页对每次工具权限请求弹通知/响铃。
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job = self.start_host("permission please", approval="full")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        types = []
        while True:
            try:
                types.append(q.get_nowait()["type"])
            except queue.Empty:
                break
        self.assertNotIn("interaction_pending", types)
        self.assertNotIn("interaction_resolved", types)
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")
        # 自动放行的瞬时交互不登记，快照/待审批列表都看不到它
        self.assertEqual(self.mon.pending_interactions("fake-session"), [])

    def test_ask_mode_emits_pending_and_resolved_events(self):
        # 静默只针对 full 自动放行；真实等待用户的审批必须广播事件，
        # 否则网页的即时刷新与“待审批”浏览器通知会静默退化。
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job = self.start_host("permission please", approval="ask")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        self.assertIn("interaction_pending", self._drain_types(q))
        pending = self.mon.pending_interactions("fake-session")[0]
        code, _ = self.mon.respond_interaction(pending["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertIn("interaction_resolved", self._drain_types(q))

    def test_full_mode_ask_user_question_still_waits(self):
        # full 模式不能替用户回答 AskUserQuestion：hook 未生效的兜底路径
        # 仍应呈现问答卡并等待作答，而不是静默放行。
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job = self.start_host("ask", approval="full")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        self.assertIn("interaction_pending", self._drain_types(q))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["kind"], "choice")
        code, _ = self.mon.respond_interaction(
            pending["id"], {"behavior": "allow", "answers": {"Q1": "A"}})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")

    @staticmethod
    def _drain_types(q):
        types = []
        while True:
            try:
                types.append(q.get_nowait()["type"])
            except queue.Empty:
                return types

    def test_write_to_closed_stdin_converts_value_error(self):
        # stop 关闭 stdin 后并发写入会抛 ValueError("write to closed file")，
        # 不转换就会逃过 _send_loop 的 (BrokenPipeError, OSError) 处理、线程裸死
        host = monitor.Hosted(self.mon, str(self.root), None)
        stream = io.BytesIO()
        stream.close()
        host.proc = SimpleNamespace(stdin=stream)
        with self.assertRaises(BrokenPipeError):
            host._write({"type": "user"})

    def test_stop_closes_stdin_under_write_lock(self):
        host = monitor.Hosted(self.mon, str(self.root), None)
        calls = []
        host.proc = SimpleNamespace(
            stdin=SimpleNamespace(close=lambda: calls.append("close")),
            wait=lambda timeout=None: calls.append("wait"),
            terminate=lambda: calls.append("terminate"),
            poll=lambda: None)
        host.status = "running"
        held = threading.Event()
        release = threading.Event()

        def hold_write_lock():
            with host.write_lock:
                held.set()
                release.wait(2)

        holder = threading.Thread(target=hold_write_lock)
        holder.start()
        self.assertTrue(held.wait(1))
        stopped = threading.Event()

        def do_stop():
            host.stop()
            stopped.set()

        threading.Thread(target=do_stop, daemon=True).start()
        time.sleep(0.1)
        self.assertEqual(calls, [], "close stdin 必须等待 write_lock 释放")
        release.set()
        holder.join(2)
        self.assertTrue(stopped.wait(2))
        self.assertEqual(calls, ["close", "wait"])

    def test_concurrent_resolve_allows_exactly_one_winner(self):
        # 用户响应与超时/中断并发到达时，resolve 的检查与置位必须原子：
        # 只有一方首次成功，另一方拿到 False
        hosted = type("H", (), {"hid": "h1", "session_id": "s"})()
        inter = monitor.Interaction("r1", hosted, {"tool_name": "Bash"})
        barrier = threading.Barrier(2)

        def attempt(behavior):
            barrier.wait()
            return inter.resolve(behavior)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt, "allow"), pool.submit(attempt, "deny")]
            results = [future.result() for future in futures]

        self.assertEqual(sum(1 for r in results if r), 1)
        winners = [behavior for behavior, r in zip(("allow", "deny"), results) if r]
        self.assertEqual(inter.state, "allowed" if winners[0] == "allow" else "denied")

    def test_allow_always_requires_suggestion(self):
        host, job = self.start_host("permission please")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertTrue(pending["allow_always"])

    def test_queue_limit(self):
        host, first = self.start_host("interrupt-me")
        host.max_queued = 2
        self.assertTrue(self.wait_for(lambda: host.current is not None))
        self.assertEqual(host.send("a")[0], 202)
        self.assertEqual(host.send("b")[0], 202)
        code, resp = host.send("c")
        self.assertEqual(code, 429)
        self.assertIn("queue", resp["error"].lower())

    def test_hosted_registers_ask_user_hook(self):
        self.mon.http_port = 12345
        self.mon.hook_token = "tok"
        captured = {}
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            captured["cmd"] = cmd
            return original([sys.executable, fake] + cmd[1:], **kwargs)

        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.host_session(str(self.root), None, "first",
                                               model="opus", approval="ask")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        cmd = captured["cmd"]
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        rule = settings["hooks"]["PreToolUse"][0]
        self.assertEqual(rule["matcher"], "AskUserQuestion")
        self.assertIn(" hook ", rule["hooks"][0]["command"])
        self.assertIn("--token", rule["hooks"][0]["command"])

    def test_hosted_merges_existing_inline_settings(self):
        self.mon.http_port = 12345
        self.mon.hook_token = "tok"
        self.mon.claude_args = ["--settings", json.dumps(
            {"permissions": {"allow": ["Bash"]}})]
        captured = {}
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            captured["cmd"] = cmd
            return original([sys.executable, fake] + cmd[1:], **kwargs)

        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.host_session(str(self.root), None, "first",
                                               model="opus", approval="ask")
        self.assertEqual(code, 202)
        self.hosts.append(self.mon.hosted[resp["hosted_id"]])
        cmd = captured["cmd"]
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["permissions"], {"allow": ["Bash"]})
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["matcher"],
                         "AskUserQuestion")

    def test_hook_command_posix_paths_for_bash(self):
        # Claude Code 在 Windows 上经 Git Bash 执行 hook，反斜杠路径会被 bash
        # 当转义吃掉（生产事故：F:\code\... → F:code...，exit 127，hook 永远失败）
        self.mon.http_port = 12345
        self.mon.hook_token = "tok"
        cmd = self.mon.hook_command()
        self.assertNotIn("\\", cmd)
        self.assertIn(" hook ", f" {cmd} ")
        self.assertIn("--token", cmd)

    def test_can_use_tool_ask_user_question_is_choice(self):
        # PreToolUse hook 失败时 AskUserQuestion 降级走 can_use_tool；
        # 仍应构造为可作答的 choice 卡，而不是只能整卡放行的 permission 卡
        host, job = self.start_host("ask")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["kind"], "choice")
        self.assertEqual([q["question"] for q in pending["questions"]], ["Q1"])
        code, _ = self.mon.respond_interaction(
            pending["id"], {"behavior": "allow", "answers": {"Q1": "A"}})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")

    def test_choice_answered_by_option_index_maps_back_to_original_label(self):
        host, job = self.start_host("ask")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertTrue(pending["answers_indexed"])
        inter = self.mon.interactions[pending["id"]]
        code, resp = self.mon.respond_interaction(
            pending["id"], {"behavior": "allow", "answers_indexed": [{"options": [1]}]})
        self.assertEqual(code, 200)
        self.assertNotIn("tool_input", resp)
        self.assertEqual(inter.answers, {"Q1": "B"})
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.jobs[job]["result"], "decision:allow")

    def test_choice_free_text_answer_uses_original_question_key(self):
        host, job = self.start_host("ask")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        inter = self.mon.interactions[pending["id"]]
        code, _ = self.mon.respond_interaction(
            pending["id"], {"behavior": "allow",
                            "answers_indexed": [{"free": "  自定义  "}]})
        self.assertEqual(code, 200)
        self.assertEqual(inter.answers, {"Q1": "自定义"})

    def test_choice_index_answers_reject_bad_input_without_resolving(self):
        host, job = self.start_host("ask")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        for payload in (
                [{"options": [5]}],          # 序号越界
                [{"options": [0, 1]}],       # 单选题给了两个
                [],                          # 数量与问题不一致
                [{"options": []}]):          # 没选也没填
            code, _ = self.mon.respond_interaction(
                pending["id"], {"behavior": "allow", "answers_indexed": payload})
            self.assertEqual(code, 400, payload)
        self.assertEqual(self.mon.interactions[pending["id"]].state, "pending")

    def test_masked_placeholder_cannot_be_used_as_legacy_answer_key(self):
        from claude_sessions.interactions import Interaction

        value = "ghp_" + "U" * 36
        question = {"question": "密钥 " + value,
                    "options": [{"label": value}]}
        inter = Interaction("i-placeholder", None, {
            "tool_name": "AskUserQuestion",
            "input": {"questions": [question]}}, session_id="fake-session",
            kind="choice", questions=[question])
        self.mon.interactions[inter.id] = inter
        code, _ = self.mon.respond_interaction(
            inter.id, {"behavior": "allow",
                       "answers": {"密钥 <redacted-token>": value}})
        self.assertEqual(code, 400)
        self.assertEqual(inter.state, "pending")
        # 序号作答仍可把原选项值交回协议
        code, _ = self.mon.respond_interaction(
            inter.id, {"behavior": "allow", "answers_indexed": [{"options": [0]}]})
        self.assertEqual(code, 200)
        self.assertEqual(inter.answers, {question["question"]: value})

    def test_exit_plan_mode_is_plan_kind(self):
        host, job = self.start_host("plan")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["kind"], "plan")
        self.assertFalse(pending["allow_always"])
        self.assertIn("Plan", pending["preview"]["text"])
        code, _ = self.mon.respond_interaction(
            pending["id"], {"behavior": "deny", "reason": "keep planning"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[job]["status"] in ("done", "failed", "cancelled")))

    def test_stream_text_is_aggregated_and_cleared(self):
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job = self.start_host("stream")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(host.info()["stream_text"], "")
        self.assertFalse(host.info()["streaming"])
        deltas = []
        end = time.time() + 2
        while time.time() < end:
            try:
                ev = q.get_nowait()
            except queue.Empty:
                time.sleep(0.01)
                continue
            if ev["type"] == "turn_delta":
                deltas.append(ev["data"]["text"])
                if "世界" in ev["data"]["text"]:
                    break
        self.assertTrue(deltas)
        self.assertIn("世界", deltas[-1])

    def test_api_retry_is_recorded_for_diagnostics(self):
        host, job = self.start_host("api-retry")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        retry = host.info().get("last_api_retry")
        self.assertEqual(retry["error_status"], 503)
        self.assertEqual(retry["attempt"], 1)

    def test_live_tool_output_flows_for_a_hosted_turn(self):
        tasks_root = self.root / "claude-tasks"
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            kwargs["env"] = dict(kwargs.get("env") or {}, FAKE_TASKS_ROOT=str(tasks_root))
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        with patch.object(config, "TOOL_TASKS_ROOT", tasks_root), \
                patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.host_session(str(self.root), None, "task-output",
                                               model="opus", approval="full")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        host.tool_tasks.interval = 0.05
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[resp["job_id"]]["status"] == "done", timeout=10))
        outputs = []
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if item["type"] == "tool_output":
                outputs.append(item["data"])
        self.assertGreaterEqual(len(outputs), 2)
        self.assertEqual([item["text"] for item in outputs if item["done"]],
                         ["line 1\nline 2\nline 3\n"])
        texts = [item["text"] for item in outputs]
        self.assertEqual(texts, sorted(texts, key=len))
        self.assertEqual((outputs[0]["name"], outputs[0]["tool_use_id"], outputs[0]["job"]),
                         ("Bash", "toolu_task", resp["job_id"]))
        self.assertEqual(host.live_outputs(), [])
        self.assertEqual(self.mon.jobs[resp["job_id"]]["result"], "task-output-done")

    def test_lifecycle_completed_before_result(self):
        host, job = self.start_host("lifecycle-first")
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[job]["status"] == "done", timeout=2))
        self.assertEqual(self.mon.jobs[job]["result"], "lifecycle-first")

    def test_set_approval_switches_live(self):
        host, job = self.start_host("first")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        host.set_approval("auto")
        self.assertEqual(host.approval, "auto")
        host.set_approval("ask")
        self.assertEqual(host.approval, "ask")

    def test_auto_switch_from_ask_sets_and_clears_flag(self):
        host, job = self.start_host("first", approval="ask")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("auto")
        self.assertEqual(host.owned_cli_mode, "auto")
        host.set_approval("ask")
        self.assertIsNone(host.owned_cli_mode)
        self.assertEqual(calls, [("set_permission_mode", {"mode": "auto"}),
                                 ("set_permission_mode", {"mode": "default"})])

    def test_ask_switch_keeps_user_permission_mode(self):
        self.mon.claude_args = ["--permission-mode", "acceptEdits"]
        host, job = self.start_host("first", approval="auto")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertIsNone(host.owned_cli_mode)
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("ask")
        self.assertEqual(calls, [])
        self.assertEqual(host.approval, "ask")

    def test_spawn_flag_and_reported_mode_for_each_approval(self):
        for approval, cli in (("plan", "plan"), ("acceptEdits", "acceptEdits"),
                             ("ask", "default"), ("full", "default")):
            host, job = self.start_host("first", approval=approval)
            self.assertTrue(self.wait_for(lambda h=host: h.cli_permission_mode == cli), approval)
            self.assertEqual(host.owned_cli_mode, cli if cli != "default" else None)
            self.assertEqual(host.info()["permission_mode"], cli)
            self.assertTrue(self.wait_for(lambda j=job: self.mon.jobs[j]["status"] == "done"))
            host.stop(kill=True)
            self.assertTrue(self.wait_for(lambda h=host: h.proc.poll() is not None))

    def test_switch_to_plan_and_accept_edits_then_back(self):
        host, job = self.start_host("first", approval="ask")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("plan")
        self.assertEqual((host.approval, host.owned_cli_mode), ("plan", "plan"))
        host.set_approval("acceptEdits")
        self.assertEqual(host.owned_cli_mode, "acceptEdits")
        host.set_approval("full")        # 命令行模式是服务自己设的：切回 default
        self.assertIsNone(host.owned_cli_mode)
        host.set_approval("ask")         # 没设过：不发
        self.assertEqual(host.approval, "ask")
        self.assertEqual(calls, [("set_permission_mode", {"mode": "plan"}),
                                 ("set_permission_mode", {"mode": "acceptEdits"}),
                                 ("set_permission_mode", {"mode": "default"})])

    def test_plan_approval_resyncs_approval_from_cli_status(self):
        host, job = self.start_host("plan", approval="plan")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        events = []
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["kind"], "plan")
        code, _ = self.mon.respond_interaction(pending["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: host.approval == "ask"))
        self.assertIsNone(host.owned_cli_mode)
        self.assertEqual(self.mon.approvals.get("fake-session"), "ask")
        self.assertEqual([d for k, d in events if k == "hosted_approval"],
                         [{"hosted": host.hid, "approval": "ask", "previous": "plan",
                           "permission_mode": "default"}])
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))

    def test_status_mapping_ignores_unknown_and_stale_messages(self):
        host, job = self.start_host("first", approval="plan")
        self.assertTrue(self.wait_for(lambda: host.cli_permission_mode == "plan"))
        host._control = lambda subtype, **params: None
        host._on_permission_status({"permissionMode": "bypassPermissions"})
        self.assertEqual(host.approval, "full")
        host._on_permission_status({"permissionMode": "acceptEdits"})
        self.assertEqual(host.approval, "acceptEdits")
        host._on_permission_status({"permissionMode": "dontAsk"})
        host._on_permission_status({"permissionMode": None})
        self.assertEqual(host.approval, "acceptEdits")
        host._on_permission_status({"permissionMode": "default"})        # 命令行确实换了模式
        self.assertEqual(host.approval, "ask")
        host.approval = "full"
        host._on_permission_status({"permissionMode": "default"})        # 询问与全部允许都对应 default
        self.assertEqual(host.approval, "full", "default 不在询问与全部允许之间翻转")
        host.set_approval("plan")
        host._on_permission_status({"permissionMode": "acceptEdits"})     # 迟到的旧状态
        self.assertEqual(host.approval, "plan")
        self.assertEqual(host.owned_cli_mode, "plan")

    def test_switching_back_restores_the_mode_the_user_launched_with(self):
        self.mon.claude_args = ["--permission-mode", "acceptEdits"]
        host, job = self.start_host("first", approval="full")
        self.assertIsNone(host.owned_cli_mode)
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("plan")
        host.set_approval("full")
        self.assertEqual(calls, [("set_permission_mode", {"mode": "plan"}),
                                 ("set_permission_mode", {"mode": "acceptEdits"})])

    def test_stop_mid_turn_does_not_leave_job_running(self):
        host, job = self.start_host("slow")
        self.assertTrue(self.wait_for(lambda: host.current is not None))
        host.stop()
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[job]["status"] in ("done", "failed", "cancelled")))

    def test_stop_cancels_pending_interactions(self):
        host, job = self.start_host("permission please")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(
            lambda: not self.mon.pending_interactions("fake-session")))
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[job]["status"] in ("failed", "cancelled")))

    def test_interrupt_clears_queue_and_cancels_current(self):
        host, first = self.start_host("interrupt-me")
        _, queued = host.send("queued")
        self.assertTrue(self.wait_for(lambda: "fake-session" in self.mon.hosted_by_sid))
        code, _ = self.mon.interrupt_session("fake-session")
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[first]["status"] == "cancelled"))
        self.assertEqual(self.mon.jobs[queued["job_id"]]["status"], "cancelled")
        self.assertTrue(host.alive())

    def test_running_turn_is_registered_and_cleared_by_terminal_state(self):
        host, job = self.start_host("interrupt-me")
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        rec = self.mon.turn_ledger.get("fake-session")
        self.assertEqual((rec["prompt"], rec["approval"], rec["cwd"]), ("interrupt-me", "ask", str(self.root)))
        self.assertTrue(self.wait_for(lambda: "fake-session" in self.mon.hosted_by_sid))
        code, _ = self.mon.interrupt_session("fake-session")
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "cancelled"))
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session") is None))

    def test_turn_start_time_is_when_execution_begins_not_submit_time(self):
        host, job = self.start_host("first")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        with host.ready:
            host._register_turn_locked({"text": "queued", "started_at": util.now_ts() - 1000})
        rec = self.mon.turn_ledger.get("fake-session")
        self.assertEqual(rec["prompt"], "queued")
        self.assertGreater(rec["started_at"], util.now_ts() - 60)

    def test_new_session_keeps_the_approval_chosen_at_creation(self):
        host, job = self.start_host("first", approval="plan")
        # init 帧里先记命令行模式、再绑定偏好：等偏好落定，不看瞬时值
        self.assertTrue(self.wait_for(
            lambda: self.mon.approvals.get("fake-session") == "plan"))
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        host, job = self.start_host("first", approval="full")       # 默认档不留记录
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        self.assertEqual(self.mon.approvals.get("fake-session"), "plan")

    def test_polling_while_the_turn_runs_keeps_its_record(self):
        # 列表与快照每次轮询都会问"有没有没跑完的回合"：正在执行的这一轮不能被当成
        # 失效记录销掉，否则只要开着网页，服务被杀后就认不出被打断的回合
        host, job = self.start_host("slow")
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        self.sess.cli_live = True          # 命令行自己登记的存活（托管进程也会登记）
        for _ in range(5):
            self.assertIsNone(self.mon.interrupted_info(self.sess))
            self.assertIsNone(self.sess.summary(600).get("interrupted"))
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        self.sess.cli_live = False         # 进程已退出，存活表随后会刷新
        self.assertEqual(self.mon.interrupted_info(self.sess)["prompt"], "slow")

    def test_session_open_in_another_cli_is_not_reported_interrupted(self):
        self.mon.turn_ledger.begin("fake-session", dict(self._record(), started_at=util.now_ts() - 60))
        self.sess.cli_live = True          # 用户已在终端里开着这个会话
        self.assertIsNone(self.mon.interrupted_info(self.sess))
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"), "终端还开着：记录留着")
        self.sess.cli_live = False
        self.assertEqual(self.mon.interrupted_info(self.sess)["prompt"], "old work")

    def test_turn_cut_by_exit_stays_registered_and_is_reported_interrupted(self):
        host, job = self.start_host("interrupt-me")
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] in ("failed", "cancelled")))
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"))
        again = monitor.Monitor(600, permission_timeout=0.3)
        sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        info = again.interrupted_info(sess)
        self.assertEqual((info["prompt"], info["approval"]), ("interrupt-me", "ask"))
        sess.last_turn_end_ts = info["started_at"] + 1      # 中断之后又正常跑完过回合
        self.assertIsNone(again.interrupted_info(sess))
        self.assertIsNone(again.turn_ledger.get("fake-session"))

    def test_queued_message_is_registered_only_when_it_starts(self):
        # 排队的下一条消息在开始执行时才登记：登记表里只能是正在执行的那一轮。
        # 排队中的消息要是被登记成"正在执行"，服务被杀后横幅报的、续跑的就是没跑过的那条
        self.mon.permission_timeout = 30       # A 要等到 B 排进命令行队列之后再批准
        host, first = self.start_queued_host("permission first")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        # 与进程当前模型相同才会立即写进命令行（不同模型要等当前回合结束再切）
        _, resp = host.send("permission second", "opus")
        second = resp["job_id"]
        self.assertTrue(self.wait_for(lambda: self.written(host, second)))
        # B 已经交给命令行，但要等 A 有终态才开始：没有第二张审批卡，登记的仍是 A
        self.assertFalse(self.wait_for(
            lambda: len(self.mon.pending_interactions("fake-session")) > 1, timeout=0.3))
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["prompt"], "permission first")
        self.assertEqual(host.info()["current_job"], first)
        self.assertEqual(self.mon.jobs[second]["status"], "queued")
        # 批准 A：终态销掉 A 的登记，命令行这时才开始 B——B 的审批卡出现时登记的已经是 B
        card = self.mon.pending_interactions("fake-session")[0]
        code, _ = self.mon.respond_interaction(card["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[first]["status"] == "done"))
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        rec = self.mon.turn_ledger.get("fake-session")
        self.assertEqual(rec["prompt"], "permission second")
        self.assertGreaterEqual(rec["started_at"], self.mon.jobs[first]["finished_at"],
                                "B 登记的时刻不早于 A 的终态")
        self.assertEqual(host.info()["current_job"], second)
        # 批准 B：两条都结束，登记表清空
        card = self.mon.pending_interactions("fake-session")[0]
        code, _ = self.mon.respond_interaction(card["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[second]["status"] == "done"))
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session") is None))
        self.assertEqual((self.mon.jobs[first]["result"], self.mon.jobs[second]["result"]),
                         ("decision:allow", "decision:allow"))

    def test_turn_cut_while_a_message_is_queued_keeps_the_running_turn(self):
        # B 还在排队时托管进程被停掉（服务被硬杀后留下的就是这个状态）：登记表里留的
        # 仍是 A 那一轮——重启后报"被打断"、续跑的都是 A，排队中的 B 没执行过，不能顶替它
        self.mon.permission_timeout = 30
        host, first = self.start_queued_host("permission first")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        _, resp = host.send("permission second", "opus")     # 同模型：立即写进命令行
        second = resp["job_id"]
        self.assertTrue(self.wait_for(lambda: self.written(host, second)))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[first]["status"] in ("failed", "cancelled")))
        self.assertEqual(self.mon.jobs[second]["status"], "failed")
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["prompt"], "permission first")
        again = monitor.Monitor(600, permission_timeout=30)      # 重启后从盘上读登记表
        sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        info = again.interrupted_info(sess)
        self.assertEqual((info["prompt"], info["approval"]), ("permission first", "ask"))

    def test_turn_finished_by_a_leftover_cli_is_not_interrupted(self):
        # 被硬杀后残留的命令行会把正在跑的这一轮做完：托管（SDK）模式不写 turn_duration，
        # 只有一条正常收尾的助手消息——认不出它，横幅就会谎报"没跑完"
        again = monitor.Monitor(600, permission_timeout=0.3)
        again.turn_ledger.begin("fake-session", dict(self._record(), started_at=util.now_ts() - 60))
        sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        sess.last_end_turn_ts = util.now_ts() - 30
        self.assertIsNone(again.interrupted_info(sess))
        self.assertIsNone(again.turn_ledger.get("fake-session"))
        # 收尾早于这一轮开始（是上一轮的）：不算
        again.turn_ledger.begin("fake-session", dict(self._record(), started_at=util.now_ts() - 10))
        self.assertEqual(again.interrupted_info(sess)["prompt"], "old work")
        # 两种收尾时间取较新的那个：turn_duration 停在很早以前，之后是托管的 end_turn
        sess.last_turn_end_ts = util.now_ts() - 3000
        sess.last_end_turn_ts = util.now_ts()
        self.assertIsNone(again.interrupted_info(sess))

    def test_resume_rehosts_with_saved_settings_and_sends_prompt(self):
        self.mon.preferences.set("fake-session", "opus")
        self.mon.efforts.set("fake-session", "high")
        self.mon.turn_ledger.begin("fake-session", dict(self._record(), started_at=util.now_ts() - 60))
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertIn("没有跑完", self.mon.jobs[resp["job_id"]]["text"])
        self.assertEqual((host.approval, host.effort, host.selected_model), ("ask", "high", "opus"))
        self.assertTrue(self.wait_for(lambda j=resp["job_id"]: self.mon.jobs[j]["status"] == "done"))
        self.assertIsNone(self.mon.turn_ledger.get("fake-session"))
        self.assertEqual(self.resume("fake-session")[0], 409)

    def _record(self, cwd=None):
        return {"cwd": cwd or str(self.root), "started_at": util.now_ts(), "prompt": "old work",
                "approval": "ask", "effort": None, "model": None, "hosted_id": "h-dead"}

    def test_resume_refuses_missing_interrupted_and_over_limit(self):
        self.assertEqual(self.resume("sid-none")[0], 404)
        self.assertEqual(self.resume("fake-session")[0], 409)
        self.mon.turn_ledger.begin("fake-session", self._record())
        now = util.now_ts()
        self.mon.resume_attempts["fake-session"] = [now - 400, now - 500]
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)                # 只统计最近 5 分钟：旧的两次不算
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        host.stop(kill=True)                        # 又被打断一次
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        self.mon.turn_ledger.begin("fake-session", self._record())
        self.mon.resume_attempts["fake-session"] = [now - 1, now - 2, now - 3]
        self.assertEqual(self.resume("fake-session")[0], 429)
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"), "被限流时记录不动")
        self.assertEqual(self.mon.dismiss_interrupted("fake-session"), (200, {"ok": True}))
        self.assertEqual(self.mon.dismiss_interrupted("fake-session")[0], 409)

    def test_resume_keeps_record_when_it_cannot_rehost(self):
        gone = self.root / "gone"
        self.mon.turn_ledger.begin("fake-session", self._record(gone))
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 400)
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["cwd"], str(gone))
        self.assertEqual(len(self.mon.resume_attempts["fake-session"]), 1)

    def test_resume_anchors_legacy_drifted_record_cwd(self):
        proj = self.root / "proj"
        sub = proj / "web"
        sub.mkdir(parents=True)
        folder = self.root / "config" / "projects" / util.claude_project_slug(proj)
        folder.mkdir(parents=True, exist_ok=True)
        sess = monitor.Session("drifted-session", folder / "drifted.jsonl")
        sess.cwd = str(proj)
        self.mon.sessions[str(sess.path)] = sess
        self.mon.turn_ledger.begin("drifted-session", self._record(sub))

        code, resp = self.resume("drifted-session")

        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertEqual(host.cwd, str(proj))

    def test_resume_uses_saved_approval_otherwise_the_interrupted_turns(self):
        # 没保存过审批档：沿用被打断那一轮实际在用的（默认的"全部允许"等于悄悄放宽权限），
        # 并记成偏好，下拉显示的才是续跑真正在用的那一档
        self.mon.turn_ledger.begin("fake-session", self._record())
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertEqual((host.approval, self.mon.approvals.get("fake-session")), ("ask", "ask"))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        # 用户保存过的审批档优先于登记
        self.mon.turn_ledger.begin("fake-session", self._record())
        self.mon.approvals.set("fake-session", "plan")
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertEqual(host.approval, "plan")
        self.assertEqual(self.mon.approvals.get("fake-session"), "plan")


if __name__ == "__main__":
    unittest.main()