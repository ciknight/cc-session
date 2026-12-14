"""仅在固定本地 NTFS 上，持续拒绝写入并按句柄原子替换转录。"""
from __future__ import annotations

import ctypes as c
import re
import sys
import uuid
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from pathlib import Path
from typing import BinaryIO


class RewriteGuardError(OSError):
    """平台保护失败；不携带路径或系统报错原文。"""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


_READ = 0x80000000
_WRITE = 0x40000000
_DELETE = 0x10000
_READ_CONTROL = 0x20000
_READ_ATTRIBUTES = 0x80
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 1, 2, 4
_OPEN_EXISTING, _CREATE_NEW = 3, 1
_DIRECTORY, _REPARSE, _ENCRYPTED = 0x10, 0x400, 0x4000
_BACKUP_SEMANTICS, _OPEN_REPARSE_POINT = 0x02000000, 0x00200000
_DISK = 1
# 另请求完整性、资源声明、策略、信任标签及访问过滤 ACE；不读审计 SACL。
_ACCESS_SECURITY_INFORMATION = 0x1F7
_SE_FILE_OBJECT, _SE_DACL_PROTECTED = 1, 0x1000
_WRITE_DAC, _DACL, _UNPROTECTED_DACL = 0x40000, 0x4, 0x20000000
_INVALID_HANDLE = c.c_void_p(-1).value


class _FileInformation(c.Structure):
    _fields_ = [('attributes', w.DWORD), ('creation', w.FILETIME), ('access', w.FILETIME),
                ('write', w.FILETIME), ('volume', w.DWORD), ('size_high', w.DWORD),
                ('size_low', w.DWORD), ('links', w.DWORD), ('id_high', w.DWORD),
                ('id_low', w.DWORD)]


class _SecurityAttributes(c.Structure):
    _fields_ = [('length', w.DWORD), ('descriptor', w.LPVOID), ('inherit', w.BOOL)]


class _RenameInformation(c.Structure):
    _fields_ = [('flags', w.DWORD), ('root', w.HANDLE), ('length', w.DWORD),
                ('name', w.WCHAR * 1)]


class _Windows:
    def __init__(self):
        kernel = c.WinDLL('kernel32', use_last_error=True)
        advapi = c.WinDLL('advapi32', use_last_error=True)
        self.create = self._bind(kernel, 'CreateFileW', w.HANDLE, w.LPCWSTR, w.DWORD,
                                 w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
        self.close = self._bind(kernel, 'CloseHandle', w.BOOL, w.HANDLE)
        self.information = self._bind(kernel, 'GetFileInformationByHandle', w.BOOL,
                                      w.HANDLE, c.POINTER(_FileInformation))
        self.file_type = self._bind(kernel, 'GetFileType', w.DWORD, w.HANDLE)
        self.final_name = self._bind(kernel, 'GetFinalPathNameByHandleW', w.DWORD,
                                     w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
        self.drive_type = self._bind(kernel, 'GetDriveTypeW', w.UINT, w.LPCWSTR)
        self.volume_info = self._bind(kernel, 'GetVolumeInformationByHandleW', w.BOOL,
                                      w.HANDLE, w.LPWSTR, w.DWORD, w.LPVOID, w.LPVOID,
                                      w.LPVOID, w.LPWSTR, w.DWORD)
        self.set_info = self._bind(kernel, 'SetFileInformationByHandle', w.BOOL,
                                   w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
        self.current_process = self._bind(kernel, 'GetCurrentProcess', w.HANDLE)
        self.duplicate = self._bind(kernel, 'DuplicateHandle', w.BOOL, w.HANDLE, w.HANDLE,
                                    w.HANDLE, c.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD)
        self.local_free = self._bind(kernel, 'LocalFree', w.HLOCAL, w.HLOCAL)
        self.lock = self._bind(kernel, 'LockFile', w.BOOL, w.HANDLE, w.DWORD, w.DWORD,
                               w.DWORD, w.DWORD)
        self.security = self._bind(advapi, 'GetSecurityInfo', w.DWORD, w.HANDLE, c.c_int,
                                   w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID,
                                   c.POINTER(w.LPVOID))
        self.set_security = self._bind(advapi, 'SetSecurityInfo', w.DWORD, w.HANDLE, c.c_int,
                                       w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID)
        self.get_control = self._bind(advapi, 'GetSecurityDescriptorControl', w.BOOL,
                                      w.LPVOID, c.POINTER(w.WORD), c.POINTER(w.DWORD))
        self.set_control = self._bind(advapi, 'SetSecurityDescriptorControl', w.BOOL,
                                      w.LPVOID, w.WORD, w.WORD)
        self.get_dacl = self._bind(advapi, 'GetSecurityDescriptorDacl', w.BOOL, w.LPVOID,
                                   c.POINTER(w.BOOL), c.POINTER(w.LPVOID), c.POINTER(w.BOOL))
        self.to_sddl = self._bind(advapi, 'ConvertSecurityDescriptorToStringSecurityDescriptorW',
                                  w.BOOL, w.LPVOID, w.DWORD, w.DWORD,
                                  c.POINTER(w.LPVOID), w.LPVOID)

    @staticmethod
    def _bind(dll, symbol, result, *params):
        fn = getattr(dll, symbol)
        fn.restype = result
        fn.argtypes = params
        return fn

    def opened(self, path, access, share, *, flags=_OPEN_REPARSE_POINT,
               disposition=_OPEN_EXISTING, attributes=None):
        handle = self.create(path, access, share, attributes, disposition, flags, None)
        if handle == _INVALID_HANDLE:
            _raise_windows()
        return handle

    def info(self, handle):
        result = _FileInformation()
        if self.file_type(handle) != _DISK or not self.information(handle, c.byref(result)):
            raise RewriteGuardError('unsupported')
        return result

    def stream(self, handle, writable):
        import msvcrt
        import os

        process = self.current_process()
        copy = w.HANDLE()
        if not self.duplicate(process, handle, process, c.byref(copy), 0, False, 2):
            _raise_windows()
        mode = 'r+b' if writable else 'rb'
        try:
            fd = msvcrt.open_osfhandle(copy.value, os.O_BINARY | (os.O_RDWR if writable else os.O_RDONLY))
        except OSError:
            self.close(copy)
            raise
        try:
            return os.fdopen(fd, mode)
        except Exception:
            os.close(fd)
            raise

    @contextmanager
    def descriptor(self, handle):
        result = w.LPVOID()
        if self.security(handle, _SE_FILE_OBJECT, _ACCESS_SECURITY_INFORMATION,
                         None, None, None, None, c.byref(result)):
            raise RewriteGuardError('unsupported')
        try:
            yield result
        finally:
            self.local_free(result)

    def dacl(self, descriptor):
        acl = w.LPVOID()
        present, defaulted = w.BOOL(), w.BOOL()
        if (not self.get_dacl(descriptor, c.byref(present), c.byref(acl), c.byref(defaulted))
                or not present or not acl):
            raise RewriteGuardError('unsupported')
        return acl

    def acl_signature(self, descriptor):
        self.dacl(descriptor)
        control, revision = w.WORD(), w.DWORD()
        if not self.get_control(descriptor, c.byref(control), c.byref(revision)):
            raise RewriteGuardError('unsupported')
        result = w.LPVOID()
        if not self.to_sddl(descriptor, 1, _ACCESS_SECURITY_INFORMATION, c.byref(result), None):
            raise RewriteGuardError('unsupported')
        try:
            sddl = c.wstring_at(result)
        finally:
            self.local_free(result)
        # 仅允许普通 NTFS ACL 与完整性标签，不推断条件 ACE 或其他策略的等价性。
        if not re.fullmatch(r'O:[\w-]+G:[\w-]+D:[A-Z]*(?:\((?:A|D);[A-Z]*;[\w-]+;;;[\w-]+\))*'
                            r'(?:S:[A-Z]*(?:\(ML;[A-Z]*;[A-Z]+;;;[\w-]+\))*)?', sddl):
            raise RewriteGuardError('unsupported')
        # 自动继承历史位不是权限；保留保护位、各 ACE 及其继承来源。
        sddl = re.sub(r'D:P?(?:AR|AI)*(?=\(|S:|$)', 'D:', sddl, count=1)
        return bool(control.value & _SE_DACL_PROTECTED), sddl


def _raise_windows(*, rename=False):
    code = c.get_last_error()
    if code in (32, 33):  # ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION
        status = 'busy'
    elif code in (2, 3, 303):
        status = 'stale'
    elif rename and code in (1, 50, 87, 120, 124):
        status = 'unsupported'
    else:
        status = 'failed'
    raise RewriteGuardError(status)


def _drive_path(path):
    path = Path(path)
    if not re.fullmatch(r'[A-Za-z]:\\', path.anchor) or len(path.parts) < 2:
        raise RewriteGuardError('unsupported')
    for name in path.parts[1:]:
        if name.endswith(('.', ' ')) or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
            raise RewriteGuardError('unsupported')
    return path


def _is_fixed_ntfs(win, root, handle):
    fs = c.create_unicode_buffer(32)
    return (win.drive_type(root) == 3 and  # DRIVE_FIXED
            win.volume_info(handle, None, 0, None, None, None, fs, len(fs)) and
            fs.value == 'NTFS')


def _volume_root(win, handle):
    name = c.create_unicode_buffer(128)
    size = win.final_name(handle, name, len(name), 1)  # VOLUME_NAME_GUID
    if not 0 < size < len(name) or not re.fullmatch(r'\\\\\?\\Volume\{[0-9a-fA-F-]+\}\\', name.value):
        raise RewriteGuardError('unsupported')  # 例如 SUBST 指向分区中的子目录
    return name.value


def _identity(info):
    return info.volume, info.id_high, info.id_low


def _snapshot(info):
    return (_identity(info), info.size_high, info.size_low,
            info.write.dwHighDateTime, info.write.dwLowDateTime, info.attributes, info.links)


class RewriteGuard:
    """源句柄与暂存句柄都由外层上下文持有，直到提交后的新路径也受保护。"""

    def __init__(self, win, stack, path, parent, handle, info):
        self._win, self._stack = win, stack
        self._path, self._parent = path, parent
        self._handle, self._before = handle, _snapshot(info)
        self._stage_handle = None
        self._source_acl = None
        self._committed = False
        self.source: BinaryIO = stack.enter_context(win.stream(handle, writable=False))

    def open_stage(self) -> BinaryIO:
        if self._stage_handle is not None:
            raise RewriteGuardError('failed')
        win = self._win
        name = self._parent + '.redact-' + uuid.uuid4().hex + '.tmp'
        # 直接以源文件的权限创建，不把暂存转录暴露给父目录的更宽默认 ACL。
        with win.descriptor(self._handle) as descriptor:
            self._source_acl = win.acl_signature(descriptor)
            if not win.set_control(descriptor, _SE_DACL_PROTECTED, _SE_DACL_PROTECTED):
                raise RewriteGuardError('unsupported')
            attributes = _SecurityAttributes(c.sizeof(_SecurityAttributes), descriptor, False)
            handle = win.opened(name, _READ | _WRITE | _DELETE | _WRITE_DAC, _SHARE_READ,
                                disposition=_CREATE_NEW, attributes=c.byref(attributes))
        self._stage_handle = handle
        self._stack.callback(win.close, handle)
        self._stack.callback(self._discard_stage)
        info = win.info(handle)
        if (info.attributes & (_REPARSE | _DIRECTORY | _ENCRYPTED) or info.links != 1 or
                info.volume != self._before[0][0]):
            raise RewriteGuardError('unsupported')
        with win.descriptor(handle) as staged:
            if win.acl_signature(staged) != (True, self._source_acl[1]):
                raise RewriteGuardError('unsupported')
        if not self._source_acl[0]:
            # 只对空文件恢复继承；若计算出的实际 ACL 不同，不向此对象写任何内容。
            with win.descriptor(self._handle) as descriptor:
                if (win.acl_signature(descriptor) != self._source_acl or
                        win.set_security(handle, _SE_FILE_OBJECT, _DACL | _UNPROTECTED_DACL,
                                         None, None, win.dacl(descriptor), None)):
                    raise RewriteGuardError('unsupported')
            with win.descriptor(handle) as staged:
                if win.acl_signature(staged) != self._source_acl:
                    raise RewriteGuardError('unsupported')
        self._stage = self._stack.enter_context(win.stream(handle, writable=True))
        return self._stage

    def _discard_stage(self):
        if not self._committed:
            # 只删除本句柄创建的对象，不按可变化的名字删除。
            delete = w.BOOL(True)
            if not self._win.set_info(self._stage_handle, 4, c.byref(delete), c.sizeof(delete)):
                _raise_windows()

    def commit(self) -> None:
        if self._stage_handle is None or self._committed:
            raise RewriteGuardError('failed')
        self._stage.flush()
        win = self._win
        with win.descriptor(self._handle) as source, win.descriptor(self._stage_handle) as stage:
            if (win.acl_signature(source) != self._source_acl or
                    win.acl_signature(stage) != self._source_acl):
                raise RewriteGuardError('stale')
        name = self._path.encode('utf-16-le')
        length = _RenameInformation.name.offset + len(name)
        buffer = c.create_string_buffer(length + 2)
        rename = _RenameInformation.from_buffer(buffer)
        rename.flags = 3  # FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS
        rename.length = len(name)
        c.memmove(c.addressof(buffer) + _RenameInformation.name.offset, name, len(name))
        # 使用仍固定的目录链与真实卷名复核，不重新跟随盘符或 reparse point。
        current = win.opened(self._path, _READ_ATTRIBUTES, _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE)
        try:
            if _snapshot(win.info(current)) != self._before:
                raise RewriteGuardError('stale')
            if not win.set_info(self._stage_handle, 22, buffer, length):  # FileRenameInfoEx
                _raise_windows(rename=True)
            self._committed = True
        finally:
            win.close(current)


@contextmanager
def open_rewrite_guard(path: Path):
    """获取路径链与写入保护；不支持时不退化为 os.replace。"""
    if sys.platform != 'win32':
        raise RewriteGuardError('unsupported')
    path = _drive_path(path)
    try:
        win = _Windows()
    except (AttributeError, OSError):
        raise RewriteGuardError('unsupported') from None
    if win.drive_type(path.anchor) != 3:
        raise RewriteGuardError('unsupported')
    with ExitStack() as stack:
        def open_directory(name):
            # NTFS 打开目标目录以更新目录项，需要共享写；不共享删除，固定目录名。
            handle = win.opened(name, _READ, _SHARE_READ | _SHARE_WRITE,
                                flags=_OPEN_REPARSE_POINT | _BACKUP_SEMANTICS)
            stack.callback(win.close, handle)
            info = win.info(handle)
            if not (info.attributes & _DIRECTORY) or info.attributes & _REPARSE:
                raise RewriteGuardError('unsupported')
            return handle, info.volume

        root, volume = open_directory('\\\\?\\' + path.anchor)
        if not _is_fixed_ntfs(win, path.anchor, root):
            raise RewriteGuardError('unsupported')
        parent = _volume_root(win, root)
        for component in path.parts[1:-1]:
            parent += component
            _, directory_volume = open_directory(parent)
            if directory_volume != volume:
                raise RewriteGuardError('unsupported')
            parent += '\\'
        target = parent + path.name
        source = win.opened(target, _READ | _READ_CONTROL, _SHARE_READ | _SHARE_DELETE)
        stack.callback(win.close, source)
        info = win.info(source)
        if info.volume != volume or info.attributes & (_DIRECTORY | _REPARSE | _ENCRYPTED) or info.links != 1:
            raise RewriteGuardError('unsupported')
        # 读/删共享不排斥第二个工具改写者。在 EOF 之外占同一字节，随句柄释放。
        if not win.lock(source, 0, 0x7FFFFFFF, 1, 0):
            _raise_windows()
        yield RewriteGuard(win, stack, target, parent, source, info)
