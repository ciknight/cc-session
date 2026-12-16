"""网页密钥替换：项目范围、版本令牌、活跃写入者与写入保护。"""
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import monitor
from claude_sessions import config, core, secret_processes, secret_rewrite


TOKEN_A = 'ghp_' + 'A' * 36
TOKEN_B = 'ghp_' + 'B' * 36
PARENT_SID = '11111111-1111-1111-1111-111111111111'
CHILD_SID = '22222222-2222-2222-2222-222222222222'


class _FileGuard:
    """跨平台替身；提交前关闭句柄，避免 Windows CRT 不共享删除。"""

    def __init__(self, path):
        self.path = path
        self.stage_path = path.with_name(path.name + '.stage')
        self.source = None
        self.stage = None

    def open(self):
        @contextmanager
        def context():
            with self.path.open('rb') as source:
                self.source = source
                try:
                    yield self
                finally:
                    if self.stage is not None and not self.stage.closed:
                        self.stage.close()
                    self.stage_path.unlink(missing_ok=True)
        return context()

    def open_stage(self):
        self.stage = self.stage_path.open('x+b')
        return self.stage

    def commit(self):
        self.stage.close()
        self.source.close()
        os.replace(self.stage_path, self.path)


def _fake_rewrite_file(path, rules, *, selection=None, mark_key=None,
                       allow_write=None, guard_factory=None, **kwargs):
    return secret_rewrite.rewrite_file(
        path, rules, selection=selection, mark_key=mark_key,
        allow_write=allow_write, guard_factory=lambda p: _FileGuard(p).open(), **kwargs)


class SecretReplaceHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        cfg = patch.object(config, 'CLAUDE_DIR', self.root / '.claude')
        cfg.start()
        self.addCleanup(cfg.stop)
        self.mon = monitor.Monitor(600)
        self.server = ThreadingHTTPServer(
            ('127.0.0.1', 0), monitor.make_handler(self.mon, 3))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _stamp(self, path):
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    def _record(self, text, project=None):
        return {'cwd': str(project or self.project), 'type': 'user',
                'message': {'role': 'user', 'content': text}}

    def _add_main(self, sid, texts, *, directory=None, project=None, name=None):
        project = project or self.project
        path = (config.CLAUDE_DIR / 'projects' / (directory or project.name)
                / f'{sid}.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b''.join(
            (json.dumps(self._record(text, project)) + '\n').encode() for text in texts))
        sess = monitor.Session(sid, path)
        sess.cwd = str(project)
        sess.offset = path.stat().st_size
        sess.file_stamp = self._stamp(path)
        self.mon.sessions[str(path)] = sess
        return path, sess

    def _add_child(self, parent_path, parent_sid, agent_name, text):
        path = parent_path.with_suffix('') / 'subagents' / f'{agent_name}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((json.dumps({'isSidechain': True, 'type': 'user',
                                      'message': {'role': 'user', 'content': text}}) + '\n').encode())
        sid = f'{parent_sid}::{agent_name}'
        sess = monitor.Session(sid, path)
        sess.is_subagent = True
        sess.parent_id = parent_sid
        sess.offset = path.stat().st_size
        sess.file_stamp = self._stamp(path)
        self.mon.sessions[str(path)] = sess
        return path, sess

    def _post(self, path, data, headers=None):
        hs = {'Content-Type': 'application/json'}
        if headers:
            hs.update(headers)
        if isinstance(data, str):
            body = data.encode()
        else:
            body = json.dumps(data).encode()
        req = Request(self.base + path, data=body, headers=hs, method='POST')
        return urlopen(req)

    def _error(self, path, data, headers=None):
        with self.assertRaises(HTTPError) as caught:
            self._post(path, data, headers)
        error = caught.exception
        body = error.read().decode()
        return error.code, json.loads(body)

    def _scan(self, project=None):
        with self._post('/projects/secret-scan',
                        {'project': str(project or self.project)}) as response:
            return json.load(response)

    def _finding(self, report, line, rule='github-token'):
        found = [row for row in report['findings']
                 if row['line'] == line and row['rule'] == rule]
        self.assertEqual(len(found), 1)
        return found[0]

    def _body(self, finding, sid=None, project=None):
        return {'project': str(project or self.project),
                'sid': sid or finding['sid'], 'line': finding['line'],
                'rule': finding['rule'], 'version': finding['version']}

    def _replace(self, body, headers=None):
        with self._post('/projects/secret-replace', body, headers) as response:
            return response.status, json.load(response)

    def test_scan_details_and_version_never_leak_token(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        self._add_main(sid, [f'前缀 {TOKEN_A} 后缀'])
        with self._post('/projects/secret-scan', {'project': str(self.project)}) as response:
            raw = response.read().decode()
        self.assertNotIn(TOKEN_A, raw)
        report = json.loads(raw)
        row = self._finding(report, 1)
        self.assertEqual(row['count'], 1)
        self.assertEqual(row['editable_count'], 1)
        self.assertTrue(row['linkable'])
        self.assertEqual(len(row['version']), 64)
        detail, = row['details']
        self.assertEqual(detail['location'], '消息正文')
        self.assertEqual(detail['length'], len(TOKEN_A))
        self.assertTrue(detail['editable'])
        self.assertIn('<redacted-token>', detail['snippet'])
        self.assertIn('前缀', detail['snippet'])
        self.assertNotIn(TOKEN_A, detail['snippet'])

    def test_replace_only_selected_line_and_rule_then_rescans(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        path, sess = self._add_main(sid, [TOKEN_A, TOKEN_B])
        report = self._scan()
        row = self._finding(report, 1)
        with patch.object(core, 'rewrite_file', side_effect=_fake_rewrite_file):
            status, data = self._replace(self._body(row))
        self.assertEqual(status, 200)
        self.assertEqual(data, {'status': 'changed', 'counts': {'github-token': 1}})
        lines = [json.loads(line)['message']['content']
                 for line in path.read_bytes().splitlines()]
        self.assertEqual(lines, ['<redacted-token>', TOKEN_B])
        self.assertIsNot(self.mon.sessions[str(path)], sess)
        remaining = self._scan()
        self.assertEqual([(row['line'], row['rule']) for row in remaining['findings']],
                         [(2, 'github-token')])
        self.assertNotIn(TOKEN_A, json.dumps(remaining))

    def test_replace_rejects_stale_version_or_changed_file_without_writing(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        path, _ = self._add_main(sid, [TOKEN_A])
        row = self._finding(self._scan(), 1)
        body = self._body(row)
        with path.open('ab') as stream:
            stream.write((json.dumps(self._record('追加')) + '\n').encode())
        original = path.read_bytes()
        with patch.object(core, 'rewrite_file', side_effect=AssertionError('不应改写')):
            status, data = self._error('/projects/secret-replace', body)
        self.assertEqual((status, data), (409, {'status': 'stale'}))
        self.assertEqual(path.read_bytes(), original)
        bad = dict(body, version='0' * 64)
        status, data = self._error('/projects/secret-replace', bad)
        self.assertEqual((status, data), (409, {'status': 'stale'}))
        self.assertEqual(path.read_bytes(), original)

    def test_replace_busy_for_active_session_hosted_or_registered_writer(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        path, sess = self._add_main(sid, [TOKEN_A])
        body = self._body(self._finding(self._scan(), 1))
        original = path.read_bytes()
        checks = []
        sess.state = 'working'
        checks.append(self._error('/projects/secret-replace', body))
        sess.state = 'idle'
        self.mon.busy.add(sid)
        checks.append(self._error('/projects/secret-replace', body))
        self.mon.busy.discard(sid)
        self.mon.starting_sids.add(sid)
        checks.append(self._error('/projects/secret-replace', body))
        self.mon.starting_sids.discard(sid)
        self.mon.remote_queues[sid] = object()
        checks.append(self._error('/projects/secret-replace', body))
        self.mon.remote_queues.pop(sid)
        self.mon.hosted_by_sid[sid] = SimpleNamespace(status='running', proc=None)
        checks.append(self._error('/projects/secret-replace', body))
        self.mon.hosted_by_sid.pop(sid)
        self.mon.hosted_by_sid[sid] = SimpleNamespace(status='exited', proc=None)
        sess.buf = b'partial'
        checks.append(self._error('/projects/secret-replace', body))
        sess.buf = b''
        with patch.object(secret_processes, 'probe_registered_writers',
                          return_value=SimpleNamespace(reliable=True, processes=(object(),),
                                                       close=lambda: None)):
            checks.append(self._error('/projects/secret-replace', body))
        with patch.object(secret_processes, 'probe_registered_writers',
                          return_value=SimpleNamespace(reliable=False, processes=(),
                                                       close=lambda: None)):
            checks.append(self._error('/projects/secret-replace', body))
        for status, data in checks:
            self.assertEqual((status, data), (423, {'status': 'busy'}))
        self.assertEqual(path.read_bytes(), original)
        self.assertNotIn(sid, self.mon.secret_rewriting)

    def test_replace_maps_web_switch_and_rewrite_statuses(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        path, _ = self._add_main(sid, [TOKEN_A])
        body = self._body(self._finding(self._scan(), 1))
        with patch.object(config, 'SECRET_WEB_REPLACE', False):
            with patch.object(core, 'rewrite_file', side_effect=AssertionError('不应改写')):
                status, data = self._error('/projects/secret-replace', body)
        self.assertEqual((status, data), (501, {'status': 'unsupported'}))
        original = path.read_bytes()
        cases = [('unchanged', 200, {'status': 'unchanged'}),
                 ('stale', 409, {'status': 'stale'}),
                 ('invalid', 409, {'status': 'invalid'}),
                 ('busy', 423, {'status': 'busy'}),
                 ('unsupported', 501, {'status': 'unsupported'}),
                 ('failed', 500, {'status': 'failed'})]
        for result, code, expected in cases:
            with self.subTest(result=result):
                with patch.object(core, 'rewrite_file',
                                  return_value=secret_rewrite.RewriteResult(result)):
                    if code == 200:
                        status, data = self._replace(body)
                    else:
                        status, data = self._error('/projects/secret-replace', body)
                self.assertEqual((status, data), (code, expected))
        self.assertEqual(path.read_bytes(), original)
        self.assertIn(TOKEN_A, path.read_text(encoding='utf-8'))

    def test_replace_validation_origin_and_concurrent_slot(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        self._add_main(sid, [TOKEN_A])
        body = self._body(self._finding(self._scan(), 1))
        self.assertEqual(self._error('/projects/secret-replace', body,
                                     {'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self._error('/projects/secret-replace', body,
                                     {'Origin': 'http://outside.invalid'})[0], 403)
        self.assertEqual(self._error('/projects/secret-replace?x=1', body)[0], 400)
        self.assertEqual(self._error('/projects/secret-replace',
                                     dict(body, extra=True))[0], 400)
        for field, value in [('line', True), ('line', '1'), ('line', 0),
                             ('rule', 'unknown-rule'), ('version', 'abc'),
                             ('version', 'A' * 64), ('sid', 'not-a-uuid')]:
            with self.subTest(field=field, value=value):
                self.assertEqual(self._error('/projects/secret-replace',
                                             dict(body, **{field: value}))[0], 400)
        duplicate = '{"project":' + json.dumps(body['project']) + ',"project":' \
            + json.dumps(body['project']) + ',"sid":"' + sid \
            + '","line":1,"rule":"github-token","version":"' + body['version'] + '"}'
        self.assertEqual(self._error('/projects/secret-replace', duplicate)[0], 400)
        other = self.root / 'other-unregistered'
        other.mkdir()
        status, data = self._error('/projects/secret-replace',
                                   dict(body, project=str(other)))
        self.assertEqual((status, data), (404, {'error': '该项目未登记在看板中'}))

        entered, release = threading.Event(), threading.Event()
        results = []

        def hold(*args, **kwargs):
            entered.set()
            release.wait(5)
            return secret_rewrite.RewriteResult('unchanged')

        def first():
            try:
                results.append(self._replace(body))
            except Exception as exc:  # pragma: no cover - 失败时帮助定位
                results.append(exc)
        with patch.object(core, 'rewrite_file', side_effect=hold):
            worker = threading.Thread(target=first, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                status, data = self._error('/projects/secret-replace', body)
                self.assertEqual((status, data),
                                 (429, {'error': '已有密钥替换在运行，请稍后重试'}))
            finally:
                release.set()
                worker.join(timeout=3)
        self.assertEqual(results, [(200, {'status': 'unchanged'})])

    def test_non_linkable_sid_or_missing_session_rejected(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        self._add_main(sid, [TOKEN_A])
        other_project = self.root / 'project-other'
        other_project.mkdir()
        self._add_main(sid, [TOKEN_A], directory='project-other',
                       project=other_project)
        row = self._finding(self._scan(), 1)
        self.assertFalse(row['linkable'])
        body = self._body(row)
        original = row['sid']
        status, data = self._error('/projects/secret-replace', body)
        self.assertEqual((status, data), (409, {'status': 'stale'}))
        missing = dict(body, sid='33333333-3333-3333-3333-333333333333')
        status, data = self._error('/projects/secret-replace', missing)
        self.assertEqual((status, data), (404, {'status': 'not_found'}))
        self.assertEqual(original, row['sid'])

    def test_subagent_replace_checks_parent_state_and_parent_writer_probe(self):
        parent_path, parent = self._add_main(PARENT_SID, ['父会话正文'])
        child_path, child = self._add_child(parent_path, PARENT_SID, 'agent-abc', TOKEN_A)
        report = self._scan()
        row = self._finding(report, 1)
        self.assertEqual(row['sid'], f'{PARENT_SID}::agent-abc')
        self.assertTrue(row['linkable'])
        body = self._body(row)
        parent.state = 'working'
        status, data = self._error('/projects/secret-replace', body)
        self.assertEqual((status, data), (423, {'status': 'busy'}))
        parent.state = 'idle'
        called = []

        def probe(_claude_dir, check_sid):
            called.append(check_sid)
            return SimpleNamespace(reliable=True, processes=(), close=lambda: None)

        with patch.object(secret_processes, 'probe_registered_writers', side_effect=probe), \
                patch.object(core, 'rewrite_file', side_effect=_fake_rewrite_file):
            status, data = self._replace(body)
        self.assertEqual(status, 200)
        self.assertEqual(data['status'], 'changed')
        self.assertTrue(called)
        self.assertEqual(set(called), {PARENT_SID})
        self.assertIn('<redacted-token>', child_path.read_text(encoding='utf-8'))
        self.assertIsNot(self.mon.sessions[str(child_path)], child)
        self.assertIs(self.mon.sessions[str(parent_path)], parent)

    @unittest.skipUnless(os.name == 'nt', '需 Windows NTFS 写入保护')
    def test_real_windows_guard_rewrites_selected_finding(self):
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        path, _ = self._add_main(sid, [TOKEN_A])
        body = self._body(self._finding(self._scan(), 1))
        status, data = self._replace(body)
        self.assertEqual(status, 200)
        self.assertEqual(data, {'status': 'changed', 'counts': {'github-token': 1}})
        self.assertIn('<redacted-token>', path.read_text(encoding='utf-8'))
        self.assertNotIn(TOKEN_A, path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()