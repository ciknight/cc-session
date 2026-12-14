"""独立进程用 Win32 句柄检验固定 NTFS 上的共享与替换语义。"""
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest.mock import patch

from claude_sessions import secret_write_guard as guard


_CHILD = r'''
import ctypes as c
from ctypes import wintypes as w
import mmap
import os
import sys
from pathlib import Path

kernel = c.WinDLL('kernel32', use_last_error=True)
create = kernel.CreateFileW
create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
create.restype = w.HANDLE
reopen = kernel.ReOpenFile
reopen.argtypes = (w.HANDLE, w.DWORD, w.DWORD, w.DWORD)
reopen.restype = w.HANDLE
close = kernel.CloseHandle
close.argtypes = (w.HANDLE,)
bad = c.c_void_p(-1).value
read, append = 0x80000000, 4
path, repo, directory = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
held = None

for line in sys.stdin:
    cmd = line.strip()
    if cmd == 'exit':
        break
    if cmd in ('hold_writer', 'hold_reader', 'hold_reader_no_delete', 'append',
               'reopen_old', 'append_stage'):
        if cmd == 'reopen_old':
            handle = reopen(held, append, 7, 0)
        else:
            target = next(path.parent.glob('*.tmp')) if cmd == 'append_stage' else path
            handle = create(str(target), read if cmd.startswith('hold_reader') else append,
                            3 if cmd == 'hold_reader_no_delete' else 7, None, 3, 0, None)
        if handle == bad:
            result = c.get_last_error()
        else:
            result = 0
            if cmd.startswith('hold_'):
                held = handle
            else:
                close(handle)
    elif cmd == 'release':
        close(held)
        held = None
        result = 0
    elif cmd == 'hold_writable_mapping':
        with path.open('r+b') as stream:
            mapped = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE)
        result = 0
    elif cmd == 'release_mapping':
        mapped.close()
        result = 0
    elif cmd == 'write':
        with path.open('ab') as stream:
            stream.write(b'{"after":true}\n')
        result = 0
    elif cmd == 'rename_directory':
        try:
            directory.rename(directory.with_name('moved'))
        except OSError as e:
            result = e.winerror
        else:
            result = 0
    elif cmd == 'second_guard':
        sys.path.insert(0, repo)
        from claude_sessions.secret_write_guard import open_rewrite_guard, RewriteGuardError
        try:
            with open_rewrite_guard(path):
                result = 'acquired'
        except RewriteGuardError as exc:
            result = exc.status
    print(result, flush=True)
'''


@unittest.skipUnless(sys.platform == 'win32', 'Win32 NTFS 实测')
class NtfsGuardTests(unittest.TestCase):
    before = b'{"first":1}\r\n{"second":2}\n'
    after = b'{"first":0}\r\n{"second":2}\n'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get('SECRET_TEST_TMPDIR'))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parent = self.root / 'parent'
        self.parent.mkdir()
        self.layer = self.parent / 'nested'
        self.layer.mkdir()
        self.path = self.layer / 'sample.jsonl'
        self.path.write_bytes(self.before)

    def child(self, *, directory=None):
        repo = Path(__file__).resolve().parents[1]
        proc = subprocess.Popen([sys.executable, '-I', '-u', '-c', _CHILD,
                                 str(self.path), str(repo), str(directory or self.layer)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_child, proc)
        return proc

    @staticmethod
    def stop_child(proc):
        if proc.poll() is None:
            try:
                proc.communicate('exit\n', timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        proc.stdin.close()
        proc.stdout.close()

    def ask(self, proc, command):
        proc.stdin.write(command + '\n')
        proc.stdin.flush()
        # Windows 管道不支持 select；线程只负责为握手读行设置超时。
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                response = executor.submit(proc.stdout.readline).result(timeout=10)
            except TimeoutError:
                proc.kill()
                raise
        self.assertTrue(response, command)
        return response.strip()

    def test_ntfs_guard_rejects_existing_and_new_writers_through_replace(self):
        proc = self.child()
        self.assertEqual(self.ask(proc, 'hold_writer'), '0')
        with self.assertRaises(guard.RewriteGuardError) as err:
            with guard.open_rewrite_guard(self.path):
                self.fail('原有写句柄尚未释放')
        self.assertEqual(err.exception.status, 'busy')
        self.assertEqual(self.ask(proc, 'release'), '0')
        self.assertEqual(self.ask(proc, 'hold_reader'), '0')
        identity = self.path.stat().st_ino
        with guard.open_rewrite_guard(self.path) as locked:
            self.assertEqual(locked.source.read(), self.before)
            self.assertEqual(self.ask(proc, 'reopen_old'), '32')
            self.assertEqual(self.ask(proc, 'append'), '32')
            stage = locked.open_stage()
            stage.write(self.after)
            self.assertEqual(self.ask(proc, 'append_stage'), '32')
            locked.commit()
            self.assertEqual(self.ask(proc, 'append'), '32')
            self.assertEqual(self.ask(proc, 'reopen_old'), '32')
            self.assertEqual(self.ask(proc, 'release'), '0')
        self.assertNotEqual(self.path.stat().st_ino, identity)
        self.assertEqual(self.path.read_bytes(), self.after)
        self.assertEqual(self.ask(proc, 'write'), '0')
        self.assertEqual(self.path.read_bytes(), self.after + b'{"after":true}\n')
        self.assertEqual(list(self.layer.iterdir()), [self.path])

    def test_reader_without_delete_share_does_not_force_an_unprotected_replace(self):
        proc = self.child()
        self.assertEqual(self.ask(proc, 'hold_reader_no_delete'), '0')
        with guard.open_rewrite_guard(self.path) as locked:
            locked.open_stage().write(self.after)
            with self.assertRaises(guard.RewriteGuardError) as err:
                locked.commit()
            self.assertEqual(err.exception.status, 'busy')
            self.assertEqual(self.ask(proc, 'append'), '32')
        self.assertEqual(self.ask(proc, 'release'), '0')
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(list(self.layer.iterdir()), [self.path])

    def test_writable_mapping_without_original_file_handle_is_busy(self):
        proc = self.child()
        self.assertEqual(self.ask(proc, 'hold_writable_mapping'), '0')
        with self.assertRaises(guard.RewriteGuardError) as err:
            with guard.open_rewrite_guard(self.path):
                self.fail('尚有可写内存映射')
        self.assertEqual(err.exception.status, 'busy')
        self.assertEqual(self.ask(proc, 'release_mapping'), '0')
        with guard.open_rewrite_guard(self.path):
            pass

    def test_second_tool_writer_cannot_claim_source_or_replacement(self):
        proc = self.child()
        with guard.open_rewrite_guard(self.path) as locked:
            self.assertEqual(self.ask(proc, 'second_guard'), 'busy')
            locked.open_stage().write(self.after)
            locked.commit()
            self.assertEqual(self.ask(proc, 'second_guard'), 'busy')
        self.assertEqual(self.ask(proc, 'second_guard'), 'acquired')

    def test_pins_immediate_parent_and_ancestor_against_rename(self):
        near, far = self.child(), self.child(directory=self.parent)
        with guard.open_rewrite_guard(self.path):
            self.assertNotEqual(self.ask(near, 'rename_directory'), '0')
            self.assertNotEqual(self.ask(far, 'rename_directory'), '0')
        self.assertEqual(self.ask(near, 'rename_directory'), '0')
        self.assertEqual(self.ask(far, 'rename_directory'), '0')

    def test_hardlink_and_directory_junction_fail_closed(self):
        link = self.layer / 'other.jsonl'
        os.link(self.path, link)
        with self.assertRaises(guard.RewriteGuardError):
            with guard.open_rewrite_guard(self.path):
                self.fail('多硬链接不得写入')
        link.unlink()
        junction = self.root / 'junction'
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(self.parent)],
                       check=True, capture_output=True)
        try:
            with self.assertRaises(guard.RewriteGuardError):
                with guard.open_rewrite_guard(junction / self.layer.name / self.path.name):
                    self.fail('目录重解析点不得写入')
        finally:
            junction.rmdir()
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(list(self.layer.iterdir()), [self.path])

    def test_rejects_unc_and_non_ntfs_without_opening_source(self):
        for path in (Path(r'\\invalid\share\fixture.jsonl'), self.path):
            with self.subTest(path=path), patch.object(guard, '_is_fixed_ntfs', return_value=False):
                with self.assertRaises(guard.RewriteGuardError) as err:
                    with guard.open_rewrite_guard(path):
                        self.fail('未经验证的卷不得写入')
                self.assertEqual(err.exception.status, 'unsupported')
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_restricted_source_dacl_does_not_gain_directory_permissions(self):
        subprocess.run(['icacls.exe', str(self.path), '/deny', '*S-1-1-0:(X)'],
                       check=True, capture_output=True)
        before = subprocess.check_output(['icacls.exe', str(self.path)])
        try:
            with guard.open_rewrite_guard(self.path) as locked:
                locked.open_stage().write(self.after)
                locked.commit()
        except guard.RewriteGuardError as err:
            self.assertEqual(err.status, 'unsupported')
            self.assertEqual(self.path.read_bytes(), self.before)
        else:
            self.assertEqual(self.path.read_bytes(), self.after)
        self.assertEqual(subprocess.check_output(['icacls.exe', str(self.path)]), before)
        self.assertEqual(list(self.layer.iterdir()), [self.path])

    def test_default_dacl_keeps_inheritance_after_replacement(self):
        with guard.open_rewrite_guard(self.path) as locked:
            locked.open_stage().write(self.after)
            locked.commit()
        subprocess.run(['icacls.exe', str(self.layer), '/grant', '*S-1-1-0:(OI)(RX)'],
                       check=True, capture_output=True)
        after = subprocess.check_output(['icacls.exe', str(self.path)])
        self.assertIn(b'(I)(RX)', after)

    def test_guard_and_real_rules_redact_fixture_then_are_idempotent(self):
        from claude_sessions.secret_rewrite import rewrite_file
        from claude_sessions.secret_rules import SecretRules

        prefix = b' {"type":"user","message":{"content":"first line"}}\r\n'
        sample = b' {"type":"user","message":{"content":"fixture-only-value"}}\n'
        self.path.write_bytes(prefix + sample)
        kwargs = dict(selection=None, mark_key=None, allow_write=lambda source: True)
        rules = SecretRules(known_values=('fixture-only-value',))
        result = rewrite_file(self.path, rules, **kwargs)
        self.assertEqual(result.status, 'changed')
        self.assertEqual(result.counts, {'known-value': 1})
        self.assertEqual(self.path.read_bytes(), prefix +
                         b'{"type":"user","message":{"content":"<redacted-token>"}}\n')
        final_id = self.path.stat().st_ino
        self.assertEqual(rewrite_file(self.path, rules, **kwargs).status, 'unchanged')
        self.assertEqual(self.path.stat().st_ino, final_id)

    def test_ntfs_guard_rechecks_source_name_before_commit(self):
        moved = self.layer / 'moved.jsonl'
        with self.assertRaises(guard.RewriteGuardError) as err:
            with guard.open_rewrite_guard(self.path) as locked:
                locked.open_stage().write(self.after)
                self.path.rename(moved)
                self.path.write_bytes(self.before)
                locked.commit()
        self.assertEqual(err.exception.status, 'stale')
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(moved.read_bytes(), self.before)
        self.assertEqual(set(self.layer.iterdir()), {self.path, moved})

    def test_stage_is_removed_on_failure_without_replacing_source(self):
        with self.assertRaises(RuntimeError):
            with guard.open_rewrite_guard(self.path) as locked:
                locked.open_stage().write(self.after)
                raise RuntimeError('synthetic interruption')
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(list(self.layer.iterdir()), [self.path])
