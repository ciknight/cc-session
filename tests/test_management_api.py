import io
import json
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import monitor
from session_preferences import PreferenceStoreError
from claude_sessions import config, core, hook, hosted, http_api, system, cc_switch_cli


class ManagementAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / ".claude")
        self.config_patch.start()
        self.mon = monitor.Monitor(600)
        self.sess = monitor.Session("sid-1", self.project / "session.jsonl")
        self.sess.cwd = str(self.project)
        self.sess.model = "actual-model"
        self.mon.sessions[str(self.sess.path)] = self.sess
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), monitor.make_handler(self.mon, 3))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.config_patch.stop()
        self.temp.cleanup()

    def request(self, path, data=None, headers=None):
        body = None if data is None else json.dumps(data).encode()
        req = Request(self.base + path, data=body, headers=headers or {}, method="GET" if data is None else "POST")
        return urlopen(req)

    def snapshot_data(self, sid=None):
        response = urlopen(self.base + '/events' + ('?session=' + sid if sid else ''), timeout=5)
        try:
            while True:
                line = response.readline().decode()
                if line.startswith('data:'):
                    return json.loads(line[5:])['data']
        finally:
            response.close()

    def snapshot(self, sid=None):
        data = self.snapshot_data(sid)
        return [data['session']] if sid else data['sessions']

    def test_metadata_is_consistent_across_http_and_sse_and_preserves_transcript(self):
        self._write_transcript(1)
        original = self.sess.path.read_bytes()
        self.mon.first_scan_done = True
        events = queue.Queue()
        self.mon.subscribers.append(events)
        headers = {'Content-Type': 'application/json'}
        result = json.load(self.request('/sessions/sid-1/metadata',
            {'alias': '  自定义  ', 'pinned': True, 'archived': True}, headers))
        fields = {'alias': '自定义', 'pinned': True, 'archived': True, 'metadata_revision': 1}
        self.assertEqual(result, {'id': 'sid-1', **fields})
        for item in (json.load(self.request('/sessions'))[0],
                     json.load(self.request('/sessions?full=1'))[0],
                     json.load(self.request('/sessions/sid-1')),
                     self.snapshot()[0], self.snapshot('sid-1')[0]):
            self.assertEqual({k: item[k] for k in fields}, fields)
        self.assertEqual(events.get_nowait()['type'], 'session_metadata_changed')
        self.assertEqual(self.sess.path.read_bytes(), original)
        self.assertEqual(json.load(self.request('/sessions/sid-1/messages'))['total'], 1)

    def _secret_fixture(self, project, ident, text, *, directory=None):
        path = config.CLAUDE_DIR / 'projects' / (directory or project.name) / (ident + '.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'cwd': str(project), 'type': 'user',
                                    'message': {'content': text}}) + '\n', encoding='utf-8')
        sess = monitor.Session(ident, path)
        sess.cwd = str(project)
        stamp = path.stat()
        sess.file_stamp = (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_size)
        self.mon.sessions[str(path)] = sess
        return path, sess

    def test_browser_choice_preview_masks_labels_and_index_resolves_original_answer(self):
        from claude_sessions.interactions import Interaction

        value = 'ghp_' + 'U' * 36
        question = {'question': '检查 ' + value, 'options': [
            {'label': '选择 ' + value, 'description': value}]}
        inter = Interaction('choice-masked', None, {'tool_name': 'AskUserQuestion',
                            'input': {'questions': [question]}}, session_id='sid-1',
                            kind='choice', questions=[question])
        self.mon.interactions[inter.id] = inter
        response = json.load(self.request('/interactions'))
        self.assertNotIn(value, str(response))
        public = response['interactions'][0]
        self.assertTrue(public['answers_indexed'])
        self.assertEqual(public['questions'][0]['options'][0]['label'], '选择 <redacted-token>')
        self.assertNotIn('tool_input', public)
        with self.request('/interactions/' + inter.id + '/respond',
                          {'behavior': 'allow', 'answers_indexed': [{'options': [0]}]},
                          {'Content-Type': 'application/json'}) as reply:
            self.assertNotIn(value, reply.read().decode())
        self.assertEqual(inter.answers, {question['question']: question['options'][0]['label']})
        self.assertIs(inter.tool_input['questions'][0], question)

    def test_project_secret_scan_is_bounded_read_only_and_never_returns_secret(self):
        self.mon.sessions.pop(str(self.sess.path))
        value = 'ghp_' + 'U' * 36
        ident = '12345678-1234-1234-1234-123456789abc'
        path, _ = self._secret_fixture(self.project, ident, value)
        foreign, _ = self._secret_fixture(self.root / 'project-other',
                                          '12345678-1234-1234-1234-123456789acd', value)
        before = (path.read_bytes(), foreign.read_bytes())
        with self.request('/projects/secret-scan', {'project': str(self.project)},
                          {'Content-Type': 'application/json'}) as response:
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            body = response.read().decode()
        self.assertNotIn(value, body)
        report = json.loads(body)
        self.assertEqual(report['scanned'], 1)
        self.assertEqual(report['skipped'], 0)
        self.assertFalse(report['incomplete'])
        finding, = report['findings']
        self.assertEqual({k: finding[k] for k in
                          ('sid', 'line', 'rule', 'count', 'editable_count', 'linkable')},
                         {'sid': ident, 'line': 1, 'rule': 'github-token', 'count': 1,
                          'editable_count': 1, 'linkable': True})
        self.assertIsInstance(finding['version'], str)
        self.assertEqual(len(finding['version']), 64)
        self.assertEqual(len(finding['details']), 1)
        detail = finding['details'][0]
        self.assertEqual(set(detail), {'location', 'length', 'editable', 'snippet'})
        self.assertEqual(detail['length'], len(value))
        self.assertTrue(detail['editable'])
        self.assertIn('<redacted-token>', detail['snippet'])
        self.assertEqual((path.read_bytes(), foreign.read_bytes()), before)
        for payload, headers, status in (
                ({'project': str(self.project), 'apply': True}, {'Content-Type': 'application/json'}, 400),
                ({'project': str(self.root)}, {'Content-Type': 'application/json'}, 404),
                ({'project': str(self.project)}, {'Content-Type': 'application/json',
                                                'Origin': 'http://outside.invalid'}, 403)):
            with self.assertRaises(HTTPError) as error:
                self.request('/projects/secret-scan', payload, headers)
            self.assertEqual(error.exception.code, status)

    def test_project_secret_scan_rejects_concurrent_request_without_blocking_the_list(self):
        from claude_sessions import secret_report

        entered = threading.Event()
        release = threading.Event()
        completed = []
        headers = {'Content-Type': 'application/json'}
        self._secret_fixture(self.project, '12345678-1234-1234-1234-123456789abc', '正常')

        def hold(*args, **kwargs):
            entered.set()
            release.wait(3)
            raise OSError('不应该返回这个异常原文')

        def first():
            try:
                self.request('/projects/secret-scan', {'project': str(self.project)}, headers)
            except HTTPError as error:
                with error:
                    completed.append((error.code, error.read().decode()))

        worker = threading.Thread(target=first, daemon=True)
        with patch.object(secret_report, 'scan_project', side_effect=hold):
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(HTTPError) as error:
                    self.request('/projects/secret-scan', {'project': str(self.project)}, headers)
                self.assertEqual(error.exception.code, 429)
                self.assertTrue(json.load(self.request('/sessions')))
            finally:
                release.set()
                worker.join(timeout=3)
        self.assertEqual(completed, [(503, '{"error":"无法完成项目密钥检查"}')])
        with self.request('/projects/secret-scan', {'project': str(self.project)}, headers) as result:
            self.assertEqual(result.status, 200)

    def test_project_scoped_session_never_falls_back_to_a_same_sid_in_another_project(self):
        ident = '12345678-1234-1234-1234-123456789abc'
        _, here = self._secret_fixture(self.project, ident, '本项目')
        _, there = self._secret_fixture(self.root / 'project-other', ident, '另一个项目')
        here.last_event_ts, there.last_event_ts = 2, 3
        suffix = '?' + urllib.parse.urlencode({'project': str(self.project)})
        base = '/sessions/' + ident
        for path in (base, base + '/messages', base + '/tool-result'):
            with self.assertRaises(HTTPError) as error:
                self.request(path + suffix)
            self.assertEqual(error.exception.code, 409)
        self.assertEqual(self._message_texts(json.load(self.request(base + '/messages'))), ['另一个项目'])
        del self.mon.sessions[str(there.path)]
        scoped = json.load(self.request(base + '/messages' + suffix))
        self.assertEqual(self._message_texts(scoped), ['本项目'])
        self.assertEqual((scoped['report_readonly'], scoped['project'], scoped['id']),
                         (True, str(self.project), ident))
        self.assertTrue(json.load(self.request(base + suffix))['report_readonly'])
        del self.mon.sessions[str(here.path)]
        self.mon.sessions[str(there.path)] = there
        with self.assertRaises(HTTPError) as error:
            self.request(base + '/messages' + suffix)
        self.assertEqual(error.exception.code, 404)

    def test_project_scoped_messages_reject_mixed_cwd_on_same_inode(self):
        ident = '12345678-1234-1234-1234-123456789abc'
        path, sess = self._secret_fixture(self.project, ident, '正常记录')
        query = '?' + urllib.parse.urlencode({'project': str(self.project)})
        base = '/sessions/' + ident
        self.assertEqual(self._message_texts(json.load(self.request(base + '/messages' + query))), ['正常记录'])
        other = self.root / 'project-other'
        with path.open('ab') as stream:
            for cwd, text in ((other, '不应看到的内容'), (self.project, '原项目')):
                stream.write((json.dumps({'cwd': str(cwd), 'type': 'user',
                                          'message': {'content': text}}) + '\n').encode())
        self.assertEqual(path.stat().st_ino, sess.file_stamp[1])
        for endpoint in (base, base + '/messages', base + '/tool-result'):
            with self.assertRaises(HTTPError) as error:
                self.request(endpoint + query)
            self.assertEqual(error.exception.code, 409)

    def test_project_scoped_tool_result_reads_only_the_prevalidated_snapshot(self):
        ident = '12345678-1234-1234-1234-123456789abc'
        path, sess = self._secret_fixture(self.project, ident, '正常记录')
        text = '合成工具结果' * 2000
        record = {'type': 'user', 'cwd': str(self.project), 'message': {'content': [
                    {'type': 'tool_result', 'tool_use_id': 'synthetic', 'content': text}]}}
        with path.open('ab') as stream:
            stream.write((json.dumps(record) + '\n').encode())
        self.assertEqual(path.stat().st_ino, sess.file_stamp[1])
        query = urllib.parse.urlencode({'project': str(self.project)})
        base = '/sessions/' + ident
        messages = json.load(self.request(base + '/messages?' + query))['messages']
        ref = messages[-1]['parts'][0]['full_ref']
        with self.request(base + '/tool-result?' + query + '&ref=' + ref) as response:
            self.assertEqual(response.read().decode(), text)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_project_secret_scan_marks_unknown_sibling_as_incomplete(self):
        self.mon.sessions.pop(str(self.sess.path))
        self._secret_fixture(self.project, '12345678-1234-1234-1234-123456789abc', '正常')
        _, unknown = self._secret_fixture(self.project, '12345678-1234-1234-1234-123456789acd', '未知')
        unknown.cwd = None
        with self.request('/projects/secret-scan', {'project': str(self.project)},
                          {'Content-Type': 'application/json'}) as response:
            report = json.load(response)
        self.assertTrue(report['incomplete'])
        self.assertEqual(report['findings'], [])

    def test_project_scoped_subagent_opens_actual_parent_only_and_checks_source_inode(self):
        parent_id = '12345678-1234-1234-1234-123456789abc'
        parent, _ = self._secret_fixture(self.project, parent_id, '父会话')
        path = parent.with_suffix('') / 'subagents' / 'agent-aaa.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'type': 'user', 'isSidechain': True,
                                   'message': {'content': '目标子会话'}}) + '\n', encoding='utf-8')
        query = '?' + urllib.parse.urlencode({'project': str(self.project)})
        sid = urllib.parse.quote(parent_id + '::agent-aaa', safe='')
        endpoint = '/sessions/' + sid + '/messages' + query
        self.assertEqual(self._message_texts(json.load(self.request(endpoint))), ['目标子会话'])
        staged = path.with_suffix('.staged')
        staged.write_text(self._message_line('不要打开的替代文件'), encoding='utf-8')
        staged.replace(path)
        with self.assertRaises(HTTPError) as error:
            self.request(endpoint)
        self.assertEqual(error.exception.code, 409)

    def test_project_secret_badge_appears_in_http_and_global_snapshot_only(self):
        value = 'ghp_' + 'D' * 36
        ident = '12345678-1234-1234-1234-123456789abc'
        _, found = self._secret_fixture(self.project, ident, value)
        other = self.root / 'project-other'
        self._secret_fixture(other, '12345678-1234-1234-1234-123456789acd', '正常')
        self.mon.first_scan_done = True
        events = queue.Queue()
        self.mon.subscribers.append(events)
        self.mon.webhook = 'http://invalid.example'
        self.mon.webhook_queue = queue.Queue()
        self.mon._observe_secret_line(found, {'type': 'user', 'message': {'content': value}}, 0, b'')
        event = events.get_nowait()
        self.assertEqual((event['type'], event['session'], event['data']),
                         ('project_secret_detected', None, {}))
        self.assertTrue(self.mon.webhook_queue.empty())
        for items in (json.load(self.request('/sessions')), self.snapshot()):
            self.assertNotIn(value, repr(items))
            self.assertEqual({item['project']: item['project_secret_detected'] for item in items},
                             {str(self.project): True, str(other): False})

    def test_project_starred_roundtrip_snapshot_and_sse(self):
        cwd = str(self.project)
        other = str(self.root / "other-project")
        self.mon.first_scan_done = True
        events = queue.Queue()
        self.mon.subscribers.append(events)
        headers = {'Content-Type': 'application/json'}
        self.assertEqual(json.load(self.request('/projects/starred')),
                         {'starred': [], 'revision': 0})
        result = json.load(self.request('/projects/starred', {'cwd': cwd, 'starred': True},
                                        headers))
        self.assertEqual(result, {'cwd': cwd, 'starred': True,
                                  'starred_projects': [cwd], 'revision': 1})
        event = events.get_nowait()
        self.assertEqual((event['type'], event['session'], event['data']),
                         ('projects_starred_changed', None,
                          {'starred': [cwd], 'revision': 1}))
        self.assertEqual(json.load(self.request('/projects/starred')),
                         {'starred': [cwd], 'revision': 1})
        snapshot = self.snapshot_data()
        self.assertEqual((snapshot['starred_projects'], snapshot['starred_revision']),
                         ([cwd], 1))
        # 会话级快照不带项目星标；重复星标不写文件、不推进 revision、不广播
        self.assertNotIn('starred_projects', self.snapshot_data('sid-1'))
        self.assertEqual(json.load(self.request('/projects/starred', {'cwd': cwd, 'starred': True},
                                                headers))['revision'], 1)
        self.assertTrue(events.empty())
        json.load(self.request('/projects/starred', {'cwd': other, 'starred': True}, headers))
        self.assertEqual(json.load(self.request('/projects/starred')),
                         {'starred': [cwd, other], 'revision': 2})
        json.load(self.request('/projects/starred', {'cwd': cwd, 'starred': False}, headers))
        self.assertEqual(json.load(self.request('/projects/starred')),
                         {'starred': [other], 'revision': 3})

    def test_project_starred_validation(self):
        headers = {'Content-Type': 'application/json'}
        for body in ({}, {'cwd': '', 'starred': True}, {'cwd': '/x'},
                     {'cwd': '/x', 'starred': 1}, {'cwd': '/x', 'starred': 'yes'},
                     ['/x']):
            with self.subTest(body=body), self.assertRaises(HTTPError) as error:
                self.request('/projects/starred', body, headers)
            self.assertEqual(error.exception.code, 400)
        # 文件损坏/磁盘失败属于服务端状态，返回 500 而不是 400
        with patch.object(self.mon.project_stars, 'set',
                          side_effect=PreferenceStoreError('disk failed')):
            with self.assertRaises(HTTPError) as error:
                self.request('/projects/starred', {'cwd': '/x', 'starred': True}, headers)
            self.assertEqual(error.exception.code, 500)

    def test_hosted_rate_limit_and_reset_projection(self):
        from claude_sessions import hosted
        h = hosted.Hosted(self.mon, str(self.project))
        h.proc = object()
        h.status = "running"
        h.last_rate_limit = {"status": "allowed_warning", "resets_at": 4102444800}
        h.last_conversation_reset = {"new_conversation_id": "next-conv"}
        h.approval = "plan"
        h.stream_job = {"id": "job-1"}
        h.stream_text = "片段"
        self.mon.hosted[h.hid] = h
        self.mon.hosted_by_sid["sid-1"] = h

        for path in ("/sessions", "/sessions?full=1", "/sessions/sid-1"):
            item = json.load(self.request(path))
            if isinstance(item, list):
                item = item[0]
            self.assertEqual(item["hosted_rate_limit"]["status"], "allowed_warning")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["hosted_conversation_reset"]["new_conversation_id"],
                         "next-conv")
        self.assertEqual(detail["approval"], "plan")
        self.assertEqual(detail["hosted_id"], h.hid)
        self.assertEqual((detail["hosted_stream_job"], detail["hosted_stream_text"]), ("job-1", "片段"))
        live = self.snapshot_data("sid-1")["live"]
        self.assertEqual((live["job"], live["text"]), ("job-1", "片段"))
        self.assertEqual(self.snapshot()[0]["hosted_rate_limit"]["status"],
                         "allowed_warning")

        h.last_rate_limit = {"status": "rejected", "resets_at": 1}
        self.assertIsNone(json.load(self.request("/sessions/sid-1"))["hosted_rate_limit"])
        h.status = "exited"
        with patch.object(self.mon.approvals, "error", "存储损坏", create=True):
            detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["approval_error"], "存储损坏")
        self.assertIsNone(detail["hosted_id"])
        self.assertIsNone(detail["hosted_stream_job"])
        self.assertIsNone(self.snapshot_data("sid-1")["live"]["job"])

    def test_detail_and_session_snapshot_carry_live_outputs(self):
        # 中途打开页面、SSE 断开时靠轮询兜底：详情接口与会话级快照都带正在执行的命令的实时输出
        from claude_sessions import hosted
        live = [{"hosted": "h-1", "job": "job-1", "tool_use_id": "toolu_1", "task_id": "t-1",
                 "name": "Bash", "input": {"command": "ls"}, "description": "", "background": False,
                 "text": "a\n", "bytes": 2, "lines": 1, "done": False, "status": ""}]
        fake = hosted.Hosted(self.mon, str(self.project))
        fake.hid = "h-1"
        fake.proc = object()
        fake.status = "running"
        fake.live_outputs = lambda: list(live)
        self.mon.hosted_by_sid["sid-1"] = fake
        self.assertEqual(json.load(self.request("/sessions/sid-1"))["live_outputs"], live)
        self.assertEqual(self.snapshot_data("sid-1")["live_outputs"], live)
        fake.status = "exited"
        self.assertEqual(json.load(self.request("/sessions/sid-1"))["live_outputs"], [])

    def test_model_allows_live_host_without_transcript(self):
        self.mon.hosted_by_sid["unscanned"] = SimpleNamespace(alive=lambda: True)
        response = self.request("/sessions/unscanned/model", {"model": "m"},
                                {"Content-Type": "application/json"})
        self.assertEqual(json.load(response)["selected_model"], "m")
        self.mon.starting_sids.add("sid-1")
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/model", {"model": "m"}, {"Content-Type": "application/json"})
        self.assertEqual(error.exception.code, 409)
        self.assertIsNone(self.mon.preferences.get("sid-1"))

    def test_management_write_validation_and_queue_without_transcript(self):
        host = monitor.Hosted(self.mon, str(self.project), 'unscanned')
        host.status = 'running'
        _, response = host.send('queued', 'opus')
        jid = response['job_id']
        path = '/sessions/unscanned/jobs/' + jid + '/cancel'
        for headers, code in (({}, 415), ({'Content-Type': 'application/json', 'Origin': 'http://evil.invalid'}, 403)):
            with self.assertRaises(HTTPError) as error:
                self.request(path, {}, headers)
            self.assertEqual(error.exception.code, code)
        result = json.load(self.request('/sessions/unscanned/jobs'))
        self.assertEqual(set(result), {'session', 'running', 'queued', 'recent'})
        self.assertTrue(result['queued'][0]['cancellable'])
        headers = {'Content-Type': 'application/json'}
        self.assertEqual(json.load(self.request(path, {}, headers))['status'], 'cancelled')
        self.assertEqual(json.load(self.request(path, {}, headers))['status'], 'cancelled')
        self.assertNotIn('_owner', json.load(self.request('/jobs/' + jid)))
        for patch_body in ({}, {'revision': 2}, {'pinned': 1}):
            with self.assertRaises(HTTPError) as error:
                self.request('/sessions/sid-1/metadata', patch_body, headers)
            self.assertEqual(error.exception.code, 400)
        with patch.object(self.mon.metadata, 'update', side_effect=ValueError('disk failed')):
            with self.assertRaises(HTTPError) as error:
                self.request('/sessions/sid-1/metadata', {'archived': True}, headers)
            self.assertEqual(error.exception.code, 500)

    def test_management_unknown_subagent_and_terminal_status_codes(self):
        headers = {'Content-Type': 'application/json'}
        child = monitor.Session('parent::agent-child', self.project / 'child.jsonl')
        child.is_subagent = True
        self.mon.sessions[str(child.path)] = child
        job = self.mon._new_job('sid-1', 'done')
        with self.mon.lock:
            self.mon._terminal_job_locked(job, 'done')
        cases = [
            ('/sessions/missing/jobs', None, {}, 404),
            ('/sessions/sid-1/jobs/missing/cancel', {}, headers, 404),
            ('/sessions/other/jobs/' + job['id'] + '/cancel', {}, headers, 404),
            ('/sessions/sid-1/jobs/' + job['id'] + '/cancel', {}, headers, 409),
            ('/sessions/parent::agent-child/jobs/' + job['id'] + '/cancel', {}, headers, 400),
            ('/sessions/parent::agent-child/metadata', {'alias': 'x'}, headers, 400),
            ('/sessions/parent%3A%3Aagent-child/model', {'model': 'm'}, headers, 400),
            ('/sessions/missing/model', {'model': 'm'}, headers, 404),
            ('/sessions/missing/metadata', {'alias': 'x'}, headers, 404),
            ('/sessions/sid-1/metadata', {'alias': 'x'}, {}, 415),
            ('/sessions/sid-1/metadata', {'alias': 'x'}, {**headers, 'Origin': 'http://evil.invalid'}, 403),
        ]
        for path, body, request_headers, expected in cases:
            with self.subTest(path=path, expected=expected):
                with self.assertRaises(HTTPError) as error:
                    self.request(path, body, request_headers)
                self.assertEqual(error.exception.code, expected)

    def test_model_api_persists_selection_separately_from_actual_model(self):
        response = self.request("/sessions/sid-1/model", {"model": "custom/model"},
                                {"Content-Type": "application/json"})
        self.assertEqual(json.load(response)["selected_model"], "custom/model")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["model"], "actual-model")
        self.assertEqual(detail["selected_model"], "custom/model")
        # 网页展示当前生效的模型：用户选择优先于最近一条回复的模型
        self.assertEqual(detail["active_model"], "custom/model")

    def test_model_api_rejects_cross_origin_and_bad_model(self):
        with self.assertRaises(HTTPError) as cross:
            self.request("/sessions/sid-1/model", {"model": "opus"},
                         {"Content-Type": "application/json", "Origin": "http://evil.invalid"})
        self.assertEqual(cross.exception.code, 403)
        with self.assertRaises(HTTPError) as invalid:
            self.request("/sessions/sid-1/model", {"model": []}, {"Content-Type": "application/json"})
        self.assertEqual(invalid.exception.code, 400)

    def test_execution_writes_reject_cross_site_before_delegation(self):
        cases = (("/new", "new_session"), ("/hosted", "host_session"),
                 ("/sessions/sid-1/message", "send_message"))
        for path, method in cases:
            with self.subTest(path=path), patch.object(
                    self.mon, method, return_value=(202, {})) as call:
                with self.assertRaises(HTTPError) as error:
                    self.request(path, {"text": "hello", "cwd": str(self.project)},
                                 {"Content-Type": "text/plain",
                                  "Origin": "http://evil.invalid"})
                self.assertEqual(error.exception.code, 403)
                call.assert_not_called()

    def test_message_api_accepts_image_only_and_forwards_images(self):
        images = [{'media_type': 'image/png', 'data': 'aW1hZ2U='}]
        with patch.object(self.mon, 'send_message', return_value=(202, {'job_id': 'j1'})) as send:
            result = json.load(self.request('/sessions/sid-1/message',
                {'text': '', 'images': images}, {'Content-Type': 'application/json'}))
        self.assertEqual(result['job_id'], 'j1')
        self.assertEqual(send.call_args.args[1], '')
        self.assertEqual(send.call_args.args[4], images)

    def test_message_expected_hosted_id_and_resume_approval(self):
        headers = {"Content-Type": "application/json"}
        path = "/sessions/sid-1/message"
        with patch.object(self.mon, "send_message", return_value=(202, {})) as send:
            for kwargs in ({}, {"expected_hosted_id": None}, {"expected_hosted_id": "h1"}):
                self.request(path, {"text": "x", **kwargs}, headers).read()
                self.assertEqual(send.call_args.kwargs, kwargs)
            for invalid in (False, {}, ""):
                with self.assertRaises(HTTPError) as error:
                    self.request(path, {"text": "x", "expected_hosted_id": invalid}, headers)
                self.assertEqual(error.exception.code, 400)
            self.assertEqual(send.call_count, 3)
        with patch.object(self.mon, "host_session", return_value=(202, {})) as host:
            self.request("/hosted", {"resume_id": "sid-1", "approval": "ask"}, headers).read()
            self.assertEqual(host.call_args.args[5], "ask")

    def test_interrupted_operations_forward_record_identity_only_if_present(self):
        headers = {"Content-Type": "application/json"}
        for action, method in (("resume", "resume_interrupted"), ("dismiss-interrupted", "dismiss_interrupted")):
            path = "/sessions/sid-1/" + action
            with patch.object(self.mon, method, return_value=(200, {})) as call:
                for body in ({}, {"started_at": 123.456}):
                    self.request(path, body, headers).read()
                    call.assert_called_with("sid-1", **body)
                for bad in (None, True, "123", float("nan")):
                    with self.assertRaises(HTTPError) as error:
                        self.request(path, {"started_at": bad}, headers)
                    self.assertEqual(error.exception.code, 400)
                self.assertEqual(call.call_count, 2)

    def test_hosted_delete_rejects_cross_site_before_stopping(self):
        hosted = SimpleNamespace(stop=lambda *a: None,
                                 info=lambda: {"hosted_id": "h1"})
        self.mon.hosted["h1"] = hosted
        with patch.object(hosted, "stop") as stop:
            req = Request(self.base + "/hosted/h1", method="DELETE",
                          headers={"Origin": "http://evil.invalid"})
            with self.assertRaises(HTTPError) as error:
                urlopen(req)
            self.assertEqual(error.exception.code, 403)
            stop.assert_not_called()

    def test_static_rejects_sibling_directory_with_same_prefix(self):
        static = self.root / "static"
        static.mkdir()
        secret = self.root / "static-secret" / "secret.txt"
        secret.parent.mkdir()
        secret.write_text("not-public", encoding="utf-8")
        with patch.object(config, "STATIC_DIR", static):
            with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as sock:
                sock.sendall(b"GET /static/../static-secret/secret.txt HTTP/1.0\r\n\r\n")
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
        response = b"".join(chunks)
        self.assertIn(b" 404 ", response.split(b"\r\n", 1)[0])
        self.assertNotIn(b"not-public", response)

    def test_malformed_request_version_returns_400_without_crashing_logger(self):
        # 请求行版本号非法时 stdlib 只设置 command(None)，没有 path；
        # log_request 不应因此崩溃，客户端应收到 400 错误页而不是连接被掐断。
        # 此时 request_version 回退为 HTTP/0.9，stdlib 不发状态行/头，只有 body
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as sock:
            sock.sendall(b"GET / HTTP/9x.9\r\n\r\n")
            data = sock.recv(4096)
        self.assertIn(b"Error code: 400", data)
        self.assertIn(b"Bad request version", data)

    def test_spa_route_serves_index_html(self):
        for path in ("/", "/p/demo%5Cproject", "/pending", "/hosted", "/usage"):
            response = self.request(path)
            self.assertEqual(response.headers.get_content_type(), "text/html")
            self.assertIn("Claude Sessions", response.read().decode("utf-8"))

    def test_hosted_list_is_json_not_spa(self):
        row = {"hosted_id": "h1", "session_id": "sid-1"}
        self.mon.hosted["h1"] = SimpleNamespace(info=lambda: row)
        response = self.request("/hosted/list")
        self.assertEqual(response.headers.get_content_type(), "application/json")
        self.assertEqual(json.load(response), [row])

    def test_cc_switch_api_restricts_unknown_cwd(self):
        with patch.object(self.mon.cc_switch, "status") as status:
            with self.assertRaises(HTTPError) as error:
                self.request("/cc-switch?cwd=" + str(self.root))
        self.assertEqual(error.exception.code, 400)
        status.assert_not_called()

    def test_cc_switch_status_only_called_for_known_cwd(self):
        self.mon.claude_args = ["--model", "arg-model", "--effort", "high"]
        with patch.object(self.mon.cc_switch, "status", return_value={"profiles": ["safe"]}) as status:
            result = json.load(self.request("/cc-switch?cwd=" + str(self.project)))
        self.assertEqual(result["profiles"], ["safe"])
        self.assertEqual(result["default_model"], "arg-model")
        self.assertEqual(result["default_effort"], "high")
        self.assertIsNone(result["default_profile"])
        status.assert_called_once_with(str(self.project))

    def test_default_profile_falls_back_to_active_cc_switch_profile(self):
        payload = {"profiles": ["safe"], "global_view": {"profile": "safe"}, "current_profile": None}
        with patch.object(self.mon.cc_switch, "status", return_value=payload) as status, \
                patch.object(self.mon.cc_switch, "active_profile",
                             return_value="safe") as active:
            result = json.load(self.request("/cc-switch?cwd=" + str(self.project)))
            detail = json.load(self.request("/sessions/sid-1"))
            snapshot = self.snapshot("sid-1")[0]
        self.assertEqual(result["project_profile"], None)
        self.assertEqual(result["default_profile"], "safe")
        self.assertEqual(detail["default_profile"], "safe")
        self.assertEqual(snapshot["default_profile"], "safe")
        status.assert_called_once_with(str(self.project))
        active.assert_any_call(str(self.project))
        self.assertEqual(active.call_count, 2, "详情与快照各轻量读取一次，不重复调用 status")

    def test_session_detail_exposes_effective_defaults(self):
        self.mon.claude_args = ["--model", "arg-model", "--effort=high"]
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["default_model"], "arg-model")
        self.assertEqual(detail["default_effort"], "high")
        self.assertTrue(detail["default_effort_known"])
        host = hosted.Hosted(self.mon, str(self.project))
        host.alive = lambda: True
        host.process_model = None
        host.applied_model = "hosted-model"
        host.applied_effort = "low"
        host.applied_effort_known = True
        self.mon.hosted_by_sid["sid-1"] = host
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["default_model"], "hosted-model")
        self.assertEqual(detail["default_effort"], "low")
        self.assertTrue(detail["default_effort_known"])
        self.mon.preferences.set("sid-1", "selected")
        self.mon.claude_args = []
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertIsNone(detail["default_model"])
        self.mon.hosted_by_sid.clear()
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertIsNone(detail["default_effort"])
        self.assertFalse(detail["default_effort_known"])

    def test_grouped_project_root_is_valid_for_profile_operation(self):
        child = self.project / "web"
        child.mkdir()
        child_session = monitor.Session("child", child / "child.jsonl")
        child_session.cwd = str(child)
        self.mon.sessions[str(child_session.path)] = child_session
        self.assertTrue(self.mon.known_project_cwd(str(self.project)))

    def test_profile_apply_checks_same_origin_and_delegates_confirmed_revision(self):
        result = {"current_profile": "safe", "target_cwd": str(self.project), "backed_up": True}
        with patch.object(self.mon.cc_switch, "apply_local", return_value=result) as apply_local:
            response = self.request("/cc-switch/local", {
                "cwd": str(self.project), "profile": "safe", "confirm": True, "revision": "rev1",
            }, {"Content-Type": "application/json", "Origin": self.base})
        self.assertEqual(json.load(response), result)
        apply_local.assert_called_once_with(str(self.project), "safe", "rev1", confirm=True)

    def test_profile_apply_failure_returns_safe_error_without_leaking_secrets(self):
        from cc_switch import SwitchError

        with patch.object(self.mon.cc_switch, "apply_local",
                          side_effect=SwitchError(500, "cc-switch 切换失败（退出码 3，详见服务端日志）")):
            with self.assertRaises(HTTPError) as error:
                self.request("/cc-switch/local", {
                    "cwd": str(self.project), "profile": "safe", "confirm": True, "revision": "absent",
                }, {"Content-Type": "application/json"})
            result = json.load(error.exception)
        self.assertEqual(error.exception.code, 500)
        self.assertEqual(set(result), {"error"})
        self.assertNotIn("secret", json.dumps(result))

    def test_profile_apply_rejects_cross_origin_before_delegation(self):
        with patch.object(self.mon.cc_switch, "apply_local") as apply_local:
            with self.assertRaises(HTTPError) as error:
                self.request("/cc-switch/local", {
                    "cwd": str(self.project), "profile": "safe", "confirm": True, "revision": "rev1",
                }, {"Content-Type": "application/json", "Origin": "http://evil.invalid"})
        self.assertEqual(error.exception.code, 403)
        apply_local.assert_not_called()

    def _use_temp_cc_switch(self):
        from cc_switch import CCSwitch

        self.mon.cc_switch = CCSwitch(config.CLAUDE_DIR, home=self.root)
        return self.root / ".cc-switch"

    def test_cc_switch_status_requires_known_cwd_when_given_and_allows_global_without_cwd(self):
        self._use_temp_cc_switch()
        self.mon.claude_args = ["--model", "arg-model", "--effort", "high"]
        with self.assertRaises(HTTPError) as error:
            self.request("/cc-switch?cwd=" + urllib.parse.quote(str(self.root)))
        self.assertEqual(error.exception.code, 400)
        with self.request("/cc-switch") as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            data = json.load(response)
        self.assertFalse(data["initialized"])
        self.assertTrue(data["env_available"] is False)
        self.assertEqual(data["default_model"], "arg-model")
        self.assertEqual(data["default_effort"], "high")
        for key in ("project_profile", "project_model",
                    "project_default_model", "project_default_effort"):
            self.assertIsNone(data[key])
        with self.request("/cc-switch?cwd=" + urllib.parse.quote(str(self.project))) as response:
            data = json.load(response)
        self.assertIn("initialized", data)
        self.assertEqual(data["default_model"], "arg-model")
        self.assertIsNone(data["project_profile"])
        self.assertIsNone(data["project_model"])

    def test_cc_switch_partial_init_and_keep_base_url(self):
        headers = {"Content-Type": "application/json"}
        data_dir = self._use_temp_cc_switch()
        data_dir.mkdir(parents=True)
        (data_dir / "private.json").write_text(json.dumps({
            "ANTHROPIC_AUTH_TOKEN": "old-secret-token-value",
            "ANTHROPIC_BASE_URL": "https://custom.example/v1"}), encoding="utf-8")
        with self.request("/cc-switch") as response:
            data = json.load(response)
        self.assertFalse(data["initialized"])
        self.assertTrue(data["private_exists"])
        self.assertTrue(data["token_set"])
        with self.request("/cc-switch/init", {
                "token": "new-secret-token-value", "base_url": "",
                "confirm": True, "keep_base_url": True}, headers) as response:
            payload = json.load(response)
        self.assertTrue(payload["initialized"])
        self.assertEqual(payload["base_url"], "https://custom.example/…")
        private = json.loads((data_dir / "private.json").read_text("utf-8"))
        self.assertEqual(private["ANTHROPIC_AUTH_TOKEN"], "new-secret-token-value")
        self.assertEqual(private["ANTHROPIC_BASE_URL"], "https://custom.example/v1")
        self.assertNotIn("new-secret-token-value", json.dumps(payload))

    def test_cc_switch_init_sync_profile_crud_base_and_global_endpoints(self):
        token = "sk-ant-test-SECRET-1234567890"
        secret = "sk-custom-PROFILE-SECRET-abcdef"
        headers = {"Content-Type": "application/json"}
        data_dir = self._use_temp_cc_switch()
        with self.request("/cc-switch/init", {
                "token": token, "base_url": "https://gateway.example/anthropic/v1"},
                headers) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            raw = response.read().decode()
        payload = json.loads(raw)
        self.assertEqual(payload["affected_hosted"], 0)
        self.assertTrue(payload["initialized"])
        self.assertTrue(payload["token_set"])
        self.assertEqual(payload["base_url"], "https://gateway.example/…")
        self.assertIn("glm", payload["profiles"])
        self.assertNotIn(token, raw)
        self.assertNotIn("/anthropic/v1", raw)
        self.assertTrue((data_dir / "base.json").is_file())
        self.assertTrue((data_dir / "private.json").is_file())
        self.assertTrue((data_dir / "profiles" / "glm.json").is_file())

        # profile 摘要只给模型/档位，不含凭据
        with self.request("/cc-switch/profile?name=glm") as response:
            summary = json.load(response)
        self.assertEqual(summary["name"], "glm")
        self.assertEqual(set(summary), {"name", "builtin", "model_options",
                                        "default_model", "default_effort"})
        self.assertNotIn(token, json.dumps(summary))
        self.assertNotIn("gateway.example", json.dumps(summary))

        # 新建 profile：编辑回显脱敏，占位符回存保留原值，revision 冲突 409
        content = json.dumps({"env": {
            "ANTHROPIC_AUTH_TOKEN": secret,
            "ANTHROPIC_BASE_URL": "https://custom.example/v1",
            "ANTHROPIC_MODEL": "custom-model",
        }, "model": "custom-top"}, ensure_ascii=False)
        with self.request("/cc-switch/profiles", {"name": "custom", "content": content},
                          headers) as response:
            self.assertEqual(response.status, 201)
            created = json.load(response)
        self.assertEqual(created["name"], "custom")
        self.assertEqual(created["content"]["env"]["ANTHROPIC_AUTH_TOKEN"], "__CC_SWITCH_KEEP__")
        self.assertEqual(created["content"]["env"]["ANTHROPIC_BASE_URL"], "__CC_SWITCH_KEEP__")
        self.assertEqual(created["content"]["env"]["ANTHROPIC_MODEL"], "custom-model")
        self.assertEqual(created["content"]["model"], "custom-top")
        self.assertNotIn(secret, json.dumps(created))
        revision = created["revision"]
        with self.request("/cc-switch/profile/edit?name=custom") as response:
            edit = json.load(response)
        self.assertEqual(edit["revision"], revision)
        self.assertEqual(edit["content"]["env"]["ANTHROPIC_AUTH_TOKEN"], "__CC_SWITCH_KEEP__")
        self.assertNotIn(secret, json.dumps(edit))
        updated_content = json.dumps({
            "env": {"ANTHROPIC_AUTH_TOKEN": "__CC_SWITCH_KEEP__",
                    "ANTHROPIC_BASE_URL": "__CC_SWITCH_KEEP__",
                    "ANTHROPIC_MODEL": "custom-model-2"},
            "model": "custom-top"}, ensure_ascii=False)
        with self.request("/cc-switch/profiles/update", {
                "name": "custom", "content": updated_content, "revision": revision},
                headers) as response:
            updated = json.load(response)
        self.assertEqual(updated["content"]["env"]["ANTHROPIC_MODEL"], "custom-model-2")
        self.assertEqual(updated["affected_hosted"], 0)
        self.assertNotIn(secret, json.dumps(updated))
        on_disk = json.loads((data_dir / "profiles" / "custom.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["env"]["ANTHROPIC_AUTH_TOKEN"], secret)
        self.assertEqual(on_disk["env"]["ANTHROPIC_BASE_URL"], "https://custom.example/v1")
        with self.assertRaises(HTTPError) as error:
            self.request("/cc-switch/profiles/update", {
                "name": "custom", "content": updated_content, "revision": revision}, headers)
        self.assertEqual(error.exception.code, 409)
        self.assertNotIn(secret, error.exception.read().decode())

        # 内置 profile 不可删除，自定义可删
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(self.base + "/cc-switch/profiles/glm", method="DELETE"))
        self.assertEqual(error.exception.code, 400)
        with urlopen(Request(self.base + "/cc-switch/profiles/custom",
                             method="DELETE")) as response:
            deleted = json.load(response)
        self.assertEqual(deleted, {"ok": True, "affected_hosted": 0})
        self.assertFalse((data_dir / "profiles" / "custom.json").exists())

        # base 脱敏读取、revision 校验与占位符回填
        with self.request("/cc-switch/base") as response:
            base = json.load(response)
        self.assertIn("content", base)
        self.assertIn("revision", base)
        self.assertNotIn(token, json.dumps(base))
        base_content = json.dumps({"env": {
            "ANTHROPIC_MODEL": "base-model",
            "ANTHROPIC_AUTH_TOKEN": "base-secret-value"}}, ensure_ascii=False)
        with self.request("/cc-switch/base", {
                "content": base_content, "revision": base["revision"]}, headers) as response:
            saved_base = json.load(response)
        self.assertEqual(saved_base["affected_hosted"], 0)
        self.assertNotIn("base-secret-value", json.dumps(saved_base))
        with self.request("/cc-switch/base") as response:
            base2 = json.load(response)
        self.assertEqual(base2["revision"], saved_base["revision"])
        self.assertEqual(base2["content"]["env"]["ANTHROPIC_MODEL"], "base-model")
        self.assertEqual(base2["content"]["env"]["ANTHROPIC_AUTH_TOKEN"], "__CC_SWITCH_KEEP__")
        self.assertNotIn("base-secret-value", json.dumps(base2))
        with self.assertRaises(HTTPError) as error:
            self.request("/cc-switch/base", {
                "content": base_content, "revision": base["revision"]}, headers)
        self.assertEqual(error.exception.code, 409)

        # 同步内置 profile
        with self.request("/cc-switch/sync", {}, headers) as response:
            synced = json.load(response)
        self.assertEqual(synced["affected_hosted"], 0)
        for key in ("synced", "preserved", "changed", "profiles", "initialized"):
            self.assertIn(key, synced)

        # 全局应用写 settings 并返回备份信息；响应不含凭据
        with self.request("/cc-switch/global", {"profile": "glm", "confirm": True},
                          headers) as response:
            self.assertEqual(response.status, 200)
            raw_global = response.read().decode()
        global_result = json.loads(raw_global)
        self.assertEqual(global_result["affected_hosted"], 0)
        for key in ("backed_up", "backup_path", "retained", "message"):
            self.assertIn(key, global_result)
        self.assertNotIn(token, raw_global)
        self.assertNotIn("base-secret-value", raw_global)
        settings = json.loads((self.root / ".claude" / "settings.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(settings.get("_ccSwitchProfile"), "glm")
        self.assertIn("env", settings)

    def test_cc_switch_project_default_and_session_profile_endpoints_validation(self):
        self._use_temp_cc_switch()
        headers = {"Content-Type": "application/json"}
        self.request("/cc-switch/init", {"token": "sk-ant-test-SECRET-123456"},
                     headers).read()
        with self.assertRaises(HTTPError) as error:
            self.request("/cc-switch/project", {"cwd": str(self.root), "profile": None},
                         headers)
        self.assertEqual(error.exception.code, 400)
        for profile in ("../escape", "con", "missing-profile"):
            with self.subTest(profile=profile), self.assertRaises(HTTPError) as error:
                self.request("/cc-switch/project",
                             {"cwd": str(self.project), "profile": profile}, headers)
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            self.request("/cc-switch/project",
                         {"cwd": str(self.project), "profile": "missing-profile"}, headers)
        self.assertIn("所选 profile 不存在或不可用", json.load(error.exception)["error"])
        with self.request("/sessions/sid-1/profile", {"profile": "glm"},
                          headers) as response:
            result = json.load(response)
        self.assertEqual(result["selected_profile"], "glm")
        self.assertEqual(result["effective_profile"], "glm")
        self.assertIsNone(result["selected_model"])
        self.assertFalse(result["needs_rehost"])
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/profile", {"profile": "missing-profile"}, headers)
        self.assertEqual(error.exception.code, 400)
        for body in ({}, {"model": "m"}, {"profile": 12},
                     {"profile": None, "model": 5}):
            with self.subTest(body=body), self.assertRaises(HTTPError) as error:
                self.request("/sessions/sid-1/profile", body, headers)
            self.assertEqual(error.exception.code, 400)
        child = monitor.Session("parent::agent-child", self.project / "child.jsonl")
        child.is_subagent = True
        child.cwd = str(self.project)
        self.mon.sessions[str(child.path)] = child
        encoded = urllib.parse.quote("parent::agent-child", safe="")
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/" + encoded + "/profile", {"profile": None},
                         headers)
        self.assertEqual(error.exception.code, 400)
        bad_json = Request(self.base + "/sessions/sid-1/profile", data=b"{not json",
                           headers=headers, method="POST")
        with self.assertRaises(HTTPError) as error:
            urlopen(bad_json)
        self.assertEqual(error.exception.code, 400)
        # 超过 CC_SWITCH_BODY_LIMIT 的请求体被 _read_body 截断/拒绝
        huge = json.dumps({"name": "huge",
                           "content": "x" * (config.CC_SWITCH_BODY_LIMIT + 100)}).encode()
        req = Request(self.base + "/cc-switch/profiles", data=huge, headers=headers,
                      method="POST")
        with self.assertRaises(HTTPError) as error:
            urlopen(req)
        self.assertIn(error.exception.code, (400, 413))

    def test_cc_switch_projection_and_default_values(self):
        self._use_temp_cc_switch()
        headers = {"Content-Type": "application/json"}
        self.request("/cc-switch/init", {"token": "sk-ant-test-SECRET-123456"},
                     headers).read()
        with self.request("/cc-switch/profile?name=glm") as response:
            glm_summary = json.load(response)
        with self.request("/cc-switch/profile?name=kimi") as response:
            kimi_summary = json.load(response)
        result = json.load(self.request("/cc-switch/project", {
            "cwd": str(self.project), "profile": "glm", "model": "proj-model"}, headers))
        self.assertEqual(result, {"project_profile": "glm", "project_model": "proj-model",
                                  "affected_hosted": 0})
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertIsNone(detail["selected_profile"])
        self.assertEqual(detail["effective_profile"], "glm")
        self.assertFalse(detail["effective_profile_missing"])
        self.assertEqual(detail["project_profile"], "glm")
        self.assertEqual(detail["default_profile"], "glm")
        self.assertEqual(detail["project_model"], "proj-model")
        self.assertEqual(detail["profile_default_model"], glm_summary["default_model"])
        self.assertEqual(detail["profile_effort"], glm_summary["default_effort"])
        self.assertEqual(detail["default_model"], "proj-model")
        self.assertEqual(detail["active_model"], "proj-model")
        if glm_summary["default_effort"] is not None:
            self.assertEqual(detail["default_effort"], glm_summary["default_effort"])
            self.assertTrue(detail["default_effort_known"])
        list_item = json.load(self.request("/sessions"))[0]
        for key in ("selected_profile", "effective_profile", "effective_profile_missing",
                    "project_profile", "project_model"):
            self.assertEqual(list_item[key], detail[key], key)
        for key in ("profile_default_model", "profile_effort"):
            self.assertNotIn(key, list_item)
        snapshot_item = self.snapshot()[0]
        for key in ("selected_profile", "effective_profile", "effective_profile_missing",
                    "project_profile", "project_model"):
            self.assertEqual(snapshot_item[key], detail[key], key)
        session_snapshot = self.snapshot("sid-1")[0]
        for key in ("selected_profile", "effective_profile", "effective_profile_missing",
                    "project_profile", "project_model", "profile_default_model",
                    "profile_effort", "default_model", "active_model", "default_profile"):
            self.assertEqual(session_snapshot[key], detail[key], key)
        cc_state = json.load(self.request(
            "/cc-switch?cwd=" + urllib.parse.quote(str(self.project))))
        self.assertEqual(cc_state["project_profile"], "glm")
        self.assertEqual(cc_state["default_profile"], "glm")
        self.assertEqual(cc_state["project_model"], "proj-model")
        self.assertEqual(cc_state["project_default_model"], "proj-model")
        self.assertEqual(cc_state["project_default_effort"],
                         glm_summary["default_effort"] or cc_state["default_effort"])
        cleared = json.load(self.request("/cc-switch/project", {
            "cwd": str(self.project), "model": None}, headers))
        self.assertEqual(cleared["project_profile"], "glm")
        self.assertIsNone(cleared["project_model"])
        detail = json.load(self.request("/sessions/sid-1"))
        expected_default = glm_summary["default_model"] or "actual-model"
        self.assertEqual(detail["default_model"], expected_default)
        self.assertEqual(detail["active_model"], expected_default)
        cc_state = json.load(self.request(
            "/cc-switch?cwd=" + urllib.parse.quote(str(self.project))))
        self.assertEqual(cc_state["project_default_model"], expected_default)

        # 会话模型/配置覆盖：改配置清空会话模型，默认跟随新 profile
        self.request("/sessions/sid-1/model", {"model": "session-model"},
                     headers).read()
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["active_model"], "session-model")
        self.assertIsNone(detail["default_model"])
        result = json.load(self.request("/sessions/sid-1/profile",
                                        {"profile": "kimi"}, headers))
        self.assertEqual(result["selected_profile"], "kimi")
        self.assertEqual(result["effective_profile"], "kimi")
        self.assertIsNone(result["selected_model"])
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["selected_profile"], "kimi")
        self.assertEqual(detail["effective_profile"], "kimi")
        self.assertEqual(detail["project_profile"], "glm")
        self.assertEqual(detail["profile_default_model"], kimi_summary["default_model"])
        self.assertEqual(detail["project_model"], None)
        expected_kimi = kimi_summary["default_model"] or "actual-model"
        self.assertEqual(detail["default_model"], expected_kimi)
        self.assertEqual(detail["active_model"], expected_kimi)
        result = json.load(self.request("/sessions/sid-1/profile",
                                        {"profile": "kimi", "model": "explicit-model"},
                                        headers))
        self.assertEqual(result["selected_model"], "explicit-model")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["active_model"], "explicit-model")
        # 选中的 profile 文件被删：标记缺失、不静默回退其他配置
        (self.root / ".cc-switch" / "profiles" / "kimi.json").unlink()
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["selected_profile"], "kimi")
        self.assertEqual(detail["effective_profile"], "kimi")
        self.assertTrue(detail["effective_profile_missing"])
        self.assertIsNone(detail["profile_default_model"])
        self.assertIsNone(detail["profile_effort"])
        self.mon.preferences.set("sid-1", None)
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["default_model"], "actual-model")
        self.assertEqual(detail["active_model"], "actual-model")

    def test_management_actions_mark_affected_hosted(self):
        self._use_temp_cc_switch()
        headers = {"Content-Type": "application/json"}

        def fake(profile, status="running"):
            return SimpleNamespace(
                profile=profile, selected_profile=None, status=status,
                needs_rehost=False, hid="h-" + str(profile),
                cwd=str(self.project), current=None, pending=[], processing=None,
                alive=lambda: status != "exited")

        h_glm = fake("glm")
        h_none = fake(None)
        h_exited = fake("glm", status="exited")
        self.mon.hosted = {"h-glm": h_glm, "h-none": h_none, "h-exit": h_exited}
        with self.request("/cc-switch/init", {"token": "sk-ant-test-SECRET-123456"},
                          headers) as response:
            result = json.load(response)
        self.assertEqual(result["affected_hosted"], 1)
        self.assertTrue(h_glm.needs_rehost)
        self.assertFalse(h_none.needs_rehost)
        self.assertFalse(h_exited.needs_rehost)

        h_glm.needs_rehost = False
        with self.request("/cc-switch/base") as response:
            base = json.load(response)
        result = json.load(self.request("/cc-switch/base", {
            "content": json.dumps({"env": {}}), "revision": base["revision"]}, headers))
        self.assertEqual(result["affected_hosted"], 1)
        self.assertTrue(h_glm.needs_rehost)
        self.assertFalse(h_none.needs_rehost)

        h_glm.needs_rehost = False
        with patch.object(self.mon.cc_switch, "sync",
                          return_value={"synced": [], "preserved": [],
                                        "changed": ["glm"]}):
            result = json.load(self.request("/cc-switch/sync", {}, headers))
        self.assertEqual(result["affected_hosted"], 1)
        self.assertEqual(result["changed"], ["glm"])
        self.assertTrue(h_glm.needs_rehost)

        h_custom = fake("custom")
        self.mon.hosted["h-custom"] = h_custom
        content = json.dumps({"env": {"ANTHROPIC_MODEL": "custom-model"}})
        with self.request("/cc-switch/profiles", {"name": "custom", "content": content},
                          headers) as response:
            created = json.load(response)
        h_glm.needs_rehost = False
        updated = json.dumps({"env": {"ANTHROPIC_MODEL": "custom-model-2"}})
        result = json.load(self.request("/cc-switch/profiles/update", {
            "name": "custom", "content": updated, "revision": created["revision"]}, headers))
        self.assertEqual(result["affected_hosted"], 1)
        self.assertTrue(h_custom.needs_rehost)
        self.assertFalse(h_glm.needs_rehost)
        self.assertFalse(h_none.needs_rehost)
        h_custom.needs_rehost = False
        with urlopen(Request(self.base + "/cc-switch/profiles/custom",
                             method="DELETE")) as response:
            result = json.load(response)
        self.assertEqual(result, {"ok": True, "affected_hosted": 1})
        self.assertTrue(h_custom.needs_rehost)
        for host in (h_glm, h_none, h_custom, h_exited):
            host.needs_rehost = False
        with self.request("/cc-switch/global", {"profile": "glm", "confirm": True},
                          headers) as response:
            result = json.load(response)
        self.assertEqual(result["affected_hosted"], 3)
        self.assertTrue(h_glm.needs_rehost)
        self.assertTrue(h_none.needs_rehost)
        self.assertTrue(h_custom.needs_rehost)
        self.assertFalse(h_exited.needs_rehost)

    def test_cc_switch_invalidate_marks_hosted_by_scope(self):
        headers = {"Content-Type": "application/json"}
        other = self.root / "other"
        other.mkdir()
        subdir = self.project / "sub"
        subdir.mkdir()

        def fake(name, profile, cwd=None, status="running"):
            return SimpleNamespace(
                profile=profile, selected_profile=None, status=status,
                needs_rehost=False, hid=name, cwd=str(cwd or self.project))

        h_glm = fake("h-glm", "glm")
        h_gpt = fake("h-gpt", "gpt", cwd=subdir)
        h_other = fake("h-other", "glm", cwd=other)
        h_exited = fake("h-exit", "glm", status="exited")
        self.mon.hosted = {"h-glm": h_glm, "h-gpt": h_gpt,
                           "h-other": h_other, "h-exit": h_exited}

        with self.request("/cc-switch/invalidate", {"scope": "global"}, headers) as response:
            self.assertEqual(response.status, 200)
            result = json.load(response)
        self.assertEqual(result, {"affected_hosted": 3})
        for host in (h_glm, h_gpt, h_other):
            self.assertTrue(host.needs_rehost)
        self.assertFalse(h_exited.needs_rehost)

        for host in (h_glm, h_gpt, h_other, h_exited):
            host.needs_rehost = False
        result = json.load(self.request(
            "/cc-switch/invalidate", {"scope": "local", "cwd": str(self.project)}, headers))
        self.assertEqual(result, {"affected_hosted": 2})
        self.assertTrue(h_glm.needs_rehost)
        self.assertTrue(h_gpt.needs_rehost)
        self.assertFalse(h_other.needs_rehost)
        self.assertFalse(h_exited.needs_rehost)

        for host in (h_glm, h_gpt, h_other, h_exited):
            host.needs_rehost = False
        result = json.load(self.request(
            "/cc-switch/invalidate", {"scope": "profiles", "profiles": ["glm"]}, headers))
        self.assertEqual(result, {"affected_hosted": 2})
        self.assertTrue(h_glm.needs_rehost)
        self.assertFalse(h_gpt.needs_rehost)
        self.assertTrue(h_other.needs_rehost)
        self.assertFalse(h_exited.needs_rehost)

        # 非法载荷返回 400
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as caught:
            self.request("/cc-switch/invalidate", {"scope": "local"}, headers)
        self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(HTTPError) as caught:
            self.request("/cc-switch/invalidate", {"scope": "bad"}, headers)
        self.assertEqual(caught.exception.code, 400)

        # 经本机 CLI 通知也能标记存活托管（回环来源）
        for host in (h_glm, h_gpt, h_other, h_exited):
            host.needs_rehost = False
        affected = cc_switch_cli._notify_server(self.base, {"scope": "global"})
        self.assertEqual(affected, 3)
        self.assertTrue(h_glm.needs_rehost)

    def test_profiles_page_route_returns_spa(self):
        with self.request("/profiles") as response:
            self.assertEqual(response.headers.get_content_type(), "text/html")
            self.assertIn("Claude Sessions", response.read().decode("utf-8"))

    def test_new_and_hosted_forward_profile_parameter(self):
        headers = {"Content-Type": "application/json"}
        with patch.object(self.mon, "new_session", return_value=(202, {})) as new:
            json.load(self.request("/new", {"cwd": str(self.project), "text": "hi",
                                            "profile": "glm"}, headers))
        self.assertEqual(new.call_args.args[0], str(self.project))
        self.assertEqual(new.call_args.kwargs["profile"], "glm")
        with patch.object(self.mon, "host_session", return_value=(202, {})) as host:
            json.load(self.request("/hosted", {"cwd": str(self.project), "resume_id": "sid-1",
                                               "text": "hi", "profile": "glm"}, headers))
        self.assertEqual(host.call_args.kwargs["profile"], "glm")
        with patch.object(self.mon, "host_session", return_value=(202, {})) as host:
            json.load(self.request("/hosted", {"cwd": str(self.project), "resume_id": "sid-1",
                                               "text": "hi"}, headers))
        from session_preferences import UNSET
        self.assertIs(host.call_args.kwargs["profile"], UNSET)

    def wait_for(self, cond, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def _write_transcript(self, count):
        lines = []
        for i in range(count):
            lines.append(json.dumps({
                "type": "user", "timestamp": "2026-01-01T00:00:00Z",
                "message": {"content": f"m{i}"}}))
        path = self.project / "sid-1.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.sess.path = path

    def test_sessions_include_subagents_triggers_lazy_scan(self):
        with patch.object(self.mon, "scan_subagents_once") as scan:
            response = self.request("/sessions?include_subagents=1")
        scan.assert_called_once()
        self.assertEqual([item["id"] for item in json.load(response)], ["sid-1"])

    def test_percent_encoded_subagent_session_id_resolves(self):
        # 前端用 encodeURIComponent 拼会话 ID，`::` 会编码成 %3A%3A；
        # 服务端必须还原后再查会话，否则「查看子代理」永远 404
        self._write_transcript(1)
        subdir = self.project / "sid-1" / "subagents"
        subdir.mkdir(parents=True)
        # 子代理转录的每一行都带 isSidechain；查看子代理时不能当主转录的旁支跳过
        (subdir / "agent-abc123.jsonl").write_text(
            json.dumps({"type": "user", "isSidechain": True,
                        "timestamp": "2026-01-01T00:00:00Z",
                        "message": {"content": "子代理问题"}}) + "\n",
            encoding="utf-8")
        sid = "sid-1::agent-abc123"
        encoded = urllib.parse.quote(sid, safe="")
        detail = json.load(self.request("/sessions/" + encoded))
        self.assertEqual(detail["id"], sid)
        self.assertTrue(detail["is_subagent"])
        self.assertEqual(detail["parent_id"], "sid-1")
        messages = json.load(self.request("/sessions/" + encoded + "/messages"))
        self.assertEqual(self._message_texts(messages), ["子代理问题"])

    def test_messages_paging_default_and_before(self):
        self._write_transcript(250)
        first = json.load(self.request("/sessions/sid-1/messages"))
        self.assertEqual(first["total"], 250)
        self.assertEqual(len(first["messages"]), 100)
        self.assertEqual((first["start"], first["end"], first["has_more"]),
                         (150, 250, True))
        older = json.load(self.request("/sessions/sid-1/messages?before=150&limit=50"))
        self.assertEqual((older["start"], older["end"]), (100, 150))
        self.assertEqual(older["messages"][0]["parts"][0]["text"], "m100")
        newer = json.load(self.request("/sessions/sid-1/messages?from=240"))
        self.assertEqual([m["parts"][0]["text"] for m in newer["messages"]],
                         [f"m{i}" for i in range(240, 250)])

    def test_messages_tail_window_loads_earlier_chunks(self):
        self._write_transcript(250)
        with patch.object(config, "MSG_TAIL_BYTES", 500), \
                patch.object(config, "MSG_CHUNK_BYTES", 2000):
            page = json.load(self.request("/sessions/sid-1/messages?limit=100"))
            messages = list(page["messages"])
            self.assertLess(page["total"], 250)
            self.assertTrue(page["has_more"])
            for _ in range(100):
                if not page["has_more"]:
                    break
                page = json.load(self.request(
                    f"/sessions/sid-1/messages?before={page['start']}&limit=100"))
                messages = page["messages"] + messages
            else:
                self.fail("分页循环未结束")
        self.assertEqual(len(messages), 250)
        self.assertEqual(messages[0]["parts"][0]["text"], "m0")
        self.assertEqual(messages[-1]["parts"][0]["text"], "m249")

    @staticmethod
    def _message_texts(payload):
        return [part.get("text") for message in payload["messages"]
                for part in message.get("parts", []) if part.get("type") == "text"]

    @staticmethod
    def _message_line(text):
        return json.dumps({"type": "user", "message": {"content": text}}) + "\n"

    def test_messages_cache_is_isolated_by_transcript_path_for_same_sid(self):
        a = self.root / "a" / "same.jsonl"
        b = self.root / "b" / "same.jsonl"
        a.parent.mkdir()
        b.parent.mkdir()
        a.write_text(self._message_line("A-old") + self._message_line("A-new"), encoding="utf-8")
        b.write_text(self._message_line("B-old"), encoding="utf-8")
        sa = monitor.Session("same", a)
        sb = monitor.Session("same", b)
        sa.last_event_ts, sb.last_event_ts = 1, 2
        self.mon.sessions[str(a)], self.mon.sessions[str(b)] = sa, sb
        first = json.load(self.request("/sessions/same/messages"))
        sa.last_event_ts = 3
        second = json.load(self.request("/sessions/same/messages"))
        self.assertEqual(self._message_texts(first), ["B-old"])
        self.assertEqual(self._message_texts(second), ["A-old", "A-new"])

    def test_messages_offset_tracks_bytes_read_when_file_grows_after_stat(self):
        path = self.project / "grow.jsonl"
        path.write_text(self._message_line("one"), encoding="utf-8")
        extra = self._message_line("two")

        # 消息窗以打开的句柄采样身份/大小；仍要覆盖采样之后、读取之前发生的追加。
        real_fstat = http_api.os.fstat
        armed = True

        def growing_fstat(fd):
            nonlocal armed
            stamp = real_fstat(fd)
            if armed and stamp.st_ino == path.stat().st_ino:
                armed = False
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(extra)
            return stamp

        sess = monitor.Session("grow", path)
        self.mon.sessions[str(path)] = sess
        with patch.object(http_api.os, "fstat", growing_fstat):
            first = json.load(self.request("/sessions/grow/messages"))
        second = json.load(self.request("/sessions/grow/messages"))
        self.assertEqual(self._message_texts(first), ["one", "two"])
        self.assertEqual(self._message_texts(second), ["one", "two"])

    def test_messages_rewrite_changes_generation_but_append_does_not(self):
        path = self.sess.path
        def fetch():
            return json.load(self.request("/sessions/sid-1/messages"))
        path.write_bytes(self._message_line("old").encode())
        old = fetch()
        self.assertIsInstance(old["generation"], str)
        path.write_bytes(self._message_line("new").encode())
        new = fetch()
        self.assertEqual(self._message_texts(new), ["new"])
        self.assertNotEqual(old["generation"], new["generation"])
        path.write_bytes((self._message_line("replacement") + self._message_line("2")).encode())
        grown = fetch()
        self.assertEqual(self._message_texts(grown), ["replacement", "2"])
        self.assertNotEqual(new["generation"], grown["generation"])
        with path.open("ab") as f:
            f.write(self._message_line("3").encode())
        append = fetch()
        self.assertEqual(self._message_texts(append), ["replacement", "2", "3"])
        self.assertEqual(grown["generation"], append["generation"])
        # 轮换到新文件，即使前缀完全一样也不沿用旧游标。
        tmp = path.with_suffix(".new")
        tmp.write_bytes(path.read_bytes() + self._message_line("4").encode())
        tmp.replace(path)
        self.assertNotEqual(fetch()["generation"], append["generation"])

    def test_messages_reconcile_updates_old_tool_without_new_message(self):
        tool = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pwd"}}
        rows = json.dumps({"type": "assistant", "message": {"content": [tool]}}) + "\n"
        rows += "".join(self._message_line(str(i)) for i in range(25))
        self.sess.path.write_bytes(rows.encode())
        endpoint = "/sessions/sid-1/messages"
        first = json.load(self.request(endpoint))
        note = {"type": "user", "isMeta": True, "sourceToolUseID": "t1", "message": {"content": "n"}}
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "/work"}
        with self.sess.path.open("ab") as f:
            for row in (note, {"type": "user", "message": {"content": [result]}}):
                f.write((json.dumps(row) + "\n").encode())
        update = json.load(self.request(endpoint + "?from=26&reconcile=t1,missing,t1"))
        self.assertEqual(update["messages"], [])
        self.assertEqual(update["total"], first["total"])
        self.assertEqual(update["generation"], first["generation"])
        current = json.load(self.request(endpoint))["messages"][0]["parts"][0]
        self.assertEqual(update["updates"], [current])
        self.assertEqual(current["notes"], ["n"])
        self.assertEqual(current["result"]["text"], "/work")
        self.assertEqual(current["tool_use_id"], "t1")
        with self.assertRaises(HTTPError) as error:
            self.request(endpoint + "?reconcile=" + ",".join(map(str, range(101))))
        self.assertEqual(error.exception.code, 400)

    def test_tool_full_text_after_partial_line_and_rewrite(self):
        path = self.sess.path
        prefix = self._message_line("正文" * 6000).encode()
        stdout = "<script>" + "输出🌟" * 4000 + "末尾"
        record = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "短摘要"}]},
            "toolUseResult": {"stdout": stdout, "stderr": "警告"}}
        raw = json.dumps(record, ensure_ascii=False).encode() + b"\r\n"
        path.write_bytes(prefix + raw[:200])
        page = json.load(self.request("/sessions/sid-1/messages"))
        self.assertEqual(self._message_texts(page), ["正文" * 6000])
        with path.open("ab") as stream:
            stream.write(raw[200:])
        page = json.load(self.request("/sessions/sid-1/messages?from=1"))
        part = page["messages"][0]["parts"][0]
        self.assertEqual(part["text"], stdout[:8000] + "…")
        self.assertNotIn("末尾", str(page))
        url = "/sessions/sid-1/tool-result?ref=" + part["full_ref"]
        with self.request(url) as res:
            self.assertEqual(res.headers.get_content_type(), "text/plain")
            self.assertEqual(res.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(res.headers["Cache-Control"], "no-store")
            self.assertEqual(res.read().decode(), stdout + "\n[stderr]\n警告")
        path.write_bytes(prefix + raw.replace("末尾".encode(), "改写".encode()))
        with self.assertRaises(HTTPError) as err:
            self.request(url)
        self.assertEqual(err.exception.code, 409)
        with self.assertRaises(HTTPError) as err:
            self.request("/sessions/sid-1/tool-result?ref=bad")
        self.assertEqual(err.exception.code, 400)

    def test_tool_full_text_older_page_and_multiple_results(self):
        texts = ["a" * 8000, "b" * 8001, "c" * 8002]
        results = [{"type": "tool_result", "tool_use_id": str(i), "content": text}
                   for i, text in enumerate(texts)]
        row = json.dumps({"type": "user", "message": {"content": results}}) + "\n"
        self.sess.path.write_bytes((self._message_line("前") + row + self._message_line("后")).encode())
        with patch.object(config, "MSG_TAIL_BYTES", 10), patch.object(config, "MSG_CHUNK_BYTES", 10):
            json.load(self.request("/sessions/sid-1/messages"))
            older = json.load(self.request("/sessions/sid-1/messages?before=0"))
        parts = older["messages"][0]["parts"]
        self.assertNotIn("full_ref", parts[0])
        for part, text in zip(parts[1:], texts[1:], strict=True):
            url = "/sessions/sid-1/tool-result?ref=" + part["full_ref"]
            self.assertEqual(self.request(url).read().decode(), text)

    def test_tool_full_text_merged_subagent_diff(self):
        self.sess.is_subagent = True
        tool = {"type": "assistant", "isSidechain": True, "message": {"content": [
            {"type": "tool_use", "id": "t", "name": "Edit"}]}}
        diff = "+" + "x" * 8100
        result = {"type": "user", "isSidechain": True, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t"}]},
            "toolUseResult": {"structuredPatch": [{"lines": [diff]}]}}
        self.sess.path.write_text(json.dumps(tool) + "\n" + json.dumps(result) + "\n", encoding="utf-8")
        page = json.load(self.request("/sessions/sid-1/messages"))
        merged = page["messages"][0]["parts"][0]["result"]
        url = "/sessions/sid-1/tool-result?ref=" + merged["full_ref"]
        self.assertEqual(self.request(url).read().decode(), "@@ -0,0 +0,0 @@\n" + diff)

    def test_messages_older_chunk_absorbs_orphan_tool_result(self):
        tool = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pwd"}}]}}) + "\n"
        result = json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "/work"}]}}) + "\n"
        path = self.project / "sid-1.jsonl"
        path.write_text(tool + result, encoding="utf-8")
        self.sess.path = path
        with patch.object(config, "MSG_TAIL_BYTES", len(result.encode())), \
                patch.object(config, "MSG_CHUNK_BYTES", len(tool.encode())):
            first = json.load(self.request("/sessions/sid-1/messages"))
            self.assertEqual(first["messages"][0]["parts"][0]["type"], "tool_result")
            older = json.load(self.request("/sessions/sid-1/messages?before=0&limit=100"))
        self.assertEqual(older["total"], 1)
        self.assertEqual(older["shift"], 0)
        self.assertEqual(len(older["messages"]), 1)
        part = older["messages"][0]["parts"][0]
        self.assertEqual(part["type"], "tool")
        self.assertEqual(part["result"]["text"], "/work")

    def test_messages_older_chunk_absorbs_orphan_note(self):
        tool = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Skill"}]}}) + "\n"
        note = json.dumps({"type": "user", "isMeta": True, "sourceToolUseID": "t1",
                           "message": {"content": "n"}}) + "\n"
        self.sess.path.write_bytes((tool + note).encode())
        with patch.object(config, "MSG_TAIL_BYTES", len(note.encode())):
            first = json.load(self.request("/sessions/sid-1/messages"))
            self.assertEqual(first["messages"][0]["parts"], [
                {"type": "tool_note", "tool_use_id": "t1", "text": "n"}])
            older = json.load(self.request("/sessions/sid-1/messages?before=0"))
        self.assertEqual(older["generation"], first["generation"])
        self.assertEqual((older["total"], older["shift"]), (1, 0))
        self.assertEqual(older["messages"][0]["parts"][0]["notes"], ["n"])

    def test_messages_cache_skips_active_oldest_when_evicting(self):
        paths = []
        for i in range(3):
            path = self.project / f"s{i}.jsonl"
            path.write_bytes(self._message_line(str(i)).encode())
            self.mon.sessions[str(path)] = monitor.Session(f"s{i}", path)
            paths.append(str(path))
        for i in range(2):
            json.load(self.request(f"/sessions/s{i}/messages"))
        with self.mon.msg_locks_guard:
            self.mon.msg_active[paths[0]] += 1
            lock = self.mon.msg_locks[paths[0]]
        with patch.object(config, "MSG_CACHE_SESSION_LIMIT", 2):
            json.load(self.request("/sessions/s2/messages"))
        self.assertEqual(set(self.mon.msg_cache), {paths[0], paths[2]})
        self.assertIs(self.mon.msg_locks[paths[0]], lock)
        self.assertNotIn(paths[1], self.mon.msg_locks)

    def test_messages_cache_evicts_least_recently_used_file(self):
        for index in range(9):
            path = self.project / f"s{index}.jsonl"
            path.write_text(self._message_line(f"m{index}"), encoding="utf-8")
            sess = monitor.Session(f"s{index}", path)
            self.mon.sessions[str(path)] = sess
            response = json.load(self.request(f"/sessions/s{index}/messages"))
            self.assertEqual(response["total"], 1)
        self.assertEqual(len(self.mon.msg_cache), 8)
        self.assertNotIn(str(self.project / "s0.jsonl"), self.mon.msg_cache)
        self.assertIn(str(self.project / "s8.jsonl"), self.mon.msg_cache)

    def test_messages_cache_evicts_lru_when_byte_budget_exceeded(self):
        paths = []
        for index in range(2):
            path = self.project / f"image-cache-{index}.jsonl"
            path.write_text(self._message_line("x" * 100), encoding="utf-8")
            self.mon.sessions[str(path)] = monitor.Session(f"cache-{index}", path)
            paths.append(str(path))
        json.load(self.request("/sessions/cache-0/messages"))
        budget = self.mon.msg_cache[paths[0]]["bytes"]
        with patch.object(config, "MSG_CACHE_MAX_BYTES", budget):
            json.load(self.request("/sessions/cache-1/messages"))
        self.assertNotIn(paths[0], self.mon.msg_cache)
        self.assertIn(paths[1], self.mon.msg_cache)
        self.assertLessEqual(self.mon.msg_cache[paths[1]]["bytes"], budget)

    def test_messages_paging_rejects_bad_params(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/messages?before=1&from=2")
        self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/messages?limit=0")
        self.assertEqual(error.exception.code, 400)

    def test_emit_transient_does_not_touch_recent_or_webhook(self):
        self.mon.first_scan_done = True
        self.mon.webhook = "http://invalid.example/hook"
        q = queue.Queue()
        self.mon.subscribers.append(q)
        self.mon.emit(self.sess, "turn_delta", {"text": "hi"}, transient=True)
        self.assertEqual(list(self.sess.recent), [])
        event = q.get_nowait()
        self.assertEqual(event["type"], "turn_delta")
        self.assertEqual(event["seq"], 1)

    def test_webhook_events_ordered_single_worker_without_transient(self):
        # webhook 由单 worker 顺序发送：保序、不随事件数起线程、transient 不进队列
        mon = monitor.Monitor(600, webhook="http://hook.invalid/x")
        mon.first_scan_done = True
        sess = monitor.Session("w1", self.project / "w1.jsonl")
        mon.sessions[str(sess.path)] = sess
        sent = []
        idents = set()
        done = threading.Event()

        def fake_post(ev):
            sent.append(ev["type"])
            idents.add(threading.get_ident())
            if ev["type"] == "last":
                done.set()

        with patch.object(mon, "_post", fake_post):
            for kind in ("a", "b", "c"):
                mon.emit(sess, kind, {})
            mon.emit(sess, "transient_kind", {}, transient=True)
            mon.emit(sess, "last", {})
            self.assertTrue(done.wait(2), "webhook worker 应顺序处理完事件")

        self.assertEqual(sent, ["a", "b", "c", "last"])
        self.assertEqual(len(idents), 1, "全部事件应由同一个 worker 线程发送")

    def test_webhook_queue_full_drops_event_without_raising(self):
        mon = monitor.Monitor(600, webhook="http://hook.invalid/x")
        mon.first_scan_done = True
        sess = monitor.Session("w1", self.project / "w1.jsonl")
        mon.sessions[str(sess.path)] = sess

        class FullQueue:
            def put_nowait(self, item):
                raise queue.Full

        with patch.object(mon, "webhook_queue", FullQueue()):
            mon.emit(sess, "kind", {})   # 队列满只丢弃，不抛给 emit 调用方

    def test_json_responses_use_compact_separators(self):
        body = urlopen(self.base + "/healthz").read().decode("utf-8")
        self.assertNotIn("\n", body)
        self.assertEqual(json.loads(body), {"ok": True, "sessions": 1,
                                            "scan_alive": None, "last_scan_success": None})
        self.mon.scan_thread = self.thread
        self.mon.last_scan_success = 123.5
        self.assertEqual(json.load(self.request("/healthz")), {
            "ok": True, "sessions": 1, "scan_alive": True, "last_scan_success": 123.5})
        self.mon.scan_thread = SimpleNamespace(is_alive=lambda: False)
        with self.assertRaises(HTTPError) as error:
            self.request("/healthz")
        self.assertEqual(error.exception.code, 503)
        self.assertEqual(json.load(error.exception), {
            "ok": False, "sessions": 1, "scan_alive": False, "last_scan_success": 123.5})

    def test_sse_snapshot_seq_precedes_events_during_collection(self):
        # snapshot 的 seq 必须在采集数据前分配：采集期间发出的事件 seq
        # 都大于 snapshot seq，客户端按 seq 去重不会丢掉这些增量
        self.mon.first_scan_done = True
        events = queue.Queue()
        self.mon.subscribers.append(events)
        original_map = self.mon.project_map
        emitted = []

        def map_and_emit():
            if not emitted:
                emitted.append(True)
                self.mon.emit(self.sess, "user_message", {"text": "late"})
            return original_map()

        handler = monitor.make_handler(self.mon, 3)
        writes = []

        class FakeWfile:
            def write(self, data):
                writes.append(data)
                if len(writes) >= 2:
                    raise OSError("stop")   # 拿到 snapshot 帧即可断开

            def flush(self):
                pass

        fake = SimpleNamespace(
            wfile=FakeWfile(), send_response=lambda *a: None,
            send_header=lambda *a: None, end_headers=lambda *a: None)
        fake._snapshot = lambda only: handler._snapshot(fake, only)
        with patch.object(self.mon, "project_map", map_and_emit):
            try:
                handler._sse(fake, None)
            except OSError:
                pass
        frame = b"".join(writes).decode("utf-8", "replace")
        snapshot_seq = json.loads(
            frame[frame.index("data: ") + 6:frame.index("\n", frame.index("data: "))])["seq"]
        event = events.get_nowait()
        self.assertLess(snapshot_seq, event["seq"])

    def test_hook_resolves_session_under_monitor_lock(self):
        # hook 请求与扫描线程并发：by_sid 遍历 sessions 必须持 mon.lock，
        # 否则字典尺寸变化会抛 RuntimeError
        self.mon.hook_token = "tok"
        self.mon.first_scan_done = True
        lock_held = []
        original_by_sid = self.mon.by_sid

        def locked_by_sid(sid):
            free = self.mon.lock.acquire(blocking=False)
            if free:
                self.mon.lock.release()
            lock_held.append(not free)
            return original_by_sid(sid)

        real_init = monitor.Interaction.__init__

        def init_spy(inter, *args, **kwargs):
            real_init(inter, *args, **kwargs)

            def wait_spy(timeout=None):
                return True

            inter.event.wait = wait_spy

        payload = {"session_id": "sid-1", "tool_use_id": "t1",
                   "tool_name": "AskUserQuestion",
                   "tool_input": {"questions": [
                       {"question": "Q1", "options": [{"label": "A"}]}]}}
        with patch.object(self.mon, "by_sid", locked_by_sid), \
                patch.object(monitor.Interaction, "__init__", init_spy):
            json.load(self.request("/hook/PreToolUse", payload,
                                   {"Content-Type": "application/json",
                                    "X-Monitor-Token": "tok"}))
        self.assertTrue(lock_held, "hook 流程应调用 by_sid")
        self.assertTrue(all(lock_held), "by_sid 必须在 mon.lock 内调用")

    def test_sse_connection_starts_with_snapshot(self):
        response = urlopen(self.base + "/events", timeout=5)
        lines = []
        try:
            while True:
                line = response.readline().decode().rstrip("\n")
                lines.append(line)
                if line == "" and any(x.startswith("data:") for x in lines):
                    break
        finally:
            response.close()
        self.assertIn("event: snapshot", lines)
        data = json.loads([x for x in lines if x.startswith("data:")][0][5:])
        self.assertIn("sessions", data["data"])
        self.assertIn("interactions", data["data"])
        self.assertIsInstance(data["seq"], int)

    def test_choice_requires_all_answers(self):
        hosted = type("H", (), {"hid": None, "session_id": "sid-1"})()
        inter = monitor.Interaction("c1", hosted, {"tool_name": "AskUserQuestion"},
                                    kind="choice",
                                    questions=[{"question": "Q1"}])
        self.mon.interactions["c1"] = inter
        code, _ = self.mon.respond_interaction("c1", {"behavior": "allow"})
        self.assertEqual(code, 400)
        code, _ = self.mon.respond_interaction(
            "c1", {"behavior": "allow", "answers": {"Q1": "A"}})
        self.assertEqual(code, 200)
        self.assertEqual(inter.answers, {"Q1": "A"})

    def test_hook_client_round_trip(self):
        self.mon.http_port = self.server.server_port
        self.mon.hook_token = "tok"
        result = subprocess.run(
            self.mon.hook_command(), shell=True,
            input=json.dumps({"tool_name": "Bash", "note": "中文"}, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {})

    def test_hook_wait_uses_unlimited_timeout_when_permission_timeout_zero(self):
        # --permission-timeout 0 的语义是无限等待：hook 路径不能截断成 3600 秒
        for permission_timeout, expected in ((0, None), (300, 300)):
            with self.subTest(permission_timeout=permission_timeout):
                self.mon.permission_timeout = permission_timeout
                self.mon.hook_token = "tok"
                self.mon.first_scan_done = True
                waits = []
                real_init = monitor.Interaction.__init__

                def init_spy(inter, *args, **kwargs):
                    real_init(inter, *args, **kwargs)

                    def wait_spy(timeout=None):
                        waits.append(timeout)
                        return True

                    inter.event.wait = wait_spy

                payload = {"session_id": "sid-1", "tool_use_id": "t1",
                           "tool_name": "AskUserQuestion",
                           "tool_input": {"questions": [
                               {"question": "Q1", "options": [{"label": "A"}]}]}}
                with patch.object(monitor.Interaction, "__init__", init_spy):
                    result = json.load(self.request(
                        "/hook/PreToolUse", payload,
                        {"Content-Type": "application/json", "X-Monitor-Token": "tok"}))
                self.assertEqual(waits, [expected])
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_hook_client_maps_zero_timeout_to_unlimited(self):
        captured = {}

        class FakeResp:
            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(req, timeout=None):
            captured["timeout"] = timeout
            return FakeResp()

        fake_opener = SimpleNamespace(open=fake_open)
        with patch.object(sys, "stdin",
                          SimpleNamespace(buffer=io.BytesIO(b"{}"))), \
                patch.object(hook.urllib.request, "build_opener",
                             return_value=fake_opener):
            monitor.hook_client(["--port", "1234", "--token", "tok",
                                 "--timeout", "0"])
        self.assertIsNone(captured["timeout"])

    def test_hook_command_carries_permission_timeout(self):
        self.mon.http_port = 1234
        self.mon.hook_token = "tok"
        self.mon.permission_timeout = 0
        self.assertIn("--timeout 0", self.mon.hook_command())

    def test_hook_requires_token(self):
        self.mon.hook_token = "tok"
        with self.assertRaises(HTTPError) as error:
            self.request("/hook/PreToolUse", {"tool_name": "AskUserQuestion"},
                         {"Content-Type": "application/json"})
        self.assertEqual(error.exception.code, 401)

    def test_hook_non_question_returns_empty(self):
        self.mon.hook_token = "tok"
        result = json.load(self.request(
            "/hook/PreToolUse", {"tool_name": "Bash"},
            {"Content-Type": "application/json", "X-Monitor-Token": "tok"}))
        self.assertEqual(result, {})

    def test_hook_blocks_until_answered(self):
        self.mon.hook_token = "tok"
        payload = {"session_id": "sid-1", "tool_use_id": "t1",
                   "tool_name": "AskUserQuestion",
                   "tool_input": {"questions": [
                       {"question": "Q1", "options": [{"label": "A"}]}]}}
        box = {}

        def call():
            box["resp"] = json.load(self.request(
                "/hook/PreToolUse", payload,
                {"Content-Type": "application/json", "X-Monitor-Token": "tok"}))

        thread = threading.Thread(target=call)
        thread.start()
        self.assertTrue(self.wait_for(
            lambda: self.mon.pending_interactions("sid-1")))
        inter = self.mon.pending_interactions("sid-1")[0]
        self.assertEqual(inter["kind"], "choice")
        code, _ = self.mon.respond_interaction(
            inter["id"], {"behavior": "allow", "answers": {"Q1": "A"}})
        self.assertEqual(code, 200)
        thread.join(timeout=5)
        self.assertEqual(
            box["resp"]["hookSpecificOutput"]["updatedInput"]["answers"],
            {"Q1": "A"})

    def test_interactions_endpoint(self):
        hosted = type("H", (), {"hid": "h1", "session_id": "sid-1"})()
        inter = monitor.Interaction("r1", hosted, {
            "tool_name": "Bash", "tool_use_id": "t1", "input": {"command": "ls"}})
        self.mon.interactions["r1"] = inter
        result = json.load(self.request("/interactions?session=sid-1"))
        self.assertEqual(result["interactions"][0]["tool_name"], "Bash")
        self.assertEqual(result["interactions"][0]["preview"]["kind"], "text")

    def test_default_approval_is_full_but_saved_mode_wins(self):
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["approval"], "full")
        self.mon.approvals.set("sid-1", "ask")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["approval"], "ask")

    def test_approval_names_all_five_modes_when_rejecting(self):
        code, resp = self.mon.set_approval("sid-1", "bypass")
        self.assertEqual((code, resp["error"]), (400, "approval 必须是 ask / auto / full / plan / acceptEdits"))
        code, resp = self.mon.host_session(str(self.project), None, "hi", approval="bypass")
        self.assertEqual(code, 400)
        self.assertIn("plan / acceptEdits", resp["error"])

    def test_approval_endpoint_persists(self):
        response = self.request("/sessions/sid-1/approval", {"approval": "full"},
                                {"Content-Type": "application/json"})
        self.assertEqual(json.load(response)["approval"], "full")
        self.assertEqual(self.mon.approvals.get("sid-1"), "full")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["approval"], "full")

    def test_interrupted_is_projected_and_endpoints_route(self):
        self.assertIsNone(json.load(self.request("/sessions"))[0].get("interrupted"))
        json_headers = {"Content-Type": "application/json"}
        self.mon.turn_ledger.begin("sid-1", {
            "cwd": str(self.project), "started_at": 1.0, "prompt": "半截活", "approval": "full",
            "effort": None, "model": None, "hosted_id": "h-dead"})
        item = next(s for s in json.load(self.request("/sessions")) if s["id"] == "sid-1")
        self.assertEqual(item["interrupted"]["prompt"], "半截活")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["interrupted"]["prompt"], "半截活")
        # 会话级与全局 SSE 快照都带 interrupted：断线重连后横幅靠它对账
        self.assertEqual(self.snapshot("sid-1")[0]["interrupted"]["prompt"], "半截活")
        self.assertEqual(self.snapshot()[0]["interrupted"]["prompt"], "半截活")
        self.assertEqual(json.load(self.request("/sessions/sid-1/dismiss-interrupted", data={},
                                           headers=json_headers)), {"ok": True})
        self.assertIsNone(self.mon.turn_ledger.get("sid-1"))
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/resume", data={}, headers=json_headers)
        self.assertEqual(error.exception.code, 409)
        # 与其他执行类写接口一样要求 JSON 内容类型：表单发不出的类型，跨站页面伪造不了
        with patch.object(self.mon, "resume_interrupted") as resume:
            with self.assertRaises(HTTPError) as error:
                self.request("/sessions/sid-1/resume", {})
            self.assertEqual(error.exception.code, 415)
            resume.assert_not_called()

    def test_turn_records_nobody_owns_are_pruned(self):
        rec = {"cwd": str(self.project), "prompt": "半截活", "approval": "full",
               "effort": None, "model": None, "hosted_id": "h-dead"}
        self.mon.turn_ledger.begin("sid-1", dict(rec, started_at=1.0))       # 会话还在
        self.mon.turn_ledger.begin("sid-gone", dict(rec, started_at=1.0))    # 转录已清理
        self.mon.turn_ledger.begin("sid-new", dict(rec, started_at=time.time()))   # 刚登记，可能还没被扫到
        with patch("builtins.print"):
            self.mon._prune_turn_ledger()
        self.assertEqual(sorted(self.mon.turn_ledger.all()), ["sid-1", "sid-new"])

    def test_resume_rejects_cross_origin_before_rehosting(self):
        self.mon.turn_ledger.begin("sid-1", {
            "cwd": str(self.project), "started_at": 1.0, "prompt": "半截活", "approval": "full",
            "effort": None, "model": None, "hosted_id": "h-dead"})
        for action in ("resume", "dismiss-interrupted"):
            with self.subTest(action=action), \
                    patch.object(self.mon, "resume_interrupted") as resume, \
                    patch.object(self.mon, "dismiss_interrupted") as dismiss:
                with self.assertRaises(HTTPError) as error:
                    self.request("/sessions/sid-1/" + action, {},
                                 {"Origin": "http://evil.invalid"})
                self.assertEqual(error.exception.code, 403)
                resume.assert_not_called()
                dismiss.assert_not_called()
        # 忽略不查会话、只看登记表：没有记录（包括不认识的会话）一律 409
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/missing/dismiss-interrupted", data={},
                         headers={"Content-Type": "application/json"})
        self.assertEqual(error.exception.code, 409)

    def test_interrupt_non_hosted_returns_409(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/interrupt", {},
                         {"Content-Type": "application/json"})
        self.assertEqual(error.exception.code, 409)

    def test_live_approval_switch_failure_does_not_persist(self):
        class FakeHost:
            def alive(self):
                return True

            def set_approval(self, mode):
                raise RuntimeError("切换失败")

        self.mon.hosted_by_sid["sid-1"] = FakeHost()
        with patch.object(self.mon.approvals, "set") as save:
            code, _ = self.mon.set_approval("sid-1", "auto")
        self.assertEqual(code, 409)
        save.assert_not_called()

    def test_live_approval_switch_persists_after_success(self):
        calls = []

        class FakeHost:
            def alive(self):
                return True

            def set_approval(self, mode):
                calls.append(("host", mode))

        self.mon.hosted_by_sid["sid-1"] = FakeHost()
        real_set = self.mon.approvals.set
        def record(sid, mode):
            calls.append(("disk", mode))
            return real_set(sid, mode)
        with patch.object(self.mon.approvals, "set", side_effect=record):
            code, _ = self.mon.set_approval("sid-1", "full")
        self.assertEqual(code, 200)
        self.assertEqual(calls, [("host", "full"), ("disk", "full")])

    def test_respond_cross_origin_rejected(self):
        hosted = type("H", (), {"hid": "h1", "session_id": "sid-1"})()
        inter = monitor.Interaction("r1", hosted, {"tool_name": "Bash", "input": {}})
        self.mon.interactions["r1"] = inter
        with self.assertRaises(HTTPError) as error:
            self.request("/interactions/r1/respond", {"behavior": "allow"},
                         {"Content-Type": "application/json", "Origin": "http://evil.invalid"})
        self.assertEqual(error.exception.code, 403)
        self.assertEqual(inter.state, "pending")

    def test_effort_endpoint_persists_and_validates(self):
        headers = {'Content-Type': 'application/json'}
        result = json.load(self.request('/sessions/sid-1/effort',
                                        {'effort': 'high'}, headers))
        self.assertEqual(result, {'effort': 'high'})
        self.assertEqual(self.mon.efforts.get('sid-1'), 'high')
        detail = json.load(self.request('/sessions/sid-1'))
        self.assertEqual(detail['effort'], 'high')
        self.assertEqual(detail['commands'], [])
        try:
            self.request('/sessions/sid-1/effort', {'effort': 'ultra'}, headers)
            self.fail('应返回 400')
        except HTTPError as e:
            self.assertEqual(e.code, 400)
        # default 清除
        result = json.load(self.request('/sessions/sid-1/effort',
                                        {'effort': 'default'}, headers))
        self.assertEqual(result, {'effort': 'default'})
        self.assertIsNone(self.mon.efforts.get('sid-1'))


    def test_commands_endpoint_scans_user_and_project_dirs(self):
        user_commands = config.CLAUDE_DIR / "commands"
        user_commands.mkdir(parents=True)
        (user_commands / "global.md").write_text("# /global", encoding="utf-8")
        (user_commands / "notes.txt").write_text("not a command", encoding="utf-8")
        project_commands = self.project / ".claude" / "commands"
        (project_commands / "sub").mkdir(parents=True)
        (project_commands / "sub" / "dep.md").write_text("# /dep", encoding="utf-8")
        with self.assertRaises(HTTPError) as ctx:
            self.request('/commands?cwd=' + urllib.parse.quote(str(self.root / "unknown")))
        self.assertEqual(ctx.exception.code, 400)
        result = json.load(self.request('/commands?cwd=' + urllib.parse.quote(str(self.project))))
        self.assertEqual(result, {'commands': ['global', 'sub/dep']})

    def test_detail_commands_fall_back_to_static_scan_when_not_hosted(self):
        # 未托管会话没有 init 广播，detail 的指令目录回退到文件系统静态扫描
        skills = self.project / ".claude" / "skills" / "deploy"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_text("deploy", encoding="utf-8")
        detail = json.load(self.request('/sessions/sid-1'))
        self.assertEqual(detail['commands'], ['deploy'])
        self.assertFalse(detail['hosted'])

    def test_system_endpoint_returns_snapshot(self):
        fake = SimpleNamespace(
            cpu_percent=lambda interval=None, percpu=False: [11.0, 22.0] if percpu else 99.0,
            virtual_memory=lambda: SimpleNamespace(total=8 * 2**30, used=4 * 2**30,
                                                   available=4 * 2**30, percent=50.0),
            swap_memory=lambda: SimpleNamespace(total=2 * 2**30, used=2**30, percent=50.0),
            boot_time=lambda: time.time() - 3600,
        )
        with patch.object(system, "psutil", fake):
            result = json.load(self.request('/system'))
        # cpu_percent 必须来自 per-core 列表的均值（非 percpu 值 99.0 不应出现）
        self.assertEqual(result['cpu_percent'], 16.5)
        self.assertEqual(result['cpu_cores'], [11.0, 22.0])
        self.assertEqual(result['mem_total'], 8 * 2**30)
        self.assertEqual(result['mem_percent'], 50.0)
        self.assertEqual(result['swap_total'], 2 * 2**30)
        self.assertGreaterEqual(result['uptime'], 3599)
        self.assertTrue(result['hostname'])

    def test_usage_stats_endpoint_passes_days_and_treats_bad_days_as_all(self):
        with patch.object(self.mon, "usage_report", return_value={"days": []}) as report:
            json.load(self.request("/usage/stats?days=14"))
            report.assert_called_once_with(14)
            report.reset_mock()
            json.load(self.request("/usage/stats?days=abc"))
            report.assert_called_once_with(None)
            report.reset_mock()
            json.load(self.request("/usage/stats"))
            report.assert_called_once_with(None)

    def test_system_endpoint_handles_edge_cases(self):
        edge = SimpleNamespace(
            cpu_percent=lambda interval=None, percpu=False: [],
            virtual_memory=lambda: SimpleNamespace(total=1, used=0, available=1, percent=0.0),
            swap_memory=lambda: SimpleNamespace(total=0, used=0, percent=0.0),
            boot_time=lambda: time.time() + 100,
        )
        with patch.object(system, "psutil", edge):
            result = json.load(self.request('/system'))
        self.assertEqual(result['cpu_percent'], 0.0)
        self.assertEqual(result['cpu_cores'], [])
        self.assertEqual(result['uptime'], 0)

    def test_power_command_platform_matrix(self):
        with patch.object(system.sys, "platform", "win32"):
            self.assertEqual(monitor.power_command("restart"), ["shutdown", "/r", "/t", "3"])
            self.assertEqual(monitor.power_command("shutdown"), ["shutdown", "/s", "/t", "3"])
            self.assertEqual(monitor.power_command("sleep"),
                             ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        with patch.object(system.sys, "platform", "linux"):
            self.assertEqual(monitor.power_command("restart"), ["systemctl", "reboot"])
            self.assertEqual(monitor.power_command("shutdown"), ["systemctl", "poweroff"])
            self.assertEqual(monitor.power_command("sleep"), ["systemctl", "suspend"])
        with self.assertRaises(ValueError):
            monitor.power_command("halt")

    def test_power_endpoint_spawns_command(self):
        calls = []
        commands = {"restart": ["x", "r"], "shutdown": ["x", "off"], "sleep": ["x", "s"]}
        with patch.object(system, "power_command", lambda action: commands[action]), \
             patch.object(system.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd)):
            result = json.load(self.request('/system/power', {"action": "restart"},
                                            {"Content-Type": "application/json"}))
            result_off = json.load(self.request('/system/power', {"action": "shutdown"},
                                                {"Content-Type": "application/json"}))
        self.assertEqual(result, {"ok": True})
        self.assertEqual(result_off, {"ok": True})
        self.assertEqual(calls, [["x", "r"], ["x", "off"]])

    def test_power_endpoint_rejects_unknown_action(self):
        with self.assertRaises(HTTPError) as ctx:
            self.request('/system/power', {"action": "halt"}, {"Content-Type": "application/json"})
        self.assertEqual(ctx.exception.code, 400)

    def test_power_endpoint_reports_spawn_failure(self):
        commands = {"restart": ["x", "r"]}
        def boom(cmd, **kw):
            raise OSError("no such file")
        with patch.object(system, "power_command", lambda action: commands[action]), \
             patch.object(system.subprocess, "Popen", boom):
            with self.assertRaises(HTTPError) as ctx:
                self.request('/system/power', {"action": "restart"},
                             {"Content-Type": "application/json"})
            self.assertEqual(ctx.exception.code, 500)

    def test_power_endpoint_rejects_non_dict_body(self):
        # 非法 JSON 请求体（JSON 数组）取不到 action，走 ValueError 分支返回 400
        with self.assertRaises(HTTPError) as ctx:
            self.request('/system/power', ["restart"], {"Content-Type": "application/json"})
        self.assertEqual(ctx.exception.code, 400)

    def test_power_endpoint_requires_json_content_type(self):
        with self.assertRaises(HTTPError) as ctx:
            self.request('/system/power', {"action": "restart"}, {})
        self.assertEqual(ctx.exception.code, 415)

    def test_system_endpoint_unavailable_without_psutil(self):
        with patch.object(system, "psutil", None):
            with self.assertRaises(HTTPError) as ctx:
                self.request('/system')
            self.assertEqual(ctx.exception.code, 503)

    def test_sleep_timer_set_query_and_replace(self):
        headers = {'Content-Type': 'application/json'}
        try:
            result = json.load(self.request('/system/sleep-timer', {"minutes": 30}, headers))
            self.assertTrue(result['ok'])
            self.assertGreaterEqual(result['remaining'], 1795)
            self.assertLessEqual(result['remaining'], 1800)
            snapshot = json.load(self.request('/system'))
            self.assertIsNotNone(snapshot['sleep_timer_remaining'])
            # 重复设定替换旧定时
            result = json.load(self.request('/system/sleep-timer', {"minutes": 15}, headers))
            self.assertGreaterEqual(result['remaining'], 895)
            self.assertLessEqual(result['remaining'], 900)
        finally:
            json.load(self.request('/system/sleep-timer', {"minutes": 0}, headers))

    def test_sleep_timer_cancel_stops_timer(self):
        headers = {'Content-Type': 'application/json'}
        with patch.object(core.threading, "Timer") as timer_cls:
            json.load(self.request('/system/sleep-timer', {"minutes": 30}, headers))
            self.assertTrue(timer_cls.called)
            result = json.load(self.request('/system/sleep-timer', {"minutes": 0}, headers))
            timer_cls.return_value.cancel.assert_called()
            self.assertIsNone(result['remaining'])
        snapshot = json.load(self.request('/system'))
        self.assertIsNone(snapshot['sleep_timer_remaining'])

    def test_sleep_timer_rejects_invalid_minutes(self):
        headers = {'Content-Type': 'application/json'}
        # json.dumps 会把 inf/nan 编码成 Infinity/NaN 字面量，服务端 json.loads 照单全收，
        # 必须在 int(raw) 之前拦下（否则 OverflowError/ValueError 打崩请求线程）
        for bad in (-5, 1000, "30", None, True, [15], 1.5, float('inf'), float('nan')):
            with self.assertRaises(HTTPError) as ctx:
                self.request('/system/sleep-timer', {"minutes": bad}, headers)
            self.assertEqual(ctx.exception.code, 400, bad)

    def test_sleep_timer_fire_clears_state_and_spawns_sleep(self):
        self.mon.sleep_timer_deadline = time.time() + 60
        self.mon.sleep_timer = threading.current_thread()   # fire 只认自己所属的 Timer 线程
        with patch.object(system, "spawn_power") as spawn:
            self.mon._fire_sleep_timer()
        spawn.assert_called_once_with("sleep")
        self.assertIsNone(self.mon.sleep_timer_deadline)
        self.assertIsNone(self.mon.sleep_timer)

    def test_sleep_timer_fire_swallows_spawn_failure(self):
        self.mon.sleep_timer_deadline = time.time() + 60
        self.mon.sleep_timer = threading.current_thread()
        with patch.object(system, "spawn_power", side_effect=OSError("boom")):
            self.mon._fire_sleep_timer()   # 不应抛出
        self.assertIsNone(self.mon.sleep_timer_deadline)

    def test_keep_awake_unsupported_platform_returns_400(self):
        with patch.object(system, "keep_awake_supported", return_value=False):
            code, resp = self.mon.set_keep_awake(True)
        self.assertEqual(code, 400)
        self.assertFalse(self.mon.keep_awake)

    def test_keep_awake_follows_working_sessions_and_persists(self):
        calls = []
        with patch.object(system, "keep_awake_supported", return_value=True), \
                patch.object(system, "set_keep_awake", side_effect=lambda on: calls.append(on)):
            self.mon.set_keep_awake(True)   # 无 working 会话：不开持有
            self.assertEqual(calls, [])
            self.sess.state = "working"
            self.sess.last_event_ts = time.time()
            self.mon._apply_keep_awake()
            self.assertEqual(calls, [True])
            self.assertTrue(self.mon.awake_held)
            self.sess.state = "idle"
            self.mon._apply_keep_awake()
            self.assertEqual(calls, [True, False])
            self.assertFalse(self.mon.awake_held)
        data = json.loads((self.root / ".claude" / "claude-sessions" / "power.json")
                          .read_text(encoding="utf-8"))
        self.assertTrue(data["keep_awake"])

    def test_sleep_timer_stale_fire_aborts_without_clearing_replacement(self):
        # 旧 Timer 的 cancel 来不及时 fire 仍会跑：发现自己已被新定时替换就作废，
        # 不清新状态、不执行睡眠
        new_timer = threading.Timer(900, lambda: None)
        try:
            self.mon.sleep_timer_deadline = time.time() + 900
            self.mon.sleep_timer = new_timer
            with patch.object(system, "spawn_power") as spawn:
                self.mon._fire_sleep_timer()   # 当前线程不是 new_timer
            spawn.assert_not_called()
            self.assertEqual(self.mon.sleep_timer, new_timer)
            self.assertIsNotNone(self.mon.sleep_timer_deadline)
        finally:
            new_timer.cancel()


class SSEDisconnectTests(unittest.TestCase):
    def test_client_abort_does_not_escape_handler(self):
        # Windows 上客户端断开抛 ConnectionAbortedError(10053)，不应冒泡成 traceback
        mon = monitor.Monitor(600)
        handler = monitor.make_handler(mon, 3)

        class AbortingWfile:
            def write(self, data):
                raise ConnectionAbortedError(10053, "你的主机中的软件中止了一个已建立的连接")

            def flush(self):
                pass

        fake = SimpleNamespace(
            wfile=AbortingWfile(),
            send_response=lambda *a: None,
            send_header=lambda *a: None,
            end_headers=lambda *a: None,
            _snapshot=lambda only: {"seq": 1, "session": None, "type": "snapshot", "data": {}},
        )
        handler._sse(fake, None)   # 不应抛出
        self.assertEqual(mon.subscribers, [])

    def test_queue_full_marks_subscriber_overflowed(self):
        # 队列满时不再静默丢事件：标记溢出，由 SSE 循环断开强制全量对账
        mon = monitor.Monitor(600)
        mon.first_scan_done = True
        sess = monitor.Session("sid-1", Path("x.jsonl"))
        q = queue.Queue(maxsize=1)
        mon.subscribers.append(q)
        mon.emit(sess, "user_message", {"text": "a"})
        self.assertFalse(getattr(q, "overflowed", False))
        mon.emit(sess, "user_message", {"text": "b"})   # 队列已满，第二条被丢弃并标记
        self.assertTrue(q.overflowed)

    def test_sse_disconnects_overflowed_subscriber(self):
        # 溢出标记置位后 SSE 循环立即结束并移除订阅者（客户端重连走 snapshot 对账）
        mon = monitor.Monitor(600)
        handler = monitor.make_handler(mon, 3)
        writes = []

        def snapshot(only):
            mon.subscribers[0].overflowed = True   # q 已注册、尚未进入事件循环
            return {"seq": 1, "session": None, "type": "snapshot", "data": {}}

        fake = SimpleNamespace(
            wfile=SimpleNamespace(write=lambda data: writes.append(data), flush=lambda: None),
            send_response=lambda *a: None,
            send_header=lambda *a: None,
            end_headers=lambda *a: None,
            _snapshot=snapshot,
        )
        handler._sse(fake, None)   # 不 hang、不抛出
        self.assertEqual(mon.subscribers, [])


if __name__ == "__main__":
    unittest.main()
