import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from claude_sessions import app, config, secret_rules


TOKEN = 'ghp_' + 'A' * 36


class SecretReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.claude = self.base / 'config'
        self.projects = self.claude / 'projects'
        self.projects.mkdir(parents=True)
        self.repo = self.base / 'repo'

    def transcript(self, directory, sid, *records):
        path = self.projects / directory / f'{sid}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b''.join(json.dumps(record).encode() + b'\n' for record in records))
        return path

    @staticmethod
    def record(cwd, text=TOKEN):
        record = {'type': 'user', 'message': {'role': 'user', 'content': text}}
        if cwd is not None:
            record['cwd'] = str(cwd)
        return record

    def scan(self, *paths, **options):
        from claude_sessions import secret_report

        sids = options.pop('sids', {path.stem for path in paths})
        return secret_report.scan_project(self.claude, str(self.repo), iter(paths), sids, **options)

    def test_removed_cli_rejects_old_command_without_starting_monitor(self):
        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        original = path.read_bytes()
        with (patch.object(config, 'CLAUDE_DIR', self.claude),
              patch.object(sys, 'argv', ['monitor.py', 'secrets', '--project', str(self.repo)]),
              patch.object(app, 'Monitor', side_effect=AssertionError('不应启动服务')),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as exc):
            app.main()
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(path.read_bytes(), original)

    def test_只读报告合并同一行同一规则的普通和签名命中(self):
        path = self.transcript('target', UUID(int=1), self.record(self.repo, '普通消息'), {
            'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'text', 'text': f'{TOKEN} {TOKEN}'},
                {'type': 'thinking', 'thinking': TOKEN, 'signature': 'fixture-signature'},
            ]},
        })
        original = path.read_bytes()
        (self.claude / 'settings.json').write_text('无效设置，不应读取', encoding='utf-8')
        result = self.scan(path)
        self.assertEqual(result, {'findings': [{
            'sid': path.stem, 'line': 2, 'rule': 'github-token', 'count': 3, 'linkable': True,
        }], 'scanned': 1, 'skipped': 0, 'incomplete': False})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_只读指定主文件且冲突目录不进入检测(self):
        parent = self.transcript('target', UUID(int=1), self.record(self.repo, 'main'))
        nested = self.transcript('nested', UUID(int=2), self.record(self.repo / 'sub', 'nested'))
        tree = self.transcript('tree', UUID(int=3),
                               self.record(self.repo / '.claude/worktrees/w/sub', 'worktree'))
        children = Path('target') / parent.stem / 'subagents'
        agent = self.transcript(children, 'agent-123abc', self.record(None, 'agent'))
        other = self.base / 'repo-other'
        self.transcript(children, 'agent-abc123', self.record(other, 'foreign agent'))
        unselected = self.transcript('adjacent', parent.stem, self.record(other, 'foreign'))
        unknown = self.transcript('missing', UUID(int=4), self.record(None, 'unknown'))
        conflict = self.transcript('target', UUID(int=5), self.record(self.repo, 'conflict first'),
                                   self.record(other, 'conflict middle'), self.record(self.repo, 'conflict last'))
        conflict_child = self.transcript(Path('target') / conflict.stem / 'subagents',
                                         'agent-a', self.record(None, 'foreign parent'))
        opened, seen = set(), []
        open_path, inspect = Path.open, secret_rules.SecretRules.inspect

        def check_open(path, *args, **kwargs):
            opened.add(path)
            return open_path(path, *args, **kwargs)

        def observe(rules, record):
            seen.append(record['message']['content'])
            return inspect(rules, record)

        with patch.object(Path, 'open', check_open), patch.object(secret_rules.SecretRules, 'inspect', observe):
            result = self.scan(parent, nested, tree, unknown, conflict)
        self.assertTrue({parent, nested, tree, agent} <= opened)
        self.assertFalse({unselected, conflict_child} & opened)
        self.assertCountEqual(seen, ['main', 'nested', 'worktree', 'agent'])
        self.assertEqual(result, {'findings': [], 'scanned': 4, 'skipped': 3, 'incomplete': True})

    def test_子代理只有唯一父会话才可导航(self):
        duplicate = UUID(int=1)
        unique = UUID(int=2)
        parents = [self.transcript(directory, sid, self.record(self.repo))
                   for directory, sid in [('one', duplicate), ('two', duplicate), ('three', unique)]]
        for parent in parents:
            self.transcript(Path(parent.parent.name) / parent.stem / 'subagents',
                            'agent-123abc', self.record(None))
        findings = self.scan(*parents, sids={str(unique)})['findings']
        self.assertCountEqual([(row['sid'], row['linkable']) for row in findings], [
            (str(duplicate), False), (str(duplicate), False),
            (f'{duplicate}::agent-123abc', False), (f'{duplicate}::agent-123abc', False),
            (str(unique), True), (f'{unique}::agent-123abc', True),
        ])
        finding = self.scan(parents[0], sids=set())['findings'][0]
        self.assertFalse(finding['linkable'])  # 另一个同 ID 文件可能根本不在本项目里。

    def test_其它位置已登记的同ID子代理不生成链接(self):
        parent = self.transcript('target', UUID(int=1), self.record(self.repo))
        child = self.transcript(parent.with_suffix('') / 'subagents', 'agent-abc', self.record(None))
        sid = f'{parent.stem}::{child.stem}'
        old = self.projects / 'other' / parent.stem / 'subagents' / child.name
        for paths, linkable in [((), True), ((child,), True), ((old,), False), ((child, old), False)]:
            with self.subTest(paths=paths):
                result = self.scan(parent, registered_agents={sid: paths})
                self.assertEqual(result['findings'], [
                    {'sid': parent.stem, 'line': 1, 'rule': 'github-token', 'count': 1, 'linkable': True},
                    {'sid': sid, 'line': 1, 'rule': 'github-token', 'count': 1, 'linkable': linkable},
                ])
                self.assertEqual(result['scanned'], 2)
                self.assertFalse(result['incomplete'])

    @unittest.skipUnless(os.name == 'nt', 'Windows glob 会发现大小写不同的扩展名')
    def test_跳过不符合约定的子代理文件不能冒充已查完(self):
        parent = self.transcript('target', UUID(int=1), self.record(self.repo))
        children = parent.with_suffix('') / 'subagents'
        children.mkdir(parents=True)
        (children / 'AGENT-abc.JSONL').write_bytes(parent.read_bytes())
        result = self.scan(parent)
        self.assertEqual(result['scanned'], 1)
        self.assertEqual(result['skipped'], 1)
        self.assertTrue(result['incomplete'])

    def test_拒绝越界和链接且不开文件(self):
        outside = self.base / 'outside'
        outside.mkdir()
        escaped = outside / f'{UUID(int=1)}.jsonl'
        escaped.write_bytes(json.dumps(self.record(self.repo)).encode() + b'\n')
        junction = self.projects / 'junction'
        if os.name == 'nt':
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(outside)],
                           check=True, capture_output=True)
            self.addCleanup(junction.rmdir)
        else:
            junction.symlink_to(outside, target_is_directory=True)
        hardlink = self.projects / 'directory' / escaped.name
        hardlink.parent.mkdir()
        os.link(escaped, hardlink)
        unsafe_layout = self.transcript(Path('directory') / 'too-deep', UUID(int=2), self.record(self.repo))
        with patch.object(Path, 'open', side_effect=AssertionError('不应打开不安全的文件')):
            result = self.scan(escaped, junction / escaped.name, hardlink, unsafe_layout)
        self.assertEqual(result, {'findings': [], 'scanned': 0, 'skipped': 4, 'incomplete': True})

    def test_导航身份核对与扫描器一致(self):
        from claude_sessions.secret_report import checked_transcript_identity

        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        agent = self.transcript(path.with_suffix('') / 'subagents', 'agent-abc', self.record(None))
        for item in (path, agent):
            info = item.stat()
            self.assertEqual(checked_transcript_identity(self.claude, item), (info.st_dev, info.st_ino))
        alias = path.with_stem(str(UUID(int=2)))
        os.link(path, alias)
        for item in (alias, path, self.claude / 'outside.jsonl'):
            with self.assertRaises((OSError, ValueError)):
                checked_transcript_identity(self.claude, item)

    def test_预检证实归属前不检测不完整或歧义的行(self):
        for tail in [b'{', b'{"cwd":"side","cwd":"other"}\n', b'[]\n', b'{"value":NaN}\n', b'\xff\n']:
            with self.subTest(tail=tail):
                path = self.transcript('target', UUID(int=1), self.record(self.repo))
                with path.open('ab') as source:
                    source.write(tail)
                with patch.object(secret_rules.SecretRules, 'inspect', side_effect=AssertionError('预检未完成')):
                    self.assertEqual(self.scan(path), {
                        'findings': [], 'scanned': 0, 'skipped': 1, 'incomplete': True,
                    })

    def test_同大小同修改时间的外部内容不能绕过行摘要验证(self):
        from claude_sessions import secret_report

        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        foreign = self.transcript('unselected', UUID(int=2), self.record(self.base / 'peer')).read_bytes()
        original = path.stat()
        self.assertEqual(len(foreign), original.st_size)
        lines = secret_report._lines
        passes = 0

        def mutate_before_second_pass(*args):
            nonlocal passes
            passes += 1
            if passes == 2:
                path.write_bytes(foreign)
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            yield from lines(*args)

        with (patch.object(secret_report, '_lines', mutate_before_second_pass),
              patch.object(secret_rules.SecretRules, 'inspect', side_effect=AssertionError('外部内容不能进入规则'))):
            self.assertEqual(self.scan(path), {'findings': [], 'scanned': 0, 'skipped': 1, 'incomplete': True})
        self.assertEqual(passes, 2)

    def test_文件变动时丢弃本文件的全部命中(self):
        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        inspect = secret_rules.SecretRules.inspect

        def append_while_scanning(rules, record):
            with path.open('ab') as source:
                source.write(b'{}\n')
            return inspect(rules, record)

        with patch.object(secret_rules.SecretRules, 'inspect', append_while_scanning):
            self.assertEqual(self.scan(path), {'findings': [], 'scanned': 0, 'skipped': 1, 'incomplete': True})

    def test_字节行数和单行上限包含两遍读取(self):
        from claude_sessions.secret_report import ScanBudget

        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        size = path.stat().st_size
        for budget in [ScanBudget(max_bytes=size * 2 - 1), ScanBudget(max_lines=1),
                       ScanBudget(max_line_bytes=size - 1)]:
            with self.subTest(budget=budget):
                self.assertEqual(self.scan(path, budget=budget), {
                    'findings': [], 'scanned': 0, 'skipped': 1, 'incomplete': True,
                })
        result = self.scan(path, budget=ScanBudget(max_bytes=size * 2, max_lines=2, max_line_bytes=size))
        self.assertEqual(len(result['findings']), 1)
        self.assertFalse(result['incomplete'])

    def test_目录预算计算非转录条目且保留已验证主文件(self):
        from claude_sessions.secret_report import ScanBudget

        parent = self.transcript('target', UUID(int=1), self.record(self.repo))
        children = parent.with_suffix('') / 'subagents'
        children.mkdir(parents=True)
        (children / 'extra.txt').touch()
        agent = self.transcript(children, 'agent-1', self.record(None))
        result = self.scan(parent, budget=ScanBudget(max_entries=2))
        self.assertTrue(result['incomplete'])
        self.assertEqual([f['sid'] for f in result['findings']], [parent.stem])
        result = self.scan(parent, budget=ScanBudget(max_entries=3))
        self.assertFalse(result['incomplete'])
        self.assertCountEqual([f['sid'] for f in result['findings']], [parent.stem, f'{parent.stem}::{agent.stem}'])

    def test_核验后消失的子代理目录要标记为部分完成(self):
        parent = self.transcript('target', UUID(int=1), self.record(self.repo))
        children = parent.with_suffix('') / 'subagents'
        children.mkdir(parents=True)
        scandir = os.scandir

        def remove_after_stat(path):
            if path == children:
                children.rmdir()
            return scandir(path)

        with patch.object(os, 'scandir', remove_after_stat):
            result = self.scan(parent)
        self.assertEqual(result['scanned'], 1)
        self.assertTrue(result['incomplete'])

    def test_密集候选不会进入规则排序且保留其他文件的稳定结果(self):
        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        dense = self.transcript('target', UUID(int=2), self.record(self.repo, f'{TOKEN} ' * 10_000))
        inspect = secret_rules.SecretRules.inspect

        def verify_sparse(rules, record):
            self.assertEqual(record['message']['content'], TOKEN, '密集候选进入了规则排序')
            return inspect(rules, record)

        with patch.object(secret_rules.SecretRules, 'inspect', verify_sparse):
            result = self.scan(path, dense)
        self.assertEqual(result, {'findings': [{
            'sid': path.stem, 'line': 1, 'rule': 'github-token', 'count': 1, 'linkable': True,
        }], 'scanned': 1, 'skipped': 1, 'incomplete': True})

    def test_报告上限和调用方给定的部分状态(self):
        from claude_sessions.secret_report import ScanBudget

        older = self.transcript('target', UUID(int=1), self.record(self.repo), self.record(None))
        path = self.transcript('target', UUID(int=2), self.record(self.repo))
        result = self.scan(older, path, budget=ScanBudget(max_findings=1))
        self.assertEqual([(f['sid'], f['line']) for f in result['findings']], [(older.stem, 1)])
        self.assertEqual(result['scanned'], 1)
        self.assertTrue(result['incomplete'])
        result = self.scan(path, incomplete=True)
        self.assertEqual(result['scanned'], 1)
        self.assertTrue(result['incomplete'])

    def test_空子代理目录读取耗时也计入软预算(self):
        from claude_sessions import secret_report

        parent = self.transcript('target', UUID(int=1), self.record(self.repo))
        children = parent.with_suffix('') / 'subagents'
        children.mkdir(parents=True)
        scandir = os.scandir
        now = 0.0

        def slow_directory(path):
            nonlocal now
            if path == children:
                now = 21.0
            return scandir(path)

        with (patch.object(secret_report.time, 'monotonic', lambda: now),
              patch.object(os, 'scandir', slow_directory)):
            result = self.scan(parent)
        self.assertEqual(result['scanned'], 1)
        self.assertTrue(result['incomplete'])

    def test_超时发生在检测内时不得发布不稳定文件的命中(self):
        from claude_sessions import secret_report

        path = self.transcript('target', UUID(int=1), self.record(self.repo))
        inspect = secret_rules.SecretRules.inspect
        now = 0.0

        def advance(rules, record):
            nonlocal now
            now = 21.0
            return inspect(rules, record)

        with (patch.object(secret_report.time, 'monotonic', lambda: now),
              patch.object(secret_rules.SecretRules, 'inspect', advance)):
            self.assertEqual(self.scan(path), {'findings': [], 'scanned': 0, 'skipped': 1, 'incomplete': True})

    def test_项目组件及报告可安全回显的会话ID(self):
        from claude_sessions.secret_report import project_contains, valid_sid

        project = str(self.repo)
        self.assertTrue(project_contains(project, project))
        self.assertTrue(project_contains(project, str(self.repo / 'sub')))
        self.assertTrue(project_contains(project, str(self.repo / '.worktrees' / 'name')))
        self.assertFalse(project_contains(project, str(self.base / 'repo-other')))
        self.assertFalse(project_contains(project, 'repo'))
        self.assertFalse(project_contains(project, project + '\0'))
        self.assertFalse(project_contains('?', project))
        self.assertEqual(project_contains(project, str(self.base / 'REPO')), os.name == 'nt')
        self.assertEqual(project_contains(project, project + '\\sub'), os.name == 'nt')
        if os.name == 'nt':
            for cwd in (project + '\\NUL', project + '\\sub:stream', project + '\\sub.',
                        '\\\\?\\' + project):
                self.assertFalse(project_contains(project, cwd))
        sid = str(UUID(int=1))
        for valid in [sid, f'{sid}::agent-af09']:
            self.assertTrue(valid_sid(valid))
        for invalid in ['agent-123', sid + '\n', f'{sid}::agent-../../abc', f'{sid}::agent-zz',
                        f'{sid}::agent-', f'{sid}.jsonl', TOKEN]:
            self.assertFalse(valid_sid(invalid))
