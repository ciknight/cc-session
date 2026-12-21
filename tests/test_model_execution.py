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
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import monitor
from cc_switch import SwitchError
from claude_sessions import cc_launch, config, core, hosted


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        try:
            # Windows 上后台线程可能仍在关闭文件，清理失败不应让测试失败
            self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        except TypeError:   # Python 3.9
            self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.config_patch.start()
        self.mon = monitor.Monitor(600)
        self.sess = monitor.Session("existing", self.root / "existing.jsonl")
        self.sess.cwd = str(self.root)
        self.sess.state = "idle"
        self.mon.sessions[str(self.sess.path)] = self.sess
        self.hosts = []

    def tearDown(self):
        for host in self.hosts:
            host.stop(kill=True)
            if host.proc:
                host.proc.wait(timeout=5)
        self.config_patch.stop()
        self.tmp.cleanup()

    def wait_done(self, job_id):
        for _ in range(300):
            job = self.mon.job_snapshot(job_id)
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.01)
        self.fail("任务未在测试期限内结束")

    def wait_until(self, cond, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def _use_temp_cc_switch(self, profiles=()):
        from cc_switch import CCSwitch
        home = self.root / "home"
        profile_dir = home / ".cc-switch" / "profiles"
        profile_dir.mkdir(parents=True, exist_ok=True)
        for name in profiles:
            (profile_dir / f"{name}.json").write_text(json.dumps({"env": {}}),
                                                       encoding="utf-8")
        cc = CCSwitch(config.CLAUDE_DIR, home=home)
        self.mon.cc_switch = cc
        return cc, profile_dir

    def start_host(self, model="opus", text="first"):
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **kwargs):
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, text, model=model)
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        return host, response["job_id"]

    def test_oneshot_model_overrides_service_args(self):
        self.mon.claude_args = ["--model=haiku", "--verbose"]
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(core.subprocess, "run", return_value=completed) as run:
            code, response = self.mon.send_message("existing", "hello", model="vendor-model-7")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["requested_model"], "vendor-model-7")
        cmd = run.call_args.args[0]
        self.assertIn("--resume=existing", cmd)
        self.assertEqual(cmd[-1], "--model=vendor-model-7")
        self.assertNotIn("--model=haiku", cmd)
        self.assertEqual(self.mon.preferences.get("existing"), "vendor-model-7")

    def test_oneshot_child_env_strips_parent_session(self):
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.dict(os.environ, {"CLAUDECODE": "1",
                                     "CLAUDE_CODE_SESSION_ID": "parent",
                                     "ANTHROPIC_API_KEY": "k"}), \
                patch.object(core.subprocess, "run", return_value=completed) as run:
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            self.wait_done(response["job_id"])
        env = run.call_args.kwargs["env"]
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(env["PWD"], str(self.root))

    def test_oneshot_error_uses_structured_result_fields(self):
        payload = {"is_error": True, "subtype": "success",
                   "result": "API Error: 529 overloaded",
                   "errors": ["overloaded"], "api_error_status": 529,
                   "terminal_reason": "api_error"}
        completed = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with patch.object(core.subprocess, "run", return_value=completed):
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("HTTP 529", job["error"])
        self.assertIn("overloaded", job["error"])

    def test_hosted_child_env_strips_parent_session(self):
        captured = {}
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            captured.update(kwargs)
            return original([sys.executable, fake] + cmd[1:], **kwargs)

        with patch.dict(os.environ, {"CLAUDECODE": "1",
                                     "CLAUDE_CODE_SESSION_ID": "parent",
                                     "ANTHROPIC_API_KEY": "k"}), \
                patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, "hi")
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        env = captured["env"]
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(env["PWD"], str(self.root))
        self.wait_done(response["job_id"])

    def test_oneshot_messages_queue_while_running(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def fake_exec(self, job, cmd, cwd, text, settings_path=None):
            calls.append(text)
            if text == "first":
                started.set()
                release.wait(5)
            with self.lock:
                job["result"] = text
                job["status"] = "done"
                job["finished_at"] = monitor.now_ts()

        with patch.object(monitor.Monitor, "_exec", fake_exec):
            code, first = self.mon.send_message("existing", "first")
            self.assertEqual(code, 202)
            self.assertTrue(started.wait(2))
            code, second = self.mon.send_message("existing", "second")
            self.assertEqual(code, 202)
            self.assertEqual(second["status"], "queued")
            release.set()
            self.assertEqual(self.wait_done(first["job_id"])["status"], "done")
            self.assertEqual(self.wait_done(second["job_id"])["status"], "done")
        self.assertEqual(calls, ["first", "second"])
        with self.mon.lock:
            self.assertNotIn("existing", self.mon.busy)
            self.assertNotIn("existing", self.mon.remote_queues)

    def test_working_session_requires_force_for_oneshot(self):
        self.sess.state = "working"
        code, _ = self.mon.send_message("existing", "hello")
        self.assertEqual(code, 409)
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(core.subprocess, "run", return_value=completed):
            code, response = self.mon.send_message("existing", "hello", force=True)
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")

    def test_hosted_queue_keeps_model_snapshot(self):
        host, first = self.start_host(text="slow")
        _, second = host.send("second", "sonnet")
        _, third = host.send("third", "haiku")
        self.assertEqual(self.wait_done(first)["result"], "opus:slow")
        self.assertEqual(self.wait_done(second["job_id"])["result"], "sonnet:second")
        self.assertEqual(self.wait_done(third["job_id"])["result"], "haiku:third")
        self.assertEqual(host.turns, 3)
        self.assertEqual(self.mon.preferences.get("fake-session"), "opus")

    def test_control_error_does_not_send_text_to_previous_model(self):
        host, first = self.start_host()
        self.wait_done(first)
        _, rejected = host.send("must-not-send", "reject")
        self.assertEqual(self.wait_done(rejected["job_id"])["status"], "failed")
        code, rejected = host.send("after", "sonnet")
        self.assertEqual(code, 409)
        self.assertIn("rehost", rejected["error"])
        self.assertEqual(host.turns, 1)

    def test_control_timeout_fails_queue(self):
        host, first = self.start_host()
        self.wait_done(first)
        host.control_timeout = 0.1
        _, stalled = host.send("must-not-send", "timeout")
        _, pending = host.send("queued", "haiku")
        self.assertEqual(self.wait_done(stalled["job_id"])["status"], "failed")
        self.assertEqual(self.wait_done(pending["job_id"])["status"], "failed")
        self.assertEqual(host.turns, 1)
        self.assertFalse(host.alive())

    def test_clear_hosted_override_restores_service_model(self):
        self.mon.claude_args = ["--model=haiku"]
        host, first = self.start_host()
        self.wait_done(first)
        # 首轮显式模型已绑定成会话偏好：清掉它之后“默认”才回落到服务参数
        self.mon.preferences.set("fake-session", None)
        _, response = host.send("default", None)
        self.assertEqual(self.wait_done(response["job_id"])["result"], "haiku:default")

    def test_queue_cancel_is_atomic_and_preserves_fifo_models(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def run(cmd, **kwargs):
            calls.append((kwargs['input'], cmd[-1]))
            if kwargs['input'] == 'first':
                entered.set()
                self.assertTrue(release.wait(5))
            if kwargs['input'] == 'third':
                finished.set()
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'ok'}), '')
        with patch.object(core.subprocess, 'run', side_effect=run):
            _, first = self.mon.send_message('existing', 'first', model='opus')
            self.assertTrue(entered.wait(2))
            _, middle = self.mon.send_message('existing', 'middle', model='sonnet')
            _, third = self.mon.send_message('existing', 'third', model='haiku')
            code, snapshot = self.mon.session_jobs('existing')
            self.assertEqual(code, 200)
            self.assertEqual([j['position'] for j in snapshot['queued']], [1, 2])
            self.assertEqual(self.mon.cancel_job('other', middle['job_id'])[0], 404)
            self.assertEqual(self.mon.cancel_job('existing', first['job_id'])[0], 409)
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            self.assertEqual(self.mon.session_jobs('existing')[1]['queued'][0]['position'], 1)
            release.set()
            self.assertTrue(finished.wait(2))
            self.wait_done(third['job_id'])
        self.assertEqual(calls, [('first', '--model=opus'), ('third', '--model=haiku')])

    def test_registered_job_is_visible_but_not_cancellable_and_history_is_bounded(self):
        active = self.mon._new_job('existing', 'unpublished')
        self.assertEqual(self.mon.cancel_job('existing', active['id'])[0], 409)
        item = self.mon.session_jobs('existing')[1]['queued'][0]
        self.assertFalse(item['cancellable'])
        self.assertIsNone(item['position'])
        for i in range(105):
            job = self.mon._new_job('existing', str(i))
            with self.mon.lock:
                self.mon._terminal_job_locked(job, 'done')
                self.mon._terminal_job_locked(job, 'failed')
        self.assertIn(active['id'], self.mon.jobs)
        self.assertEqual(len(self.mon.jobs), 101)
        self.assertEqual(len(self.mon.session_jobs('existing')[1]['recent']), 20)
        copy = self.mon.job_snapshot(active['id'])
        copy['status'] = 'corrupted'
        self.assertEqual(active['status'], 'queued')
        self.assertNotIn('_owner', copy)

    def _host_with_fake_stdin(self, host):
        """启动发送线程但不接真实进程；返回 (sender, written, stop)。"""
        written = []
        def write(obj):
            written.append(obj)

        patchers = [patch.object(host, "_control", return_value={}),
                    patch.object(host, "_write", side_effect=write)]
        for p in patchers:
            p.start()
        sender = threading.Thread(target=host._send_loop, daemon=True)
        sender.start()

        def stop():
            with host.ready:
                host.stopping = True
                host.ready.notify_all()
            sender.join(2)
            for p in patchers:
                p.stop()
        return sender, written, stop

    def test_host_delivers_followup_without_waiting_for_turn_end(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        events = []
        host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
        sender, written, stop = self._host_with_fake_stdin(host)
        try:
            _, first = host.send('first', None)
            _, second = host.send('second', None)
            with host.ready:
                self.assertTrue(host.ready.wait_for(
                    lambda: self.mon.jobs[second['job_id']].get('_written'), timeout=2))
            self.assertEqual(
                sum(1 for w in written if w.get('type') == 'user'), 2,
                '两条消息都应立即写入 stdin，而不是等上一条结束')
            self.assertEqual(self.mon.jobs[second['job_id']]['status'], 'queued')
            cu1 = self.mon.jobs[first['job_id']]['command_uuid']
            cu2 = self.mon.jobs[second['job_id']]['command_uuid']
            host._on_lifecycle({'command_uuid': cu1, 'state': 'started'})
            host._on_lifecycle({'command_uuid': cu2, 'state': 'started'})   # 工具轮之间被吸收
            host._on_result({'result': 'answer', 'session_id': 'fake-session',
                             'user_message_uuids': [cu1, cu2]})
            host._on_lifecycle({'command_uuid': cu1, 'state': 'completed'})
            host._on_lifecycle({'command_uuid': cu2, 'state': 'completed'})
        finally:
            stop()
        self.assertEqual(self.mon.jobs[first['job_id']]['status'], 'done')
        self.assertEqual(self.mon.jobs[second['job_id']]['status'], 'done')
        self.assertEqual([e for e in events if e[0] == 'hosted_turn_done'].__len__(), 1,
                         '同一回合吸收多条消息只应通知一次')
        self.assertEqual(host.turns, 1)

    def test_result_without_uuid_finishes_queued_jobs_in_order(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        host._emit_session_event = lambda kind, data, transient=False: None
        _, first = host.send('one', None)
        _, second = host.send('two', None)
        first_job = self.mon.jobs[first['job_id']]
        second_job = self.mon.jobs[second['job_id']]
        with host.ready:
            for _, job, _ in host.pending:
                job['_claimed'] = True
                job['_written'] = True
            host.current = first_job
            first_job['status'] = 'running'
        # 极旧 CLI：result 不带 uuid；两轮结果应按提交顺序分别落位
        host._on_result({'result': 'r1'})
        self.assertTrue(first_job['_result_seen'])
        self.assertFalse(second_job.get('_result_seen'))
        host._finish_job(first_job, 'completed', notify=True)
        host._on_result({'result': 'r2'})
        self.assertTrue(second_job['_result_seen'])
        self.assertEqual(second_job['result'], 'r2')

    def test_host_cancel_delivered_queued_job_uses_control_request(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        sender, written, stop = self._host_with_fake_stdin(host)
        try:
            _, first = host.send('first', None)
            _, second = host.send('second', None)
            with host.ready:
                self.assertTrue(host.ready.wait_for(
                    lambda: self.mon.jobs[second['job_id']].get('_written'), timeout=2))
                self.assertEqual(sum(1 for w in written if w.get('type') == 'user'), 2)
                cu2 = self.mon.jobs[second['job_id']]['command_uuid']
            with patch.object(host, '_control', return_value={'cancelled': False}):
                self.assertEqual(self.mon.cancel_job('existing', second['job_id'])[0], 409)
            with patch.object(host, '_control', return_value={'cancelled': True}) as control:
                code, summary = self.mon.cancel_job('existing', second['job_id'])
            self.assertEqual(code, 200)
            self.assertEqual(summary['status'], 'cancelled')
            control.assert_called_once_with('cancel_async_message', timeout=10, message_uuid=cu2)
            self.assertIs(host.current, self.mon.jobs[first['job_id']])
            events = []
            host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
            host._on_lifecycle({'command_uuid': cu2, 'state': 'cancelled'})
            self.assertFalse([e for e in events if e[0] == 'hosted_foreign_turn'],
                             '本地取消的消息不应再被当成外部回合')
        finally:
            stop()

    def test_turn_preempted_is_reported_as_superseded_not_failed(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        events = []
        host._emit_session_event = lambda kind, data, transient=False: events.append((kind, data))
        _, first = host.send('first', None)
        job = self.mon.jobs[first['job_id']]
        with host.ready:
            host.current = job
            job['status'] = 'running'
        host._on_turn_preempted({'preempted_message_uuids': [job['command_uuid']],
                                 'preempted_by_uuid': 'follow-up'})
        host._on_lifecycle({'command_uuid': job['command_uuid'], 'state': 'cancelled'})
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['result'], '已被后续消息接管')
        done = [e for e in events if e[0] == 'hosted_turn_done']
        self.assertEqual(done[0][1]['status'], 'done')

    def test_host_cancel_does_not_finish_current_turn_or_clear_stream(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status = 'running'
        _, first = host.send('first', 'opus')
        _, middle = host.send('middle', 'sonnet')
        _, third = host.send('third', 'haiku')
        with host.ready:
            _, current, _ = host.pending.popleft()
            host.current = current
            current['status'] = 'running'
            host.stream_job, host.stream_text = current, 'partial'
        with patch.object(host, '_write') as write:
            self.assertEqual(self.mon.cancel_job('existing', middle['job_id'])[0], 200)
            write.assert_not_called()
        self.assertIs(host.current, current)
        self.assertEqual(host.stream_text, 'partial')
        self.assertEqual(host.turns, 0)
        self.assertEqual([j['id'] for j in self.mon.session_jobs('existing')[1]['queued']], [third['job_id']])
        host._on_init('corrected')
        self.assertEqual(self.mon.session_jobs('corrected')[0], 200)
        self.assertEqual(self.mon.jobs[middle['job_id']]['session'], 'corrected')

    def test_host_claim_wins_during_model_switch_and_cancel_wins_before_claim(self):
        host = monitor.Hosted(self.mon, str(self.root), 'existing', selected_model='opus')
        host.status = 'running'
        entered, release, written = threading.Event(), threading.Event(), threading.Event()
        def control(subtype, **kwargs):
            if subtype == 'set_model':
                entered.set()
                self.assertTrue(release.wait(5))
        def write(obj):
            written.set()
            with host.ready:
                host.stopping = True
                host.ready.notify_all()
        _, cancelled = host.send('cancel before claim', 'haiku')
        self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
        _, claimed = host.send('claimed', 'sonnet')
        with patch.object(host, '_control', side_effect=control), patch.object(host, '_write', side_effect=write):
            sender = threading.Thread(target=host._send_loop)
            sender.start()
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.mon.cancel_job('existing', claimed['job_id'])[0], 409)
            snapshot = self.mon.session_jobs('existing')[1]
            self.assertEqual(snapshot['running'][0]['id'], claimed['job_id'])
            release.set()
            self.assertTrue(written.wait(2))
            sender.join(2)
            self.assertFalse(sender.is_alive())
        self.assertEqual(self.mon.jobs[cancelled['job_id']]['status'], 'cancelled')
        host._finish_job(self.mon.jobs[claimed['job_id']], 'completed')

    def test_oneshot_claim_wins_and_cancel_releases_queue_capacity(self):
        first_entered, release_first, second_entered, release_second = (threading.Event() for _ in range(4))
        def run(cmd, **kwargs):
            if kwargs['input'] == 'first':
                first_entered.set()
                self.assertTrue(release_first.wait(5))
            elif kwargs['input'] == 'second':
                second_entered.set()
                self.assertTrue(release_second.wait(5))
            return subprocess.CompletedProcess(cmd, 0, '{"result":"ok"}', '')
        with patch.object(core.subprocess, 'run', side_effect=run), patch.object(config, 'REMOTE_QUEUE_LIMIT', 1):
            self.mon.send_message('existing', 'first')
            self.assertTrue(first_entered.wait(2))
            _, cancelled = self.mon.send_message('existing', 'cancel')
            self.assertEqual(self.mon.send_message('existing', 'overflow')[0], 429)
            self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
            _, second = self.mon.send_message('existing', 'second')
            release_first.set()
            self.assertTrue(second_entered.wait(2))
            self.assertEqual(self.mon.cancel_job('existing', second['job_id'])[0], 409)
            release_second.set()
            self.wait_done(second['job_id'])

    def test_host_stop_keeps_cancelled_and_old_host_owner_history(self):
        from unittest.mock import Mock
        old = monitor.Hosted(self.mon, str(self.root), 'existing')
        old.status = 'running'
        old.proc = Mock()
        _, cancelled = old.send('cancel', 'opus')
        self.assertEqual(self.mon.cancel_job('existing', cancelled['job_id'])[0], 200)
        _, queued = old.send('stop', 'haiku')
        old.stop(kill=True)
        self.assertEqual(self.mon.jobs[cancelled['job_id']]['status'], 'cancelled')
        self.assertEqual(self.mon.jobs[queued['job_id']]['status'], 'failed')
        replacement = monitor.Hosted(self.mon, str(self.root), 'existing')
        replacement.status = 'running'
        self.mon.hosted_by_sid['existing'] = replacement
        _, response = replacement.send('new owner', 'sonnet')
        self.assertEqual(self.mon.cancel_job('existing', response['job_id'])[0], 200)
        history = self.mon.session_jobs('existing')[1]['recent']
        self.assertEqual({j['id'] for j in history}, {cancelled['job_id'], queued['job_id'], response['job_id']})
        self.assertEqual(len(self.mon.terminal_jobs), 3)

    def test_new_oneshot_result_binds_session_atomically(self):
        completed = subprocess.CompletedProcess([], 0, '{"session_id":"new-id","result":"ok"}', '')
        with patch.object(core.subprocess, 'run', return_value=completed):
            _, response = self.mon.new_session(str(self.root), 'new')
            self.wait_done(response['job_id'])
        snapshot = self.mon.session_jobs('new-id')[1]
        self.assertEqual(snapshot['recent'][0]['id'], response['job_id'])
        self.assertEqual(self.mon.job_snapshot(response['job_id'])['session'], 'new-id')

    def test_oneshot_image_uses_stream_json_without_base64_in_job(self):
        stdout = '\n'.join([
            '{"type":"system","subtype":"init","session_id":"new-id"}',
            '{"type":"assistant","message":{"content":[]}}',
            '{"type":"result","session_id":"new-id","result":"ok"}',
        ])
        completed = subprocess.CompletedProcess([], 0, stdout, '')
        self.mon.claude_args = ['--output-format=json', '--input-format', 'text']
        with patch.object(core.subprocess, 'run', return_value=completed) as run:
            code, response = self.mon.new_session(str(self.root), '看图', images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            self.assertEqual(code, 202)
            job = self.wait_done(response['job_id'])
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--input-format') + 1], 'stream-json')
        self.assertEqual(cmd[cmd.index('--output-format') + 1], 'stream-json')
        self.assertIn('--verbose', cmd)
        self.assertEqual(cmd.count('--input-format'), 1)
        self.assertEqual(cmd.count('--output-format'), 1)
        self.assertNotIn('json', cmd)
        payload = json.loads(run.call_args.kwargs['input'])
        self.assertEqual(payload['message']['content'][0], {'type': 'text', 'text': '看图'})
        self.assertEqual(payload['message']['content'][1]['source']['data'], 'aW1hZ2U=')
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['result'], 'ok')
        self.assertEqual(job['result_session_id'], 'new-id')
        self.assertNotIn('aW1hZ2U=', job['text'])
        self.assertIn('[图片 1 张]', job['text'])

    def test_oneshot_stream_json_requires_result_event(self):
        completed = subprocess.CompletedProcess([], 0, '{"type":"system","subtype":"init"}', '')
        with patch.object(core.subprocess, 'run', return_value=completed):
            _, response = self.mon.new_session(str(self.root), '', images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            job = self.wait_done(response['job_id'])
        self.assertEqual(job['status'], 'failed')
        self.assertIn('result', job['error'])

    def test_hosted_image_message_queues_content_blocks(self):
        from unittest.mock import Mock
        host = monitor.Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', Mock()
        self.mon.hosted_by_sid['existing'] = host
        code, _ = self.mon.send_message('existing', '', images=[{
            'media_type': 'image/png', 'data': 'aW1hZ2U='}])
        self.assertEqual(code, 202)
        content = host.pending[0][0]
        self.assertEqual(len(content), 1)
        self.assertEqual(content[0]['type'], 'image')
        self.assertEqual(content[0]['source']['media_type'], 'image/png')
        self.assertNotIn('aW1hZ2U=', host.pending[0][1]['text'])
        host.status = 'exited'

    def test_accepted_response_carries_masked_text_for_echo(self):
        # 回包带服务端打码后的正文：网页在转录落盘前据此回显，本机草稿不参与展示
        token = "ghp_" + "T" * 36
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")
        with patch.object(core.subprocess, "run", return_value=completed):
            code, response = self.mon.send_message('existing', 'hello ' + token)
            self.assertEqual(code, 202)
            self.assertEqual(response['text'], 'hello <redacted-token>')
            self.wait_done(response['job_id'])
            code, response = self.mon.new_session(str(self.root), '看图 ' + token, images=[{
                'media_type': 'image/png', 'data': 'aW1hZ2U='}])
            self.assertEqual(code, 202)
            self.assertEqual(response['text'], '看图 <redacted-token>')
            self.wait_done(response['job_id'])
        host, _ = self.start_host(text='first')
        code, response = host.send('second ' + token)
        self.assertEqual(code, 202)
        self.assertEqual(response['text'], 'second <redacted-token>')
        self.assertNotIn('aW1hZ2U=', json.dumps(response))
        self.assertNotIn(token, json.dumps(response))

    def test_invalid_image_does_not_create_job(self):
        for image in ({'media_type': 'image/png', 'data': 'not base64!'},
                      {'media_type': [], 'data': 'aW1hZ2U='}):
            with self.subTest(image=image):
                code, response = self.mon.send_message('existing', 'hi', images=[image])
                self.assertEqual(code, 400)
                self.assertEqual(self.mon.jobs, {})

    def test_invalid_model_does_not_create_job(self):
        code, _ = self.mon.send_message("existing", "hi", model=[])
        self.assertEqual(code, 400)
        self.assertEqual(self.mon.jobs, {})

    def start_host_capturing(self, **kwargs):
        captured = []
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **popen_kwargs):
            captured.append(cmd)
            return original([sys.executable, fake] + cmd[1:], **popen_kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), kwargs.pop("resume_id", None),
                                                   "hi", **kwargs)
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        return host, response["job_id"], captured

    def test_hosted_tracks_rate_limit_and_conversation_reset(self):
        host = hosted.Hosted(self.mon, str(self.root))
        host._on_rate_limit({"rate_limit_info": {
            "status": "rejected", "resets_at": 4102444800,
            "rate_limit_type": "five_hour", "utilization": 1.0}})
        self.assertEqual(host.last_rate_limit["status"], "rejected")
        self.assertEqual(host.info()["last_rate_limit"]["resets_at"], 4102444800)
        host.last_rate_limit["resets_at"] = 1
        self.assertIsNone(host.info()["last_rate_limit"])
        host._on_conversation_reset({"new_conversation_id": "new-conv"})
        self.assertEqual(host.last_conversation_reset["new_conversation_id"], "new-conv")
        self.assertEqual(host.info()["last_conversation_reset"]["new_conversation_id"],
                         "new-conv")

    def test_conversation_reset_switches_session_and_mappings(self):
        host = hosted.Hosted(self.mon, str(self.root), resume_id="original")
        host.session_id = "old"
        host.resume_id = "original"
        self.mon.hosted_by_sid["old"] = host
        self.mon.hosted_by_sid["original"] = host
        host._on_conversation_reset({"new_conversation_id": "fresh"})
        self.assertEqual(host.pending_conversation_reset["from"], "old")
        self.assertEqual(host.pending_conversation_reset["resume_from"], "original")
        # 同 session id / 子代理帧不能触发迁移
        host._maybe_switch_after_reset({"session_id": "old"})
        host._maybe_switch_after_reset({"session_id": "new",
                                        "parent_tool_use_id": "tool-1"})
        self.assertEqual(host.session_id, "old")
        self.assertIsNotNone(host.pending_conversation_reset)
        host._maybe_switch_after_reset({"type": "result", "session_id": "new"})
        self.assertEqual(host.session_id, "new")
        self.assertEqual(host.resume_id, "new")
        self.assertIs(self.mon.hosted_by_sid.get("new"), host)
        self.assertIsNone(self.mon.hosted_by_sid.get("old"))
        self.assertIsNone(self.mon.hosted_by_sid.get("original"))
        self.assertIsNone(host.pending_conversation_reset)
        self.assertEqual(host.last_conversation_reset["session_id"], "new")

    def test_terminate_process_closes_and_kills(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            hosted._terminate_process(proc, grace=0.2)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_hosted_effort_spawn_argument(self):
        host, job_id, captured = self.start_host_capturing(resume_id="existing", effort="high")
        self.assertIn("--resume=existing", captured[0])
        self.assertIn("--effort=high", captured[0])
        self.assertEqual(self.mon.efforts.get("existing"), "high")
        self.assertEqual(host.effort, "high")
        self.wait_done(job_id)

    def test_hosted_effort_default_uses_service_args(self):
        _, job_id, captured = self.start_host_capturing(resume_id="existing")
        self.assertFalse(any(a.startswith("--effort") for a in captured[0]))
        self.wait_done(job_id)

    def test_hosted_effort_invalid_rejected(self):
        code, response = self.mon.host_session(str(self.root), "existing", "hi",
                                               effort="ultra")
        self.assertEqual(code, 400)
        self.assertIn("effort", response["error"])
        self.assertIsNone(self.mon.efforts.get("existing"))

    def test_hosted_effort_binds_new_session(self):
        _, job_id, _ = self.start_host_capturing(effort="low")
        self.wait_done(job_id)
        # fake_claude 的 init 携带 fake-session；首轮选择应绑定到该 sid
        self.assertEqual(self.mon.efforts.get("fake-session"), "low")

    def test_set_effort_switches_live_host_and_persists(self):
        host, _, _ = self.start_host_capturing(resume_id="existing")
        code, resp = self.mon.set_effort("existing", "high")
        self.assertEqual(code, 200)
        self.assertEqual(resp, {"effort": "high"})
        self.assertEqual(host.process_effort, "high")
        self.assertEqual(self.mon.efforts.get("existing"), "high")
        # default 清除偏好并回落模型默认
        code, resp = self.mon.set_effort("existing", "default")
        self.assertEqual(code, 200)
        self.assertEqual(resp, {"effort": "default"})
        self.assertIsNone(host.process_effort)
        self.assertIsNone(self.mon.efforts.get("existing"))

    def test_set_effort_invalid_value(self):
        code, resp = self.mon.set_effort("existing", "ultra")
        self.assertEqual(code, 400)
        self.assertIn("effort", resp["error"])

    def test_set_effort_without_host_only_persists(self):
        code, resp = self.mon.set_effort("existing", "medium")
        self.assertEqual(code, 200)
        self.assertEqual(self.mon.efforts.get("existing"), "medium")

    def test_set_effort_control_failure_keeps_preference(self):
        host, _, _ = self.start_host_capturing(resume_id="existing")
        with patch.object(host, "_control",
                          side_effect=RuntimeError("控制请求失败: apply_flag_settings")):
            code, resp = self.mon.set_effort("existing", "low")
        self.assertEqual(code, 200)
        self.assertTrue(resp["warning"])
        self.assertEqual(self.mon.efforts.get("existing"), "low")

    def test_hosted_captures_applied_settings_and_init_model(self):
        host, job_id, _ = self.start_host_capturing(resume_id="existing")
        self.wait_done(job_id)
        deadline = time.time() + 3
        while (host.applied_model != "fake-default-model"
               or not host.applied_effort_known
               or host.applied_effort != "medium"
               or host.init_model != "fake-default-model") and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.applied_model, "fake-default-model")
        self.assertTrue(host.applied_effort_known)
        self.assertEqual(host.applied_effort, "medium")
        self.assertEqual(host.init_model, "fake-default-model")
        code, _ = self.mon.set_effort("existing", "high")
        self.assertEqual(code, 200)
        deadline = time.time() + 3
        while host.applied_effort != "high" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.applied_effort, "high")

    def test_refresh_applied_settings_keeps_only_applied_and_rejects_stale(self):
        host = hosted.Hosted(self.mon, str(self.root))
        with patch.object(host, "_control", return_value={
                "applied": {"model": "m1", "effort": "high"},
                "sources": [{"settings": {"token": "secret-value"}}]}):
            host.refresh_applied_settings()
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        self.assertTrue(host.applied_effort_known)
        self.assertNotIn("secret-value", repr(vars(host)))
        host._settings_seq = 2
        with patch.object(host, "_control", return_value={
                "applied": {"model": "stale", "effort": "low"}}):
            host.refresh_applied_settings(_seq=1)
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        output = io.StringIO()
        with patch("sys.stdout", output), patch.object(host, "_control", return_value={
                "sources": [{"settings": {"token": "secret-value"}}]}):
            host.refresh_applied_settings()
        self.assertNotIn("secret-value", output.getvalue())
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")
        with patch.object(host, "_control", return_value=["not-a-dict"]):
            host.refresh_applied_settings()
        self.assertEqual(host.applied_model, "m1")
        self.assertEqual(host.applied_effort, "high")

    def test_settings_refresh_failure_is_swallowed(self):
        host = hosted.Hosted(self.mon, str(self.root))
        with patch.object(host, "_control", side_effect=TimeoutError("timeout")):
            host._schedule_settings_refresh()
            time.sleep(0.05)
        self.assertIsNone(host.applied_model)
        self.assertFalse(host.applied_effort_known)

    def test_settings_refresh_is_async_and_old_cli_does_not_delay_first_turn(self):
        host = hosted.Hosted(self.mon, str(self.root))
        entered, release = threading.Event(), threading.Event()
        def slow_control(subtype, timeout=None, **params):
            entered.set()
            release.wait(2)
            return {"applied": {"model": "m2", "effort": "low"}}
        with patch.object(host, "_control", side_effect=slow_control):
            started = time.time()
            host._schedule_settings_refresh()
            self.assertLess(time.time() - started, 0.5)
            self.assertTrue(entered.wait(0.5))
            release.set()
            deadline = time.time() + 2
            while host.applied_model != "m2" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(host.applied_model, "m2")
            self.assertEqual(host.applied_effort, "low")
        for mode in ("ignore", "error"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"FAKE_GET_SETTINGS": mode}):
                started = time.time()
                host, job_id, _ = self.start_host_capturing(resume_id="existing")
                job = self.wait_done(job_id)
                self.assertEqual(job["status"], "done")
                self.assertLess(time.time() - started, 3)
                self.assertIsNone(host.applied_model)
                host.stop(kill=True)
                if host.proc:
                    host.proc.wait(timeout=5)

    def test_settings_refresh_coalesces_inflight_requests(self):
        host = hosted.Hosted(self.mon, str(self.root))
        entered, release = threading.Event(), threading.Event()
        calls = []
        def control(subtype, timeout=None, **params):
            calls.append(subtype)
            if len(calls) == 1:
                entered.set()
                release.wait(2)
                return {"applied": {"model": "m1", "effort": "low"}}
            return {"applied": {"model": "m2", "effort": "high"}}
        with patch.object(host, "_control", side_effect=control):
            host._schedule_settings_refresh()
            self.assertTrue(entered.wait(0.5))
            host._schedule_settings_refresh()
            host._schedule_settings_refresh()
            time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            release.set()
            deadline = time.time() + 2
            while host.applied_model != "m2" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(calls), 2)
            self.assertEqual(host.applied_model, "m2")
            self.assertEqual(host.applied_effort, "high")

    def test_hosted_commands_from_init(self):
        host, job_id = self.start_host()
        self.wait_done(job_id)
        deadline = time.time() + 2
        while not host.commands and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.commands, ["compact", "fast", "model", "review"])

    def test_set_fast_requires_live_host(self):
        code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 409)
        self.assertIn("托管", resp["error"])

    def test_set_fast_roundtrip_tracks_state(self):
        host, job_id, _ = self.start_host_capturing(resume_id="existing")
        self.wait_done(job_id)
        # 首轮 init 未 opt-in：CLI 上报 off + sdk_opt_in_required
        deadline = time.time() + 2
        while host.fast_mode_reason is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(host.fast_mode_state, "off")
        self.assertEqual(host.fast_mode_reason, "sdk_opt_in_required")
        # 开启：先 opt-in 再发 /fast on，fake 的 result 带 fast_mode_state=on
        code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 202)
        self.assertTrue(host.fast_mode)
        job = self.wait_done(resp["job_id"])
        self.assertIn("Fast mode ON", job["result"])
        self.assertEqual(host.fast_mode_state, "on")
        self.assertIsNone(host.fast_mode_reason)
        # 关闭：/fast off 清 opt-in，fake 下一回合 init 回到 sdk_opt_in_required
        code, resp = self.mon.set_fast("existing", False)
        self.assertEqual(code, 202)
        self.assertFalse(host.fast_mode)
        job = self.wait_done(resp["job_id"])
        self.assertIn("Fast mode OFF", job["result"])

    def test_set_fast_control_failure_returns_409(self):
        host, _, _ = self.start_host_capturing(resume_id="existing")
        with patch.object(host, "_control",
                          side_effect=RuntimeError("控制请求失败: apply_flag_settings")):
            code, resp = self.mon.set_fast("existing", True)
        self.assertEqual(code, 409)
        self.assertIn("opt-in", resp["error"])
        self.assertIsNone(host.fast_mode)

    def test_set_fast_interrupted_before_execution_rolls_back(self):
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))
        def popen(cmd, **kw):
            return original([sys.executable, fake] + cmd[1:], **kw)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(str(self.root), None, "interrupt-me")
        self.assertEqual(code, 202)
        host = self.mon.hosted[response["hosted_id"]]
        self.hosts.append(host)
        # 用控制响应作屏障：先确认首条已写入，再等命令行处理完它的 init / started。
        with host.ready:
            self.assertTrue(host.ready.wait_for(
                lambda: self.mon.jobs[response['job_id']].get('_written'), timeout=2))
        host._control('apply_flag_settings', settings={})
        code, resp = self.mon.set_fast("fake-session", True)
        self.assertEqual(code, 202)
        self.assertTrue(host.fast_mode)
        # 首轮还在执行，此时中断会清掉排队的 /fast on
        code, _ = host.interrupt()
        self.assertEqual(code, 200)
        self.assertIsNone(host.fast_mode, "命令未执行应回滚到切换前的值")

    def test_finish_job_settles_fast_intent_by_outcome(self):
        host = hosted.Hosted(self.mon, str(self.root), 'existing')
        host.status, host.proc = 'running', object()

        def run(on, result, state='completed', **extra):
            with patch.object(host, '_control', return_value={}):
                code, resp = host.set_fast(on) if on is not None else host.send('hello')
            self.assertEqual(code, 202)
            with host.ready:
                job = self.mon.jobs[resp['job_id']]
                job.update(result=result, **extra)
            host._finish_job(job, state)

        run(True, 'Fast mode ON · model set to Opus')
        self.assertIs(host.fast_mode, True)
        run(False, 'Fast mode unavailable: ...')
        self.assertIs(host.fast_mode, True)
        run(None, 'hello', 'cancelled')
        self.assertIs(host.fast_mode, True)
        run(False, 'Fast mode OFF')
        self.assertIs(host.fast_mode, False)
        run(True, None, _preempted=True)
        self.assertIs(host.fast_mode, False)
        run(True, None, 'cancelled')
        self.assertIs(host.fast_mode, False)

    def test_update_fast_mode_ignores_and_validates(self):
        host = hosted.Hosted(self.mon, str(self.root))
        events = []
        host._emit_session_event = lambda kind, data: events.append(kind)
        # 不带字段的帧（assistant 等）不产生状态
        host._update_fast_mode({"type": "assistant"})
        self.assertIsNone(host.fast_mode_state)
        # 未知 state 归 None，reason 原样保留（开放集合）；每次变化各发一次事件
        host._update_fast_mode({"fast_mode_state": "warp", "fast_mode_disabled_reason": "brand_new"})
        self.assertIsNone(host.fast_mode_state)
        self.assertEqual(host.fast_mode_reason, "brand_new")
        host._update_fast_mode({"fast_mode_state": "off"})
        self.assertEqual(events, ["hosted_fast_mode", "hosted_fast_mode"])
        # 收敛到稳定值后，重复帧不重发事件
        host._update_fast_mode({"fast_mode_state": "off"})
        self.assertEqual(len(events), 2)
        # info() 投影
        info = host.info()
        self.assertEqual(info["fast_mode_state"], "off")
        self.assertIsNone(info["fast_mode_reason"])
        self.assertIsNone(info["fast_mode"])

    def test_hosted_stream_parts_reach_sse(self):
        # 托管进程的 thinking / tool_use 预览通过 transient SSE 进入网页
        sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        sess.cwd = str(self.root)
        self.mon.sessions[str(sess.path)] = sess
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        host, job_id = self.start_host(text="stream-parts")
        self.wait_done(job_id)
        events, deadline = [], time.time() + 3
        while time.time() < deadline:
            while True:
                try:
                    events.append(q.get_nowait())
                except queue.Empty:
                    break
            if any(e["type"] == "hosted_turn_done" for e in events):
                break
            time.sleep(0.02)
        self.mon.subscribers.remove(q)

        parts = [e["data"] for e in events if e["type"] == "stream_part"]
        thinking_done = [p for p in parts
                         if p["kind"] == "thinking" and p["phase"] == "done"]
        tool_done = [p for p in parts
                     if p["kind"] == "tool" and p["phase"] == "done"]
        self.assertTrue(thinking_done, "缺少 thinking 完成事件")
        self.assertEqual(thinking_done[0]["text"], "想一想")
        self.assertTrue(tool_done, "缺少 tool 完成事件")
        self.assertEqual(tool_done[0]["input"], {"command": "echo hi"})
        self.assertTrue(any(e["type"] == "hosted_turn_done" for e in events))
        self.assertEqual(host.stream_blocks, {}, "回合结束后预览块应清空")

    # ---------- Task 5：一次性与新会话按 profile 启动 ----------

    def test_one_shot_send_uses_project_default_profile_and_cleans_temp(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.project_cc.set(str(self.root), profile="glm")
        self.mon.claude_args = ["--model", "arg-model", "--verbose"]
        patch_data = {"env": {"ANTHROPIC_MODEL": "m-glm",
                              "ANTHROPIC_AUTH_TOKEN": "secret-token-abc"},
                      "effortLevel": "high"}
        seen = {}
        completed = subprocess.CompletedProcess([], 0, json.dumps({"result": "ok"}), "")

        def run(cmd, **kwargs):
            settings = cmd[cmd.index("--settings") + 1]
            seen["cmd"] = cmd
            seen["settings_path"] = settings
            seen["content"] = json.loads(Path(settings).read_text(encoding="utf-8"))
            return completed

        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data), \
                patch.object(core.subprocess, "run", side_effect=run):
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")
        cmd = seen["cmd"]
        self.assertEqual(cmd.count("--settings"), 1)
        self.assertIn("--model=m-glm", cmd)
        self.assertNotIn("--model=arg-model", cmd)
        self.assertEqual(seen["content"]["env"]["ANTHROPIC_AUTH_TOKEN"],
                         "secret-token-abc")
        self.assertEqual(seen["content"]["effortLevel"], "high")
        self.assertFalse(Path(seen["settings_path"]).exists())
        self.assertNotIn("secret-token-abc", json.dumps(job))

    def test_one_shot_send_timeout_or_failure_still_removes_temp_settings(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.project_cc.set(str(self.root), profile="glm")
        token = "secret-timeout-token"
        seen = {}

        def timeout_run(cmd, **kwargs):
            seen["settings_path"] = cmd[cmd.index("--settings") + 1]
            raise subprocess.TimeoutExpired(cmd, 5)

        with patch.object(cc, "load_env_settings", create=True, return_value={
                "env": {"ANTHROPIC_AUTH_TOKEN": token}}), \
                patch.object(core.subprocess, "run", side_effect=timeout_run):
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("超时", job["error"])
        self.assertNotIn(token, job["error"])
        self.assertFalse(Path(seen["settings_path"]).exists())

        seen.clear()

        def missing_run(cmd, **kwargs):
            seen["settings_path"] = cmd[cmd.index("--settings") + 1]
            raise FileNotFoundError()

        with patch.object(cc, "load_env_settings", create=True, return_value={
                "env": {"ANTHROPIC_AUTH_TOKEN": token}}), \
                patch.object(core.subprocess, "run", side_effect=missing_run):
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertNotIn(token, job["error"])
        self.assertFalse(Path(seen["settings_path"]).exists())

    def test_one_shot_send_missing_profile_fails_without_secret_and_no_fallback(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.project_cc.set(str(self.root), profile="glm")
        error = SwitchError(400, "cc-switch profile 不存在或不可用：glm")
        with patch.object(cc, "load_env_settings", create=True, side_effect=error), \
                patch.object(core.subprocess, "run") as run:
            code, response = self.mon.send_message("existing", "hello")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("cc-switch profile 不存在或不可用", job["error"])
        run.assert_not_called()
        env_dir = config.CLAUDE_DIR / "claude-sessions" / "cc-switch-env"
        self.assertFalse(env_dir.exists() and any(env_dir.iterdir()))

    def test_new_session_explicit_profile_binds_after_sid_but_project_default_does_not(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        patch_data = {"env": {"ANTHROPIC_MODEL": "m-glm",
                              "ANTHROPIC_AUTH_TOKEN": "s3cret"}}
        seen = []
        result = {"session_id": "new-sid", "result": "ok"}

        def run(cmd, **kwargs):
            path = cmd[cmd.index("--settings") + 1]
            seen.append((cmd, path, json.loads(Path(path).read_text(encoding="utf-8"))))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(result), "")

        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data), \
                patch.object(core.subprocess, "run", side_effect=run):
            code, response = self.mon.new_session(str(self.root), "new", profile="glm")
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
            self.assertTrue(self.wait_until(
                lambda: self.mon.profiles.get("new-sid") == "glm"))
        self.assertEqual(job["status"], "done")
        self.assertEqual(self.mon.profiles.get("new-sid"), "glm")
        self.assertIsNone(self.mon.preferences.get("new-sid"))
        cmd, path, content = seen[-1]
        self.assertEqual(cmd.count("--settings"), 1)
        self.assertIn("--model=m-glm", cmd)
        self.assertEqual(content["env"]["ANTHROPIC_AUTH_TOKEN"], "s3cret")
        self.assertFalse(Path(path).exists())
        key = os.path.normcase(str(Path(self.root).resolve()))
        self.assertTrue(self.wait_until(lambda: key not in self.mon.new_cwd_busy))

        # 项目默认 profile：不固化到会话偏好，但启动时仍生效
        self.mon.profiles.set("new-sid", None)
        self.mon.project_cc.set(str(self.root), profile="glm")
        result["session_id"] = "new-sid-2"
        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data), \
                patch.object(core.subprocess, "run", side_effect=run):
            code, response = self.mon.new_session(str(self.root), "new2", profile=None)
            self.assertEqual(code, 202)
            job = self.wait_done(response["job_id"])
            self.assertTrue(self.wait_until(lambda: key not in self.mon.new_cwd_busy))
        self.assertEqual(job["status"], "done")
        self.assertIsNone(self.mon.profiles.get("new-sid-2"))
        cmd, path, _ = seen[-1]
        self.assertIn("--model=m-glm", cmd)
        self.assertFalse(Path(path).exists())

    def test_remote_queue_cancel_and_jobs_still_work_with_profile_tuple(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.project_cc.set(str(self.root), profile="glm")
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake_exec(self, job, cmd, cwd, text, settings_path=None):
            calls.append((job["id"], text))
            if text == "first":
                entered.set()
                release.wait(5)
            if settings_path:
                cc_launch.remove_temp_settings(settings_path)
            with self.lock:
                job["result"] = text
                job["status"] = "done"
                job["finished_at"] = monitor.now_ts()

        with patch.object(cc, "load_env_settings", create=True, return_value={"env": {"X": "1"}}), \
                patch.object(monitor.Monitor, "_exec", fake_exec):
            code, first = self.mon.send_message("existing", "first", model="opus")
            self.assertEqual(code, 202)
            self.assertTrue(entered.wait(2))
            code, second = self.mon.send_message("existing", "second")
            self.assertEqual(code, 202)
            self.assertEqual(second["status"], "queued")
            with self.mon.lock:
                item = self.mon.remote_queues["existing"][0]
            self.assertEqual(len(item), 4)
            self.assertEqual(item[1], "second")
            self.assertEqual(item[3], "glm")
            code, jobs = self.mon.session_jobs("existing")
            self.assertEqual(code, 200)
            self.assertEqual([j["position"] for j in jobs["queued"]], [1])
            self.assertEqual(self.mon.cancel_job("existing", second["job_id"])[0], 200)
            release.set()
            self.assertEqual(self.wait_done(first["job_id"])["status"], "done")
        self.assertEqual(calls, [(first["job_id"], "first")])
        with self.mon.lock:
            self.assertNotIn("existing", self.mon.remote_queues)
            self.assertNotIn("existing", self.mon.busy)

    # ---------- Task 6：托管 profile 启动与配置切换失效 ----------

    def _start_host_with_capture(self, **kwargs):
        captured = []
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **popen_kwargs):
            entry = {"cmd": list(cmd)}
            if "--settings" in cmd:
                idx = cmd.index("--settings")
                if idx + 1 < len(cmd):
                    path = cmd[idx + 1]
                    entry["settings_path"] = path
                    try:
                        entry["settings"] = json.loads(
                            Path(path).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        entry["settings"] = None
            captured.append(entry)
            return original([sys.executable, fake] + cmd[1:], **popen_kwargs)

        resume_id = kwargs.pop("resume_id", None)
        text = kwargs.pop("text", "hi")
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, response = self.mon.host_session(
                str(self.root), resume_id, text, **kwargs)
        host = self.mon.hosted.get(response.get("hosted_id")) if code == 202 else None
        if host is not None:
            self.hosts.append(host)
        return code, response, captured, host

    def test_hosted_start_with_profile_passes_single_settings_with_hook_and_cleans_on_exit(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.http_port = 8765
        self.mon.hook_token = "hook-token"
        patch_data = {"env": {"ANTHROPIC_MODEL": "m-glm",
                              "ANTHROPIC_AUTH_TOKEN": "hosted-secret"},
                      "effortLevel": "high"}
        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data):
            code, response, captured, host = self._start_host_with_capture(profile="glm")
        self.assertEqual(code, 202)
        entry = captured[0]
        cmd = entry["cmd"]
        self.assertEqual(cmd.count("--settings"), 1)
        path = Path(entry["settings_path"])
        self.assertTrue(path.exists())
        settings = entry["settings"]
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "hosted-secret")
        rules = settings["hooks"]["PreToolUse"]
        self.assertTrue(any("monitor.py" in str(hook.get("command"))
                            for rule in rules for hook in (rule.get("hooks") or [])))
        self.assertEqual(host.profile, "glm")
        self.assertEqual(host.selected_profile, "glm")
        self.assertEqual(host.info()["profile"], "glm")
        job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")
        host._cleanup_env_settings()
        self.assertFalse(path.exists())
        self.assertIsNone(host.env_settings_path)
        host.stop(kill=True)
        if host.proc:
            host.proc.wait(timeout=5)

        # 进程退出（_read_out 收尾）同样删除临时 settings
        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data):
            code, response, captured2, host2 = self._start_host_with_capture(
                resume_id="existing", profile="glm")
        self.assertEqual(code, 202)
        path2 = Path(captured2[0]["settings_path"])
        self.assertTrue(path2.exists())
        self.wait_done(response["job_id"])
        host2.stop(kill=True)
        self.assertTrue(self.wait_until(
            lambda: host2.status == "exited" and not path2.exists()))

        # Popen 失败时也要清理临时 settings
        env_dir = config.CLAUDE_DIR / "claude-sessions" / "cc-switch-env"
        before = set(env_dir.iterdir()) if env_dir.exists() else set()
        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data), \
                patch.object(hosted.subprocess, "Popen", side_effect=OSError("boom")):
            code, response = self.mon.host_session(
                str(self.root), None, "hi", profile="glm")
        self.assertEqual(code, 500)
        after = set(env_dir.iterdir()) if env_dir.exists() else set()
        self.assertEqual(after, before)

    def test_hosted_start_merges_user_settings_arg_and_strips_it(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.claude_args = ["--settings", '{"env": {"X": "user"}}',
                                "--model", "arg"]
        patch_data = {"env": {"ANTHROPIC_MODEL": "m-glm",
                              "ANTHROPIC_AUTH_TOKEN": "tok"},
                      "effortLevel": "high"}
        with patch.object(cc, "load_env_settings", create=True, return_value=patch_data):
            code, response, captured, host = self._start_host_with_capture(
                profile="glm")
        self.assertEqual(code, 202)
        cmd = captured[0]["cmd"]
        self.assertEqual(cmd.count("--settings"), 1)
        self.assertNotIn('{"env": {"X": "user"}}', cmd)
        settings = captured[0]["settings"]
        self.assertEqual(settings["env"]["X"], "user")
        self.assertEqual(settings["env"]["ANTHROPIC_MODEL"], "m-glm")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "tok")
        self.assertEqual(settings["effortLevel"], "high")
        self.assertIn("--model=m-glm", cmd)
        self.assertNotIn("--model=arg", cmd)
        self.wait_done(response["job_id"])

    def test_hosted_model_and_effort_default_follow_project_then_profile_then_args(self):
        self.mon.claude_args = ["--model", "arg-model", "--effort", "max"]
        host = hosted.Hosted(self.mon, str(self.root), "existing",
                             profile_default_model="p-model",
                             profile_effort="high")
        self.assertEqual(host.default_model(), "p-model")
        self.mon.project_cc.set(str(self.root), model="project-model")
        self.assertEqual(host.default_model(), "project-model")
        self.mon.project_cc.set(str(self.root), model=None)
        self.assertEqual(host.default_model(), "p-model")
        host.profile_default_model = None
        self.assertEqual(host.default_model(), "arg-model")
        self.mon.preferences.set("existing", "session-model")
        self.assertEqual(host.default_model(), "session-model")
        self.mon.preferences.set("existing", None)

        self.assertEqual(host.default_effort(), "high")
        host.effort = "low"
        self.assertEqual(host.default_effort(), "low")
        host.effort = None
        host.profile_effort = None
        self.assertEqual(host.default_effort(), "max")

        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.claude_args = ["--model", "arg-model", "--effort", "max"]
        self.mon.profiles.set("existing", "glm")
        with patch.object(cc, "load_env_settings", create=True, return_value={
                "model": "m-glm", "effortLevel": "high"}):
            code, response, captured, h2 = self._start_host_with_capture(
                resume_id="existing")
        self.assertEqual(code, 202)
        cmd = captured[0]["cmd"]
        self.assertIn("--model=m-glm", cmd)
        self.assertIn("--effort=high", cmd)
        self.assertNotIn("--model=arg-model", cmd)
        self.assertNotIn("--effort=max", cmd)
        self.wait_done(response["job_id"])
        with patch.object(h2, "_control") as control, \
                patch.object(h2, "_schedule_settings_refresh"):
            h2.set_effort(None)
        control.assert_called_once_with("apply_flag_settings",
                                        settings={"effortLevel": "high"})
        self.assertIsNone(h2.effort)
        self.assertEqual(h2.process_effort, "high")

    def test_hosted_send_switches_to_new_project_default_model_without_rehost(self):
        code, response, captured, host = self._start_host_with_capture(
            resume_id="existing", text="first")
        self.assertEqual(code, 202)
        self.wait_done(response["job_id"])
        self.assertFalse(host.needs_rehost)
        self.mon.project_cc.set(str(self.root), model="new-model")
        code, response = self.mon.send_message("existing", "second")
        self.assertEqual(code, 202)
        job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"], "new-model:second")
        self.assertEqual(host.process_model, "new-model")
        self.assertFalse(host.needs_rehost)

    def test_set_session_profile_busy_409_idle_marks_rehost_and_clears_model(self):
        cc, _ = self._use_temp_cc_switch(("glm", "other"))
        self.mon.preferences.set("existing", "model-x")
        host = monitor.Hosted(self.mon, str(self.root), "existing")
        host.status = "running"
        host.proc = object()
        host.current = {"id": "job-1"}
        self.mon.hosted_by_sid["existing"] = host
        code, resp = self.mon.set_session_profile("existing", "glm")
        self.assertEqual(code, 409)
        self.assertIn("正在执行或排队", resp["error"])
        self.assertIsNone(self.mon.profiles.get("existing"))
        self.assertEqual(self.mon.preferences.get("existing"), "model-x")
        self.assertFalse(host.needs_rehost)
        host.current = None
        code, resp = self.mon.set_session_profile("existing", "glm")
        self.assertEqual(code, 200)
        self.assertEqual(resp["selected_profile"], "glm")
        self.assertEqual(resp["effective_profile"], "glm")
        self.assertIsNone(resp["selected_model"])
        self.assertTrue(resp["needs_rehost"])
        self.assertEqual(self.mon.profiles.get("existing"), "glm")
        self.assertIsNone(self.mon.preferences.get("existing"))
        self.assertTrue(host.needs_rehost)
        code, resp = self.mon.set_session_profile("existing", "other",
                                                  model="explicit")
        self.assertEqual(code, 200)
        self.assertEqual(resp["selected_profile"], "other")
        self.assertEqual(resp["selected_model"], "explicit")
        self.assertEqual(resp["effective_model"], "explicit")
        self.assertEqual(self.mon.profiles.get("existing"), "other")
        self.assertEqual(self.mon.preferences.get("existing"), "explicit")
        code, resp = self.mon.set_session_profile("existing", "other", model=None)
        self.assertEqual(code, 200)
        self.assertIsNone(resp["selected_model"])
        code, resp = self.mon.set_session_profile("existing", "missing")
        self.assertEqual(code, 400)
        self.assertIn("所选 profile 不存在或不可用", resp["error"])
        code, resp = self.mon.set_session_profile("existing", "../x")
        self.assertEqual(code, 400)

    def test_set_project_profile_resets_model_and_marks_dependent_hosted(self):
        cc, _ = self._use_temp_cc_switch(("glm", "other"))
        self.mon.project_cc.set(str(self.root), profile="glm", model="old-model")
        other_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(other_tmp.cleanup)
        other_dir = Path(other_tmp.name)
        other_sess = monitor.Session("other-sid", other_dir / "s.jsonl")
        other_sess.cwd = str(other_dir)
        self.mon.sessions[str(other_sess.path)] = other_sess
        dep = monitor.Hosted(self.mon, str(self.root))
        dep.status, dep.proc, dep.profile = "running", object(), "glm"
        ovr = monitor.Hosted(self.mon, str(self.root), selected_profile="glm")
        ovr.status, ovr.proc, ovr.profile = "running", object(), "glm"
        far = monitor.Hosted(self.mon, str(other_dir))
        far.status, far.proc, far.profile = "running", object(), "glm"
        self.mon.hosted.update({"h-dep": dep, "h-ovr": ovr, "h-far": far})
        code, resp = self.mon.set_project_cc(str(self.root), profile="other")
        self.assertEqual(code, 200)
        self.assertEqual(resp["project_profile"], "other")
        self.assertIsNone(resp["project_model"])
        self.assertEqual(resp["affected_hosted"], 1)
        self.assertTrue(dep.needs_rehost)
        self.assertFalse(ovr.needs_rehost)
        self.assertFalse(far.needs_rehost)
        self.assertEqual(self.mon.project_cc.get(str(self.root)),
                         {"profile": "other", "model": None})
        # 只改模型：不标 needs_rehost，忙碌也允许
        dep.needs_rehost = False
        dep.current = {"id": "j"}
        code, resp = self.mon.set_project_cc(str(self.root), model="m2")
        self.assertEqual(code, 200)
        self.assertEqual(resp["project_profile"], "other")
        self.assertEqual(resp["project_model"], "m2")
        self.assertEqual(resp["affected_hosted"], 0)
        self.assertFalse(dep.needs_rehost)
        # profile 变化时忙碌托管阻止切换且不保存
        code, resp = self.mon.set_project_cc(str(self.root), profile="glm")
        self.assertEqual(code, 409)
        self.assertIn("正在执行或排队", resp["error"])
        self.assertEqual(self.mon.project_cc.get(str(self.root))["profile"],
                         "other")
        dep.current = None
        self.assertEqual(self.mon.set_project_cc(
            str(self.root), profile="missing")[0], 400)
        self.assertEqual(self.mon.set_project_cc(
            str(self.root), profile="../x")[0], 400)
        self.assertEqual(self.mon.set_project_cc(
            str(self.root), model="--bad")[0], 400)
        self.assertEqual(self.mon.set_project_cc(
            str(self.root / "nope"), profile="glm")[0], 400)

    def test_mark_affected_hosted_rules(self):
        a = SimpleNamespace(profile=None, status="running", needs_rehost=False)
        b = SimpleNamespace(profile="glm", status="running", needs_rehost=False)
        c = SimpleNamespace(profile="other", status="running", needs_rehost=False)
        d = SimpleNamespace(profile="glm", status="exited", needs_rehost=False)
        self.mon.hosted.update({"a": a, "b": b, "c": c, "d": d})
        self.assertEqual(self.mon.mark_affected_hosted(), 2)
        self.assertFalse(a.needs_rehost)
        self.assertTrue(b.needs_rehost)
        self.assertTrue(c.needs_rehost)
        self.assertFalse(d.needs_rehost)
        for h in (a, b, c):
            h.needs_rehost = False
        self.assertEqual(self.mon.mark_affected_hosted(all_hosted=True), 3)
        self.assertTrue(a.needs_rehost and b.needs_rehost and c.needs_rehost)
        self.assertFalse(d.needs_rehost)
        for h in (a, b, c):
            h.needs_rehost = False
        self.assertEqual(self.mon.mark_affected_hosted({"glm"}), 1)
        self.assertTrue(b.needs_rehost)
        self.assertFalse(a.needs_rehost or c.needs_rehost)

    def test_hosted_new_session_explicit_profile_binds_after_init(self):
        cc, _ = self._use_temp_cc_switch(("glm", "other"))
        with patch.object(cc, "load_env_settings", create=True, return_value={"env": {"X": "1"}}):
            code, response, captured, host = self._start_host_with_capture(
                profile="glm")
        self.assertEqual(code, 202)
        self.assertEqual(host.selected_profile, "glm")
        self.assertEqual(host.profile, "glm")
        job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertTrue(self.wait_until(
            lambda: self.mon.profiles.get("fake-session") == "glm"))
        host.stop(kill=True)
        if host.proc:
            host.proc.wait(timeout=5)
        self.mon.profiles.set("fake-session", None)
        self.mon.hosted_by_sid.pop("fake-session", None)
        self.mon.project_cc.set(str(self.root), profile="other")
        with patch.object(cc, "load_env_settings", create=True, return_value={"env": {"Y": "2"}}):
            code, response, captured, host2 = self._start_host_with_capture(
                profile=None)
        self.assertEqual(code, 202)
        self.assertIsNone(host2.selected_profile)
        self.assertEqual(host2.profile, "other")
        job = self.wait_done(response["job_id"])
        self.assertEqual(job["status"], "done")
        time.sleep(0.05)
        self.assertIsNone(self.mon.profiles.get("fake-session"))

    def test_host_resume_explicit_profile_saves_override_and_clears_model(self):
        cc, _ = self._use_temp_cc_switch(("glm",))
        self.mon.preferences.set("existing", "old-model")
        with patch.object(cc, "load_env_settings", create=True, return_value={"env": {"X": "1"}}):
            code, response, captured, host = self._start_host_with_capture(
                resume_id="existing", profile="glm")
        self.assertEqual(code, 202)
        self.assertEqual(self.mon.profiles.get("existing"), "glm")
        self.assertIsNone(self.mon.preferences.get("existing"))
        self.assertEqual(host.selected_profile, "glm")
        self.assertEqual(host.profile, "glm")
        self.wait_done(response["job_id"])
        # 缺失 profile：托管直接 400 固定错误，不静默回退
        before = len(self.mon.hosted)
        code, resp = self.mon.host_session(
            str(self.root), None, "hi", profile="missing")
        self.assertEqual(code, 400)
        self.assertIn("所选 profile 不存在或不可用", resp["error"])
        self.assertEqual(len(self.mon.hosted), before)


if __name__ == "__main__":
    unittest.main()
