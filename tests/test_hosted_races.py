"""托管队列的交错顺序：手动送入命令行帧、触发定时器，不依赖延时碰运气。"""
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from claude_sessions import config, hosted, util
from claude_sessions.core import Monitor


class HostedRaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.patch(config, 'CLAUDE_DIR', self.root)
        self.mon = Monitor(600)
        self.host = hosted.Hosted(self.mon, str(self.root), 'sid')
        self.host.status, self.host.proc = 'running', Mock()
        self.host._control = Mock(return_value={})
        self.events = []
        self.host._emit_session_event = lambda kind, data, **kw: self.events.append((kind, data))
        self.timers = []
        self.patch(hosted.threading, 'Timer', lambda _, callback: Mock(start=lambda: self.timers.append(callback)))

    def patch(self, obj, name, value):
        context = patch.object(obj, name, value)
        context.start()
        self.addCleanup(context.stop)

    def send(self, text):
        code, response = self.host.send(text)
        self.assertEqual(code, 202)
        return self.mon.jobs[response['job_id']]

    def lifecycle(self, job, state):
        self.host._on_lifecycle({'command_uuid': job['command_uuid'], 'state': state})

    def start_sender(self):
        sender = threading.Thread(target=self.host._send_loop, daemon=True)
        sender.start()

        def stop():
            with self.host.ready:
                self.host.stopping = True
                self.host.ready.notify_all()
            sender.join(2)
            self.assertFalse(sender.is_alive())
        self.addCleanup(stop)
        return sender

    def test_cancel_removes_unsent_before_first_unlock(self):
        host = self.host
        job = self.send('撤回')
        seen = []

        class ObserveRelease(threading.Condition):
            def __exit__(condition, *args):
                result = super().__exit__(*args)
                if not seen:
                    # 在取消线程首次解锁时模拟发送者抢到锁领取消息。
                    with host.lock:
                        seen.append((host._next_unsent_locked(), job['status']))
                return result

        host.ready = ObserveRelease(host.lock)
        self.assertEqual(host.cancel_queued(job)[0], 200)
        self.assertEqual(seen, [(None, 'cancelled')])
        host._control.assert_not_called()
        self.assertFalse(self.events)

    def test_cancel_retries_only_succeed_for_cancelled_jobs(self):
        job = self.send('撤回')
        for _ in range(2):
            code, result = self.host.cancel_queued(job)
            self.assertEqual((code, result['status'], result['error']), (200, 'cancelled', None))
        done = self.send('已经执行')
        self.host._finish_job(done, 'completed')
        self.assertEqual(self.host.cancel_queued(done)[0], 409)

    def test_interrupt_cannot_overtake_user_after_last_check(self):
        host = self.host
        entered, release, competing = threading.Event(), threading.Event(), threading.Event()
        frames = []
        lock = threading.Lock()

        class ObserveWriteLock:
            def __enter__(self):
                if entered.is_set():
                    competing.set()
                lock.acquire()

            def __exit__(self, *args):
                lock.release()

        def write(frame):
            if frame['type'] == 'user':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('等待测试放行')
            frames.append(frame['type'])

        host._write = write
        host.write_lock = ObserveWriteLock()
        self.send('正在写入')
        self.start_sender()
        self.assertTrue(entered.wait(2))
        result = []
        worker = threading.Thread(target=lambda: result.append(host.interrupt()[0]), daemon=True)
        worker.start()
        try:
            self.assertTrue(competing.wait(2))
            self.assertTrue(host.lock.acquire(timeout=1), '管道阻塞时应能读取状态')
            host.lock.release()
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(result, [200])
        self.assertEqual(frames, ['user', 'control_request'])

    def test_interrupt_before_write_prevents_delivery(self):
        host = self.host
        host._write = Mock()
        entered, release = threading.Event(), threading.Event()

        def control(subtype, **kw):
            if subtype == 'set_model':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('等待测试放行')

        host._control = control
        _, response = host.send('切模型', 'sonnet')
        job = self.mon.jobs[response['job_id']]
        self.start_sender()
        self.assertTrue(entered.wait(2))
        try:
            self.assertEqual(host.interrupt()[0], 200)
        finally:
            release.set()
        with host.ready:
            self.assertTrue(host.ready.wait_for(lambda: job['status'] == 'cancelled', timeout=2))
        self.assertEqual([call.args[0]['type'] for call in host._write.call_args_list], ['control_request'])

    def handoff(self):
        a, b = self.send('A'), self.send('B')
        self.lifecycle(a, 'started')
        self.lifecycle(a, 'completed')
        self.assertIsNone(self.host.current)
        self.assertIsNone(self.mon.turn_ledger.get('sid'))
        self.lifecycle(b, 'started')
        self.host._on_stream_event({'event': {'type': 'content_block_delta',
                                    'delta': {'type': 'text_delta', 'text': 'B 输出'}}})
        return a, b

    def assert_running(self, job):
        self.assertIs(self.host.current, job)
        self.assertIs(self.host.stream_job, job)
        self.assertEqual(self.host.stream_text, 'B 输出')
        self.assertEqual(self.mon.turn_ledger.get('sid')['prompt'], 'B')
        self.assertEqual(self.host.queued_count(), 0)
        self.assertIsNone(job['result'])
        self.assertEqual(job['status'], 'running')

    def test_late_result_and_timer_leave_new_turn_alone(self):
        a, b = self.handoff()
        self.host._on_result({'user_message_uuid': a['command_uuid'], 'result': 'A 回复'})
        self.assertEqual(a['result'], 'A 回复')
        self.assertEqual(a['status'], 'done')
        self.timers[0]()
        self.assert_running(b)
        self.assertEqual(self.host.turns, 1)
        self.assertEqual([d['job'] for k, d in self.events if k == 'hosted_turn_done'], [a['id']])

    def test_old_host_terminal_does_not_remove_replacement_turn(self):
        job = self.send('原进程')
        self.lifecycle(job, 'started')
        replacement = self.mon.turn_ledger.begin('sid', {
            'cwd': str(self.root), 'prompt': '接替进程', 'started_at': 123,
            'approval': 'ask', 'hosted_id': 'replacement'})
        self.lifecycle(job, 'completed')
        self.assertEqual(self.mon.turn_ledger.get('sid'), replacement)

    def test_timer_first_and_unknown_uuid_never_settle_current(self):
        a, b = self.handoff()
        self.timers[0]()
        for old in ({'user_message_uuid': a['command_uuid']}, {'user_message_uuid': '未知'},
                    {'user_message_uuids': ['未知']}, {'user_message_uuids': []}):
            self.host._on_result(dict(old, result='旧回复'))
        self.host._on_turn_preempted({'preempted_message_uuids': [a['command_uuid']]})
        self.assertFalse(b.get('_preempted'))
        self.assertEqual(len(self.timers), 1)
        self.assert_running(b)

    def test_interrupt_after_handoff_leaves_completed_job_alone(self):
        a, b = self.handoff()
        self.assertEqual(self.host.interrupt()[0], 200)
        self.assertIs(self.host.interrupt_target, b)
        self.host._on_result({'result': '无 UUID 的旧版回复'})
        self.assertEqual((a['status'], a['result']), ('done', '无 UUID 的旧版回复'))
        self.lifecycle(b, 'cancelled')
        self.assertEqual(b['status'], 'cancelled')
        self.assertEqual(self.host.turns, 2)

    def test_legacy_absorbed_uuid_finishes_only_its_own_turn(self):
        a, follow, b = self.send('A'), self.send('追发'), self.send('B')
        for job in (a, follow):
            self.lifecycle(job, 'started')
        for job in (a, follow):
            self.lifecycle(job, 'completed')
        self.lifecycle(b, 'running')
        self.host._on_result({'user_message_uuid': follow['command_uuid'], 'result': '合并回复'})
        for timer in self.timers:
            timer()
        self.assertEqual((a['result'], follow['result']), ('合并回复', '合并回复'))
        self.assertEqual(self.host.turns, 1)
        self.assertIs(self.host.current, b)
        self.assertIsNone(b['result'])

    def test_fast_rollback_is_order_independent(self):
        h = self.host
        for on in (True, False, True):
            self.assertEqual(h.set_fast(on)[0], 202)
        self.assertEqual(h.interrupt()[0], 200)
        self.assertIsNone(h.fast_mode)
        _, first = h.set_fast(True)
        _, second = h.set_fast(False)
        h._finish_job(self.mon.jobs[second['job_id']], 'completed')
        h._finish_job(self.mon.jobs[first['job_id']], 'completed')
        self.assertIs(h.fast_mode, False)
        _, first = h.set_fast(False)
        _, second = h.set_fast(True)
        self.assertEqual(h.cancel_queued(self.mon.jobs[first['job_id']])[0], 200)
        self.assertIs(h.fast_mode, True)
        self.assertEqual(h.cancel_queued(self.mon.jobs[second['job_id']])[0], 200)
        self.assertIs(h.fast_mode, False)

    def test_fast_settled_before_enqueue_returns(self):
        def finish(sid):
            if self.host.pending:
                self.host._finish_job(self.host.pending[0][1], 'refused')
        with patch.object(self.mon, 'queue_changed', finish):
            self.assertEqual(self.host.set_fast(True)[0], 202)
        self.assertIsNone(self.host.fast_mode)

    def test_surrogate_rejected_before_job_creation(self):
        self.mon.hosted_by_sid['sid'] = self.host
        with patch.object(hosted.subprocess, 'Popen') as spawn:
            self.assertEqual(self.mon.send_message('sid', '\ud800')[0], 400)
            self.assertEqual(self.mon.new_session(str(self.root), '\udfff')[0], 400)
            self.assertEqual(self.mon.host_session(str(self.root), None, '\ud800')[0], 400)
            spawn.assert_not_called()
        self.assertEqual(self.mon.jobs, {})

    def test_unexpected_sender_exit_rejects_followups(self):
        first, second = self.send('第一条'), self.send('第二条')
        self.host._write = Mock(side_effect=ValueError('编码失败'))
        self.host._send_loop()
        self.assertFalse(self.host.alive())
        self.assertEqual(self.host.send('不再接单')[0], 409)
        self.assertEqual((first['status'], second['status']), ('failed', 'failed'))

    def test_log_falls_back_on_gbk_and_closed_stdout(self):
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding='gbk') as stream:
            with patch.object(util.sys, 'stdout', stream):
                util.safe_log('项目\U00020000')
                self.assertEqual(raw.getvalue().decode('gbk').strip(), '项目\\U00020000')
                stream.close()
                util.safe_log('已关闭')
